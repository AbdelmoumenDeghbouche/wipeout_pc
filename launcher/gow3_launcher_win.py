#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""WipEout Omega Collection launcher for Windows and Linux (Tkinter), from gow3_pc's launcher.

Every setting of the port in one window: the game folder and saves, gow3.ini (upscaler,
preset, output, effects), start-up options passed to run.py as environment variables
(frame rate, presentation, HDR, ...), mods, third-party patches and controls.
Launcher options live in %APPDATA%/gow3-launcher/settings.json (~/.config/gow3-launcher on Linux).

Frozen with PyInstaller (packaging/windows/package.sh) the same WipEout.exe also runs the
game without the window (`--play`), run.py (`--run`) and the preparation scripts (`--script`),
so a packaged port needs no Python installation.
"""
import base64
import contextlib
import glob
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import queue
import re
import shlex
import runpy
import shutil
import stat
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
import zipfile

WINDOWS = sys.platform == 'win32'
import ctypes  # GDI on Windows, fontconfig elsewhere
# Windows without a cursor of their own show the X root window's, which XWayland leaves blank.
ARROW = '' if WINDOWS else 'left_ptr'
if WINDOWS:
    # AMD hybrid laptops: this layer hides the NVIDIA GPU from Vulkan and the game stays black (#263).
    os.environ.setdefault('VK_LOADER_LAYERS_DISABLE', 'VK_LAYER_AMD_switchable_graphics')
FROZEN = getattr(sys, 'frozen', False)
PORT_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PORT_DIR / 'scripts'))
import graphics_options  # noqa: E402  (scripts/)
import online_host  # noqa: E402  (scripts/)
import save_backup  # noqa: E402  (scripts/)
import steam_shortcut  # noqa: E402  (scripts/)
from patches import game_profile, game_sfo  # noqa: E402  (scripts/)
from prepare import load_sfo  # noqa: E402  (scripts/)
DATA_DIR = Path(os.environ.get('GOW3_DATA_DIR', PORT_DIR))
CONFIG_DIR = (Path(os.environ.get('APPDATA', Path.home())) if WINDOWS else
              Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')) / 'wipeout-launcher'
if (DATA_DIR / 'settings.json').is_file():  # #203 portable: the launcher's settings stay next to it
    CONFIG_DIR = DATA_DIR
CONFIG_FILE = CONFIG_DIR / 'settings.json'
WINDOW_POSITION = CONFIG_DIR / 'window.json'  # #151: the launcher's last position
MOD_PRESETS = DATA_DIR / 'mods_presets.json'
APP_NAME = 'WipEout Omega Collection'
MAX_LOG_LINES = 6000
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
# The game and everything it starts form one process group, ended together (GameJob).
NEW_GROUP = {} if WINDOWS else {'start_new_session': True}
UI_FONT, MONO_FONT, SERIF_FONT = 'Segoe UI', 'Consolas', 'Georgia'
# This build; GitHub release tags are windows-v<VERSION>.
VERSION = '0.2.82'
RELEASES_API = 'https://api.github.com/repos/AbdelmoumenDeghbouche/wipeout_pc/releases/latest'
RELEASES_PAGE = 'https://github.com/AbdelmoumenDeghbouche/wipeout_pc/releases/latest'
# The support box (Launcher.support_popup), as the README's Donate section.
REPO_PAGE = 'https://github.com/AbdelmoumenDeghbouche/wipeout_pc'
KOFI_URL = 'https://ko-fi.com/abd_dbh'
PAYPAL_EMAIL = 'a.deghbouche@esi-sba.dz'
# Requests from the support box go to the maintainer's private Discord channel (a webhook: it can
# post there, not read).
REQUESTS_HOOK = base64.b64decode('aHR0cHM6Ly9kaXNjb3JkLmNvbS9hcGkvd2ViaG9va3MvMTU3OTQ1MzMzMDY4ODgzNTYxNi9XMXdUbjROX2lwMHJBQ3VBMUxqcTNvUmJKaS1td2RMZEhyank2TGNCQWNySHBGMEs3UEZrcUhlNzk0TTg1UXhQVUJQSA==').decode()
UPDATE_DIR = Path(tempfile.gettempdir()) / 'gow3-update'
# Never copied over an installation by an update (the package does not hold them either).
USER_FILES = ('user', 'out', 'mods', 'gow3.ini', 'mods.json', 'mods_presets.json', 'patches.json', 'last_run.log')
# The title face (Russo One), next to gow3.ico; main() registers it for this process only.
FONT_FILE = PORT_DIR / 'launcher' / 'RussoOne-Regular.ttf'
FR_PRIVATE = 0x10


# ---------------------------------------------------------------------------------------------
# Command line roles of the frozen executable.

def attach_stdio():
    """A windowed executable starts without sys.stdout; inherited pipes or a console still exist."""
    if not WINDOWS:
        return
    import msvcrt
    for name, std in (('stdout', -11), ('stderr', -12)):
        if getattr(sys, name) is not None:
            continue
        stream = None
        handle = ctypes.windll.kernel32.GetStdHandle(std)
        if handle and handle != ctypes.c_void_p(-1).value:
            try:
                stream = open(msvcrt.open_osfhandle(handle, os.O_WRONLY), 'w', encoding='utf-8',
                              errors='replace', buffering=1)
            except OSError:
                stream = None
        setattr(sys, name, stream or open(os.devnull, 'w'))


class QuietStream:
    """Writes to `stream` and drops what the system refuses: a front-end such as QuiverLauncher may
    close the pipe that holds the output, and print() then raised OSError 22 (#63)."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        try:
            return self.stream.write(text)
        except OSError:
            return len(text)

    def flush(self):
        with contextlib.suppress(OSError):
            self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def load_mods():
    """Use the disk loader in every role; PyInstaller's importer otherwise wins over sys.path.
    Adapted from Kristian Andreev's PR #234."""
    path = PORT_DIR / 'scripts' / 'mods.py'
    if not FROZEN or not path.is_file():
        return importlib.import_module('mods')
    previous = sys.modules.get('mods')
    if previous and getattr(previous, '__file__', None) == str(path):
        return previous
    spec = importlib.util.spec_from_file_location('mods', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules['mods'] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if previous is None:
            sys.modules.pop('mods', None)
        else:
            sys.modules['mods'] = previous
        raise RuntimeError('Could not load scripts/mods.py. Reinstall the complete port update.') from None
    return module


def run_role(argv):
    """--run [args]: run.py; --script <file> [args]: a preparation script. Returns an exit code."""
    attach_stdio()
    for stream in (sys.stdout, sys.stderr):  # keep messages in order with the game's output
        try:
            stream.reconfigure(encoding='utf-8', line_buffering=True)
        except (AttributeError, ValueError):
            pass
    sys.stdout, sys.stderr = QuietStream(sys.stdout), QuietStream(sys.stderr)
    if argv[0] == '--script':
        path, sys.argv = argv[1], argv[1:]
    else:
        path = str(PORT_DIR / 'run.py')
        sys.argv = [path, *argv[1:]]
    if argv[0] == '--run':
        try:
            load_mods()
        except RuntimeError as error:
            print(str(error), file=sys.stderr, flush=True)
            return 1
    try:
        runpy.run_path(path, run_name='__main__')
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
    return 0


def run_command():
    """The command that starts run.py: this executable when frozen, else Python."""
    return [sys.executable, '--run'] if FROZEN else [sys.executable, str(PORT_DIR / 'run.py')]


def find_tool(name):
    """A port executable: bin/ in a packaged build, out/ in a source checkout (as run.py looks)."""
    return next((str(p) for p in (PORT_DIR / 'bin' / name, PORT_DIR / 'out' / name) if p.is_file()), None)


def parse_gpu_list(text):
    """One tuple per line of `gow3-gpu-capabilities --list`: index, name, type and, from the tools
    that print them, the game's multisampling default on that driver ('off' or 'on') and '1' on
    the GPU the game picks without GOW3_GPU_ID. Other lines are skipped."""
    rows = [line.split('\t') for line in text.splitlines()]
    return [tuple(row) for row in rows if len(row) >= 3 and row[0].isdigit()]


def chosen_gpu(gpus, gpu_id):
    """The row of parse_gpu_list the game will run on: the Graphics card setting when it is in the
    list, else the GPU the tool marks as the game's pick; None when neither is known."""
    chosen = [row for row in gpus if row[0] == str(gpu_id)]
    return (chosen or [row for row in gpus if len(row) > 4 and row[4] == '1'] or [None])[0]


def no_msaa_options(gpus, gpu_id):
    """NO_MSAA with Automatic naming the chosen card and the game's decision for it."""
    row = chosen_gpu(gpus, gpu_id)
    if row is None or len(row) < 4 or row[3] not in ('off', 'on'):
        return list(NO_MSAA)
    label = _('Automatic ({}: off)' if row[3] == 'off' else 'Automatic ({}: on)').format(row[1])
    return [('', (label,))] + NO_MSAA[1:]


def list_gpus():
    """The Vulkan GPUs in the order the game numbers them, or [] when the tool cannot tell."""
    tool = find_tool('gow3-gpu-capabilities' + ('.exe' if WINDOWS else ''))
    if not tool:
        return []
    try:
        done = subprocess.run([tool, '--list'], capture_output=True, text=True, timeout=5,
                              creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_gpu_list(done.stdout) if done.returncode == 0 else []


# ---------------------------------------------------------------------------------------------
# Languages: every text is written in English with the Russian next to it; the other
# languages are in gow3_lang.py, keyed by the English text.

sys.path.insert(0, str(Path(__file__).resolve().parent))
import button_icons  # noqa: E402
import gow3_lang  # noqa: E402

LANG = 'en'
FONT_LOADED = False  # set by main() for the window; the command-line roles never need the font


WARN = '  ⚠'  # marks a risky choice; the text before it is translated as usual


def monitor_under_pointer(root):
    """(x, y, width, height) of the monitor holding the mouse pointer, from xrandr; zeros if unknown."""
    try:
        text = subprocess.run(['xrandr', '--query'], capture_output=True, text=True, timeout=3,
                              env=host_environment()).stdout
    except (OSError, subprocess.SubprocessError):
        return 0, 0, 0, 0
    pointer_x, pointer_y = root.winfo_pointerxy()
    monitors = [(x, y, width, height) for width, height, x, y in
                (tuple(map(int, match.groups())) for match in
                 re.finditer(r' connected (?:primary )?(\d+)x(\d+)\+(\d+)\+(\d+)', text))]
    for x, y, width, height in monitors:
        if x <= pointer_x < x + width and y <= pointer_y < y + height:
            return x, y, width, height
    return monitors[0] if monitors else (0, 0, 0, 0)


def pick_fonts(families):
    """Prefer installed desktop fonts, ending with Tk's portable font aliases."""
    global UI_FONT, MONO_FONT, SERIF_FONT, FONT_LOADED
    available = set(families)
    # Registration can succeed in fontconfig even when Tk uses the X core font backend.
    FONT_LOADED = FONT_LOADED and 'Russo One' in available
    pick = lambda names: next((name for name in names if name in available), names[-1])
    UI_FONT = pick(('Segoe UI', 'Helvetica Neue', 'Noto Sans', 'DejaVu Sans', 'Helvetica'))
    MONO_FONT = pick(('Consolas', 'Menlo', 'Noto Sans Mono', 'DejaVu Sans Mono', 'Courier'))
    SERIF_FONT = pick(('Georgia', 'Noto Serif', 'DejaVu Serif', 'Times'))


def positive_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (ValueError, TypeError):
        return None


def x11_font_dpi(root):
    """The Xft resource shared by X11/XWayland desktops, independent of screen millimeters."""
    from ctypes.util import find_library
    try:
        library = find_library('X11')
        if not library:
            return None
        x11 = ctypes.CDLL(library)
        x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], ctypes.c_void_p
        x11.XGetDefault.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        x11.XGetDefault.restype = ctypes.c_char_p
        x11.XCloseDisplay.argtypes, x11.XCloseDisplay.restype = [ctypes.c_void_p], ctypes.c_int
        display = x11.XOpenDisplay(os.fsencode(root.winfo_screen()))
        if not display:
            return None
        try:
            return positive_number(x11.XGetDefault(display, b'Xft', b'dpi'))
        finally:
            x11.XCloseDisplay(display)
    except (AttributeError, OSError):
        return None


def x11_window_scale():
    """Fallback for desktops whose window scale is separate from their font DPI."""
    value = os.environ.get('GDK_SCALE', '')
    if not value and 'xfce' in (
            os.environ.get('XDG_CURRENT_DESKTOP', '') + os.environ.get('DESKTOP_SESSION', '')).lower():
        try:
            value = subprocess.run(['xfconf-query', '-c', 'xsettings', '-p', '/Gdk/WindowScalingFactor'],
                                   capture_output=True, text=True, timeout=1, env=host_environment()).stdout
        except (OSError, subprocess.SubprocessError):
            pass
    scale = positive_number(value)
    return scale if scale and 1 <= scale <= 4 else 1.0


def desktop_ui_scale(root):
    """Capture the platform scale once; launcher zoom must not change Tk's unit conversion."""
    backend = root.tk.call('tk', 'windowingsystem')
    if backend == 'aqua':
        # Tk uses logical coordinates here; macOS already handles Retina's backing pixels.
        return 1.0
    scale = float(root.tk.call('tk', 'scaling')) * 72.0 / 96.0
    has_native_scale = root.tk.call('info', 'exists', 'tk::scalingPct')
    if has_native_scale:
        scale = (positive_number(root.tk.getvar('tk::scalingPct')) or 100) / 100.0
    if backend == 'x11':
        dpi = x11_font_dpi(root)
        if dpi and 36 <= dpi <= 768:
            # Tk 8.6.15+ converts pixel fonts to points before passing them to Xft.
            # Match that conversion to Xft once, never to the user's 1x/2x override.
            root.tk.call('tk', 'scaling', dpi / 72.0)
            scale = max(scale, dpi / 96.0) if has_native_scale else dpi / 96.0
        if scale <= 1.05:
            scale = max(scale, x11_window_scale())
    return max(1.0, min(scale, 4.0))


def launcher_ui_scale(mode, desktop_scale=1.0):
    """Manual zoom is absolute in the toolkit's logical coordinates, including on Retina."""
    return float(mode) if mode in ('1', '2') else desktop_scale


def can_update():
    """Windows installs a zip; Linux replaces the AppImage it runs from (Knack #28)."""
    return WINDOWS or bool(os.environ.get('APPIMAGE'))


def host_environment():
    """The environment of the user's session for programs outside the bundle (xdg-open)."""
    env = dict(os.environ)
    for name in ('LD_LIBRARY_PATH', 'PYTHONHOME', 'PYTHONPATH', 'TCL_LIBRARY', 'TK_LIBRARY'):
        env.pop(name, None)
    return env


def open_url(url):
    if WINDOWS:
        webbrowser.open(url)
    else:
        subprocess.Popen(['xdg-open', url], env=host_environment(), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _(en, ru=None):
    if en.endswith(WARN):
        return _(en[:-len(WARN)], ru and ru.removesuffix(WARN)) + WARN
    if LANG == 'ru':
        return ru or en
    return gow3_lang.table(LANG).get(en) or en


def environment_language():
    for name in ('LC_ALL', 'LC_MESSAGES', 'LANG'):
        code = re.match(r'[a-z]{2}', os.environ.get(name, ''))
        if code:
            return code.group()
    return 'en'


def windows_language():
    if not WINDOWS:
        return environment_language()
    try:
        primary = ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3ff
    except (AttributeError, OSError):
        return 'en'
    return gow3_lang.WINDOWS_LANGUAGES.get(primary, 'en')


def register_font(path):
    """Makes a font file available to this process (nothing else sees it): GDI on Windows, fontconfig (which Tk
    uses) elsewhere. False when the file is missing or the system refuses it: the launcher then keeps its
    standard fonts."""
    if not path.is_file():
        return False
    try:
        if WINDOWS:
            return bool(ctypes.windll.gdi32.AddFontResourceExW(str(path), FR_PRIVATE, 0))
        fontconfig = ctypes.CDLL('libfontconfig.so.1')
        fontconfig.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        fontconfig.FcConfigAppFontAddFile.restype = ctypes.c_int
        return bool(fontconfig.FcConfigAppFontAddFile(None, os.fsencode(path)))
    except (AttributeError, OSError):
        return False


# The heading face (Russo One, SIL OFL 1.1, launcher/OFL-RussoOne.txt) covers the Latin-script
# languages; the other scripts keep the launcher's usual families.
LATIN_UI_LANGUAGES = ('en', 'es', 'pt', 'fr', 'de', 'it', 'pl', 'tr')


def heading_face(every_language=False):
    """Whether headings are drawn with the heading face: once its file is registered, in the
    Latin-script languages, or in every language for the game's name."""
    return FONT_LOADED and (every_language or LANG in LATIN_UI_LANGUAGES)


def heading_font(size, fallback=None, every_language=False):
    if heading_face(every_language):
        return ('Russo One', size)
    return (fallback or SERIF_FONT, size)


# ---------------------------------------------------------------------------------------------
# Settings. gow3.ini keys (the game reads them, the in-game menu edits them) and the
# launcher's own settings.json (passed to run.py as environment variables).

INI_FLAGS = {'cheat_double_jumps', 'cheat_very_hard', 'object_motion', 'show_fps', 'vsync', 'async_shaders', 'deferred_readback',
             'stale_readback', 'music', 'music_shuffle', 'music_continue'}
# The graphics keys are also in the in-game menu (Insert / R3+L2); run.py reads the startup ones.
INI_DEFAULTS = {'upscaler': 'fsr3', 'preset': '0', 'dlss_preset': '0',
                'object_motion': '1', 'show_fps': '1', 'output_res': '1920x1080',
                'live_resolution': 'auto', 'display_mode': 'windowed', 'vsync': '1', 'fps_limit': '0',
                'async_shaders': '1', 'deferred_readback': '1', 'stale_readback': '1',
                'render_resolution': 'native', 'engine_fps': '120',
                'frames_queued': '1', 'cheat_very_hard': '0', 'cheat_double_jumps': '0',
                'anisotropy': '0', 'vibration': '100', 'stick_deadzone': '0', 'mouse_prompt_distance': '48', 'mouse_lock': '1',
                'mouse_aim_style': '0', 'mouse_aim_sensitivity': '100', 'music': '1', 'music_shuffle': '1', 'music_continue': '0',
                'music_volume': '100', 'game_music_volume': '100'}
DISPLAY_MODES = [('windowed', ('Windowed',)), ('borderless', ('Borderless',)), ('fullscreen', ('Fullscreen',))]
ANISOTROPY = [('0', ('Game default',)), ('2', ('2x',)), ('4', ('4x',)), ('8', ('8x',)), ('16', ('16x',))]
FPS_LIMITS = [('30', ('30',)), ('40', ('40',)), ('60', ('60',)), ('100', ('100',)), ('120', ('120',)), ('144', ('144',)), ('165', ('165',)), ('240', ('240',)), ('0', ('Unlimited',))]
# The sidebar's pages, top to bottom, and the methods that refresh a page's lists when it is shown.
PAGES = ('home', 'graphics', 'performance', 'game', 'online', 'cheats', 'music', 'controls', 'mods', 'advanced')
PAGE_REFRESH = {'home': ('refresh_status',), 'game': ('refresh_game_patches',), 'music': ('refresh_music',),
                'mods': ('refresh_lists',)}
# #145: XInput buttons (the left stick reads as the D-pad) and what they do in the launcher.
PAD_ACTIONS = ((0x1, 'up'), (0x2, 'down'), (0x4, 'left'), (0x8, 'right'), (0x10, 'play'), (0x20, 'save'),
               (0x100, 'prev_page'), (0x200, 'next_page'), (0x1000, 'select'), (0x2000, 'back'))


def xinput_buttons():
    """The first connected Xbox controller's buttons, None when there is none (LINUX_PAD on Linux)."""
    if not WINDOWS:
        return LINUX_PAD.read()
    global _xinput
    if '_xinput' not in globals():
        _xinput = None
        for name in ('xinput1_4', 'xinput9_1_0'):
            with contextlib.suppress(OSError):
                _xinput = ctypes.WinDLL(name).XInputGetState
                break
    if not _xinput:
        return None
    state = (ctypes.c_ubyte * 16)()  # dwPacketNumber, wButtons, triggers, thumb LX, LY, RX, RY
    for pad in range(4):
        if _xinput(pad, state) == 0:
            buttons, lx, ly = int.from_bytes(bytes(state[4:6]), 'little'), \
                int.from_bytes(bytes(state[8:10]), 'little', signed=True), \
                int.from_bytes(bytes(state[10:12]), 'little', signed=True)
            return buttons | (ly > 16000) | (ly < -16000) << 1 | (lx < -16000) << 2 | (lx > 16000) << 3
    return None


# Knack #28: on Linux the first joystick device (/dev/input/js*, readable without extra groups) gives
# the same bits as xinput_buttons. Its buttons and axes are found by the kernel's codes (JSIOCGBTNMAP,
# JSIOCGAXMAP), so Xbox, PlayStation and Steam Deck pads map alike.
JS_KEYS = {0x130: 0x1000, 0x131: 0x2000, 0x136: 0x100, 0x137: 0x200, 0x13a: 0x20, 0x13b: 0x10,
           0x220: 0x1, 0x221: 0x2, 0x222: 0x4, 0x223: 0x8}  # BTN_SOUTH, EAST, TL, TR, SELECT, START, D-pad
JS_AXES = {0x00: (0x4, 0x8), 0x01: (0x1, 0x2), 0x10: (0x4, 0x8), 0x11: (0x1, 0x2)}  # X, Y, hat X, hat Y
JS_DEFAULT_KEYS = (0x130, 0x131, 0x133, 0x134, 0x136, 0x137, 0x13a, 0x13b, 0x13c, 0x13d, 0x13e)  # xpad order
JS_DEFAULT_AXES = (0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x10, 0x11)


class LinuxPad:
    def __init__(self):
        self.fd, self.keys, self.axes, self.down, self.values, self.centered, self.next_try = \
            None, JS_DEFAULT_KEYS, JS_DEFAULT_AXES, set(), {}, set(), 0.0

    def feed(self, data):
        """js_event records (u32 time, s16 value, u8 type, u8 number), JS_EVENT_INIT ones included.
        #225: a button down at open (JS_EVENT_INIT) and an axis never seen near its middle (one that
        rests at an end, as a trigger or a pedal) are stuck, not pressed: they moved the cursor alone."""
        for offset in range(0, len(data) - 7, 8):
            _time, value, kind, number = struct.unpack_from('<IhBB', data, offset)
            if kind & 0x7f == 1 and number < len(self.keys) and not (kind & 0x80 and value):
                (self.down.add if value else self.down.discard)(self.keys[number])
            elif kind & 0x7f == 2 and number < len(self.axes):
                self.values[self.axes[number]] = value
                if abs(value) < 16000:
                    self.centered.add(self.axes[number])

    def buttons(self):
        bits = 0
        for code in self.down:
            bits |= JS_KEYS.get(code, 0)
        for code, (negative, positive) in JS_AXES.items():
            value = self.values.get(code, 0) if code in self.centered else 0
            bits |= negative if value < -16000 else positive if value > 16000 else 0
        return bits

    def read(self):
        """The buttons now; None without a joystick (looked for every 3 seconds)."""
        if self.fd is None:
            if time.monotonic() < self.next_try:
                return None
            self.next_try = time.monotonic() + 3
            for path in sorted(glob.glob('/dev/input/js*')):
                with contextlib.suppress(OSError):
                    self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    self.keys, self.axes, self.down, self.values, self.centered = \
                        JS_DEFAULT_KEYS, JS_DEFAULT_AXES, set(), {}, set()
                    with contextlib.suppress(OSError, ImportError):
                        import array
                        import fcntl
                        count = array.array('B', [0])
                        fcntl.ioctl(self.fd, 0x80016a12, count)  # JSIOCGBUTTONS
                        keys = array.array('H', [0] * 0x200)
                        fcntl.ioctl(self.fd, 0x84006a34, keys)  # JSIOCGBTNMAP
                        self.keys = tuple(keys[:count[0]])
                        count = array.array('B', [0])
                        fcntl.ioctl(self.fd, 0x80016a11, count)  # JSIOCGAXES
                        axes = array.array('B', [0] * 0x40)
                        fcntl.ioctl(self.fd, 0x80406a32, axes)  # JSIOCGAXMAP
                        self.axes = tuple(axes[:count[0]])
                    break
            if self.fd is None:
                return None
        try:
            while data := os.read(self.fd, 8 * 64):
                self.feed(data)
        except BlockingIOError:
            pass
        except OSError:  # unplugged
            os.close(self.fd)
            self.fd = None
            return None
        return self.buttons()


LINUX_PAD = LinuxPad()
# The custom soundtrack's file types, as src/runtime_music.c.
MUSIC_TYPES = ('.mp3', '.ogg', '.oga', '.opus', '.flac', '.wav', '.m4a', '.aac', '.wma')
UI_SCALES = [('auto', ('Auto',)), ('1', ('1x',)), ('2', ('2x',))]
# GOW3_PAD_SCHEME (src/runtime_pad.c apply_scheme): the Vita's "Racer" layout of WipEout 2048 (#99).
PAD_SCHEMES = [('', ("Standard (the game's)",)), ('racer', ('Racer: R2 accelerate, L2 brake',))]
GAMEPAD_NUMBERS = [('1', ('First connected',)), ('2', ('Second connected',)), ('3', ('Third connected',)),
                   ('4', ('Fourth connected',))]
APP_DEFAULTS = {'ui_language': 'en', 'ui_scale': 'auto', 'game_dir': os.environ.get('GOW3_GAME_DIR', str(PORT_DIR.parent / 'CUSA07671') if WINDOWS else ''), 'update_dir': '', 'experimental_upscaler': False, 'ps4_pro': False, 'cheat_events': False, 'cheat_rank': False, 'cheat_ships': False, 'cheat_van_uber': False, 'cheat_vr_ships': False,
                'video_backend': 'auto', 'gamemode': False, 'mangohud': False, 'desktop_integration': True, 'user_dir': '', 'savedata_dir': '',
                'music_dir': '', 'player_name': '', 'profile': '', 'online_enabled': False, 'online_role': 'host', 'online_code': '', 'online_port': '7788', 'mods_dir': '', 'mods_enabled': True, 'patches_dir': '', 'language': '1',
                'hdr': False, 'draw_pipe': '', 'readbacks': '', 'no_msaa': '', 'stream_memory': 'cached', 'texture_limit': '',
                'gpu_id': '', 'partial_height_views': True, 'background_warmup': True, 'parallel_warmup': True, 'pipeline_binary_cache': True,
                'perf_diag': False, 'frame_capture_key': False, 'upscaler_key': False, 'frame_stats': False, 'gpu_profile': False,
                'vk_validation': False, 'close_on_play': False, 'discord_rpc': False,
                'update_popup': True, 'support_popup': True, 'launcher_gamepad': True, 'menu_fps_cap': True, 'photo_flare': True, 'adaptive_reflections': True, 'game_patches': {}, 'controls': {}, 'pad_style': 'playstation', 'gamepad_number': '1', 'pad_scheme': '',
                'controls_layout': 2,
                'glyph_style': 'off', 'eliminator_limit': '2000'}

# PS4 button, default key, default gamepad button (SDL names; src/runtime_pad.c). L2/R2 come
# from the analog triggers and the left touchpad click (photo mode) from L1 + the right click's
# button; neither is remapped on the gamepad.
CONTROLS = [('cross', 'Space', 'a'), ('circle', 'Left Shift', 'b'), ('square', 'E', 'x'),
            ('triangle', 'Q', 'y'), ('l1', '1', 'leftshoulder'), ('r1', '3', 'rightshoulder'),
            ('l2', 'R', None), ('r2', 'F', None), ('l3', 'Z', 'leftstick'),
            ('r3', 'C', 'rightstick'), ('options', 'Return', 'start'),
            ('touchpad_left', 'Tab', None), ('touchpad_right', 'Backspace', 'back'),
            ('up', 'I', 'dpup'), ('down', 'K', 'dpdown'), ('left', 'J', 'dpleft'), ('right', 'L', 'dpright'),
            ('trick', 'V', '')]  # #207: no gamepad button by default ('' = none, bindable)
PS_BUTTON_NAMES = {'cross': 'Cross', 'circle': 'Circle', 'square': 'Square', 'triangle': 'Triangle',
                   'l1': 'L1', 'r1': 'R1', 'l2': 'L2', 'r2': 'R2', 'l3': 'L3', 'r3': 'R3',
                   'options': 'Options', 'touchpad_left': 'Touchpad left', 'touchpad_right': 'Touchpad right',
                   'up': 'D-pad up', 'down': 'D-pad down', 'left': 'D-pad left', 'right': 'D-pad right',
                   'trick': 'Side-shift / barrel roll'}
# Gamepad buttons by SDL name, labelled as on a PlayStation or an Xbox controller.
PAD_STYLES = {
    'playstation': {'a': 'Cross', 'b': 'Circle', 'x': 'Square', 'y': 'Triangle', 'leftshoulder': 'L1',
                    'rightshoulder': 'R1', 'leftstick': 'L3', 'rightstick': 'R3', 'start': 'Options',
                    'back': 'Share / Create', 'touchpad': 'Touchpad click', 'guide': 'PS button',
                    'dpup': 'D-pad up', 'dpdown': 'D-pad down', 'dpleft': 'D-pad left',
                    'dpright': 'D-pad right', 'misc1': 'Mute button'},
    'xbox': {'a': 'A', 'b': 'B', 'x': 'X', 'y': 'Y', 'leftshoulder': 'LB', 'rightshoulder': 'RB',
             'leftstick': 'LS (left stick click)', 'rightstick': 'RS (right stick click)', 'start': 'Menu',
             'back': 'View', 'touchpad': 'Touchpad click', 'guide': 'Xbox button', 'dpup': 'D-pad up',
             'dpdown': 'D-pad down', 'dpleft': 'D-pad left', 'dpright': 'D-pad right', 'misc1': 'Share'},
    # By position, as printed on a Nintendo controller: the south button is B, the east one A.
    'nintendo': {'a': 'B', 'b': 'A', 'x': 'Y', 'y': 'X', 'leftshoulder': 'L', 'rightshoulder': 'R',
                 'leftstick': 'Left stick click', 'rightstick': 'Right stick click', 'start': 'Plus (+)',
                 'back': 'Minus (−)', 'touchpad': 'Touchpad click', 'guide': 'Home button', 'dpup': 'D-pad up',
                 'dpdown': 'D-pad down', 'dpleft': 'D-pad left', 'dpright': 'D-pad right', 'misc1': 'Capture'},
}
PAD_STYLE_NAMES = {'playstation': 'PlayStation', 'xbox': 'Xbox', 'nintendo': 'Nintendo'}
# The device whose table the Controls page shows; both keep working in the game.
CONTROL_DEVICES = (('keyboard', 'Keyboard & mouse'), ('gamepad', 'Gamepad'))


def connected_gamepad():
    """Whether gow3-probe sees a gamepad now; None when the probe is missing or fails."""
    name = 'gow3-probe.exe' if WINDOWS else 'gow3-probe'
    probe = next((p for p in (PORT_DIR / 'bin' / name, PORT_DIR / 'out' / name) if p.is_file()), None)
    if not probe:
        return None
    env = dict(os.environ)
    # As run.py: a development build loads the MSYS2 CLANG64 DLLs (SDL3, FFmpeg); without them Windows
    # would show a missing-DLL dialog, so the probe is not run at all.
    if WINDOWS and not (probe.parent / 'SDL3.dll').is_file():
        clang64 = Path(env.get('MSYS2_ROOT', r'C:\msys64')) / 'clang64' / 'bin'
        if not (clang64 / 'SDL3.dll').is_file():
            return None
        env['PATH'] = f'{clang64}{os.pathsep}{env.get("PATH", "")}'
    try:
        out = subprocess.run([str(probe), '--gamepad'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, timeout=15, creationflags=NO_WINDOW,
                             env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return 'Gamepad: type=' in out




# Keyboard capture on the Controls page: the Tk keysym of a pressed key and the SDL scancode
# name the game reads (key_source in runtime_pad.c). Letters, digits and F1-F24 map to themselves.
# Comma and = are saved as Comma and Equals: their own names separate GOW3_KEY_MAP entries. The
# numpad with Num Lock off reports its other names; SDL sees the same keypad keys.
TK_TO_SDL_KEYS = {
    'space': 'Space', 'Return': 'Return', 'Tab': 'Tab', 'BackSpace': 'Backspace', 'Delete': 'Delete',
    'Escape': 'Escape', 'Home': 'Home', 'End': 'End', 'Prior': 'PageUp', 'Next': 'PageDown',
    'Caps_Lock': 'CapsLock', 'Num_Lock': 'Numlock', 'Scroll_Lock': 'ScrollLock', 'Pause': 'Pause',
    'App': 'Application', 'Menu': 'Application',
    'Up': 'Up', 'Down': 'Down', 'Left': 'Left', 'Right': 'Right',
    'Shift_L': 'Left Shift', 'Shift_R': 'Right Shift', 'Control_L': 'Left Ctrl', 'Control_R': 'Right Ctrl',
    'Alt_L': 'Left Alt', 'Alt_R': 'Right Alt',
    'minus': '-', 'equal': 'Equals', 'comma': 'Comma', 'bracketleft': '[', 'bracketright': ']',
    'backslash': '\\', 'semicolon': ';', 'apostrophe': "'", 'period': '.', 'slash': '/', 'grave': '`',
    'KP_Enter': 'Keypad Enter', 'KP_Add': 'Keypad +', 'KP_Subtract': 'Keypad -',
    'KP_Multiply': 'Keypad *', 'KP_Divide': 'Keypad /', 'KP_Decimal': 'Keypad .',
    **{f'KP_{d}': f'Keypad {d}' for d in range(10)},
    'KP_Insert': 'Keypad 0', 'KP_End': 'Keypad 1', 'KP_Down': 'Keypad 2', 'KP_Next': 'Keypad 3',
    'KP_Left': 'Keypad 4', 'KP_Begin': 'Keypad 5', 'KP_Right': 'Keypad 6', 'KP_Home': 'Keypad 7',
    'KP_Up': 'Keypad 8', 'KP_Prior': 'Keypad 9', 'KP_Delete': 'Keypad .',
}
# Keys that never reach the game as a button: shown in the box when pressed.
RESERVED_KEYS = {'Insert': 'Insert opens the port\'s menu',
                 'Win_L': 'The Windows key opens the Start menu', 'Win_R': 'The Windows key opens the Start menu',
                 'Super_L': 'The Windows key opens the Start menu', 'Super_R': 'The Windows key opens the Start menu',
                 'Print': 'Windows keeps Print Screen'}
CAPTURE_SECONDS = 5  # a waiting key box gives up after this long

# Tk mouse button numbers while a key box waits: 1 left, 2 middle, 3 right; on Windows 4 and 5 are
# the side buttons (XButton1 back, XButton2 forward). The wheel arrives as <MouseWheel> deltas.
TK_TO_MOUSE = {1: 'Mouse Left', 2: 'Mouse Middle', 3: 'Mouse Right', 4: 'Mouse Back', 5: 'Mouse Forward'}


def mouse_name(button=None, wheel_delta=0):
    """Name of a mouse button (Tk number) or of a wheel turn (delta: up > 0), or None."""
    if wheel_delta:
        return 'Wheel Up' if wheel_delta > 0 else 'Wheel Down'
    return TK_TO_MOUSE.get(button)


def sdl_key_name(keysym):
    """SDL name of a Tk keysym, or None when the key cannot be bound."""
    if keysym in TK_TO_SDL_KEYS:
        return TK_TO_SDL_KEYS[keysym]
    if len(keysym) == 1 and keysym.isascii() and keysym.isalnum():
        return keysym.upper()
    if keysym[:1] == 'F' and keysym[1:].isdigit() and 1 <= int(keysym[1:]) <= 24:
        return keysym
    return None


def bind_key(bindings, button, name):
    """Gives `name` to `button` in {button: key name}; a button that had it takes the old key of
    `button`, so no key presses two buttons. Returns the button that swapped, or None."""
    old = bindings.get(button, '')
    other = next((b for b, k in bindings.items() if b != button and k.strip().lower() == name.lower()), None)
    bindings[button] = name
    if other:
        bindings[other] = old
    return other


# The keyboard & mouse table: keys and mouse inputs for the PS4 buttons. Its defaults put Square and
# Triangle on the mouse, the shoulder buttons next to WASD and the D-pad on 1-4; CONTROLS keeps the
# game's own keys (src/runtime_pad.c), so only what differs from them is sent.
KEY_DEFAULTS = {'cross': 'Space', 'circle': 'Left Shift', 'square': 'Mouse Left', 'triangle': 'Mouse Right',
                'l1': 'Q', 'r1': 'E', 'l2': 'R', 'r2': 'Mouse Forward', 'l3': 'Z', 'r3': 'X',
                'options': 'Tab', 'touchpad_left': 'P', 'touchpad_right': 'Escape',
                'up': '1', 'right': '2', 'down': '3', 'left': '4'}
CONTROLS_LAYOUT = 2  # settings layout: 2 = one keyboard & mouse table (migrate_controls)

MOUSE_NAMES = {name.casefold() for name in (*TK_TO_MOUSE.values(), 'Wheel Up', 'Wheel Down')}


def is_mouse_name(name):
    return name.strip().casefold() in MOUSE_NAMES


def default_input(row, kind):
    """Default input of a table row for 'key' or 'pad' ('' or None when it has none)."""
    button, key, pad = row
    if kind == 'pad':
        return pad
    return KEY_DEFAULTS.get(button, key) if key else key


def keyboard_map(controls):
    """GOW3_KEY_MAP of the keyboard & mouse table: each button on its chosen input, written where
    that differs from the game's own key."""
    chosen = control_values(controls, 'key')
    entries = []
    for row in CONTROLS:
        button, key, _pad = row
        if not key:
            continue
        value = (chosen.get(button) or default_input(row, 'key')).strip()
        if value.casefold() != key.casefold() and not set(value) & set(',='):
            entries.append(f'{button}={value}')
    return ','.join(entries)


def control_changes(values, kind):
    """The buttons whose chosen key or SDL gamepad name differs from the default."""
    return {row[0]: values[row[0]].strip() for row in CONTROLS
            if default_input(row, kind) is not None and values.get(row[0], '').strip()
            and values[row[0]].strip().casefold() != default_input(row, kind).casefold()}


def control_values(controls, kind):
    """The saved inputs ('key') or gamepad names ('pad') by game button, for the rows of that
    table. 'touchpad', saved before the sides were split, is the left click."""
    chosen = controls.get(kind, {}) if isinstance(controls, dict) else {}
    if not isinstance(chosen, dict):
        return {}
    values = {button: value for button, value in chosen.items() if button != 'touchpad'}
    if 'touchpad' in chosen and 'touchpad_left' not in values:
        values['touchpad_left'] = chosen['touchpad']
    return {button: values[button] for button, key, pad in CONTROLS
            if (pad if kind == 'pad' else key) is not None and isinstance(values.get(button), str)
            and values[button].strip()}


def control_map(controls, kind):
    """GOW3_PAD_MAP value: 'cross=a,circle=b' for the changed buttons."""
    chosen = control_values(controls, kind)
    return ','.join(f'{button}={chosen[button].strip()}' for button, _key, _pad in CONTROLS
                    if button in chosen and not set(chosen[button]) & set(',='))


def migrate_controls(saved):
    """Settings saved before the keyboard & mouse table (CONTROLS_LAYOUT). A player who saved keys
    in Keyboard Mapping keeps the whole layout they had (the game's keys for the rest); one who
    used Native Translation keeps that table."""
    if not isinstance(saved, dict) or not saved or saved.get('controls_layout') == CONTROLS_LAYOUT:
        return saved
    saved = dict(saved)
    controls = dict(saved['controls']) if isinstance(saved.get('controls'), dict) else {}
    native = controls.pop('native', None)
    if saved.pop('native_input', False) and isinstance(native, dict):
        controls['key'] = dict(native)  # its defaults are the new ones
    elif controls.get('key'):
        kept = control_values(controls, 'key')
        controls['key'] = {button: kept.get(button) or key for button, key, _pad in CONTROLS if key}
    saved.pop('native_rage', None)
    saved['controls'] = controls
    saved['controls_layout'] = CONTROLS_LAYOUT
    return saved

UPSCALERS = [('fsr3', ('FSR 3.1 (every GPU)', 'FSR 3.1 (любая видеокарта)')),
             ('taa', ('TAA (native resolution anti-aliasing)', 'TAA (нативное сглаживание)')),
             ('off', ('Off', 'Выключен'))]
# WipEout's anti-aliasing (Graphics page): native size only, fed by the game's own motion vectors.
# TAA reprojects with God of War III's camera and is left out.
AA_CHOICES = [('off', ('Off',)), ('fsr3', ('FSR 3.1 (every GPU)',))]
DLSS_CHOICE = ('dlss', ('DLAA (NVIDIA RTX)',))
DLSS_PRESETS = [('0', ('Driver default (K)',)), ('11', ('K (transformer)',)),
                ('13', ('M (transformer 2, DLSS 4.5)',)), ('12', ('L (transformer 2, cleanest, slowest)',)),
                ('10', ('J (less ghosting, more flicker)',))]
PRESETS = [('0', ('Native AA (×1.0)',)), ('1', ('Quality (×1.5)',)), ('2', ('Balanced (×1.7)',)),
           ('3', ('Performance (×2)',)), ('4', ('Ultra Performance (×3)',))]
# The upscaling choice of the Anti-aliasing section (#51): the scene at 1/x of the render
# resolution per axis, scaled up by FSR 3.1 or DLSS; the HUD stays at full size.
UPSCALE_PRESETS = [('0', ('Off (full resolution)',)), ('1', ('Quality (scene at 1/1.5)',)),
                   ('2', ('Balanced (scene at 1/1.7)',)), ('3', ('Performance (scene at 1/2)',))]
OUTPUTS = [('1280x720', ('1280 × 720 (Steam Deck)',)), ('1920x1080', ('1920 × 1080',)),
           ('2560x1440', ('2560 × 1440',)), ('3840x2160', ('3840 × 2160 (4K)',))]
LIVE = [('auto', ('Auto (by graphics card)', 'Авто (по видеокарте)')), ('0', ('Off (faster)', 'Выключена (быстрее)')),
        ('1', ('On (change without restarting)', 'Включена (без перезапуска)'))]
# (PS4 system language ID, name, regions): the game's own table (eboot.bin 0x9B89A0) only takes a
# language its region has, from USER_DEFINED_PARAM_1 of param.sfo: 1 Europe (CUSA05670),
# 2 Americas (CUSA07671), 4 Japan, 8 Asia, 16 China. Any other ID gets the region's default.
LANGUAGES = [('18', ('English', 'Английский'), 1 | 4 | 8), ('1', ('English', 'Английский'), 2),
             ('2', ('French', 'Французский'), 1), ('22', ('French', 'Французский'), 2),
             ('3', ('Spanish', 'Испанский'), 1), ('20', ('Spanish', 'Испанский'), 2),
             ('4', ('German', 'Немецкий'), 1), ('5', ('Italian', 'Итальянский'), 1), ('6', ('Dutch',), 1),
             ('7', ('Portuguese',), 1), ('17', ('Portuguese',), 2), ('8', ('Russian', 'Русский'), 1),
             ('12', ('Finnish',), 1), ('13', ('Swedish',), 1), ('14', ('Danish',), 1),
             ('15', ('Norwegian',), 1), ('16', ('Polish',), 1), ('19', ('Turkish',), 1),
             ('0', ('Japanese', 'Японский'), 4), ('9', ('Korean',), 8), ('10', ('Chinese (Traditional)',), 8),
             ('11', ('Chinese (Simplified)',), 16)]


def music_songs(folder):
    """The songs the game plays from `folder` (subfolders too), in the order of its Music tab."""
    folder = Path(folder)
    try:
        found = [p for p in folder.rglob('*') if p.suffix.lower() in MUSIC_TYPES and p.is_file()]
    except OSError:
        return []
    return sorted(found, key=lambda p: p.relative_to(folder).as_posix().lower())


def game_languages(folder):
    """The (ID, name) pairs the game in `folder` can show; every name once without a game."""
    region = game_sfo(folder).get('USER_DEFINED_PARAM_1') if folder else None
    region = region if isinstance(region, int) and region else 0xff
    pairs = {}
    for value, text, regions in LANGUAGES:
        if regions & region:
            pairs.setdefault(text, value)
    return [(value, text) for text, value in pairs.items()]
DRAW_PIPE = [('', ('Auto (8+ threads)', 'Авто (8+ потоков)')), ('1', ('On', 'Включён')),
             ('0', ('Off (more stable)', 'Выключен (стабильнее)'))]
# GOW3_READBACKS=2 (Precise) is not offered: the copy and recording threads deadlock on its read
# faults at boot (#37), and with them off the race draws black.
READBACKS = [('', ('Relaxed (default)', 'Relaxed (по умолчанию)')), ('0', ('Off', 'Выключены'))]
# GOW3_NO_MSAA: '' leaves the game's own default, off on AMD's and Intel's Windows drivers
# (video_core/amdgpu/gow3_msaa_default.h); no_msaa_options names the chosen card in Automatic.
NO_MSAA = [('', ('Automatic',)), ('1', ('Off (fixes black lines)',)), ('0', ('On',))]
NO_MSAA_HINT = ("The game's 2-sample depth buffer, read as a texture by its lighting. AMD's and Intel's Windows "
                'drivers read it wrong and the lighting shows black lines, so Automatic turns multisampling off '
                'on those cards (Radeon, Arc) and keeps it on elsewhere (NVIDIA). Off and On force the choice on '
                'any card.')
STREAM_MEMORY = [('cached', ('System RAM (cached, default)',)),
                 ('host', ('System RAM (uncached)',)),
                 ('device', ('GPU memory (previous behavior)',))]
FRAMES_QUEUED = [('1', ('1 (lowest latency)',)), ('2', ('2',)), ('0', ('Unlimited',))]
# GOW3_TEXTURE_LIMIT (texture_cache.h LimitTextureSize): the largest textures load at most this big.
TEXTURE_LIMITS = [('', ('Full (default)',)), ('4096', ('Medium (largest textures at 4096)',)),
                  ('2048', ('Low (for 4 GB graphics cards)',))]
# The Cheats page: (setting, patch in the game's patch file, title, hint).
CHEATS = (('cheat_events', 'Cheat - Unlock all HD and Fury events', 'Unlock all HD and HD Fury events',
           ('Every event of the HD and HD Fury campaigns is open; the campaign screen shows 99998 points. '
            'Off: the events need your own points again.')),
          ('cheat_rank', 'Cheat - Top rank in 2048', 'Top rank in 2048 (rank 50)',
           ('Your 2048 rank shows 50, so what needs a rank is open. Your real experience points stay in your '
            'save. Off: your own rank comes back.')),
          ('cheat_ships', 'Cheat - Unlock all ships', 'Unlock all ships (HD, HD Fury and 2048)',
           ('Every ship and livery is open: the ones that need medals, team loyalty, play time or a campaign '
            'grid, Tigron, and the 2048 ships that need a rank, a 2048 event or a prototype challenge. Not the VR '
            'versions, nor the Van-Uber team (their own cheats below). Off: they need your own progress again.')),
          ('cheat_van_uber', 'Cheat - Van Uber team (owned DLC)', 'Van Über team (owned DLC)',
           ('For a copy whose PSN account owns the Van Über team DLC: the game sees it as installed, offline. '
            "Off: the team needs the console's entitlement again.")),
          ('cheat_vr_ships', 'Cheat - VR ships outside VR', 'VR ship liveries outside VR',
           ('The VR HD and VR Fury liveries can be picked on a normal screen too, once they are unlocked. '
            'Off: they need PlayStation VR mode again.')))
UI_LANGUAGES = gow3_lang.LANGUAGE_NAMES

def fsr4_folder():
    """Next to the port; in the data directory when the port is read-only (AppImage)."""
    if WINDOWS or os.access(PORT_DIR, os.W_OK):
        return PORT_DIR / 'fsr4_shaders'
    return DATA_DIR / 'fsr4_shaders'


def on_screen(x, y):
    """Whether a window's top-left corner at x, y lies on a monitor (Windows; elsewhere: yes)."""
    if not WINDOWS:
        return True
    import ctypes.wintypes
    point = ctypes.wintypes.POINT(x + 40, y + 20)  # a little inside: the title bar
    return bool(ctypes.windll.user32.MonitorFromPoint(point, 0))  # MONITOR_DEFAULTTONULL


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def ini_path():
    return Path(os.environ.get('GOW3_CONFIG', DATA_DIR / 'gow3.ini'))


DMI_PRODUCT_NAME = Path('/sys/devices/virtual/dmi/id/product_name')


def steam_deck():
    """A Steam Deck (LCD: Jupiter, OLED: Galileo), by the product name Linux reads from the firmware."""
    if WINDOWS:
        return False
    try:
        return DMI_PRODUCT_NAME.read_text(encoding='utf-8').strip() in ('Jupiter', 'Galileo')
    except OSError:
        return False


def load_ini():
    values, lines = dict(INI_DEFAULTS), []
    # The Deck shows 16:9 letterboxed in its 1280x800 panel: a 1280x720 output is the same picture,
    # races 47-53 -> 58-60 FPS (2026-11-02, docs/steam-deck-performance.md). A saved value wins.
    if steam_deck():
        values['output_res'] = '1280x720'
    try:
        lines = ini_path().read_text(encoding='utf-8').splitlines()
    except OSError:
        pass
    for line in lines:
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    return values, lines


def atomic_write(path, text):
    """Replace a complete file from its own directory, preserving the old file on write failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_ini(values, lines):
    """Rewrites the edited keys in place, appends missing ones, keeps comments and other keys."""
    written, out = set(), []
    for line in lines:
        if '=' in line and not line.lstrip().startswith('#'):
            key = line.split('=', 1)[0].strip()
            if key in values:
                out.append(f'{key}={values[key]}')
                written.add(key)
                continue
        out.append(line)
    if not lines:
        out.append('# gow3 settings (in-game menu: Insert / R3+L2)')
    out += [f'{key}={value}' for key, value in values.items() if key not in written]
    atomic_write(ini_path(), '\n'.join(out) + '\n')


def game_info(folder):
    """(title, app version) of a game folder, or None without eboot.bin."""
    folder = Path(folder or '.')
    if not (folder / 'eboot.bin').is_file():
        return None
    values = game_sfo(folder)
    return values.get('TITLE', APP_NAME).replace('™', '').replace('®', '').strip(), values.get('APP_VER', '?')


def meta_folder(game_dir, update_dir):
    """The folder the title, version and patches are read from: the update when there is one."""
    if update_dir and (Path(update_dir) / 'eboot.bin').is_file():
        return update_dir
    return game_dir


VIDEO_BACKENDS = [('auto', ('Automatic',)), ('wayland', ('Wayland',)), ('x11', ('X11 (XWayland)',))]
VULKAN_LAYER_DIRS = ('/usr/share/vulkan/implicit_layer.d', '/etc/vulkan/implicit_layer.d',
                     os.path.expanduser('~/.local/share/vulkan/implicit_layer.d'))


def linux_tools():
    """Which of the optional Linux integrations this system has."""
    return {'wayland': bool(os.environ.get('WAYLAND_DISPLAY')),
            'gamemode': bool(shutil.which('gamemoderun')),
            'mangohud': bool(shutil.which('mangohud')) or any(
                glob.glob(os.path.join(d, '*angoHud*.json')) for d in VULKAN_LAYER_DIRS)}


def file_state(path):
    """'ok', 'missing', 'folder', 'empty' or 'unreadable' for a file the port needs, from one
    stat: an empty one (a copy that failed, a placeholder made by hand) is as good as missing."""
    try:
        status = Path(path).stat()
    except (FileNotFoundError, NotADirectoryError):
        return 'missing'
    except OSError:
        return 'unreadable'
    if stat.S_ISDIR(status.st_mode):
        return 'folder'
    if not stat.S_ISREG(status.st_mode):
        return 'missing'
    if status.st_size == 0:
        return 'empty'
    try:
        with Path(path).open('rb') as stream:
            stream.read(1)
    except OSError:
        return 'unreadable'
    return 'ok'


def usable(path):
    return file_state(path) == 'ok'


def sfo_state(path):
    """file_state for a param.sfo, which must also parse: 'invalid' when it does not."""
    state = file_state(path)
    if state != 'ok':
        return state
    try:
        load_sfo(path)
    except OSError:
        return 'unreadable'
    except ValueError:
        return 'invalid'
    return 'ok'


# The files the port loads from a dump, each with the check it must pass.
REQUIRED_GAME_FILES = (('eboot.bin', file_state), ('sce_sys/param.sfo', sfo_state),
                       ('sce_module/libc.prx', file_state), ('sce_module/libSceFios2.prx', file_state))
REQUIRED_UPDATE_FILES = REQUIRED_GAME_FILES[:2]


def missing_game_files(folder, requirements=REQUIRED_GAME_FILES):
    """[(name, state)] for the required files that do not pass their check in the folder: an
    incomplete dump, a placeholder made by hand, a file this user may not read, a param.sfo
    that is not one."""
    folder = Path(folder or '.')
    return [(name, state) for name, check in requirements if (state := check(folder / name)) != 'ok']


def describe_missing(missing):
    """The entries of missing_game_files as shown to the player."""
    labels = {'empty': _('{} (empty)'), 'unreadable': _('{} (unreadable)'),
              'invalid': _('{} (not a param.sfo)'), 'folder': _('{} (a folder, not a file)')}
    return [labels[state].format(name) if state in labels else name for name, state in missing]


def ready_to_play(game_dir, update_dir=''):
    """Whether --play (Steam, "Play WipEout.exe") may start the game at once; anything
    the Play button would refuse opens the launcher window instead."""
    if update_dir and same_folder(update_dir, game_dir or '.'):
        return False
    return not (missing_game_files(game_dir)
                or (update_dir and missing_game_files(update_dir, REQUIRED_UPDATE_FILES)))


def same_folder(a, b):
    """Whether two paths name one folder (links and 8.3 spellings included)."""
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def system_files_beside(folder, reference=None, base=None):
    """PKG extractors write the system files (param.sfo, icon0.png, pic1.png, trophy/) to Sc0/
    beside the game files (Image0/), while the port reads them from the folder's sce_sys/: the
    Sc0 folder beside `folder` holding a God of War III param.sfo (patches.game_profile), while
    `folder` has none worth keeping (an unreadable one is a different problem). For an update
    folder the title must be that of `reference` (the base game's param.sfo values); an Sc0
    beside the base game itself (`base`) is the base game's own unless the base game's param.sfo
    says another version."""
    folder = Path(os.path.abspath(folder or '.'))
    if sfo_state(folder / 'sce_sys/param.sfo') in ('ok', 'unreadable') or folder.parent == folder:
        return None
    try:
        with os.scandir(folder.parent) as entries:  # a linked Sc0 (mklink /J) counts too
            names = [e.name for e in entries if e.is_dir() and e.name.casefold() == 'sc0']
    except OSError:
        return None
    if len(names) != 1 or os.path.normcase(names[0]) == os.path.normcase(folder.name):
        return None
    sibling = folder.parent / names[0]
    try:
        values = load_sfo(sibling / 'param.sfo')
    except (OSError, ValueError):
        return None
    title = values.get('TITLE')
    if not game_profile(values.get('TITLE_ID'), title if isinstance(title, str) else None):
        return None
    if reference is not None and values.get('TITLE_ID') != reference.get('TITLE_ID'):
        return None
    if base is not None and same_folder(folder.parent, Path(os.path.abspath(base)).parent) and (
            reference is None or values.get('APP_VER') == reference.get('APP_VER')):
        return None
    return sibling


@contextlib.contextmanager
def replacing(destination):
    """A .part path to write `destination` through: the file takes its place whole on success
    and is removed on failure, so a write cut short never passes for the file."""
    part = destination.with_name(destination.name + '.part')
    try:
        yield part
        os.replace(part, destination)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def adopt_system_files(source, game):
    """Copies the files of `source` (an Sc0/ folder) into <game>/sce_sys, keeping every usable
    file the game already has there (empty ones, and a param.sfo that is not one, are replaced);
    returns the relative names copied. Each file lands whole or not at all, and param.sfo goes
    last: while it is missing, a copy that failed halfway is offered again."""
    source, target = Path(source), Path(game) / 'sce_sys'

    def unreadable(error):  # os.walk would skip the folder silently
        raise error
    files = sorted(((Path(directory) / name).relative_to(source)
                    for directory, _folders, names in os.walk(source, onerror=unreadable) for name in names),
                   key=lambda relative: (relative.as_posix() == 'param.sfo', relative.as_posix()))
    copied = []
    for relative in files:
        destination = target / relative
        if destination.is_dir():
            raise OSError(f'{destination} is a folder: {source / relative} cannot replace it')
        check = sfo_state if relative.as_posix() == 'param.sfo' else file_state
        if check(destination) == 'ok':
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        with replacing(destination) as part:
            shutil.copy2(source / relative, part)
        copied.append(relative.as_posix())
    return copied


DESKTOP_MARKER = 'X-GOW3-Integration=true'


def desktop_entry(command, icon, marker=False):
    """The menu entry; its StartupWMClass is the application id of the launcher and of the game window."""
    return ('[Desktop Entry]\nType=Application\nName=WipEout Omega Collection\n'
            f'Exec={command}\nIcon={icon}\nTerminal=false\nCategories=Game;\nStartupWMClass=gow3\n'
            + (DESKTOP_MARKER + '\n' if marker else ''))


def other_desktop_entries(applications, appimage):
    """Menu entries, other than ours, that start this very AppImage: another tool (Gear Lever,
    AppImageLauncher, appimaged) has integrated it. The program is the first word of Exec or
    TryExec, after any `env NAME=value` prefix and the quotes."""
    here = os.path.realpath(appimage)
    found = []
    try:
        entries = sorted(Path(applications).glob('*.desktop'))
    except OSError:
        return found
    for entry in entries:
        if entry.name == 'gow3.desktop':
            continue
        try:
            lines = entry.read_text(encoding='utf-8', errors='replace').splitlines()
        except OSError:
            continue
        for line in lines:
            key, _, value = line.partition('=')
            if key not in ('Exec', 'TryExec'):
                continue
            try:
                words = shlex.split(value)
                while words and (words[0] == 'env' or re.match(r'[A-Za-z_][A-Za-z0-9_]*=', words[0])):
                    words.pop(0)
                # A file that another program left broken (a NUL byte in a path) is ignored, not fatal.
                matches = bool(words) and os.path.realpath(words[0]) == here
            except (OSError, ValueError):
                continue
            if matches:
                found.append(entry)
                break
    return found


def integrated_by_other_tool(applications, appimage, environment=None):
    """True when another tool (Gear Lever sets DESKTOPINTEGRATION, AppImageLauncher and appimaged leave an
    entry) already put this AppImage in the menu: an entry of ours would be a duplicate."""
    return bool((environment if environment is not None else os.environ).get('DESKTOPINTEGRATION')
                or (appimage and other_desktop_entries(applications, appimage)))


def integrate_desktop(enabled, appimage, icon_source, data_dir, home=None, environment=None):
    """AppImage on Linux: the menu entry the desktop matches the windows (application id gow3) to,
    which is what shows their icon in the dock. The entry is ours while it carries the marker; one
    without it was written by hand (the Desktop shortcut button) and is left alone. When another
    tool already integrated this AppImage (an entry that starts it, or DESKTOPINTEGRATION in the
    environment, which Gear Lever sets), ours would be a duplicate: it is not made, and removed."""
    applications = Path(home or Path.home()) / '.local' / 'share' / 'applications'
    entry = applications / 'gow3.desktop'
    try:
        ours = entry.is_file() and DESKTOP_MARKER in entry.read_text(encoding='utf-8', errors='replace')
        if not enabled:
            if ours:
                entry.unlink()
            return None
        if not appimage or (entry.is_file() and not ours):
            return None
        if integrated_by_other_tool(applications, appimage, environment):
            if ours:
                entry.unlink()
            return None
        icon = Path(data_dir) / 'gow3.png'
        icon.parent.mkdir(parents=True, exist_ok=True)
        if not icon.is_file() or icon.read_bytes() != Path(icon_source).read_bytes():
            shutil.copyfile(icon_source, icon)
        text = desktop_entry(f'"{appimage}"', icon, marker=True)
        entry.parent.mkdir(parents=True, exist_ok=True)
        if not entry.is_file() or entry.read_text(encoding='utf-8') != text:
            entry.write_text(text, encoding='utf-8')
        return entry
    except (OSError, ValueError):  # runs before the window opens: it must never stop the launcher
        return None


def write_linux_shortcut(command, appimage, icon_source, desktop, home=None, environment=None):
    """The shortcut button: the desktop entry on the desktop folder (when it exists) and in the applications
    menu, except in the menu when another tool already integrated this AppImage (a second entry would
    show the game twice). Returns the files written."""
    home = Path(home or Path.home())
    icon_dir = home / '.local' / 'share' / 'icons'
    icon = icon_dir / 'gow3.png'
    try:
        icon_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(icon_source, icon)
    except OSError:
        icon = 'gow3'
    entry = desktop_entry(command, icon)
    applications = home / '.local' / 'share' / 'applications'
    folders = [] if integrated_by_other_tool(applications, appimage, environment) else [applications]
    folders.append(Path(desktop))
    created = []
    for folder in folders:
        if not folder.is_dir() and folder != folders[0]:  # the first one is the point of the click
            continue
        folder.mkdir(parents=True, exist_ok=True)
        # In the applications menu the file is named after the window's application id.
        target = folder / ('gow3.desktop' if folder == applications else 'WipEout Omega Collection.desktop')
        target.write_text(entry, encoding='utf-8')
        target.chmod(0o755)
        created.append(str(target))
    return created


def steam_icon(game):
    """Picture of the Steam shortcut's icon: the launcher's own on Linux, the game's on Windows."""
    return Path(game) / 'sce_sys' / 'icon0.png' if WINDOWS else PORT_DIR / 'launcher' / 'gow3.png'


def steam_launch_command():
    """(program, launch options, start folder) with which Steam starts the game without the window."""
    appimage = os.environ.get('APPIMAGE')
    if appimage:
        return appimage, '--play', str(Path(appimage).parent)
    if FROZEN:
        return sys.executable, '--play', str(Path(sys.executable).parent)
    return sys.executable, f'"{Path(__file__).resolve()}" --play', str(PORT_DIR)


def game_profile_of(folder):
    """(title id, (ids, built-in XML, app version)) of a game with a patch profile, else (id, None)."""
    from patches import game_profile_for, game_title_id
    title_id = game_title_id(folder) if folder else None
    return title_id, game_profile_for(folder)


# NVIDIA's DLSS runtime is not in the package: the launcher downloads it on request from NVIDIA's
# own repository, the SDK release gow3_dlss.dll is built with (.github/workflows/windows-zip.yml),
# and keeps it only when its SHA-256 matches. Updates copy over bin/ and keep it.
DLSS_SDK_VERSION = '310.9.16'
DLSS_RUNTIME_URL = ('https://raw.githubusercontent.com/NVIDIA/DLSS/v' + DLSS_SDK_VERSION +
                    '/lib/Windows_x86_64/rel/nvngx_dlss.dll')
DLSS_RUNTIME_SHA256 = 'd00b5b0ab29c3ca101b70c3a5ecb3a01b7ef33766a3383a28a18623083e6123e'
DLSS_RUNTIME_MB = 56


def dlss_directory():
    """Where gow3-probe looks for gow3_dlss.dll and nvngx_dlss.dll: beside itself."""
    probe = find_tool('gow3-probe' + ('.exe' if WINDOWS else ''))
    return Path(probe).parent if probe else PORT_DIR / ('bin' if FROZEN else 'out')


def dlss_bridge_installed():
    """gow3_dlss.dll (the port's bridge to NVIDIA's SDK, Windows only) is in this build."""
    return WINDOWS and (dlss_directory() / 'gow3_dlss.dll').is_file()


def dlss_installed():
    """Whether the DLSS bridge and NVIDIA's runtime sit next to gow3-probe. Whether the GPU can run
    DLSS is only known in the game; without it the game uses FSR 3.1."""
    return dlss_bridge_installed() and (dlss_directory() / 'nvngx_dlss.dll').is_file()


def rtx_gpu(gpus):
    """True when a GPU is an NVIDIA RTX card (DLSS needs one), False when none is, None when unknown."""
    if not gpus:
        return None
    return any('RTX' in row[1].upper() for row in gpus)  # also 'Quadro RTX 4000', without NVIDIA


def download_dlss_runtime(directory, progress=None, url=DLSS_RUNTIME_URL, sha256=DLSS_RUNTIME_SHA256,
                          opener=urllib.request.urlopen):
    """Downloads NVIDIA's nvngx_dlss.dll into `directory` and keeps it only when its SHA-256 matches;
    progress(done, total) is called per MiB. Returns the file; raises OSError or ValueError."""
    directory = Path(directory)
    part = directory / 'nvngx_dlss.dll.part'
    digest = hashlib.sha256()
    try:
        request = urllib.request.Request(url, headers={'User-Agent': 'wipeout-launcher'})
        with opener(request, timeout=60) as response, open(part, 'wb') as out:
            total, done = int(response.headers.get('Content-Length') or 0), 0
            while chunk := response.read(1 << 20):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if digest.hexdigest() != sha256:
            raise ValueError("the download does not match NVIDIA's file (SHA-256)")
        target = directory / 'nvngx_dlss.dll'
        os.replace(part, target)
        return target
    finally:
        part.unlink(missing_ok=True)


def game_environment(s):
    env = dict(os.environ)
    env['GOW3_GAME_DIR'] = s['game_dir']
    env.pop('GOW3_PATCH_DIR', None)
    # The Graphics page's anti-aliasing switch (build_graphics); off, run.py keeps the upscaler out.
    env['GOW3_EXPERIMENTAL_UPSCALER'] = '1' if s.get('experimental_upscaler') else '0'
    env['GOW3_NEO'] = '1' if s.get('ps4_pro') else '0'  # the game asks sceKernelIsNeoMode
    if not s.get('menu_fps_cap', True):  # #177: menus at the frame rate limit too (the profile caps them at 60)
        env['GOW3_MENU_FPS'] = '0'
    if not s.get('photo_flare', True):  # #199: the photo mode's lens flare left out
        env['GOW3_PHOTO_FLARE'] = '0'
    if not s.get('adaptive_reflections', True):  # the camera ship's reflection always at its full rate
        env['GOW3_CUBE_BUDGET'] = 'off'
    if s.get('update_dir'):
        env['GOW3_PATCH_DIR'] = s['update_dir']
    if not WINDOWS:
        backend = s.get('video_backend', 'auto')
        if backend in ('wayland', 'x11'):
            env['SDL_VIDEO_DRIVER'] = env['SDL_VIDEODRIVER'] = backend
        env['GOW3_GAMEMODE'] = '1' if s.get('gamemode') else '0'
        env['GOW3_MANGOHUD'] = '1' if s.get('mangohud') else '0'
    # The launcher's patch selection is the whole list (run.py, patches.py).
    title_id, profile = game_profile_of(meta_folder(s['game_dir'], s.get('update_dir')))
    chosen = s.get('game_patches', {}).get(title_id) if title_id else None
    if profile and chosen is not None:
        env['GOW3_PATCHES'] = ';'.join(chosen)
        env['GOW3_PATCHES_ONLY'] = '1'
    # The Cheats page: its patches join the selection (patches/WipEout_Omega_Collection.xml).
    if cheats := [patch for key, patch, _t, _h in CHEATS if s.get(key)]:
        env['GOW3_PATCHES'] = ';'.join([n for n in env.get('GOW3_PATCHES', '').split(';') if n] + cheats)
    if s['user_dir']:
        env['GOW3_USER_DIR'] = s['user_dir']
    env.pop('GOW3_SAVEDATA_DIR', None)
    if s.get('savedata_dir'):
        env['GOW3_SAVEDATA_DIR'] = s['savedata_dir']
    env['GOW3_GAMEPAD'] = str(s.get('gamepad_number') or '1')
    env.pop('GOW3_PAD_SCHEME', None)
    if s.get('pad_scheme') == 'racer':
        env['GOW3_PAD_SCHEME'] = 'racer'
    env.pop('GOW3_MUSIC_DIR', None)
    if s.get('music_dir'):
        env['GOW3_MUSIC_DIR'] = s['music_dir']
    if not WINDOWS:
        env['GOW3_FSR4_DIR'] = str(fsr4_folder())
    env['GOW3_MODS_DIR'] = s['mods_dir'] or str(DATA_DIR / 'mods')
    env['GOW3_MODS_CONFIG'] = str(DATA_DIR / 'mods.json')
    env['GOW3_MODS_ENABLED'] = '1' if s['mods_enabled'] else '0'
    env['GOW3_PATCHES_DIR'] = s['patches_dir'] or str(DATA_DIR / 'patches')
    env['GOW3_PATCHES_CONFIG'] = str(DATA_DIR / 'patches.json')
    env['GOW3_LANGUAGE'] = s['language']
    env.pop('GOW3_PROFILE', None)
    if s.get('profile', '').strip():  # #162: src/runtime_savedata.c keeps its saves in profiles/<name>
        env['GOW3_PROFILE'] = s['profile'].strip()
    env.pop('GOW3_USER_NAME', None)
    if s.get('player_name', '').strip():
        env['GOW3_USER_NAME'] = s['player_name'].strip()[:16]
    # The Online page's switch: off, the game is signed out of its network. On, it hosts the match
    # server itself (runtime_matchserver.c) or joins one, at the address PLAY found.
    for key in ('GOW3_NET_SERVER', 'GOW3_NET_HOST', 'GOW3_NET_PORT'):
        env.pop(key, None)
    if s.get('online_enabled'):
        env['GOW3_USER_NAME'] = online_host.online_name(s.get('player_name', ''))
        if s.get('online_role') == 'join':
            address = s.get('online_address')
            if not address:
                try:
                    address = online_host.join_candidates(s.get('online_code', ''))[-1]
                except ValueError:
                    address = ''
            if address:
                env['GOW3_NET_SERVER'] = address
        else:
            env['GOW3_NET_HOST'] = '1'
            env['GOW3_NET_PORT'] = str(s.get('online_host_port') or s.get('online_port') or online_host.DEFAULT_PORT)
    env['GOW3_ELIMINATOR_LIMIT'] = str(s.get('eliminator_limit', APP_DEFAULTS['eliminator_limit']))
    env['GOW3_DISCORD'] = '1' if s.get('discord_rpc') else '0'
    if s['hdr']:
        env['GOW3_HDR'] = '1'
    for key, name, options in (('draw_pipe', 'GOW3_DRAW_PIPE', DRAW_PIPE), ('readbacks', 'GOW3_READBACKS', READBACKS),
                               ('no_msaa', 'GOW3_NO_MSAA', NO_MSAA)):
        if s.get(key) and s[key] in dict(options):
            env[name] = s[key]
    # The saved UI choice wins over inherited diagnostic overrides, including when reverting.
    stream_memory = s.get('stream_memory', APP_DEFAULTS['stream_memory'])
    env['GOW3_STREAM_MEMORY'] = stream_memory if stream_memory in ('cached', 'host', 'device') else 'cached'
    env.pop('GOW3_TEXTURE_LIMIT', None)
    if s.get('texture_limit') in ('4096', '2048'):
        env['GOW3_TEXTURE_LIMIT'] = s['texture_limit']
    gpu_id = str(s.get('gpu_id', ''))
    env.pop('GOW3_GPU_ID', None)
    if gpu_id.isdigit():
        env['GOW3_GPU_ID'] = gpu_id
    env['GOW3_BACKGROUND_WARMUP'] = '1' if s.get('background_warmup', True) else '0'
    env['GOW3_PARALLEL_WARMUP'] = '1' if s.get('parallel_warmup', True) else '0'
    env['GOW3_PIPELINE_BINARIES'] = '1' if s.get('pipeline_binary_cache', True) else '0'
    env['GOW3_PERF_DIAG'] = '1' if s.get('perf_diag', False) else '0'
    env['GOW3_PARTIAL_HEIGHT_VIEWS'] = '1' if s.get('partial_height_views', True) else '0'
    for key, name in (('frame_stats', 'GOW3_FRAME_STATS'), ('gpu_profile', 'GOW3_GPU_PROFILE'),
                      ('vk_validation', 'GOW3_VK_VALIDATION'), ('frame_capture_key', 'GOW3_FRAME_CAPTURE_KEY'),
                      ('upscaler_key', 'GOW3_UPSCALER_KEY')):
        if s[key]:
            env[name] = '1'
    controls = s.get('controls', {})
    if value := keyboard_map(controls):
        env['GOW3_KEY_MAP'] = value
    if value := control_map(controls, 'pad'):
        env['GOW3_PAD_MAP'] = value
    env.pop('GOW3_GLYPH_STYLE', None)  # God of War III's button icons (R_UI.WAD): WipEout has none
    env['PYTHONUNBUFFERED'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    return env


# ---------------------------------------------------------------------------------------------
# The window.

# WipEout's colors: near black, steel and the cyan of the Omega Collection menus.
BG, PANEL, CARD, LINE = '#0b0d10', '#12161b', '#181d23', '#232a32'
TEXT, MUTED, ACCENT, ACCENT_HI = '#e2e8ee', '#7f8a94', '#0a7fc0', '#1fa8e6'
CONFLICT = '#e0a0a0'
def pad_labels(style):
    """SDL gamepad button name -> its label in this naming style, in the launcher's language."""
    return {name: _(label) for name, label in PAD_STYLES[style].items()}


RESOLUTION_CHOICES = [(name, (graphics_options.resolution_label(name),)) for name in graphics_options.RESOLUTIONS]
ENGINE_FPS_CHOICES = [('60', ('60 (original)',)), ('100', ('100',)), ('120', ('120',)), ('240', ('240',))]


def window_icon(root, tk, game_icon, own_icon, ico_file):
    """The launcher window's icon: the game's (icon0.png) when the game is set, else the port's own.
    Windows gets an .ico made with Pillow (ico_file); without Pillow, Tk reads the PNG itself.
    Returns the PhotoImage the caller must keep alive, or None.
    Tk 9 applies the -default forms only to toplevels created later (the window itself kept Tk's
    feather in the title bar and the taskbar), so the window gets the icon by itself first."""
    if WINDOWS:
        try:
            from PIL import Image
            ico_file.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(game_icon) as image:
                image.convert('RGBA').save(ico_file, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
            root.iconbitmap(str(ico_file))
            root.iconbitmap(default=str(ico_file))
            return None
        except (ImportError, OSError, tk.TclError):
            pass
    for icon in ((game_icon, own_icon) if WINDOWS else (own_icon, game_icon)):
        try:
            photo = tk.PhotoImage(file=str(icon))
            if photo.width() > 128:
                photo = photo.subsample(photo.width() // 64)
            root.iconphoto(False, photo)
            root.iconphoto(True, photo)
            return photo
        except (tk.TclError, OSError):
            continue
    return None


class Launcher:
    def __init__(self, root, tk, ttk, filedialog, messagebox):
        self.tk, self.ttk, self.filedialog, self.messagebox = tk, ttk, filedialog, messagebox
        self.root = root
        self.app = {**APP_DEFAULTS, **migrate_controls(load_json(CONFIG_FILE, {}))}
        self.ini, self.ini_lines = load_ini()
        self.vars = {}
        self.process = self.job = None
        self.output = queue.Queue()
        self.banner_source = self.banner_image = None
        self.ui_calls = queue.Queue()  # work for the Tk thread from helper threads
        self.mod_order, self.mod_vars, self.patch_vars = [], {}, {}
        self.selected_mod, self.mod_rows, self.mod_conflicts, self.conflicts_open = None, {}, [], False
        self.mod_details_shown, self.mod_picture_key, self.mod_photo = False, None, None
        self.pending_update = None  # (version, url, page, notes) once offered
        self.update_window, self.update_parts, self.update_popped = None, None, False
        self.support_close = None  # closes the support box while it is up
        root.title(f'{APP_NAME} (PC)')
        if sys.platform == 'win32':
            try:  # the taskbar shows this window's icon, not Python's
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('gow3pc.launcher')
            except (AttributeError, OSError):
                pass
        root.configure(bg=BG)
        self.fonts = {}
        self.desktop_scale = desktop_ui_scale(root)
        self.monitor = (monitor_under_pointer(root) if root.tk.call('tk', 'windowingsystem') == 'x11'
                        else (0, 0, 0, 0))
        self.apply_ui_scale()
        self.size_window()
        self.set_icon()
        self.style()
        self.build()
        self.show('home')
        self.refresh_lists()  # the Mods page's lists now, so the first visit does not count as a change
        self.refresh_game_patches()
        self.saved = self.gather()
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(100, self.drain_output)
        root.after(500, self.watch_changes)
        root.after(500, self.poll_gamepad)
        if can_update() and self.app['update_popup']:
            threading.Thread(target=self.check_update, daemon=True).start()

    def meta_dir(self):
        return meta_folder(self.var('game_dir', 'app').get(), self.var('update_dir', 'app').get())

    def artwork_file(self, name):
        """Prefer an update's image, falling back to the base dump when it omits that file."""
        preferred = Path(self.meta_dir() or '.') / 'sce_sys' / name
        base = self.var('game_dir', 'app').get()
        if preferred.is_file() or not base:
            return preferred
        return Path(base) / 'sce_sys' / name

    def px(self, size):
        if isinstance(size, tuple):
            return tuple(self.px(value) for value in size)
        return round(size * self.dpi)

    def font(self, family, points, *style):
        # Own the fonts instead of changing TkDefaultFont and other platform-owned fonts.
        from tkinter.font import Font
        key = (family, points, style)
        if key not in self.fonts:
            self.fonts[key] = Font(self.root, family=family, weight='bold' if 'bold' in style else 'normal')
        result = self.fonts[key]
        result.configure(size=-max(1, self.px(points * 96.0 / 72.0)))
        return result

    def heading_font(self, size, fallback=None, every_language=False, bold=False):
        style = ('bold',) if bold else ()
        return self.font(*heading_font(size, fallback, every_language), *style)

    def apply_ui_scale(self):
        self.dpi = launcher_ui_scale(self.app.get('ui_scale'), self.desktop_scale)
        for family, points, style in self.fonts:
            self.font(family, points, *style)

    def size_window(self):
        left, top, width, height = self.monitor
        window_width, window_height = self.px(1120), self.px(740)
        if width:
            window_width, window_height = min(window_width, int(width * 0.9)), min(window_height, int(height * 0.9))
            self.root.geometry(f'{window_width}x{window_height}{left + (width - window_width) // 2:+d}'
                               f'{top + (height - window_height) // 2:+d}')
        else:
            window_width = min(window_width, int(self.root.winfo_screenwidth() * 0.9))
            window_height = min(window_height, int(self.root.winfo_screenheight() * 0.9))
            self.root.geometry(f'{window_width}x{window_height}')
        # #151: where the window was when it was last closed, while that spot is still on a screen.
        position = load_json(WINDOW_POSITION, {})
        x, y = (position.get('x'), position.get('y')) if isinstance(position, dict) else (None, None)
        if isinstance(x, int) and isinstance(y, int) and on_screen(x, y):
            self.root.geometry(f'{window_width}x{window_height}{x:+d}{y:+d}')
        self.root.minsize(min(self.px(980), window_width), min(self.px(660), window_height))

    def set_icon(self):
        game_icon = self.artwork_file('icon0.png')
        self.icon = window_icon(self.root, self.tk, game_icon, PORT_DIR / 'launcher' / 'gow3.png',
                                CONFIG_DIR / 'game_icon.ico')

    # ---- look --------------------------------------------------------------------------------
    def check_images(self):
        """16 px (DPI-scaled) check box images: the clam theme draws a cross."""
        tk = self.tk
        n = max(14, int(16 * self.dpi))
        images = []
        for checked in (False, True):
            image = getattr(self, 'check_on' if checked else 'check_off', None)
            if image is None:
                image = tk.PhotoImage(width=n + self.px(8), height=n)
            else:
                image.configure(width=n + self.px(8), height=n)
                image.blank()  # keep the image name used by the existing theme element
            fill = ACCENT if checked else CARD
            image.put(ACCENT_HI if checked else '#3a434c', to=(0, 0, n, n))
            border = self.px(1)
            image.put(fill, to=(border, border, n - border, n - border))
            if checked:
                # Tick: down from (0.22n, 0.52n) to (0.42n, 0.72n), up to (0.78n, 0.30n).
                pts = []
                x0, y0, x1, y1, x2, y2 = .22 * n, .52 * n, .42 * n, .72 * n, .78 * n, .28 * n
                for t in range(40):
                    f = t / 39
                    pts.append((x0 + (x1 - x0) * f, y0 + (y1 - y0) * f))
                    pts.append((x1 + (x2 - x1) * f, y1 + (y2 - y1) * f))
                width = max(1, round(n / 9))
                for x, y in pts:
                    image.put('#f4ece0', to=(int(x), int(y), int(x) + width, int(y) + width))
            images.append(image)
        self.check_off, self.check_on = images

    def style(self):
        ttk = self.ttk
        s = ttk.Style(self.root)
        s.theme_use('clam')
        first_style = not hasattr(self, 'check_on')
        self.check_images()
        if first_style:  # a rebuilt window keeps the element and its image names
            s.element_create('Bb.indicator', 'image', self.check_off, ('selected', self.check_on), sticky='')
        s.layout('TCheckbutton', [('Checkbutton.padding', {'sticky': 'nswe', 'children': [
            ('Bb.indicator', {'side': 'left', 'sticky': ''}),
            ('Checkbutton.focus', {'side': 'left', 'sticky': 'w', 'children': [
                ('Checkbutton.label', {'sticky': 'nswe'})]})]})])
        base = self.font(UI_FONT, 10)
        # These widgets have a font option that overrides the ttk style's font.
        # Keep the option scoped so labels can still use their heading/hint styles.
        for widget in ('TEntry', 'TCombobox', 'TSpinbox'):
            self.root.option_add(f'*{widget}.font', base)
        self.root.option_add('*TCombobox*Listbox.background', CARD)
        self.root.option_add('*TCombobox*Listbox.foreground', TEXT)
        self.root.option_add('*TCombobox*Listbox.selectBackground', ACCENT)
        self.root.option_add('*TCombobox*Listbox.font', base)
        s.configure('.', background=PANEL, foreground=TEXT, fieldbackground=CARD, bordercolor=LINE,
                    lightcolor=LINE, darkcolor=LINE, troughcolor=CARD, focuscolor=ACCENT, font=base,
                    borderwidth=self.px(1), focusthickness=self.px(1))
        s.configure('TFrame', background=PANEL)
        s.configure('TLabel', background=PANEL, foreground=TEXT)
        s.configure('Muted.TLabel', background=PANEL, foreground=MUTED, font=self.font(UI_FONT, 9))
        s.configure('Restart.TLabel', background=PANEL, foreground=ACCENT_HI, font=self.font(UI_FONT, 8, 'bold'))
        s.configure('Section.TLabel', background=PANEL, foreground=ACCENT_HI, font=self.heading_font(12))
        s.configure('TCheckbutton', background=PANEL, foreground=TEXT, padding=self.px((0, 3)))
        s.map('TCheckbutton', background=[('active', PANEL)], foreground=[('disabled', MUTED)])
        for name, color in (('Card', CARD), ('Picked', LINE)):  # check boxes on the Mods page's rows
            s.configure(f'{name}.TCheckbutton', background=color, padding=0)
            s.map(f'{name}.TCheckbutton', background=[('active', color)])
        s.configure('Conflict.TLabel', background=PANEL, foreground=CONFLICT)
        s.configure('TRadiobutton', background=PANEL, foreground=TEXT, indicatorcolor=CARD,
                    indicatorsize=self.px(12), indicatormargin=self.px((1, 1, 4, 1)))
        s.map('TRadiobutton', background=[('active', PANEL)], indicatorcolor=[('selected', ACCENT)])
        s.configure('Warning.TLabel', background='#2a1414', foreground='#e0a0a0', padding=self.px((10, 6)))
        s.configure('TCombobox', arrowcolor=MUTED, foreground=TEXT, padding=self.px(4), arrowsize=self.px(14))
        s.map('TCombobox', fieldbackground=[('readonly', CARD)], foreground=[('readonly', TEXT)],
              selectbackground=[('readonly', CARD)], selectforeground=[('readonly', TEXT)])
        s.configure('TEntry', foreground=TEXT, insertcolor=TEXT, padding=self.px(4))
        s.configure('TSpinbox', foreground=TEXT, arrowcolor=MUTED, insertcolor=TEXT, padding=self.px(4),
                    arrowsize=self.px(10))
        s.configure('TButton', background=CARD, foreground=TEXT, padding=self.px((12, 6)), borderwidth=self.px(1))
        s.map('TButton', background=[('active', LINE), ('disabled', PANEL)], foreground=[('disabled', MUTED)])
        s.configure('Small.TButton', padding=self.px((4, 1)))
        s.configure('Link.TButton', background=PANEL, foreground=MUTED, borderwidth=0, padding=self.px((2, 1)),
                    font=self.font(UI_FONT, 9, 'underline'))
        s.map('Link.TButton', background=[('active', PANEL)], foreground=[('active', TEXT)])
        s.configure('Play.TButton', background=ACCENT, foreground='#f4ece0', font=self.heading_font(15, bold=True),
                    padding=self.px((36, 10)), borderwidth=0)
        s.map('Play.TButton', background=[('active', ACCENT_HI), ('disabled', '#1c252e')],
              foreground=[('disabled', '#78848e')])
        for name, color, active in (('Kofi', '#ff5e5b', '#ff7b78'), ('Paypal', '#0070ba', '#1a86cf')):  # support box
            s.configure(f'{name}.TButton', background=color, foreground='#ffffff', borderwidth=0,
                        font=self.heading_font(12, bold=True), padding=self.px((18, 8)))
            s.map(f'{name}.TButton', background=[('active', active)])
        s.configure('Horizontal.TProgressbar', background=ACCENT, troughcolor=CARD, bordercolor=LINE,
                    arrowsize=self.px(14), sliderlength=self.px(30))
        s.configure('TScrollbar', background=CARD, arrowcolor=MUTED, troughcolor=PANEL, bordercolor=PANEL,
                    arrowsize=self.px(14))

    # ---- widget helpers ----------------------------------------------------------------------
    def var(self, key, store):
        """The Tk variable of a setting (one per setting, shared by every widget that shows it)."""
        tk = self.tk
        if key not in self.vars:
            if store == 'ini':
                value = self.ini.get(key, INI_DEFAULTS[key])
                if key in INI_FLAGS:
                    v = tk.BooleanVar(value=value == '1')
                else:
                    v = tk.StringVar(value=value)
            else:
                value = self.app.get(key, APP_DEFAULTS[key])
                if isinstance(APP_DEFAULTS[key], bool):
                    v = tk.BooleanVar(value=bool(value))
                else:
                    v = tk.StringVar(value=str(value))
            v.store = store
            self.vars[key] = v
        return self.vars[key]

    def choice(self, parent, key, store, options, width=30, var=None):
        """A combobox over (value, (english, russian)) pairs, kept in sync with its variable.
        `options` can be a function returning the pairs: it is asked again each time the list opens."""
        var = var if var is not None else self.var(key, store)
        pairs = options if callable(options) else (lambda: options)

        def values():
            return [v for v, _t in pairs()]

        def labels():
            return [_(*text) for _v, text in pairs()]

        def fit(texts):
            # Wide enough for the longest label: the dropdown list is as wide as the box.
            return max([width] + [len(t) + 2 for t in texts])

        def reload():
            texts = labels()
            box.configure(values=texts, width=fit(texts))
        texts = labels()
        box = self.ttk.Combobox(parent, values=texts, state='readonly', width=fit(texts), postcommand=reload)
        if var.get() not in values():
            var.set(values()[0])

        def show(*_args):
            reload()  # the list may have changed since it was last opened
            current, known = var.get(), values()
            box.current(known.index(current) if current in known else 0)
        show()
        box.bind('<<ComboboxSelected>>', lambda _e: var.set(values()[box.current()]))
        var.trace_add('write', show)
        return box

    def mod_resolutions(self):
        """(size, (label,)) of the render resolutions the enabled mods add: the "Resolution Patch - <size>"
        entries of their patch files (a mod is on when its box is ticked on the Mods page, else as saved)."""
        from mods import patch_files, selected
        from patches import resolution_names
        if not self.var('mods_enabled', 'app').get():
            return []
        root = Path(self.var('mods_dir', 'app').get() or DATA_DIR / 'mods')
        names = ([n for n in self.mod_order if self.mod_vars.get(n) is None or self.mod_vars[n].get()]
                 if getattr(self, 'mod_vars', None) else selected(root, DATA_DIR / 'mods.json', self.var('game_dir', 'app').get()))
        files = [f for n in names for f in patch_files(root / n)]
        return [(size, (graphics_options.resolution_label(size) + ' (mod)',)) for size in resolution_names(files)
                if size not in graphics_options.RESOLUTIONS]

    def resolution_options(self):
        """The render resolutions to choose from: the built-in ones and those of the enabled mods."""
        return RESOLUTION_CHOICES + self.mod_resolutions()

    def aspect_var(self):
        """The Aspect ratio filter (Home and Performance): not saved, it follows the render resolution;
        choosing another one moves the resolution to that aspect's closest size."""
        if getattr(self, 'aspect', None) is None:
            resolution = self.var('render_resolution', 'ini')
            self.aspect = self.tk.StringVar(value=graphics_options.aspect_of(resolution.get()) or '16:9')

            def aspect_chosen(*_a):
                names = [v for v, _t in self.resolution_options()]
                closest = graphics_options.closest_resolution(self.aspect.get(), resolution.get(), names)
                if closest and closest != resolution.get():
                    resolution.set(closest)

            def resolution_chosen(*_a):
                aspect = graphics_options.aspect_of(resolution.get())
                if aspect and aspect != self.aspect.get():
                    self.aspect.set(aspect)
            self.aspect.trace_add('write', aspect_chosen)
            resolution.trace_add('write', resolution_chosen)
        return self.aspect

    def game_resolution_options(self):
        """The render resolutions with a patch for the chosen game (its profile's
        GOW3_ALLOWED_RESOLUTIONS), else all built-in ones."""
        import game_profiles
        from patches import game_title_id
        folder = self.var('game_dir', 'app').get()
        title_id = game_title_id(folder) if folder else None
        allowed = game_profiles.PROFILES.get(title_id, {}).get('env', {}).get('GOW3_ALLOWED_RESOLUTIONS')
        if not allowed:
            return RESOLUTION_CHOICES
        names = allowed.split(';')
        return [(n, t) for n, t in RESOLUTION_CHOICES if n in names] + \
            [(n, (graphics_options.resolution_label(n),)) for n in names
             if n not in dict(RESOLUTION_CHOICES)]

    def aspect_options(self):
        """The aspect ratios the render resolutions have (built-in and mods)."""
        return [(a, (a,)) for a in graphics_options.aspects([v for v, _t in self.resolution_options()])]

    def aspect_resolution_options(self):
        """The render resolutions of the chosen aspect ratio, smallest first, without the ratio in the
        label (the Aspect ratio box above says it)."""
        options = dict(self.resolution_options())
        names = graphics_options.resolutions_for(self.aspect_var().get(), list(options))
        mod = ' (mod)'
        return [(n, (graphics_options.resolution_label(n, aspect=False) + (mod if options[n][0].endswith(mod) else ''),))
                for n in names]

    def next_row(self, parent):
        return parent.grid_size()[1]

    def title_cell(self, parent, title, restart=False):
        """The name of a row; `restart` adds a mark: changing it needs a new start of the game."""
        cell = self.ttk.Frame(parent)
        self.ttk.Label(cell, text=title).pack(side='left')
        if restart:
            self.ttk.Label(cell, text=_('restart'), style='Restart.TLabel').pack(side='left', padx=self.px((8, 0)))
        return cell

    def row(self, parent, title, widget, hint=None, restart=False):
        """Name on the left, control on the right, an optional note below."""
        r = self.next_row(parent)
        self.title_cell(parent, title, restart).grid(row=r, column=0, sticky='w', padx=self.px((0, 18)), pady=self.px((8, 0)))
        widget.grid(row=r, column=1, sticky='w', pady=self.px((5, 0)))
        if hint:
            self.ttk.Label(parent, text=hint, style='Muted.TLabel', wraplength=self.px(640), justify='left').grid(
                row=r + 1, column=0, columnspan=2, sticky='w', pady=self.px((1, 2)))
        return widget

    def check(self, parent, key, store, title, hint=None, var=None, restart=False):
        box = self.ttk.Checkbutton(parent, variable=var if var is not None else self.var(key, store))
        return self.row(parent, title, box, hint, restart)

    def note(self, parent, text, top=12):
        self.ttk.Label(parent, text=text, style='Muted.TLabel', wraplength=self.px(680), justify='left').grid(
            row=self.next_row(parent), column=0, columnspan=2, sticky='w', pady=self.px((top, 0)))

    def slider(self, parent, key, low, high, unit, store='ini', step=1):
        """A gow3.ini (or launcher) number on a slider, with its value beside it."""
        holder = self.ttk.Frame(parent)
        amount = self.var(key, store)
        self.tk.Scale(holder, from_=low, to=high, resolution=step, orient='horizontal', variable=amount, showvalue=False,
                      length=self.px(260), width=self.px(12), sliderlength=self.px(18), bg=ACCENT, troughcolor=CARD,
                      activebackground=ACCENT_HI, highlightthickness=0, bd=0, sliderrelief='flat').pack(side='left')
        value = self.ttk.Label(holder, width=7)
        value.pack(side='left', padx=self.px(10))
        show = lambda *_a: value.configure(text=f'{amount.get()}{unit}')
        amount.trace_add('write', show)
        show()
        return holder

    def section(self, parent, title, top=20):
        """A section heading with a line under it."""
        r = self.next_row(parent)
        self.ttk.Label(parent, text=title.upper(), style='Section.TLabel').grid(
            row=r, column=0, columnspan=2, sticky='w', pady=self.px((top, 0)))
        self.tk.Frame(parent, bg=LINE, height=self.px(1)).grid(row=r + 1, column=0, columnspan=2, sticky='we', pady=self.px((2, 2)))

    def folder(self, parent, key, title, prompt, hint=None, on_change=None):
        ttk = self.ttk
        var = self.var(key, 'app')
        holder = ttk.Frame(parent)
        ttk.Entry(holder, textvariable=var, width=46).pack(side='left')

        def browse():
            chosen = self.filedialog.askdirectory(title=prompt, initialdir=var.get() or str(PORT_DIR))
            if chosen:
                var.set(str(Path(chosen)))
        ttk.Button(holder, text=_('Browse…', 'Обзор…'), command=browse).pack(side='left', padx=self.px((6, 0)))
        ttk.Button(holder, text=_('Open', 'Открыть'), command=lambda: self.open_path(var.get(), key)).pack(
            side='left', padx=self.px((6, 0)))
        if on_change:
            var.trace_add('write', lambda *_a: on_change())
        return self.row(parent, title, holder, hint)

    def scrolled_page(self, name, title, subtitle):
        """A settings page: a heading and content that scrolls vertically."""
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.content)
        head = ttk.Frame(outer, padding=self.px((28, 22, 28, 6)))
        head.pack(fill='x')
        ttk.Label(head, text=title.upper(), background=PANEL, foreground=TEXT, font=self.heading_font(20)).pack(anchor='w')
        ttk.Label(head, text=subtitle, style='Muted.TLabel').pack(anchor='w')
        canvas = tk.Canvas(outer, bg=PANEL, highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(outer, orient='vertical', command=canvas.yview)
        inner = ttk.Frame(canvas, padding=self.px((28, 0, 28, 24)))
        inner.columnconfigure(1, weight=1)
        window = canvas.create_window(0, 0, window=inner, anchor='nw')
        inner.bind('<Configure>', lambda _e: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window, width=e.width))
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        outer.scroll = lambda units: canvas.yview_scroll(units, 'units') if inner.winfo_height() > canvas.winfo_height() else None

        def see(widget):  # a controller moved the focus (#145): keep it in view
            height = max(1, inner.winfo_height())
            y = widget.winfo_rooty() - inner.winfo_rooty()
            top, bottom = (f * height for f in canvas.yview())
            if y < top or y + widget.winfo_height() > bottom:
                canvas.yview_moveto(max(0.0, (y - canvas.winfo_height() / 3) / height))
        outer.see = see

        def fit():  # after a section is hidden: the shorter content, kept in view
            canvas.update_idletasks()
            canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), inner.winfo_reqheight()))
            canvas.yview_moveto(min(canvas.yview()[0], max(0.0, 1 - canvas.winfo_height() / max(1, inner.winfo_reqheight()))))
        outer.fit = fit
        self.pages[name] = outer
        return inner

    # ---- layout ------------------------------------------------------------------------------
    def build(self):
        tk, ttk = self.tk, self.ttk
        side = tk.Frame(self.root, bg=BG, width=self.px(220))
        side.pack(side='left', fill='y')
        side.pack_propagate(False)
        self.side_title = tk.Label(side, text=APP_NAME.upper(), bg=BG, fg=TEXT,
                                   font=self.heading_font(15, every_language=True),
                                   wraplength=self.px(190), justify='left')
        self.side_title.pack(anchor='w', padx=self.px(22), pady=self.px((24, 22)))
        self.side = side
        self.nav, self.current_page = {}, None
        titles = {'home': _('Home'), 'graphics': _('Graphics', 'Графика'), 'performance': _('Performance'),
                  'game': _('Game', 'Игра'), 'online': _('Online', 'Онлайн'), 'cheats': _('Cheats'), 'music': _('Music'), 'controls': _('Controls', 'Управление'), 'mods': _('Mods', 'Моды'), 'advanced': _('Advanced', 'Дополнительно')}
        for name in PAGES:
            item = tk.Label(side, text='    ' + titles[name], bg=BG, fg=TEXT, anchor='w',
                            font=self.heading_font(11, UI_FONT),
                            pady=self.px(10), cursor='hand2')
            item.pack(fill='x')
            item.bind('<Button-1>', lambda _e, n=name: self.show(n))
            item.bind('<Enter>', lambda _e, n=name: n != self.current_page and self.nav[n].configure(bg='#151a20'))
            item.bind('<Leave>', lambda _e, n=name: n != self.current_page and self.nav[n].configure(bg=BG))
            self.nav[name] = item
        tk.Frame(side, bg=BG).pack(fill='both', expand=True)
        self.update_box = None
        self.side_note = tk.Label(side, text=_('In the game: Insert or R3+L2\nopens the port\'s menu.',
                                               'В игре: Insert или R3+L2\nоткрывает меню порта.'),
                                  bg=BG, fg=MUTED, font=self.font(UI_FONT, 9), justify='left', wraplength=self.px(210))
        self.side_note.pack(anchor='w', padx=self.px(22), pady=self.px((0, 4)))
        tk.Label(side, text=f'v{VERSION}', bg=BG, fg=MUTED, font=self.font(UI_FONT, 9)).pack(anchor='w', padx=self.px(22), pady=self.px((0, 18)))

        right = tk.Frame(self.root, bg=PANEL)
        right.pack(side='left', fill='both', expand=True)
        bar = tk.Frame(right, bg=BG, height=self.px(72))
        bar.pack(fill='x', side='bottom')
        bar.pack_propagate(False)
        self.status = tk.Label(bar, text='', bg=BG, fg=MUTED, font=self.font(UI_FONT, 10), anchor='w', justify='left')
        self.status.pack(side='left', padx=self.px(24))
        self.play_button = ttk.Button(bar, text=_('PLAY', 'ИГРАТЬ'), style='Play.TButton', command=self.play)
        self.play_button.pack(side='right', padx=(self.px(10), self.px(24)), pady=self.px(11))
        self.save_button = ttk.Button(bar, text=_('Save', 'Сохранить'), command=self.save, state='disabled')
        self.save_button.pack(side='right', pady=self.px(11))
        if can_update():  # next to Save (on the Advanced page players did not find it); Linux: the AppImage
            ttk.Button(bar, text=_('Check for updates', 'Проверить обновления'),
                       command=lambda: threading.Thread(target=self.check_update, args=(True,), daemon=True).start()
                       ).pack(side='right', padx=self.px((0, 6)), pady=self.px(11))
        self.content = tk.Frame(right, bg=PANEL)
        self.content.pack(fill='both', expand=True)

        self.pages = {}
        self.build_home()
        self.build_graphics()
        self.build_performance()
        self.build_game()
        self.build_online()
        self.build_cheats()
        self.build_music_page()
        self.build_controls()
        self.build_mods_page()
        self.build_advanced()
        self.root.bind_all('<MouseWheel>', self.wheel)
        if not WINDOWS:  # X11 (Tk 8.6): the wheel arrives as buttons 4 and 5; on Windows those are side buttons
            self.root.bind_all('<Button-4>', self.wheel)
            self.root.bind_all('<Button-5>', self.wheel)
        self.game_changed()

    def wheel(self, event):
        if hasattr(self, 'pad_marker'):  # it would stay put over the scrolled page
            self.pad_marker.place_forget()
        if self.capture_wheel:
            return self.capture_wheel(event)
        page = self.pages.get(self.current_page)
        if hasattr(page, 'scroll') and not isinstance(event.widget, (self.tk.Text, self.tk.Listbox, self.ttk.Combobox)) \
                and 'popdown' not in str(event.widget):
            page.scroll({4: -1, 5: 1}.get(event.num) or int(-event.delta / 120))

    def in_front(self):
        """Whether the launcher window has the focus (its gamepad input is only for itself)."""
        if WINDOWS:
            return ctypes.windll.user32.GetForegroundWindow() == int(self.root.wm_frame(), 16)
        try:  # #225: not focus_displayof(), whose name lookup raised KeyError in a list's popdown
            return str(self.root.tk.call('focus', '-displayof', self.root._w)) not in ('', 'none')
        except self.tk.TclError:
            return False

    def poll_gamepad(self):
        """#145: an Xbox (XInput) controller drives the launcher while its window is in front:
        LB/RB pages, D-pad or left stick up/down moves, left/right changes a choice or a slider,
        A selects, B goes home, Start plays, Back saves."""
        state = xinput_buttons()
        on = self.var('launcher_gamepad', 'app').get()  # #179: off for players who move the cursor with the stick
        held = state if on and state and self.in_front() else 0
        now = time.monotonic()
        fire = held & ~getattr(self, 'pad_prev', 0)
        if fire:
            self.pad_repeat_at = now + 0.4
        elif held & 0xF and now >= getattr(self, 'pad_repeat_at', now):  # a held direction repeats
            fire, self.pad_repeat_at = held & 0xF, now + 0.12
        self.pad_prev = held
        for bit, action in PAD_ACTIONS:
            if fire & bit:
                self.gamepad_action(action)
        self.root.after(33 if state is not None else 1000, self.poll_gamepad)

    def gamepad_action(self, action):
        page = self.pages[self.current_page]
        widget = self.root.focus_get()
        if self.support_close:  # the support box is up: up/down move in it, A presses, B closes it
            nxt = widget and action in ('up', 'down') and \
                (widget.tk_focusNext() if action == 'down' else widget.tk_focusPrev())
            if nxt:
                nxt.focus_set()
            elif action == 'select' and hasattr(widget, 'invoke'):
                widget.invoke()
            elif action == 'back':
                self.support_close()
            return
        if action in ('prev_page', 'next_page'):
            i = PAGES.index(self.current_page) + (1 if action == 'next_page' else -1)
            self.show(PAGES[i % len(PAGES)])
        elif action in ('up', 'down'):
            nxt = (widget.tk_focusNext() if action == 'down' else widget.tk_focusPrev()) if widget else \
                page.tk_focusNext()
            if nxt:
                nxt.focus_set()
                if hasattr(page, 'see') and str(nxt).startswith(str(page)):
                    page.see(nxt)
                if not hasattr(self, 'pad_marker'):  # the focus ring of the theme is hard to see
                    self.pad_marker = self.tk.Frame(self.root, bg=ACCENT_HI)
                self.pad_marker.place(in_=nxt, x=-self.px(10), y=0, width=self.px(4), relheight=1)
                self.pad_marker.lift()
        elif action in ('left', 'right', 'select') and widget:
            step = -1 if action == 'left' else 1
            if isinstance(widget, self.ttk.Combobox) and widget['values']:
                widget.current((widget.current() + step) % len(widget['values']))
                widget.event_generate('<<ComboboxSelected>>')
            elif isinstance(widget, (self.ttk.Scale, self.tk.Scale)):
                low, high = sorted((float(widget.cget('from')), float(widget.cget('to'))))
                widget.set(min(high, max(low, float(widget.get()) + step * max(1.0, (high - low) / 20))))
            elif action == 'select' and hasattr(widget, 'invoke'):
                widget.invoke()
        elif action == 'back':
            self.show('home')
        elif action == 'play':
            self.play()
        elif action == 'save' and str(self.save_button['state']) != 'disabled':
            self.save()

    def show(self, name):
        if hasattr(self, 'pad_marker'):
            self.pad_marker.place_forget()
        for page in self.pages.values():
            page.pack_forget()
        self.pages[name].pack(fill='both', expand=True)
        self.current_page = name
        for n, item in self.nav.items():
            item.configure(bg=PANEL if n == name else BG, fg=ACCENT_HI if n == name else TEXT)
        for method in PAGE_REFRESH.get(name, ()):
            getattr(self, method)()

    def build_home(self):
        tk, ttk = self.tk, self.ttk
        page = tk.Frame(self.content, bg=PANEL)
        self.pages['home'] = page
        self.banner = tk.Canvas(page, height=self.px(330), bg=BG, highlightthickness=0, bd=0)
        self.banner.pack(fill='x')
        self.banner.bind('<Configure>', lambda _e: self.draw_banner())
        self.banner_button = ttk.Button(self.banner, text=_('Choose the game folder'),
                                        command=lambda: self.show('game'))
        quick = ttk.Frame(page, padding=self.px((28, 14, 28, 8)))
        quick.pack(fill='x')
        ttk.Label(quick, text=_('Quick settings', 'Основное').upper(), style='Section.TLabel').grid(
            row=0, column=0, columnspan=4, sticky='w')
        tk.Frame(quick, bg=LINE, height=self.px(1)).grid(row=1, column=0, columnspan=4, sticky='we', pady=self.px((2, 6)))
        # WipEout renders 1080p at 60 FPS: no engine frame rate or render resolution patches.
        items = ((0, 0, _('Display mode'), 'display_mode', DISPLAY_MODES),
                 (1, 0, _('Frame rate limit'), 'fps_limit', FPS_LIMITS),
                 (0, 2, _('Frames queued'), 'frames_queued', FRAMES_QUEUED),
                 (1, 2, _('Anisotropic filtering'), 'anisotropy', ANISOTROPY))
        for row, c, title, key, options in items:
            r = 2 + row
            ttk.Label(quick, text=title).grid(row=r, column=c, sticky='w', pady=self.px(6), padx=self.px((0, 12)))
            self.choice(quick, key, 'ini', options, width=18).grid(row=r, column=c + 1, sticky='w', padx=self.px((0, 40)))

    def draw_banner(self):
        """The cover art of the selected dump (sce_sys/pic0.png, else pic1.png) under the title."""
        tk, c = self.tk, self.banner
        c.delete('all')
        w, h, bar = max(c.winfo_width(), self.px(400)), int(c['height']), self.px(44)
        folder = self.meta_dir()
        info = game_info(folder)
        art = self.artwork_file('pic0.png')  # WipEout's cover art; its pic1.png is a plain background
        if not art.is_file():
            art = self.artwork_file('pic1.png')
        if self.banner_source != art:
            self.banner_source, self.banner_image, self.banner_size = art, None, None
            try:
                self.banner_image = tk.PhotoImage(file=str(art))
            except (tk.TclError, OSError):
                pass
        if self.banner_image:
            if self.banner_size != w:
                self.banner_size, self.banner_scaled = w, self.scaled_art(art, w)
            # The logo sits in the upper half of the cover: show that part.
            c.create_image(w // 2, int(h * 0.62), image=self.banner_scaled)
            # A solid strip under the art: the title id and version sit in it, not over the picture.
            c.create_rectangle(0, h - bar, w, h, fill=PANEL, outline='')
        else:
            c.create_text(self.px(30), h - self.px(74), text=APP_NAME.upper(), anchor='w', fill=TEXT,
                          font=self.heading_font(32, every_language=True))
        if info:
            title_id = game_profile_of(folder)[0]
            sub = _('{} · version {}', '{} · версия {}').format(title_id or '?', info[1])
            c.create_text(self.px(33), h - bar // 2, text=sub, anchor='w', fill=ACCENT_HI, font=self.font(UI_FONT, 11, 'bold'))
        else:
            c.create_text(w // 2, h // 2 - self.px(40), text=_('Choose your game folder to play.'),
                          fill=TEXT, font=self.font(UI_FONT, 12))
            c.create_window(w // 2, h // 2, window=self.banner_button)

    def scaled_art(self, path, width):
        """The cover art scaled to `width`: Pillow (smooth) or Tk's integer subsampling."""
        try:
            from PIL import Image, ImageTk
            with Image.open(path) as image:
                height = round(image.height * width / image.width)
                return ImageTk.PhotoImage(image.convert('RGB').resize((width, height), Image.LANCZOS))
        except (ImportError, OSError):
            factor = max(1, round(self.banner_image.width() / max(width, 1)))
            return self.banner_image.subsample(factor) if factor > 1 else self.banner_image

    def build_graphics(self):
        """Window and overlay controls, render resolution and WipEout's anti-aliasing; God of War III's
        upscaler presets stay commented out."""
        f = self.scrolled_page('graphics', _('Graphics', 'Графика'), _('How the game appears on your screen.'))
        self.build_display(f)
        self.section(f, _('Resolution'))
        self.row(f, _('Render resolution'), self.choice(f, 'render_resolution', 'ini', self.game_resolution_options()),
                 _('Sizes with a resolution patch for this game. Wider than 16:9 keeps the HUD at 16:9.'),
                 restart=True)
        self.row(f, _('Output resolution', 'Разрешение вывода'), self.choice(f, 'output_res', 'ini', OUTPUTS),
                 _('From 1920x1080 up it follows Render resolution, which sets how sharp the race is; Upscaling divides that.',
                   'От 1920x1080 и выше следует разрешению рендера, которое задаёт чёткость гонки; апскейлинг делит его.'), restart=True)
        self.row(f, _('Texture quality'), self.choice(f, 'texture_limit', 'app', TEXTURE_LIMITS),
                 _('Low loads the largest textures at half size or less: about 1 GB less video memory in a race. '
                   'For graphics cards with 4 GB that crash or freeze in races.'), restart=True)
        self.check(f, 'ps4_pro', 'app', _('PS4 Pro mode (experimental)'),
                   _('The game runs as on a PS4 Pro, with its Pro graphics. Menus and a race start work; other events '
                     'are not tested yet. Turn it off if something looks wrong.'), restart=True)
        self.section(f, _('Anti-aliasing (experimental)'))
        self.check(f, 'experimental_upscaler', 'app', _('Temporal anti-aliasing'),
                   _('Off (default): the game\'s own image. On: FSR 3.1 or DLAA smooth edges at the render '
                     'resolution, from the game\'s own motion vectors, in place of the game\'s multisampling. '
                     'The method can also be changed while playing: in-game menu (Insert / R3+L2) > Image.'),
                   restart=True)
        # DLAA is listed once NVIDIA's runtime is installed (the list is asked again when it opens).
        self.row(f, _('Method'), self.choice(f, 'upscaler', 'ini',
                                             lambda: AA_CHOICES + ([DLSS_CHOICE] if dlss_installed() else [])),
                 restart=True)
        if WINDOWS:
            self.build_dlss_row(f)
        self.row(f, _('Upscaling'), self.choice(f, 'preset', 'ini', UPSCALE_PRESETS),
                 _('Draws the race at a lower resolution and scales it up with the method above: more FPS, a '
                   'softer picture. The HUD and menus stay sharp. Off: smooth edges only, at full resolution. '
                   'Also in the game: Insert > Image.'))
        # Only DLAA has presets; FSR 3.1 at native size has none (its quality modes choose
        # an upscaling ratio). The row (title, box, note) hides with another method.
        first = self.next_row(f)
        self.row(f, _('DLAA preset'), self.choice(f, 'dlss_preset', 'ini', DLSS_PRESETS),
                 _('K is the driver\'s default for DLAA. M and L are the newer second-generation '
                   'models; L costs a few percent more.'), restart=True)
        preset_widgets = [w for r in range(first, self.next_row(f)) for w in f.grid_slaves(row=r)]
        method = self.var('upscaler', 'ini')

        def preset_visible(*_args):
            for widget in preset_widgets:
                widget.grid() if method.get() == 'dlss' and dlss_installed() else widget.grid_remove()
        method.trace_add('write', preset_visible)
        self.dlss_preset_visible = preset_visible
        preset_visible()
        # Temporal upscaling is parked until its image quality is validated.
        # self.section(f, _('Experimental'))
        # self.check(f, 'experimental_upscaler', 'app', _('Enable the upscaler (experimental)'),
        #            _('Off (default): the game runs without temporal upscaling; FSR 3.1 and TAA need this switch on. '
        #              'FSR 3.1 is not calibrated for this game yet: expect ghosting or flicker. The remaining options require this switch; '
        #              'leave it off for normal gameplay.',
        #              'Выкл. (по умолчанию): игра без временного апскейлинга; FSR 3.1 и TAA нужен этот переключатель. '
        #              'FSR 3.1 ещё не откалиброван для этой игры: возможны гостинг и мерцание.'), restart=True)
        # self.section(f, _('Upscaling', 'Апскейлинг'))
        # self.row(f, _('Upscaler', 'Апскейлер'), self.choice(f, 'upscaler', 'ini', UPSCALERS))
        # self.row(f, _('Quality preset', 'Пресет'), self.choice(f, 'preset', 'ini', PRESETS),
        #          _('Render scale per axis: Quality renders at 1/1.5 of the output size.',
        #            'Масштаб рендера по каждой оси: Quality рисует в 1/1.5 размера вывода.'))
        # self.row(f, _('Live resolution changes', 'Смена разрешения на лету'), self.choice(f, 'live_resolution', 'ini', LIVE),
        #          _('Off: outputs other than 1080p are set by a patch at start (fastest; changing them in the '
        #            'game restarts it). On: change output and preset in the game without a restart, at a cost.',
        #            'Выкл.: разрешения кроме 1080p задаются патчем при запуске (быстрее). Вкл.: менять в игре '
        #            'без перезапуска, но медленнее.'))
        # self.check(f, 'object_motion', 'ini', _('Object motion vectors', 'Векторы движения объектов'),
        #            _('Less ghosting on characters, cloth and weapons; costs about 10% FPS.',
        #              'Меньше гостинга на персонажах и одежде; стоит около 10% FPS.'))

    def build_display(self, f):
        """Window and overlay: the top of the Graphics page."""
        self.section(f, _('Window', 'Окно'), top=4)
        self.row(f, _('Display mode'), self.choice(f, 'display_mode', 'ini', DISPLAY_MODES),
                 _('Borderless covers the screen without changing the display mode.'))
        self.check(f, 'vsync', 'ini', _('VSync'), _('Off allows tearing for the lowest latency.'))
        self.check(f, 'hdr', 'app', _('Allow HDR output', 'Разрешить HDR'),
                   _('When HDR is on in Windows and the display supports it.',
                     'Если HDR включён в Windows и монитор его поддерживает.'))
        self.section(f, _('Textures'))
        self.row(f, _('Anisotropic filtering'), self.choice(f, 'anisotropy', 'ini', ANISOTROPY),
                 _('Sharper floors and walls seen at an angle, at little cost on most graphics cards.'),
                 restart=True)
        self.section(f, _('Overlay'))
        self.check(f, 'show_fps', 'ini', _('Show performance overlay'),
                   _('Items, size and corner: in-game menu (Insert / R3+L2) > Overlay.'))
        self.section(f, _('Screenshots'))
        shots = self.ttk.Button(f, text=_('Open the screenshots folder'),
                           command=lambda: self.open_path(
                               Path(self.var('user_dir', 'app').get() or DATA_DIR / 'user') / 'screenshots'))
        self.row(f, _('F12 in the game'), shots,
                 _("Saves the game's image, without the overlay, as a PNG in the screenshots folder of the saves."))
        self.check(f, 'photo_flare', 'app', _('Lens flare in photo mode'),
                   _("Off: no colour flare over the ship and its exhaust in the game's photo mode."),
                   restart=True)

    def build_performance(self):
        f = self.scrolled_page('performance', _('Performance'), _('Frame rate and speed options.'))
        self.section(f, _('Frame rate', 'Частота кадров'), top=4)
        self.row(f, _('Frame rate limit'), self.choice(f, 'fps_limit', 'ini', FPS_LIMITS),
                 _("Unlimited: up to 240 FPS. With VSync on, your monitor's refresh rate is the highest it goes."))
        self.check(f, 'menu_fps_cap', 'app', _('Menus at 60 FPS'),
                   _('On: the menus and the pause menu run at 60 FPS like on PS4. Off: at the frame rate limit '
                     '(some menu animations then run faster).'))
        self.check(f, 'adaptive_reflections', 'app', _('Adaptive ship reflections'),
                   _("On: while the game runs below its frame rate, your ship's reflection of the track updates "
                     'half as often, as it does with two players. Off: always at the full rate.'))
        self.row(f, _('Frames queued'), self.choice(f, 'frames_queued', 'ini', FRAMES_QUEUED),
                 _('1 is the lowest input latency; more can raise FPS when the graphics card is the limit.'))
        self.section(f, _('Shaders'))
        self.check(f, 'pipeline_binary_cache', 'app', _('Use pipeline binary cache (A/B test)'),
                   _('Reuse saved Vulkan pipelines. Disable to compare FPS with normal compilation. '
                     'Takes effect on the next launch; saved caches are preserved.'))
        self.check(f, 'background_warmup', 'app', _('Load shader cache in the background'),
                   _('On: start at once, using pipeline binaries on demand or loading shaders in the background. '
                     'Off: wait on the loading screen for saved pipelines without disabling the binary cache. '
                     'New areas can still need shader compilation.'))
        self.check(f, 'async_shaders', 'ini', _('Compile new shaders in the background'),
                   _('Fewer stutters in new areas: the game keeps running while new shaders compile. An object '
                     'or effect may appear a moment later. Switch it off if something stays missing.'))
        self.check(f, 'parallel_warmup', 'app', _('Fast shader cache loading (parallel)'),
                   _('Loading screen only: builds the cached pipelines on several CPU threads.'))
        self.section(f, _('GPU data'))
        gpus = list_gpus()
        cards = [('', ('Automatic',))] + [(row[0], (row[1],)) for row in gpus]
        self.row(f, _('Graphics card'), self.choice(f, 'gpu_id', 'app', cards),
                 _('The GPU the game runs on. Choose your dedicated card if the game uses the integrated one.'),
                 restart=True)
        self.row(f, _('Stream buffer memory'), self.choice(f, 'stream_memory', 'app', STREAM_MEMORY),
                 _('System RAM can improve FPS on NVIDIA laptops. Choose GPU memory to restore the previous '
                   'behavior. Applies on the next game launch.'), restart=True)
        self.check(f, 'stale_readback', 'ini', _('Game reads GPU data without waiting (big FPS gain)'),
                   _('About 40 to 66 FPS in a heavy scene. Needs deferred GPU readbacks. Switch it off if lighting '
                     'or objects look wrong.'), restart=True)
        self.check(f, 'deferred_readback', 'ini', _('Deferred GPU readbacks'),
                   _('Fewer waits for the GPU. Switch it off if textures or shadows look wrong.'), restart=True)
        self.check(f, 'partial_height_views', 'app', _('Fast screen effects'),
                   _('Keeps screen effects at full FPS. Switch it off if a screen effect '
                     '(blur, distortion, a color change) looks stretched, shifted or wrong.'),
                   restart=True)
        self.row(f, _('Two-stage GPU pipeline', 'Двухстадийный конвейер GPU'), self.choice(f, 'draw_pipe', 'app', DRAW_PIPE),
                 _('20–30% faster; switch it off if the game is unstable.', 'Быстрее на 20–30%; при нестабильности выключите.'))
        self.row(f, _('GPU readbacks', 'Чтение данных GPU'), self.choice(f, 'readbacks', 'app', READBACKS),
                 _('How exactly data the GPU writes is copied back for the game.',
                   'Насколько точно данные, записанные GPU, возвращаются игре.'))
        card = self.var('gpu_id', 'app')
        box = self.choice(f, 'no_msaa', 'app', no_msaa_options(gpus, card.get()), width=46)
        self.row(f, _('Game multisampling'), box, _(NO_MSAA_HINT), restart=True)

        def relabel(*_args):  # Automatic names the card the game will run on
            index = max(box.current(), 0)
            box['values'] = [_(*text) for _value, text in no_msaa_options(gpus, card.get())]
            box.current(index)
        card.trace_add('write', relabel)

    def build_cheats(self):
        """Cheats: game patches that open parts of the game while they are on (CHEATS)."""
        f = self.scrolled_page('cheats', _('Cheats'), _('Open parts of the game without playing for them. Your saves keep your own progress.'))
        self.section(f, _('Unlocks'), top=4)
        for key, _patch, title, hint in CHEATS:
            self.check(f, key, 'app', _(title), _(hint), restart=True)
        self.note(f, _('Not yet: the 2049 and 2050 cups of 2048 (they open when you finish the cup before them).'))

    def build_game(self):
        f = self.scrolled_page('game', _('Game', 'Игра'), _('Your game dump, saves and the game patches.'))
        self.section(f, _('Folders'), top=4)
        self.folder(f, 'game_dir', _('Game folder', 'Папка игры'),
                    _('Choose the folder with eboot.bin', 'Выберите папку с eboot.bin'),
                    _('Your own dump of the game (eboot.bin, sce_module, sce_sys): WipEout Omega Collection, '
                      'with or without its update.',
                      'Ваш дамп игры (eboot.bin, sce_module, sce_sys): WipEout Omega Collection, '
                      'с обновлением или без.'), on_change=self.game_changed)
        self.folder(f, 'update_dir', _('Update folder (optional)'),
                    _('Choose the folder of the update (eboot.bin, sce_sys)'),
                    _('Only if the update is dumped apart from the game: it is laid over the game folder '
                      'without changing either. Leave empty when the game folder already has the update.'),
                    on_change=self.game_changed)
        self.folder(f, 'user_dir', _('Saves folder', 'Папка сохранений'),
                    _('Choose the saves folder', 'Выберите папку сохранений'),
                    _('Empty: {} (shader caches are kept there too).',
                      'Пусто: {} (там же кэш шейдеров).').format(DATA_DIR / 'user'), on_change=self.refresh_status)
        self.folder(f, 'savedata_dir', _('Save data folder (optional)'), _('Choose the save data folder'),
                    _('Only the saves, in a folder of their own: for example a network share two PCs play '
                      'from (not both at once). Empty: savedata in the saves folder.'), on_change=self.refresh_status)
        self.section(f, _('Saves'))
        self.build_save_backups(f)
        self.section(f, _('Language'))
        self.row(f, _('Game language', 'Язык игры'), self.choice(f, 'language', 'app',
                                                                  lambda: game_languages(self.meta_dir())))
        name = self.ttk.Entry(f, textvariable=self.var('player_name', 'app'), width=20, validate='key',
                              validatecommand=(self.root.register(lambda text: len(text) <= 16), '%P'))
        self.row(f, _('Player name'), name,
                 _('Your name in the game (profile, records). Up to 16 characters. Empty: Player.'))
        self.note(f, _('Online, this is your name too (see the Online page).'), top=2)
        profiles = lambda: [''] + sorted(p.name for p in (self.savedata_dir() / 'profiles').glob('*') if p.is_dir())
        box = self.ttk.Combobox(f, textvariable=self.var('profile', 'app'), width=20, validate='key',
                                validatecommand=(self.root.register(
                                    lambda text: len(text) <= 32 and re.fullmatch(r'[\w -]*', text) is not None), '%P'))
        box.configure(postcommand=lambda: box.configure(values=profiles()))
        self.row(f, _('Profile'), box,
                 _('Each profile has its own saves and stats. Type a new name to start one. Empty: the main saves.'))
        self.build_patches(f)
        # scripts/menu_patches.py (#89): each digit over 3 takes an indentation space (the menu has 4).
        self.section(f, _('In-game menu patches', 'Патчи меню игры'))
        self.row(f, _('Eliminator target limit', 'Предел цели Eliminator'),
                 self.slider(f, 'eliminator_limit', 600, 10000, '', store='app', step=100),
                 _("The highest target of the Eliminator slider in the race setup (the game's own: 600 points).",
                   'Наибольшая цель ползунка Eliminator в настройке гонки (в самой игре: 600 очков).'),
                 restart=True)

    def savedata_dir(self):
        return Path(self.var('savedata_dir', 'app').get() or self.user_dir() / 'savedata')

    def user_dir(self):
        return Path(self.var('user_dir', 'app').get() or DATA_DIR / 'user')

    def build_online(self):
        """The Online switch; on, PLAY hosts or joins (scripts/online_host.py, docs/online-multiplayer.md)."""
        tk, ttk = self.tk, self.ttk
        f = self.scrolled_page('online', _('Online', 'Онлайн'), _('Races with other players over the internet.'))
        enabled = self.var('online_enabled', 'app')
        self.check(f, 'online_enabled', 'app', _('Play online', 'Играть онлайн'),
                   _("Off: the game plays offline. On: PLAY connects it, and its ONLINE menu works."))
        panel = ttk.Frame(f)
        panel.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we')
        role = self.var('online_role', 'app')
        self.row(panel, _('I want to', 'Я хочу'), self.choice(panel, 'online_role', 'app', [
            ('host', ('Host a game', 'Создать игру')), ('join', ('Join a friend', 'Присоединиться к другу'))]))
        name = ttk.Entry(panel, textvariable=self.var('player_name', 'app'), width=20, validate='key',
                         validatecommand=(self.root.register(lambda text: len(text) <= 16), '%P'))
        self.row(panel, _('Player name'), name)
        seen_as = ttk.Label(panel, style='Muted.TLabel')
        seen_as.grid(row=self.next_row(panel), column=0, columnspan=2, sticky='w', pady=self.px((1, 2)))

        def show_name(*_args):
            seen_as.configure(text=_('Other players see you as {}. This is the Player name of the Game page too.')
                              .format(online_host.online_name(self.var('player_name', 'app').get())))
        self.var('player_name', 'app').trace_add('write', show_name)
        show_name()
        join = ttk.Frame(panel)
        join.grid(row=self.next_row(panel), column=0, columnspan=2, sticky='we')
        code = ttk.Entry(join, textvariable=self.var('online_code', 'app'), width=24)
        self.row(join, _('Join code', 'Код игры'), code,
                 _("Your friend sees this code when they host. A server's address works here too."))
        self.note(join, _("Press PLAY. Then in the game: ONLINE, Join Game."), top=12)
        host = ttk.Frame(panel)
        host.grid(row=self.next_row(panel), column=0, columnspan=2, sticky='we')
        self.note(host, _("Press PLAY. Your router's port opens automatically and your join code appears here, "
                          "copied and ready to send. Then in the game: ONLINE, Create Game."), top=12)
        self.host_panel = ttk.Frame(host)
        self.host_panel.grid(row=self.next_row(host), column=0, columnspan=2, sticky='w', pady=self.px((12, 0)))
        self.host_code = tk.Label(self.host_panel, text='', bg=PANEL, fg=ACCENT_HI, font=self.heading_font(22, bold=True))
        self.host_code.grid(row=0, column=0, sticky='w')
        ttk.Button(self.host_panel, text=_('Copy', 'Копировать'), command=self.copy_host_code).grid(
            row=0, column=1, padx=self.px((14, 0)))
        self.host_state = ttk.Label(self.host_panel, style='Muted.TLabel', wraplength=self.px(680), justify='left')
        self.host_state.grid(row=1, column=0, columnspan=2, sticky='w', pady=self.px((6, 0)))
        port = ttk.Entry(host, textvariable=self.var('online_port', 'app'), width=8, validate='key',
                         validatecommand=(self.root.register(lambda text: text.isdigit() and len(text) <= 5 or text == ''), '%P'))
        self.row(host, _('Port'), port, _('7788 unless you have a reason to change it. The next free one is taken '
                                          'when it is in use.'))
        self.note(host, _("The code holds your internet address: send it to people you want to play with. Hosting "
                          "asks a public STUN server what that address is. If Windows asks about the firewall, "
                          "allow access."), top=12)
        self.host_panel.grid_remove()  # after the rows below it: a hidden row would be given away

        def show_parts(*_args):
            if enabled.get():
                panel.grid()
            else:
                panel.grid_remove()
            if role.get() == 'join':
                join.grid()
                host.grid_remove()
            else:
                host.grid()
                join.grid_remove()
        show_parts()

        def changed(*_args):
            show_parts()
            self.refresh_status()
        enabled.trace_add('write', changed)
        role.trace_add('write', changed)

    def online_summary(self):
        """The status bar's word on what PLAY will do."""
        enabled, role = self.vars.get('online_enabled'), self.vars.get('online_role')
        if not enabled or not enabled.get():
            return ''
        return ' · ' + (_('Online: joining a friend') if role and role.get() == 'join' else _('Online: hosting'))

    def prepare_online(self):
        """On the way to launch_game: the network part of PLAY, off the Tk thread."""
        settings = self.app
        if settings.get('online_role') == 'join':
            try:
                candidates = online_host.join_candidates(settings.get('online_code', ''))
            except ValueError:
                self.messagebox.showerror(APP_NAME, _("Enter the join code your friend sees when they host. "
                                                      "Check it for typos."))
                self.show('online')
                return
            work = lambda: online_host.reachable_address(candidates)
            done = lambda address: self.joined(candidates, address)
            text = _('Looking for the host…')
        else:
            try:
                port = int(settings.get('online_port') or online_host.DEFAULT_PORT)
            except ValueError:
                port = online_host.DEFAULT_PORT
            work = online_host.HostSession(port).start
            done = self.hosted
            text = _('Opening the port on your router…')
        self.online_busy = True
        self.play_button.configure(state='disabled')
        self.status.configure(text=text, fg=TEXT)

        def run():
            try:
                result = work()
            except OSError as error:
                self.ui_calls.put(lambda failure=error: self.online_failed(failure))
                return
            self.ui_calls.put(lambda: done(result))
        threading.Thread(target=run, name='Online setup', daemon=True).start()

    def online_failed(self, error):
        self.online_busy = False
        self.refresh_status()
        self.messagebox.showerror(APP_NAME, _('Could not set up online play: {}').format(error))

    def joined(self, candidates, address):
        self.online_busy = False
        if not address:
            if not self.messagebox.askyesno(APP_NAME, _(
                    "The host does not answer yet. Their game has to be running, with this code.\n\n"
                    "Start the game anyway? You can join from its ONLINE menu once they are ready.")):
                self.refresh_status()
                return
            address = candidates[-1]
        self.launch_game({**self.app, 'online_address': address})

    def hosted(self, session):
        self.online_busy = False
        self.launch_game({**self.app, 'online_host_port': session.port}, session)

    def show_hosting(self, session):
        self.host_session = session
        self.copy_host_code()
        self.status.configure(text=_('Hosting. Your join code is {} (copied).').format(session.code), fg=TEXT)
        self.append(_('Hosting on port {}. Join code: {}').format(session.port, session.code) + '\n')
        if session.router_error:
            self.append(_('Router: {}').format(session.router_error) + '\n')
        if not hasattr(self, 'host_panel'):
            return
        self.host_code.configure(text=session.code)
        self.host_state.configure(text={
            online_host.OPEN: _('Your router opened port {port} automatically. Friends can join with this code.'),
            online_host.MANUAL: _("Your router did not open the port automatically. Turn on UPnP in its settings, or "
                                  "forward port {port} (TCP and UDP) to this PC, {lan}. Until then only players on "
                                  "your network can join."),
            online_host.SHARED: _("Players outside your home cannot reach you: your internet provider or a second "
                                  "router shares one public address, so no port can be opened here. Players on your "
                                  "network can join. Ask your provider for a public address, let a friend host, or "
                                  "use a virtual LAN such as Tailscale."),
            online_host.LAN_ONLY: _('No internet address was found. Only players on your network can join.'),
        }[session.status].format(port=session.port, lan=session.lan_ip))
        self.host_panel.grid()
        self.show('online')

    def copy_host_code(self):
        session = getattr(self, 'host_session', None)
        if session and session.code:
            self.root.clipboard_clear()
            self.root.clipboard_append(session.code)
            self.root.update_idletasks()

    def stop_hosting(self):
        """The game ended: the router's port closes, and so does the code."""
        session = getattr(self, 'host_session', None)
        self.host_session = None
        if session:
            threading.Thread(target=session.close, name='UPnP close', daemon=False).start()
        if hasattr(self, 'host_panel'):
            self.host_panel.grid_remove()


    def build_music_page(self):
        """Your own music: a guide, the folder, the switches (gow3.ini, also in the in-game Music tab)
        and the songs found."""
        tk, ttk = self.tk, self.ttk
        f = self.scrolled_page('music', _('Music'), _("Play your own songs in the game instead of its music."))
        self.section(f, _('How it works'), top=4)
        self.note(f, _("1. Put your songs in the music folder below: MP3, OGG, FLAC, WAV or M4A. Subfolders are fine.\n"
                       "2. Click PLAY. Your songs play in menus and races instead of the game's music. The sound "
                       "effects stay. Set how loud with Music volume below.\n"
                       "3. In the game, press Insert (or R3 + L2) and open the Music tab: pick a song, skip to the "
                       "next one or turn shuffle off."), top=8)
        self.note(f, _("Menu songs: put the songs for the menus in a subfolder named menu. They play only in the "
                       "menus, and the other songs play in races."), top=8)
        self.note(f, _("Mode songs: songs in subfolders named zone, eliminator or detonator play only in that "
                       "mode. A mode without its own folder plays the race songs."), top=4)
        self.section(f, _('Settings'))
        self.folder(f, 'music_dir', _('Music folder'), _('Choose your music folder'),
                    _('Empty: the music folder next to your saves.'), on_change=self.refresh_music)
        self.check(f, 'music', 'ini', _('Play my music'), _("Off: the game's own music, even with songs in the folder."))
        self.check(f, 'music_shuffle', 'ini', _('Shuffle'), _('Off: the songs play in the order of the list below.'))
        self.check(f, 'music_continue', 'ini', _('Keep the song between races'),
                   _('Each race goes on with the song that was playing. Off: a new song starts with each race.'))
        self.row(f, _('Music volume'), self.slider(f, 'music_volume', 0, 200, '%'),
                 _("100%: about as loud as the game's own music. Each song is leveled, so quiet and loud songs "
                   "sound alike."))
        self.row(f, _('Game music volume'), self.slider(f, 'game_music_volume', 0, 300, '%'),
                 _("The game's own music, on top of its Audio Options. Above 100% it is louder than the game "
                   "allows; very loud parts may clip."))
        head = ttk.Frame(f)
        head.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we', pady=self.px((24, 0)))
        ttk.Label(head, text=_('Songs').upper(), style='Section.TLabel').pack(side='left')
        ttk.Button(head, text=_('Refresh', 'Обновить'), style='Link.TButton', command=self.refresh_music).pack(side='right')
        tk.Frame(f, bg=LINE, height=self.px(1)).grid(row=self.next_row(f), column=0, columnspan=2, sticky='we',
                                                     pady=self.px((2, 10)))
        self.music_count = ttk.Label(f, text='', style='Muted.TLabel', wraplength=self.px(680), justify='left')
        self.music_count.grid(row=self.next_row(f), column=0, columnspan=2, sticky='w')
        self.music_list = tk.Listbox(f, height=12, bg=CARD, fg=TEXT, borderwidth=0, highlightthickness=0,
                                     activestyle='none', font=self.font(UI_FONT, 10))
        self.music_list.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we', pady=self.px((8, 0)))

    def music_dir(self):
        return Path(self.var('music_dir', 'app').get() or self.user_dir() / 'music')

    def refresh_music(self):
        if not hasattr(self, 'music_list'):
            return
        folder = self.music_dir()
        songs = music_songs(folder)
        self.music_list.delete(0, 'end')
        for song in songs:
            self.music_list.insert('end', song.stem.replace('_', ' '))
        self.music_count.configure(text=_('{} songs in {}').format(len(songs), folder) if songs else
                                   _('No songs yet in {}. Put your music there, then click Refresh.').format(folder))

    def build_save_backups(self, f):
        """run.py backs the saves up before every start; one of them can be restored here."""
        ttk = self.ttk
        holder = ttk.Frame(f)
        self.backup_choice = ttk.Combobox(holder, state='readonly', width=30)
        self.backup_choice.pack(side='left')
        ttk.Button(holder, text=_('Restore', 'Восстановить'), command=self.restore_backup).pack(side='left', padx=self.px((6, 0)))
        ttk.Button(holder, text=_('Refresh', 'Обновить'), command=self.refresh_backups).pack(side='left', padx=self.px((6, 0)))
        self.row(f, _('Save backups', 'Резервные копии'), holder,
                 _('Made before every start, newest first; the last {} are kept. Restoring backs up the '
                   'current saves first.').format(save_backup.KEEP))
        self.refresh_backups()

    def refresh_backups(self):
        names = save_backup.list_backups(self.user_dir())
        self.backup_choice.configure(values=names)
        self.backup_choice.set(names[0] if names else '')

    def restore_backup(self):
        name = self.backup_choice.get()
        if not name:
            return
        if self.process:
            self.messagebox.showwarning(APP_NAME, _('Close the game before restoring saves.'))
            return
        if not self.messagebox.askyesno(APP_NAME, _('Replace the current saves with the backup {}? '
                                                    'The current saves are backed up first.').format(name)):
            return
        try:
            safety = save_backup.restore(self.user_dir(), name, savedata=self.var('savedata_dir', 'app').get() or None)
        except (OSError, ValueError) as error:
            self.messagebox.showerror(APP_NAME, _('Could not restore: {}').format(error))
            return
        self.refresh_backups()
        self.refresh_status()
        self.messagebox.showinfo(APP_NAME, _('Saves restored from {}.').format(name) +
                                 (_(' Previous saves: {}.').format(safety.name) if safety else ''))

    def build_patches(self, f):
        """Community patches of the selected game's built-in XML, on the Game page. Resolution and
        frame rate patches follow Performance (gow3.ini; run.py adds them)."""
        self.section(f, _('Game patches', 'Патчи игры'))
        self.game_patch_frame = self.ttk.Frame(f)
        self.game_patch_frame.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we')
        self.game_patch_title, self.game_patch_vars = None, {}

    def build_third_party_patches(self, f):
        """shadPS4/GoldHEN patch files the player adds, on the Mods page."""
        self.section(f, _('Third-party patches', 'Сторонние патчи'), top=28)
        self.patches_frame = self.ttk.Frame(f)
        self.patches_frame.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we', pady=self.px((6, 0)))

    def refresh_game_patches(self):
        import xml.etree.ElementTree as ET
        from patches import ALWAYS_ON, EXCLUSIVE_PREFIX
        tk, f = self.tk, self.game_patch_frame
        self.store_game_patches()
        for widget in f.winfo_children():
            widget.destroy()
        f.columnconfigure(1, weight=1)
        folder = self.meta_dir()
        title_id, profile = game_profile_of(folder)
        self.game_patch_title, self.game_patch_vars = None, {}
        if not profile:
            self.note(f, _('No built-in patches for this game.', 'Для этой игры нет встроенных патчей.'), top=0)
            return
        _ids, xml, version = profile[:3]
        metas = [m for m in ET.parse(xml).getroot().iter('Metadata') if m.get('AppVer') == version]
        chosen = self.app.get('game_patches', {}).get(title_id)
        on = set(chosen) if chosen is not None else {m.get('Name') for m in metas
                                                         if m.get('isEnabled', 'false').lower() == 'true'}
        self.note(f, _('{} · version {} · {}. Resolution and frame rate patches follow Performance.',
                       '{} · версия {} · {}.').format(title_id, version, xml.name), top=0)
        for meta in metas:
            name = meta.get('Name')
            if name.startswith((EXCLUSIVE_PREFIX, 'Frame Rate Patch', 'Cheat - ')) or name in ALWAYS_ON:
                continue
            var = tk.BooleanVar(value=name in on)
            self.game_patch_vars[name] = var
            author = meta.get('Author')
            self.check(f, None, None, name + (f'  ({author})' if author else ''), meta.get('Note') and _(meta.get('Note')),
                       var=var)
        self.game_patch_title = title_id

    def store_game_patches(self):
        """The page's selection into settings (the whole list for this game, without the resolution
        and frame rate patches: run.py adds those from gow3.ini)."""
        if not self.game_patch_title:
            return
        self.app.setdefault('game_patches', {})[self.game_patch_title] = \
            [n for n, v in self.game_patch_vars.items() if v.get()]

    def build_mods_page(self):
        """Loose-file mods layered over the game at start: the switch, the load order with a details
        panel for the selected mod, presets, third-party patches and the folders."""
        tk, ttk = self.tk, self.ttk
        f = self.scrolled_page('mods', _('Mods', 'Моды'),
                               _('Change textures, sounds and text. Your game files stay untouched.', 'Меняйте текстуры, звуки и тексты. Файлы игры не изменяются.'))
        top = ttk.Frame(f)
        top.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we', pady=self.px((14, 0)))
        ttk.Checkbutton(top, text=_('Load mods', 'Загружать моды'), variable=self.var('mods_enabled', 'app')).pack(side='left')
        self.mods_count = ttk.Label(top, text='', style='Muted.TLabel')
        self.mods_count.pack(side='left', padx=self.px((18, 0)))
        ttk.Button(top, text=_('Open folder', 'Открыть папку'), command=lambda: self.open_path(self.var('mods_dir', 'app').get(), 'mods_dir')
                   ).pack(side='right')
        head = ttk.Frame(f)
        head.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we', pady=self.px((24, 0)))
        ttk.Label(head, text=_('Load order', 'Порядок загрузки').upper(), style='Section.TLabel').pack(side='left')
        ttk.Button(head, text=_('Refresh', 'Обновить'), style='Link.TButton', command=self.refresh_lists).pack(side='right')
        ttk.Label(head, text=_('Lower in the list wins', 'Побеждает нижний в списке'), style='Muted.TLabel').pack(side='right', padx=self.px((0, 10)))
        tk.Frame(f, bg=LINE, height=self.px(1)).grid(row=self.next_row(f), column=0, columnspan=2, sticky='we',
                                                     pady=self.px((2, 10)))
        self.mods_body = ttk.Frame(f)
        self.mods_body.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we')
        self.mods_body.columnconfigure(0, weight=1)
        left = ttk.Frame(self.mods_body)
        left.grid(row=0, column=0, sticky='new')
        self.mods_frame = tk.Frame(left, bg=CARD)
        self.mods_frame.pack(fill='x')
        conflicts = ttk.Frame(left)
        conflicts.pack(fill='x', pady=self.px((10, 0)))
        self.conflict_label = ttk.Label(conflicts, text='', style='Conflict.TLabel')
        self.conflict_label.pack(side='left')
        self.conflict_toggle = ttk.Button(conflicts, text='', style='Link.TButton', command=self.toggle_conflicts)
        self.conflict_list = ttk.Label(left, text='', style='Muted.TLabel', justify='left')
        self.conflict_list.pack(anchor='w')
        self.mod_details = tk.Frame(self.mods_body, bg=CARD, padx=self.px(16), pady=self.px(16))
        self.mods_body.bind('<Configure>', lambda _e: self.place_mod_details())
        self.section(f, _('Presets', 'Пресеты'), top=28)
        presets = ttk.Frame(f)
        presets.grid(row=self.next_row(f), column=0, columnspan=2, sticky='w', pady=self.px((8, 0)))
        self.preset_choice = ttk.Combobox(presets, values=sorted(load_json(MOD_PRESETS, {})), width=24)
        self.preset_choice.pack(side='left')
        for text, command in ((_('Load', 'Загрузить'), self.load_mod_preset), (_('Save', 'Сохранить'), self.save_mod_preset),
                              (_('Delete', 'Удалить'), self.delete_mod_preset)):
            ttk.Button(presets, text=text, command=command).pack(side='left', padx=self.px((6, 0)))
        self.build_third_party_patches(f)
        self.section(f, _('Folders'), top=28)
        self.folder(f, 'mods_dir', _('Mods folder', 'Папка модов'), _('Choose the mods folder', 'Выберите папку модов'),
                    on_change=self.refresh_lists)
        self.folder(f, 'patches_dir', _('Patches folder', 'Папка патчей'), _('Choose the patches folder', 'Выберите папку патчей'),
                    on_change=self.refresh_lists)

    def build_controls(self):
        """The Controls page: the keyboard & mouse table, button icons and the gamepad remapping of
        the PS4 buttons (run.py passes GOW3_KEY_MAP and GOW3_PAD_MAP to the game)."""
        tk, ttk = self.tk, self.ttk
        f = self.scrolled_page('controls', _('Controls', 'Управление'),
                               _('Keyboard and mouse, button icons and gamepad mapping.'))
        saved = {kind: control_values(self.app.get('controls'), kind) for kind in ('key', 'pad')}
        style = self.app.get('pad_style') if self.app.get('pad_style') in PAD_STYLES else 'playstation'
        self.pad_style = tk.StringVar(value=style)
        self.control_vars, self.pad_boxes, self.pad_icons = {'key': {}, 'pad': {}}, {}, {}
        self.capturing_key = self.capture_wheel = None  # the key box waiting for an input
        size = self.px(28)
        labels = pad_labels(style)

        def icon_canvas(parent):
            return tk.Canvas(parent, width=size, height=size, bg=PANEL, highlightthickness=0, bd=0)

        def mapping_table(parent=None):
            parent = parent or f
            table = ttk.Frame(parent)
            table.grid(row=self.next_row(parent), column=0, columnspan=2, sticky='w', pady=self.px((12, 0)))
            return table

        def game_button(table, r, button):
            game_icon = icon_canvas(table)
            game_icon.grid(row=r, column=0, sticky='w', pady=self.px(3))
            if button in button_icons.GAME_BUTTONS:
                button_icons.draw(game_icon, button_icons.GAME_BUTTONS[button], 'playstation', size)
            title = _(PS_BUTTON_NAMES[button])
            ttk.Label(table, text=title, width=-14).grid(row=r, column=1, sticky='w', padx=self.px((0, 12)))

        # The device: its section is shown, the other hidden (show_device). No in-game button icons:
        # scripts/glyphs.py draws them into God of War III's R_UI.WAD, which WipEout does not have.
        page = f
        saved_device = self.app.get('controls_device')
        self.device = tk.StringVar(value=saved_device if saved_device in dict(CONTROL_DEVICES) else 'keyboard')
        self.device_chosen = saved_device in dict(CONTROL_DEVICES)

        def choose_device():
            self.device_chosen = True
            self.show_device()
        devices = ttk.Frame(page)
        for value, label in CONTROL_DEVICES:
            ttk.Radiobutton(devices, text=_(label), value=value, variable=self.device,
                            command=choose_device).pack(side='left', padx=self.px((0, 18)))
        self.row(page, _('Device'), devices,
                 _('Split-screen: a second gamepad plays as player 2, with the same gamepad mapping.'))

        # Keyboard & mouse: one table for the keys and the mouse, with its own actions.
        f = self.key_section = ttk.Frame(page)
        f.grid(row=self.next_row(page), column=0, columnspan=2, sticky='we')
        f.columnconfigure(1, weight=1)
        self.section(f, _('Keyboard & Mouse Mapping'), top=12)
        self.note(f, _('Which key or mouse input presses each button of the game.'), top=4)
        table = mapping_table()
        r = 0
        for row in CONTROLS:
            button = row[0]
            r += 1
            default = default_input(row, 'key')
            game_button(table, r, button)
            var = tk.StringVar(value=saved['key'].get(button) or default)
            self.control_vars['key'][button] = var
            box = self.key_binder(table, 'key', button, var)
            box.grid(row=r, column=2, sticky='w')
            arrow = ttk.Button(table, text='\u21a9', width=3, takefocus=False,
                               command=lambda b=button, d=default: self.assign_key('key', b, d))
            arrow.grid(row=r, column=3, sticky='w', padx=self.px((6, 0)))
        self.note(f, _('Click a box, then press a key, click a mouse button or turn the wheel (it gives up after '
                       '{} seconds). An input already used by another button swaps with it; the arrow puts one '
                       'button back on its default. Touchpad right opens the game\'s pause menu. Insert always '
                       'opens the port\'s menu and cannot be bound. Applied when the game starts.').format(CAPTURE_SECONDS))
        ttk.Button(f, text=_('Reset keyboard & mouse to defaults'), command=lambda: self.reset_controls('key')).grid(
            row=self.next_row(f), column=0, sticky='w', pady=self.px((14, 0)))
        self.check(f, 'mouse_lock', 'ini', _('Keep the mouse in the game window'),
                   _('While you play, the mouse stays in the game window, so a click cannot land on another monitor '
                     'or app. The in-game menu and switching windows get it back. Also in the in-game menu.'))

        # Gamepad: the controller type names its buttons, then the vibration and the table.
        f = self.pad_section = ttk.Frame(page)
        f.grid(row=self.next_row(page), column=0, columnspan=2, sticky='we')
        f.columnconfigure(1, weight=1)
        self.section(f, _('Gamepad Mapping'), top=12)
        self.note(f, _('Which gamepad button presses each button of the game.'), top=4)
        names = ttk.Frame(f)
        for value in PAD_STYLES:
            ttk.Radiobutton(names, text=PAD_STYLE_NAMES[value], value=value, variable=self.pad_style,
                            command=self.relabel_pad_controls).pack(side='left', padx=self.px((0, 14)))
        self.row(f, _('Controller type'), names)
        self.row(f, _('Gamepad'), self.choice(f, 'gamepad_number', 'app', GAMEPAD_NUMBERS),
                 _('With several gamepads connected: the one that plays. Player 2 gets the next free one.'))
        self.row(f, _('Button layout'), self.choice(f, 'pad_scheme', 'app', PAD_SCHEMES),
                 _("Racer (as on the PS Vita): R2 accelerates, L2 brakes, Square with left or right is that air "
                   "brake, Cross fires, Circle absorbs. Keep the game's own controls at their default with it."),
                 restart=True)
        self.row(f, _('Vibration'), self.slider(f, 'vibration', 0, 100, '%'), _("Strength of the gamepad's vibration; 0% turns it off."))
        self.row(f, _('Stick deadzone'), self.slider(f, 'stick_deadzone', 0, 50, '%'), _("Ignores small stick movements, for a stick that drifts. 0% keeps the game's own."))
        table = mapping_table(f)
        for r, (button, _key, pad) in enumerate(CONTROLS, start=1):
            game_button(table, r, button)
            pad_name = saved['pad'].get(button) or pad
            pad_var = tk.StringVar(value=pad_name or '')
            self.control_vars['pad'][button] = pad_var
            pad_icon = icon_canvas(table)
            pad_icon.grid(row=r, column=2, sticky='w', padx=self.px((0, 6)))
            self.pad_icons[button] = pad_icon
            if pad is not None:
                box = ttk.Combobox(table, state='readonly', values=list(labels.values()),
                                   width=max(22, *(len(l) + 2 for l in labels.values())))
                box.set(labels.get(pad_name, pad_name))

                def chosen(_e, b=box, v=pad_var, n=button):
                    v.set(self.pad_name(b.get()))
                    self.draw_pad_icon(n)
                box.bind('<<ComboboxSelected>>', chosen)
                self.pad_boxes[button] = box
            else:
                fixed = (_('L1 + Touchpad right') if button == 'touchpad_left'
                         else _('{} trigger').format(_(PS_BUTTON_NAMES[button])))
                box = ttk.Label(table, text=fixed, style='Muted.TLabel')
            box.grid(row=r, column=3, sticky='w')
            self.draw_pad_icon(button)
        self.note(f, _('L2/R2 stay on the triggers. Touchpad right opens the game\'s pause menu; Touchpad left '
                       '(photo mode) is L1 + Touchpad right. R3+L2 always opens the port\'s menu. '
                       'Applied when the game starts.'))
        self.note(f, _('Side-shift / barrel roll: press it with an airbrake held to side-shift that way, or while '
                       'steering left or right in the air to barrel-roll. The double taps of the game still work.'))
        ttk.Button(f, text=_('Reset gamepad to defaults'), command=lambda: self.reset_controls('pad')).grid(
            row=self.next_row(f), column=0, sticky='w', pady=self.px((14, 0)))
        self.show_device(fit=False)
        if not self.device_chosen:  # first time: the gamepad if one is connected
            def detect():
                if connected_gamepad():
                    self.ui_calls.put(lambda: (self.device.set('gamepad'), self.show_device()))
            threading.Thread(target=detect, daemon=True).start()

    def key_binder(self, parent, kind, button, var):
        """An input box of the keyboard & mouse table: click it, then press a key, click a mouse
        button or turn the wheel."""
        box = self.ttk.Button(parent, width=16, takefocus=False)
        mouse = kind == 'key'
        countdown = None

        def show(*_a):
            box.configure(text=_('(none)') if var.get() in ('', 'None') else var.get())
        var.trace_add('write', show)
        show()

        def finish(_e=None):
            nonlocal countdown
            for sequence in ('<KeyPress>', '<FocusOut>', '<ButtonPress>'):
                box.unbind(sequence)
            box.grab_release()
            if countdown:
                box.after_cancel(countdown)
                countdown = None
            if self.capturing_key is box:
                self.capturing_key = self.capture_wheel = None
            show()
            return 'break'

        def bind(name):
            self.assign_key(kind, button, name)
            return finish()

        def pressed(event):
            name = sdl_key_name(event.keysym)
            if name is None:
                reason = RESERVED_KEYS.get(event.keysym)
                box.configure(text=_(reason) if reason else _('Key not supported'))
                return 'break'
            return bind(name)

        def clicked(event):
            name = mouse_name(event.num) if mouse else None
            return bind(name) if name else finish()

        def wheeled(event):
            return bind(mouse_name(wheel_delta=event.delta or {4: 1, 5: -1}.get(event.num, 0))) if mouse else finish()

        def capture():
            if self.capturing_key not in (None, box):
                self.capturing_key.event_generate('<FocusOut>')
            self.capturing_key, self.capture_wheel = box, wheeled
            prompt = _('Press a key or mouse') if mouse else _('Press a key')

            def tick(left):
                nonlocal countdown
                if left <= 0:
                    finish()
                    return
                box.configure(text=f'{prompt} ({left})')
                countdown = box.after(1000, tick, left - 1)
            tick(CAPTURE_SECONDS)
            box.bind('<KeyPress>', pressed)
            box.bind('<ButtonPress>', clicked)
            box.bind('<FocusOut>', finish)
            box.focus_set()
            box.grab_set()  # clicks anywhere in the window come to the box
        box.configure(command=capture)
        return box

    def assign_key(self, kind, button, name):
        """Binds `name` to `button` in a table; a button that had it takes the old one (bind_key)."""
        table = self.control_vars[kind]
        bindings = {b: v.get() for b, v in table.items()}
        other = bind_key(bindings, button, name)
        if other:
            table[other].set(bindings[other])
        table[button].set(name)

    def draw_pad_icon(self, button):
        """The gamepad column's icon of a game button, in the chosen style (L2/R2: the triggers)."""
        name = self.control_vars['pad'][button].get() or button_icons.GAME_BUTTONS.get(button)
        if not name:  # the trick button has no gamepad button until one is chosen (#207)
            self.pad_icons[button].delete('all')
            return
        button_icons.draw(self.pad_icons[button], name, self.pad_style.get(), self.px(28))

    def pad_name(self, label):
        """SDL gamepad button name of a label in the current naming style."""
        return next((n for n, l in pad_labels(self.pad_style.get()).items() if l == label), label)

    def relabel_pad_controls(self):
        labels = pad_labels(self.pad_style.get())
        for button, box in self.pad_boxes.items():
            box.configure(values=list(labels.values()), width=max(22, *(len(l) + 2 for l in labels.values())))
            name = self.control_vars['pad'][button].get()
            box.set(labels.get(name, name))
        for button in self.pad_icons:
            self.draw_pad_icon(button)

    def show_device(self, fit=True):
        """Shows the chosen device's section of the Controls page and hides the other."""
        gamepad = self.device.get() == 'gamepad'
        (self.pad_section if gamepad else self.key_section).grid()
        (self.key_section if gamepad else self.pad_section).grid_remove()
        if fit:
            self.pages['controls'].fit()

    def reset_controls(self, kind=None):
        """Puts one table ('key' or 'pad') or both (None) back on the defaults."""
        for table in ('key', 'pad'):
            for row in CONTROLS:
                if kind in (None, table) and row[0] in self.control_vars.get(table, {}):
                    self.control_vars[table][row[0]].set(default_input(row, table) or '')
        self.relabel_pad_controls()

    def build_linux_options(self, f):
        """Wayland / X11, GameMode and MangoHud: only the ones this system has can be turned on."""
        tools = linux_tools()
        self.section(f, _('Linux'), top=4)
        self.check(f, 'desktop_integration', 'app', _('Menu entry and icon (AppImage)'),
                   _('Creates gow3.desktop in ~/.local/share/applications so the launcher and the game show their '
                     'icon in the dock and the menu. Turning it off removes the entry.'))
        self.row(f, _('Window system'), self.choice(f, 'video_backend', 'app', VIDEO_BACKENDS), restart=True,
                 hint=_('Automatic lets SDL choose. Pick X11 if the window misbehaves on Wayland (it runs through '
                        'XWayland).') + ('' if tools['wayland'] else '  ' + _('No Wayland session detected.')))
        for key, title, name, hint in (
                ('gamemode', _('GameMode'), 'gamemode', _('Asks GameMode (gamemoderun) for the performance governor '
                                                          'while the game runs.')),
                ('mangohud', _('MangoHud overlay'), 'mangohud', _('Shows MangoHud (FPS, frame times, temperatures) '
                                                                   'through its Vulkan layer.'))):
            box = self.check(f, key, 'app', title, hint + ('' if tools[name] else '  ' + _('Not installed.')), restart=True)
            if not tools[name]:
                box.configure(state='disabled')

    def build_advanced(self):
        tk, ttk = self.tk, self.ttk
        f = self.scrolled_page('advanced', _('Advanced', 'Дополнительно'),
                               _('Launcher options, files and diagnostics.'))
        self.section(f, _('Launcher', 'Лаунчер'), top=4)
        self.row(f, _('Launcher language', 'Язык лаунчера'), self.choice(f, 'ui_language', 'app', UI_LANGUAGES),
                 _('Applies when the launcher opens again.', 'Применится при следующем открытии лаунчера.'))
        self.row(f, _('GUI Scale'), self.choice(f, 'ui_scale', 'app', UI_SCALES),
                 _('For launcher only. Applies after Save.'))
        self.check(f, 'close_on_play', 'app', _('Close the launcher when the game starts', 'Закрывать лаунчер при запуске игры'))
        self.check(f, 'discord_rpc', 'app', _('Show Discord Rich Presence', 'Показывать Discord Rich Presence'),
                   _('Shows the game, the track and mode you play, your online lobby and the time played on your '
                     'Discord profile, as "Playing WipEout: Omega Collection" with its game page.',
                     'Показывает в вашем профиле Discord игру, трассу и режим, онлайн-лобби и время в игре: '
                     '«Playing WipEout: Omega Collection» со страницей игры.'))
        if can_update():
            self.check(f, 'update_popup', 'app', _('Check for updates when the launcher opens',
                                                    'Проверять обновления при открытии лаунчера'))
        self.check(f, 'support_popup', 'app', _('Show the support box when the launcher opens',
                                                 'Показывать окно поддержки при открытии лаунчера'))
        self.check(f, 'launcher_gamepad', 'app', _('Control the launcher with a gamepad'),
                   _('Off: the controller does nothing in the launcher (for example while it moves the mouse).'))
        holder = ttk.Frame(f)
        holder.grid(row=self.next_row(f), column=0, columnspan=2, sticky='w', pady=self.px((10, 0)))
        ttk.Button(holder, text=_('Desktop shortcut', 'Ярлык на рабочем столе'), command=self.shortcut).pack(side='left', padx=self.px((0, 6)))
        ttk.Button(holder, text=_('Add to Steam'), command=self.add_to_steam).pack(side='left')
        ttk.Label(holder, text=f'v{VERSION}', style='Muted.TLabel').pack(side='left', padx=self.px(10))
        if not WINDOWS:
            self.build_linux_options(f)
        self.section(f, _('Files'))
        holder = ttk.Frame(f)
        holder.grid(row=self.next_row(f), column=0, columnspan=2, sticky='w', pady=self.px((6, 0)))
        ttk.Button(holder, text=_('Port folder', 'Папка порта'), command=lambda: self.open_path(DATA_DIR)).pack(side='left')
        ttk.Button(holder, text=_('Settings'), command=lambda: self.open_path(ini_path())).pack(side='left', padx=self.px(6))
        holder = ttk.Frame(f)
        holder.grid(row=self.next_row(f), column=0, columnspan=2, sticky='w', pady=self.px((10, 0)))
        ttk.Button(holder, text=_('Clear shader cache', 'Очистить кэш шейдеров'), command=self.clear_cache).pack(side='left')
        ttk.Label(holder, text=_('If the game only shows a black screen, this usually helps.',
                                 'Если игра показывает только чёрный экран, обычно это помогает.'),
                  style='Muted.TLabel').pack(side='left', padx=self.px(10))
        # Diagnostics: for development, folded away until asked for.
        diagnostics = ttk.Frame(f)
        diagnostics.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we')
        diagnostics.columnconfigure(1, weight=1)
        toggle = ttk.Label(diagnostics, text='', style='Section.TLabel', cursor='hand2')
        toggle.grid(row=0, column=0, columnspan=2, sticky='w', pady=self.px((22, 2)))
        body = ttk.Frame(diagnostics)
        body.columnconfigure(1, weight=1)
        body_row = self.next_row(diagnostics)
        self.check(body, 'frame_stats', 'app', _('Frame statistics in the log (every 5 s)', 'Статистика кадров в журнале (раз в 5 с)'))
        self.check(body, 'gpu_profile', 'app', _('GPU time per pass in the log', 'Профиль GPU в журнале'))
        self.check(body, 'perf_diag', 'app', _('GPU wait and readback report in the log (every 5 s)'),
                   _('Shows where the frame waits for the GPU and which reads cause it. For performance tests.'))
        self.check(body, 'frame_capture_key', 'app', _('F11 captures a frame for analysis'),
                   _('Records how the next frame is drawn into the captures folder.'))
        self.check(body, 'upscaler_key', 'app', _('F10 switches the anti-aliasing (off, FSR 3.1, DLAA)'),
                   _('For comparing them in the same scene. Needs Graphics > Temporal anti-aliasing on; '
                     'DLAA only where the game found DLSS working.'))
        self.check(body, 'vk_validation', 'app', _('Vulkan validation layers (needs the Vulkan SDK; much slower)',
                                                   'Слои валидации Vulkan (нужен Vulkan SDK; сильно замедляет)'))
        shown = tk.BooleanVar(value=False)

        def flip(_e=None):
            shown.set(not shown.get())
            toggle.configure(text=('▾ ' if shown.get() else '▸ ') + _('Diagnostics (for development)').upper())
            if shown.get():
                body.grid(row=body_row, column=0, columnspan=2, sticky='we')
            else:
                body.grid_forget()
        toggle.bind('<Button-1>', flip)
        shown.set(True)
        flip()
        self.build_log(f)

    def build_log(self, f):
        """The game's output, at the end of the Advanced page (the wheel over it scrolls the log)."""
        tk, ttk = self.tk, self.ttk
        self.section(f, _('Log', 'Журнал'))
        buttons = ttk.Frame(f)
        buttons.grid(row=self.next_row(f), column=0, columnspan=2, sticky='w', pady=self.px((6, 8)))
        ttk.Button(buttons, text=_('Copy', 'Копировать'), command=self.copy_log).pack(side='left')
        ttk.Button(buttons, text=_('Clear', 'Очистить'), command=lambda: self.set_log('')).pack(side='left', padx=self.px(6))
        ttk.Button(buttons, text=_('Show the log file'), command=self.show_log_file).pack(side='left')
        holder = ttk.Frame(f)
        holder.grid(row=self.next_row(f), column=0, columnspan=2, sticky='we')
        self.log = tk.Text(holder, wrap='none', height=18, bg='#080a0c', fg='#cfc6bc', insertbackground=TEXT,
                           relief='flat', font=self.font(MONO_FONT, 9), padx=self.px(8), pady=self.px(6), state='disabled', highlightthickness=0)
        bar = ttk.Scrollbar(holder, command=self.log.yview)
        self.log.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        self.log.pack(side='left', fill='both', expand=True)

    # ---- state -------------------------------------------------------------------------------
    def game_changed(self):
        folder = self.meta_dir()
        info = game_info(folder)
        title = info[0] if info else APP_NAME
        self.root.title(f'{title} (PC)')
        self.side_title.configure(text=title.upper())
        if self.current_page == 'game':
            self.refresh_game_patches()
        self.banner_source = None
        self.draw_banner()
        self.set_icon()
        self.refresh_status()

    def refresh_status(self):
        if getattr(self, 'copying_system_files', False):
            return
        info = game_info(self.meta_dir())
        if not self.process:
            self.play_button.configure(text=_('PLAY', 'ИГРАТЬ'), state='normal' if info else 'disabled')
            self.status.configure(text=self.summary() + self.online_summary() if info else _('Choose the game folder first.',
                                                                     'Сначала выберите папку игры.'), fg=MUTED)

    def summary(self):
        self.store_game_patches()
        title_id, _profile = game_profile_of(self.meta_dir())
        names = self.app.get('game_patches', {}).get(title_id) or []
        resolution = dict((v, _(*t)) for v, t in self.resolution_options()).get(self.var('render_resolution', 'ini').get(), '?')
        from patches import game_patchable, patch_status
        if not game_patchable(self.meta_dir()):
            return _('{} · 60 FPS · no patches for this game').format(resolution)
        # No engine frame rate: WipEout's profile sets 240 (God of War III's engine_fps setting does nothing here).
        text = _('{} · {} patches').format(resolution, len(names))
        # Which patches the game's eboot.bin had is known once the game has started (patches.py).
        status = patch_status(DATA_DIR / 'out')
        if status and status.get('skipped') and not status.get('applied'):
            # None fit: an eboot.bin without its update (#39, #54).
            text += ' · ' + _('no patch fits your eboot.bin: add the game update (Game > Update folder)')
        elif status and status.get('skipped'):
            text += ' · ' + _('{} not found in this eboot.bin at the last start (see Log)').format(len(status['skipped']))
        return text

    def refresh_lists(self):
        if not hasattr(self, 'patches_frame'):
            return
        tk, ttk = self.tk, self.ttk
        from mods import discover, mod_info
        from patches import external_patches
        for holder in (self.mods_frame, self.patches_frame):
            for widget in holder.winfo_children():
                widget.destroy()
        root = Path(self.var('mods_dir', 'app').get() or DATA_DIR / 'mods')
        profile = load_json(DATA_DIR / 'mods.json', {})
        game = self.var('game_dir', 'app').get()
        available = discover(root, game)
        if set(self.mod_order) != set(available):
            known = [n for n in profile.get('order', []) if n in available]
            self.mod_order = known + [n for n in available if n not in known]
        if self.selected_mod not in available:
            self.selected_mod = None
        old = {n: v.get() for n, v in self.mod_vars.items()}
        self.mod_vars, self.mod_rows = {}, {}
        if not available:
            self.empty_mods(root)
        for index, name in enumerate(self.mod_order):
            if index:
                tk.Frame(self.mods_frame, bg=LINE, height=self.px(1)).pack(fill='x')
            chosen = name == self.selected_mod
            bg = LINE if chosen else CARD
            line = tk.Frame(self.mods_frame, bg=bg, padx=self.px(12), pady=self.px(5))
            line.pack(fill='x')
            var = tk.BooleanVar(value=old.get(name, name not in profile.get('disabled', [])))
            self.mod_vars[name] = var
            ttk.Checkbutton(line, variable=var, style=('Picked' if chosen else 'Card') + '.TCheckbutton',
                            command=self.refresh_conflicts).pack(side='left')
            tk.Label(line, text=str(index + 1), bg=bg, fg=MUTED, font=self.font(UI_FONT, 9), width=2, anchor='e').pack(
                side='left', padx=self.px((4, 10)))
            label = tk.Label(line, text=mod_info(root / name, game)['name'], bg=bg, anchor='w', cursor='hand2',
                             font=self.font(UI_FONT, 10, *(('bold',) if chosen else ())))
            label.pack(side='left', fill='x', expand=True)
            for widget in (line, label):
                widget.bind('<Button-1>', lambda _e, n=name: self.select_mod(n))
            ttk.Button(line, text='▼', width=2, style='Small.TButton', command=lambda i=index: self.move_mod(i, 1)).pack(side='right')
            ttk.Button(line, text='▲', width=2, style='Small.TButton', command=lambda i=index: self.move_mod(i, -1)).pack(
                side='right', padx=self.px((0, 4)))
            mark = tk.Label(line, text='', bg=bg, fg=CONFLICT, font=self.font(UI_FONT, 10))
            mark.pack(side='right', padx=self.px((0, 12)))
            self.mod_rows[name] = (label, mark, chosen)
        self.refresh_conflicts()
        self.preset_choice.configure(values=sorted(load_json(MOD_PRESETS, {})))
        chosen = load_json(DATA_DIR / 'patches.json', {})
        _title_id, game = game_profile_of(self.meta_dir())
        found = external_patches(Path(self.var('patches_dir', 'app').get() or DATA_DIR / 'patches'),
                                 game[2], game[1], game[0]) if game else []
        old = {n: v.get() for n, v in self.patch_vars.items()}
        self.patch_vars = {}
        if not found:
            ttk.Label(self.patches_frame, text=_('No patch files for this game version yet.', 'Пока нет патчей для этой версии игры.'),
                      style='Muted.TLabel').pack(anchor='w')
        for key, _path, meta in found:
            on = key in chosen.get('enabled', []) or (key not in chosen.get('disabled', []) and
                                                      meta.get('isEnabled', 'false').lower() == 'true')
            var = tk.BooleanVar(value=old.get(key, on))
            self.patch_vars[key] = var
            author = meta.get('Author')
            ttk.Checkbutton(self.patches_frame, text=key + (f'  ·  {author}' if author else ''), variable=var).pack(anchor='w')

    def empty_mods(self, root):
        """The list's place when the folder has no mod yet: where to put one."""
        tk, ttk = self.tk, self.ttk
        box = tk.Frame(self.mods_frame, bg=CARD, pady=self.px(28))
        box.pack(fill='x')
        tk.Label(box, text=_('No mods yet', 'Модов пока нет'), bg=CARD, fg=TEXT, font=self.heading_font(13)).pack()
        tk.Label(box, text=_('Drop a mod folder or .zip in the mods folder.', 'Положите папку или .zip мода в папку модов.'), bg=CARD, fg=MUTED,
                 font=self.font(UI_FONT, 10)).pack(pady=self.px((4, 14)))
        ttk.Button(box, text=_('Open mods folder', 'Открыть папку модов'), command=lambda: self.open_path(str(root), 'mods_dir')).pack()

    def refresh_conflicts(self):
        """The count of active mods, the conflict summary and marks, and the details panel."""
        from mods import conflicts
        if not getattr(self, 'conflict_label', None) or not self.conflict_label.winfo_exists():
            return
        root = Path(self.var('mods_dir', 'app').get() or DATA_DIR / 'mods')
        active = [n for n in self.mod_order if self.mod_vars[n].get()]
        found = conflicts(root, active, self.var('game_dir', 'app').get())
        self.mod_conflicts = found
        self.mods_count.configure(text=_('{} of {} active', 'активно {} из {}').format(len(active), len(self.mod_order)) if self.mod_order else '')
        involved = {name for _path, owners in found for name in owners}
        for name, (label, mark, chosen) in self.mod_rows.items():
            label.configure(fg=ACCENT_HI if chosen else TEXT if self.mod_vars[name].get() else MUTED)
            mark.configure(text='⚠' if name in involved else '')
        if not found:
            summary = ''
        elif len(found) == 1:
            summary = _('⚠ 1 file is changed by two mods. {} wins.', '⚠ 1 файл меняют два мода. Побеждает {}.').format(found[0][1][-1])
        else:
            summary = _('⚠ {} files are changed by more than one mod. The lower one in the list wins.', '⚠ {} файлов меняют несколько модов. Побеждает нижний в списке.').format(len(found))
        self.conflict_label.configure(text=summary)
        lines = [f'{path}: {" > ".join(owners)}' for path, owners in found[:12]]
        if len(found) > 12:
            lines.append(_('… and {} more', '… и ещё {}').format(len(found) - 12))
        self.conflict_list.configure(text='\n'.join(lines) if self.conflicts_open and found else '')
        if found:
            self.conflict_toggle.configure(text=_('Hide', 'Скрыть') if self.conflicts_open else _('Details', 'Подробнее'))
            self.conflict_toggle.pack(side='left', padx=self.px((10, 0)))
        else:
            self.conflict_toggle.pack_forget()
        self.show_mod_details()

    def toggle_conflicts(self):
        self.conflicts_open = not self.conflicts_open
        self.refresh_conflicts()

    def select_mod(self, name):
        """Clicking a mod's name shows its details; clicking it again closes them."""
        self.selected_mod = None if name == self.selected_mod else name
        self.refresh_lists()

    def show_mod_details(self):
        """The selected mod's picture, name, author, description, files and conflicts; hidden when
        nothing is selected or the mod has nothing but its name."""
        from mods import mod_files, mod_info, patch_files
        tk, ttk, panel = self.tk, self.ttk, self.mod_details
        for widget in panel.winfo_children():
            widget.destroy()
        name = self.selected_mod
        root = Path(self.var('mods_dir', 'app').get() or DATA_DIR / 'mods')
        game = self.var('game_dir', 'app').get()
        info = mod_info(root / name, game) if name else None
        if not info or not any(info[k] for k in ('image', 'description', 'author', 'version', 'url')):
            self.mod_details_shown = False
            self.place_mod_details()
            return
        width = self.px(268)
        picture = self.mod_picture(info['image'], width) if info['image'] else None
        if picture:
            tk.Label(panel, image=picture, bg=CARD, bd=0).pack(anchor='w', pady=self.px((0, 12)))
        tk.Label(panel, text=info['name'], bg=CARD, fg=TEXT, font=self.heading_font(13), wraplength=width,
                 justify='left').pack(anchor='w')
        byline = '  ·  '.join(filter(None, (info['author'] and _('by {}', 'автор: {}').format(info['author']),
                                            info['version'] and 'v' + info['version'])))
        if byline:
            tk.Label(panel, text=byline, bg=CARD, fg=MUTED, font=self.font(UI_FONT, 9)).pack(anchor='w', pady=self.px((2, 0)))
        if info['description']:
            tk.Label(panel, text=info['description'], bg=CARD, fg=TEXT, font=self.font(UI_FONT, 10), wraplength=width,
                     justify='left').pack(anchor='w', pady=self.px((10, 0)))
        try:
            count = sum(1 for _file in mod_files(root / name, game))
        except (OSError, ValueError):
            count = 0
        facts = (_('1 file', '1 файл') if count == 1 else _('{} files', 'файлов: {}').format(count)) + ('  ·  ' + _('game patches', 'патчи игры') if patch_files(root / name) else '')
        tk.Label(panel, text=facts, bg=CARD, fg=MUTED, font=self.font(UI_FONT, 9)).pack(anchor='w', pady=self.px((10, 0)))
        for path, owners in [c for c in self.mod_conflicts if name in c[1]][:4]:
            others = ', '.join(o for o in owners if o != name)
            tk.Label(panel, text=_('⚠ {} also in {}. {} wins.', '⚠ {} также в {}. Побеждает {}.').format(Path(path).name, others, owners[-1]), bg=CARD,
                     fg=CONFLICT, font=self.font(UI_FONT, 9), wraplength=width, justify='left').pack(anchor='w', pady=self.px((4, 0)))
        buttons = tk.Frame(panel, bg=CARD)
        buttons.pack(anchor='w', pady=self.px((14, 0)))
        ttk.Button(buttons, text=_('Open mod folder', 'Открыть папку мода'), command=lambda: self.open_path(str(root / name))).pack(side='left')
        if info['url']:
            import webbrowser
            ttk.Button(buttons, text=_('Website', 'Сайт'), command=lambda: webbrowser.open(info['url'])).pack(side='left', padx=self.px((6, 0)))
        self.mod_details_shown = True
        self.place_mod_details()

    def mod_picture(self, path, width):
        """A mod's preview scaled to `width` (at most 4:3 tall), or None when it cannot be read."""
        key = (str(path), width)
        if self.mod_picture_key != key:
            self.mod_picture_key, self.mod_photo = key, None
            try:
                from PIL import Image, ImageTk
                with Image.open(path) as image:
                    image = image.convert('RGB')
                    image.thumbnail((width, width * 3 // 4), Image.LANCZOS)
                    self.mod_photo = ImageTk.PhotoImage(image)
            except (ImportError, OSError, ValueError):
                try:
                    photo = self.tk.PhotoImage(file=str(path))
                    factor = max(1, -(-photo.width() // width))
                    self.mod_photo = photo.subsample(factor) if factor > 1 else photo
                except (self.tk.TclError, OSError):
                    pass
        return self.mod_photo

    def place_mod_details(self):
        """The details panel beside the list, or under it when the page is narrow."""
        panel = self.mod_details
        panel.grid_forget()
        if not self.mod_details_shown:
            return
        if self.mods_body.winfo_width() >= self.px(720):
            panel.grid(row=0, column=1, sticky='n', padx=self.px((16, 0)))
        else:
            panel.grid(row=1, column=0, sticky='we', pady=self.px((12, 0)))

    def save_mod_preset(self):
        name = self.preset_choice.get().strip()
        if not name:
            self.messagebox.showinfo(APP_NAME, _('Type a name for the preset first.'))
            return
        presets = load_json(MOD_PRESETS, {})
        presets[name] = {'order': self.mod_order, 'disabled': [n for n, v in self.mod_vars.items() if not v.get()]}
        MOD_PRESETS.write_text(json.dumps(presets, indent=2), encoding='utf-8')
        self.preset_choice.configure(values=sorted(presets))

    def load_mod_preset(self):
        from mods import apply_preset
        preset = load_json(MOD_PRESETS, {}).get(self.preset_choice.get().strip())
        if not isinstance(preset, dict):
            return
        order, disabled = apply_preset(preset, list(self.mod_order))
        self.mod_order = order
        for name, var in self.mod_vars.items():
            var.set(name not in disabled)
        chosen = self.preset_choice.get()
        self.refresh_lists()
        self.preset_choice.set(chosen)

    def delete_mod_preset(self):
        presets = load_json(MOD_PRESETS, {})
        if presets.pop(self.preset_choice.get().strip(), None) is not None:
            MOD_PRESETS.write_text(json.dumps(presets, indent=2), encoding='utf-8')
        self.preset_choice.configure(values=sorted(presets))
        self.preset_choice.set('')

    def move_mod(self, index, step):
        other = index + step
        if 0 <= other < len(self.mod_order):
            self.mod_order[index], self.mod_order[other] = self.mod_order[other], self.mod_order[index]
            self.refresh_lists()

    def gather(self):
        """What collect() writes, as data: settings.json, the gow3.ini values, the mods selection and
        the third-party patches selection. Reads the window and changes nothing."""
        app, ini = dict(self.app), dict(self.ini)
        if self.game_patch_title:
            app['game_patches'] = {**app.get('game_patches', {}),
                                   self.game_patch_title: [n for n, v in self.game_patch_vars.items() if v.get()]}
        for key, var in self.vars.items():
            try:
                value = var.get()
            except self.tk.TclError:  # an unfinished number in a spinbox
                value = APP_DEFAULTS.get(key, INI_DEFAULTS.get(key))
            if var.store == 'ini':
                ini[key] = ('1' if value else '0') if key in INI_FLAGS else str(value)
            else:
                app[key] = value
        app['controls'] = {kind: control_changes({b: v.get() for b, v in vars_.items()}, kind)
                           for kind, vars_ in self.control_vars.items()}
        app['pad_style'] = self.pad_style.get()
        if getattr(self, 'device_chosen', False):  # an untouched first choice stays automatic
            app['controls_device'] = self.device.get()
        mods = {'order': list(self.mod_order),
                'disabled': [n for n, v in self.mod_vars.items() if not v.get()]} if self.mod_order else None
        patches = {'enabled': sorted(k for k, v in self.patch_vars.items() if v.get()),
                   'disabled': sorted(k for k, v in self.patch_vars.items() if not v.get())} if self.patch_vars else None
        return {'app': app, 'ini': ini, 'mods': mods, 'patches': patches}

    def collect(self):
        """Writes settings.json, gow3.ini, mods.json and patches.json."""
        state = self.gather()
        _disk, lines = load_ini()
        persisted = {line.split('=', 1)[0].strip() for line in lines
                     if '=' in line and not line.lstrip().startswith('#')}
        baseline = getattr(self, 'saved', {'ini': self.ini})['ini']
        edited = {key: state['ini'][key] for key, var in self.vars.items()
                  if var.store == 'ini' and
                  (key not in persisted or state['ini'][key] != baseline.get(key))}
        try:
            save_ini(edited, lines)
            atomic_write(CONFIG_FILE, json.dumps(state['app'], indent=2, ensure_ascii=False))
            if state['mods']:
                atomic_write(DATA_DIR / 'mods.json', json.dumps(state['mods'], indent=2))
            if state['patches']:
                # Patches of other game versions keep their choice.
                chosen = load_json(DATA_DIR / 'patches.json', {})
                shown = set(self.patch_vars)
                enabled = {k for k in chosen.get('enabled', []) if k not in shown} | set(state['patches']['enabled'])
                disabled = {k for k in chosen.get('disabled', []) if k not in shown} | set(state['patches']['disabled'])
                atomic_write(DATA_DIR / 'patches.json', json.dumps(
                    {'enabled': sorted(enabled), 'disabled': sorted(disabled)}, indent=2))
        except OSError:
            self.messagebox.showerror(APP_NAME, _('Could not save all settings. Check write permissions and free disk space, then try again.',
                                                   'Не удалось сохранить все настройки. Проверьте права записи и свободное место, затем повторите.'))
            return False
        self.app = state['app']
        self.ini, self.ini_lines = load_ini()
        for key, var in self.vars.items():
            if var.store == 'ini':
                var.set(self.ini[key] == '1' if key in INI_FLAGS else self.ini[key])
        self.saved = self.gather()
        self.refresh_save_button()
        return True

    def save(self):
        """The Save button: the files, without starting the game. A new launcher language rebuilds
        the window in it."""
        if not self.collect():
            return
        language = self.app.get('ui_language') or windows_language()
        previous_scale = self.dpi
        self.apply_ui_scale()
        if self.dpi != previous_scale:
            self.size_window()
        if language != LANG or self.dpi != previous_scale:
            self.rebuild(language)

    def rebuild(self, language):
        """The window again in another language: every setting stays in its variable; the page,
        the log, the running game and a pending update offer come back."""
        global LANG
        LANG = language
        log, page, update = self.log.get('1.0', 'end-1c'), self.current_page, self.pending_update
        status = self.status['text'], self.status['fg']  # of the running game; otherwise build() redoes it
        for var in self.vars.values():  # the old widgets' value labels and links
            for modes, name in var.trace_info():
                var.trace_remove(modes, name)
        for child in self.root.winfo_children():
            child.destroy()
        self.style()
        self.build()
        self.set_log(log)
        if self.process:
            self.play_button.configure(text=_('RUNNING'), state='disabled')
            self.status.configure(text=status[0], fg=status[1])
        if update:
            self.offer_update(*update)
        self.show(page)
        self.refresh_lists()
        self.refresh_game_patches()
        self.saved = self.gather()
        self.refresh_save_button()

    def refresh_save_button(self):
        """Save is only active while the window differs from the files (gather() against the last save)."""
        self.save_button.configure(state='normal' if self.gather() != self.saved else 'disabled')

    def watch_changes(self):
        self.refresh_save_button()
        self.root.after(500, self.watch_changes)

    # ---- game process ------------------------------------------------------------------------
    def offer_system_files(self):
        """A PKG extraction (game or update) has its system files beside the game: offers the
        copy (system_files_beside) for the game folder and for an update folder with an
        eboot.bin, the update's candidate checked against the game's param.sfo. False when a
        copy was started: it runs in the background and presses Play again when it ends."""
        game_dir = self.app['game_dir'] or '.'
        update_dir = self.app.get('update_dir') or ''
        folders = [(game_dir, False)]
        if update_dir and not same_folder(update_dir, game_dir) and (Path(update_dir) / 'eboot.bin').is_file():
            folders.append((update_dir, True))
        for folder, is_update in folders:
            reference = (game_sfo(game_dir) or None) if is_update else None
            source = system_files_beside(folder, reference, game_dir if is_update else None)
            if not source or not self.messagebox.askyesno(APP_NAME, _(
                    'The files in {} look like a PKG extraction: the system files (param.sfo, icon0.png, '
                    'pic1.png and the rest) are in\n\n{}\n\nCopy all of them into its sce_sys folder now? '
                    'Files already there are kept.').format(folder, source)):
                continue
            self.adopt_in_background(source, folder)
            return False
        return True

    def adopt_in_background(self, source, folder):
        """Copies the Sc0 files off the Tk thread (a slow drive would freeze the window), shows
        the result and presses Play again, so the next offer or check follows from what is on
        disk."""
        self.copying_system_files = True
        self.play_button.configure(state='disabled')
        self.status.configure(text=_('Copying the system files…'), fg=TEXT)

        def work():
            error = None
            try:
                adopt_system_files(source, folder)
            except OSError as failure:
                error = failure

            def done():
                self.copying_system_files = False
                self.game_changed()  # whatever was copied already shows
                if error:
                    self.messagebox.showerror(APP_NAME, _('Could not copy the files: {}').format(error))
                    self.show('game')
                else:
                    self.play()
            self.ui_calls.put(done)
        threading.Thread(target=work, daemon=True).start()

    def play(self):
        if self.process or getattr(self, 'copying_system_files', False) or getattr(self, 'online_busy', False):
            return
        if not self.collect():
            return
        if not game_info(self.app['game_dir']):
            self.messagebox.showerror(APP_NAME, _('Choose the game folder with eboot.bin (CUSA07671 / CUSA05670).',
                                                  'Выберите папку игры с eboot.bin (CUSA07671 / CUSA05670).'))
            self.show('game')
            return
        if not self.offer_system_files():
            return
        missing = missing_game_files(self.app['game_dir'])
        if missing:
            self.messagebox.showerror(APP_NAME, _('The game dump is incomplete. Missing or empty files:\n\n{}\n\n'
                                                  'Dump the game again, or copy these files from a complete dump.')
                                      .format('\n'.join(describe_missing(missing))))
            self.show('game')
            return
        update_dir = self.app.get('update_dir') or ''
        if update_dir and same_folder(update_dir, self.app['game_dir'] or '.'):
            self.messagebox.showerror(APP_NAME, _('Choose two separate folders for the game and its update, '
                                                  'or leave the update folder empty.'))
            self.show('game')
            return
        missing = missing_game_files(update_dir, REQUIRED_UPDATE_FILES) if update_dir else []
        if missing:
            self.messagebox.showerror(APP_NAME, _('The update folder {} is incomplete. Missing or empty files:\n\n{}\n\n'
                                                  'Choose the folder of the update (eboot.bin, sce_sys), or leave it empty.')
                                      .format(update_dir, '\n'.join(describe_missing(missing))))
            self.show('game')
            return
        if self.app.get('online_enabled'):
            self.prepare_online()  # goes on in launch_game
        else:
            self.launch_game(self.app)

    def launch_game(self, settings, session=None):
        self.set_log('')
        self.exit_hint = None
        self.hidden_for_game = False
        # The same last_run.log as --play, so a report from the PLAY button has the file too.
        run_log = open_play_log(self.app)
        try:
            self.process = subprocess.Popen(run_command(), cwd=PORT_DIR, env=game_environment(settings),
                                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, creationflags=NO_WINDOW, **NEW_GROUP)
        except OSError as error:
            run_log.close()
            self.append(_('Could not start: {}', 'Не удалось запустить: {}').format(error) + '\n')
            self.process = None
            if session:
                session.close()
            self.refresh_status()
            return
        self.job = GameJob(self.process)
        threading.Thread(target=self.read_output, args=(self.process, run_log), daemon=True).start()
        self.play_button.configure(text=_('RUNNING'), state='disabled')
        self.status.configure(text=_('Preparing the game; it opens in its own window…',
                                     'Подготовка игры; она откроется в своём окне…'), fg=TEXT)
        if session:
            self.show_hosting(session)  # the code stays in view: no hiding for the game
        elif self.app.get('close_on_play'):
            self.root.after(5000, self.hide_for_game, self.process)

    def hide_for_game(self, process):
        # Keep the reader thread and the pipe alive until the game exits. An
        # early failure should leave its error visible; an old timer must not
        # hide the window after a different launch has started.
        if self.process is process and process.poll() is None:
            self.hidden_for_game = True
            self.root.withdraw()

    def read_output(self, process, run_log=None):
        try:
            for raw in iter(process.stdout.readline, b''):
                text = raw.decode('utf-8', errors='replace')
                if run_log:
                    try:
                        run_log.write(text)
                    except (OSError, ValueError):
                        # Disk full or folder gone: keep draining the pipe, or the game blocks
                        # on its next print and the button stays at RUNNING.
                        _close_quietly(run_log)
                        run_log = None
                self.output.put(text)
        finally:
            if run_log:
                _close_quietly(run_log)
            self.output.put((process.wait(),))

    def drain_output(self):
        while not self.ui_calls.empty():
            self.ui_calls.get_nowait()()
        try:
            for _i in range(500):
                item = self.output.get_nowait()
                if isinstance(item, tuple):
                    self.append(_('\nThe game exited (code {}).\n', '\nИгра завершилась (код {}).\n').format(item[0]))
                    if getattr(self, 'exit_hint', None):
                        self.append(self.exit_hint + '\n')
                    self.process = None
                    self.stop_hosting()
                    if self.job:
                        self.job.close()
                    if getattr(self, 'hidden_for_game', False):
                        if item[0] == 0:
                            self.root.destroy()
                            return
                        self.hidden_for_game = False
                        self.root.deiconify()
                    self.refresh_status()
                    if item[0] != 0:
                        self.root.after(0, self.report_crash, item[0])
                else:
                    self.exit_hint = exit_hint(item) or getattr(self, 'exit_hint', None)
                    if 'Entering original x86-64 code' in item:
                        self.status.configure(text=_('The game is running.', 'Игра запущена.'), fg=TEXT)
                    elif 'restarting through run.py' in item:
                        self.status.configure(text=_('Restarting with the new settings…', 'Перезапуск с новыми настройками…'), fg=TEXT)
                    self.append(item)
        except queue.Empty:
            pass
        self.root.after(100, self.drain_output)

    def append(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text)
        lines = int(self.log.index('end-1c').split('.')[0])
        if lines > MAX_LOG_LINES:
            self.log.delete('1.0', f'{lines - MAX_LOG_LINES}.0')
        self.log.see('end')
        self.log.configure(state='disabled')

    def set_log(self, text):
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.insert('end', text)
        self.log.configure(state='disabled')

    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log.get('1.0', 'end'))

    def show_log_file(self):
        """Opens the folder of last_run.log with the file selected, for a bug report."""
        path = run_log_path(self.app)
        if WINDOWS and path.is_file():
            subprocess.Popen(['explorer', '/select,', str(path)])
        else:
            self.open_path(str(path.parent))

    def report_crash(self, code):
        # Players could not find last_run.log: after a crash, say where it is.
        text = _('The game stopped because of an error (code {}).').format(code)
        if getattr(self, 'exit_hint', None):
            text += '\n\n' + self.exit_hint
        text += '\n\n' + _('To report it, attach this file to your GitHub issue:\n{}\n\nShow the file now?').format(
            run_log_path(self.app))
        if self.messagebox.askyesno(APP_NAME, text, icon='warning'):
            self.show_log_file()

    def open_path(self, path, key=None):
        if key == 'user_dir' and not path:
            path = DATA_DIR / 'user'
        elif key == 'savedata_dir' and not path:
            path = self.user_dir() / 'savedata'
        elif key == 'mods_dir' and not path:
            path = DATA_DIR / 'mods'
        elif key == 'music_dir' and not path:
            path = self.user_dir() / 'music'
        elif key == 'patches_dir' and not path:
            path = DATA_DIR / 'patches'
        path = Path(path or DATA_DIR)
        if path.suffix == '.ini':
            if not self.collect():
                return
        elif not path.exists():
            path.mkdir(parents=True, exist_ok=True)
        if WINDOWS:
            os.startfile(str(path))
        else:
            subprocess.Popen(['xdg-open', str(path)], env=host_environment(), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ---- updates -------------------------------------------------------------------------------
    def check_update(self, manual=False):
        """Helper thread: asks GitHub for the newest release and offers it when it is newer. At start it
        tries three times, so a short network drop does not hide a new version."""
        for _attempt in range(1 if manual else 3):
            try:
                version, url, page, notes = latest_release()
                break
            except (OSError, ValueError, KeyError) as failure:
                error = failure
                time.sleep(0 if manual else 20)
        else:
            if manual:
                self.ui_calls.put(lambda: self.messagebox.showerror(
                    APP_NAME, _('Could not check for updates: {}', 'Не удалось проверить обновления: {}').format(error)))
            return

        def show():
            # A release without its zip yet (it is still being built) is offered only on a manual check.
            if version_tuple(version) > version_tuple(VERSION) and (url or manual):
                self.offer_update(version, url, page, notes)
                if manual:
                    self.update_dialog(version, url, page, notes)
            elif manual:
                self.messagebox.showinfo(APP_NAME, _('You have the latest version ({}).',
                                                         'У вас последняя версия ({}).').format(VERSION))
        self.ui_calls.put(show)

    def offer_update(self, version, url, page, notes=''):
        """The side box of a newer version, and once per launcher session its pop-up."""
        if self.update_box:
            return
        tk, ttk = self.tk, self.ttk
        text = _('Version {} is available.', 'Доступна версия {}.').format(version)
        box = tk.Frame(self.side, bg=CARD, highlightthickness=self.px(1), highlightbackground=ACCENT)
        self.update_label = tk.Label(box, text=text, bg=CARD, fg=TEXT, font=self.font(UI_FONT, 10, 'bold'),
                                     wraplength=self.px(160), justify='left')
        self.update_label.pack(anchor='w', padx=self.px(10), pady=self.px((8, 6)))
        buttons = tk.Frame(box, bg=CARD)
        buttons.pack(fill='x', padx=self.px(10), pady=self.px((0, 10)))
        self.update_button = ttk.Button(buttons, text=_('Update', 'Обновить'),
                                        command=lambda: self.update_dialog(version, url, page, notes))
        self.update_button.pack(fill='x')
        ttk.Button(buttons, text=_("What's new", 'Что нового'), command=lambda: open_url(page)).pack(
            fill='x', pady=self.px((4, 0)))
        box.pack(fill='x', padx=self.px((22, 18)), pady=self.px((0, 14)), before=self.side_note)
        self.update_box = box
        self.pending_update = (version, url, page, notes)
        if not self.process:
            self.status.configure(text=text, fg=TEXT)
        if not self.update_popped:
            self.update_popped = True
            self.update_dialog(version, url, page, notes)

    def update_dialog(self, version, url, page, notes):
        """The pop-up of a newer version: what is new, then UPDATE NOW downloads and installs it."""
        if self.update_window and self.update_window.winfo_exists():
            self.update_window.deiconify()
            self.update_window.lift()
            return
        tk, ttk = self.tk, self.ttk
        win = self.update_window = tk.Toplevel(self.root, bg=PANEL)
        win.title(APP_NAME)
        win.transient(self.root)
        win.resizable(False, False)
        pad = self.px(22)
        tk.Label(win, text=_('A new version is ready'), bg=PANEL, fg=TEXT, font=self.heading_font(17)).pack(
            anchor='w', padx=pad, pady=(pad, self.px(2)))
        tk.Label(win, text=_('Version {} is out. You have version {}.').format(version, VERSION), bg=PANEL, fg=MUTED,
                 font=self.font(UI_FONT, 10)).pack(anchor='w', padx=pad)
        if notes:
            tk.Label(win, text=_("What's new", 'Что нового'), bg=PANEL, fg=TEXT,
                     font=self.font(UI_FONT, 10, 'bold')).pack(anchor='w', padx=pad, pady=(self.px(14), self.px(4)))
            text = tk.Text(win, width=70, height=min(12, notes.count('\n') + len(notes) // 70 + 2), wrap='word', bg=CARD, fg=TEXT,
                           relief='flat', highlightthickness=0, font=self.font(UI_FONT, 10),
                           padx=self.px(12), pady=self.px(10))
            text.insert('1.0', notes)
            text.configure(state='disabled')
            text.pack(fill='x', padx=pad)
        status = tk.Label(win, text=_('Your saves, settings, mods and music stay.'), bg=PANEL, fg=MUTED,
                          font=self.font(UI_FONT, 9), anchor='w', justify='left')
        status.pack(fill='x', padx=pad, pady=(self.px(12), 0))
        bar = ttk.Progressbar(win, maximum=100)
        buttons = tk.Frame(win, bg=PANEL)
        buttons.pack(fill='x', padx=pad, pady=(self.px(14), pad))
        later = ttk.Button(buttons, text=_('Later'), command=win.destroy)
        later.pack(side='right')
        now = ttk.Button(buttons, text=_('UPDATE NOW'), style='Play.TButton',
                         command=lambda: self.install_update(version, url, page))
        now.pack(side='right', padx=(0, self.px(10)))
        ttk.Button(buttons, text=_('Release page'), style='Link.TButton', command=lambda: open_url(page)).pack(side='left')
        self.update_parts = status, bar, now, later
        win.update_idletasks()  # centred over the launcher
        root = self.root
        x = root.winfo_rootx() + max(0, (root.winfo_width() - win.winfo_reqwidth()) // 2)
        y = root.winfo_rooty() + max(0, (root.winfo_height() - win.winfo_reqheight()) // 3)
        win.geometry(f'+{x}+{y}')
        win.lift()
        now.focus_set()

    def support_popup(self):
        """The support box over the launcher at every start: Ko-fi and PayPal. It holds the window
        until Close, Escape or the window's X closes it; the next start shows it again, unless
        "Don't show this again" was ticked (support_popup, on the Advanced page too)."""
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root, bg=PANEL)
        win.title(APP_NAME)
        win.transient(self.root)
        win.resizable(False, False)

        hide = tk.BooleanVar(win, value=False)

        def close(_event=None):
            self.support_close = None
            if hide.get():  # saved now, alone: the box held the launcher, so nothing else changed
                self.var('support_popup', 'app').set(False)
                self.app['support_popup'] = self.saved['app']['support_popup'] = False
                settings = load_json(CONFIG_FILE, {})
                settings['support_popup'] = False
                with contextlib.suppress(OSError):
                    atomic_write(CONFIG_FILE, json.dumps(settings, indent=2, ensure_ascii=False))
            win.destroy()
        self.support_close = close
        win.protocol('WM_DELETE_WINDOW', close)
        win.bind('<Escape>', close)

        pad, inner = self.px(26), self.px(16)
        tk.Frame(win, bg=ACCENT_HI, height=self.px(4)).pack(fill='x')
        head = tk.Frame(win, bg=PANEL)
        head.pack(fill='x', padx=pad, pady=(self.px(22), 0))
        tk.Label(head, text='♥', bg=PANEL, fg='#ff5e5b', font=self.font(UI_FONT, 24)).pack(
            side='left', padx=(0, self.px(12)))
        tk.Label(head, text=_('Enjoying the port?', 'Нравится порт?'), bg=PANEL, fg=TEXT,
                 font=self.heading_font(20)).pack(side='left')
        tk.Label(win, text=_('Thank you to everyone who has donated. You are the reason I keep working on this port and '
                             'pushing it forward, even with a busy schedule.',
                             'Спасибо всем, кто уже поддержал проект. Благодаря вам я продолжаю работать над этим портом '
                             'и развивать его, даже при плотном графике.'),
                 bg=PANEL, fg=ACCENT_HI, font=self.font(UI_FONT, 10, 'bold'), wraplength=self.px(500),
                 justify='left').pack(anchor='w', padx=pad, pady=(self.px(10), 0))
        tk.Label(win, text=_('I make this port in my free time, and every update is free. If it gave you a good race, a small tip '
                             'helps me keep the fixes and new features coming.',
                             'Я делаю этот порт в свободное время, и все обновления бесплатны. Если он подарил вам хорошую '
                             'гонку, небольшой донат поможет мне и дальше выпускать исправления и новые функции.'),
                 bg=PANEL, fg=TEXT, font=self.font(UI_FONT, 10), wraplength=self.px(500), justify='left').pack(
            anchor='w', padx=pad, pady=(self.px(10), self.px(18)))

        cards = tk.Frame(win, bg=PANEL)
        cards.pack(fill='x', padx=pad)
        cards.columnconfigure((0, 1), weight=1, uniform='card')

        def card(column, name, color, detail):
            box = tk.Frame(cards, bg=CARD)
            box.grid(row=0, column=column, sticky='nsew', padx=(0, self.px(12)) if column == 0 else 0)
            tk.Frame(box, bg=color, height=self.px(3)).pack(fill='x')
            tk.Label(box, text=name, bg=CARD, fg=TEXT, font=self.heading_font(15)).pack(
                anchor='w', padx=inner, pady=(self.px(12), 0))
            tk.Label(box, text=detail, bg=CARD, fg=MUTED, font=self.font(UI_FONT, 9)).pack(anchor='w', padx=inner)
            return box

        kofi = ttk.Button(card(0, 'Ko-fi', '#ff5e5b', 'ko-fi.com/abd_dbh'), style='Kofi.TButton',
                          text=_('Buy me a coffee', 'Угостить кофе'), command=lambda: open_url(KOFI_URL))
        kofi.pack(anchor='w', padx=inner, pady=(self.px(12), inner))
        paypal = ttk.Button(card(1, 'PayPal', '#0070ba', PAYPAL_EMAIL), style='Paypal.TButton',
                            text=_('Copy email', 'Копировать адрес'))

        def copy():
            self.root.clipboard_clear()
            self.root.clipboard_append(PAYPAL_EMAIL)
            paypal.configure(text=_('Copied!', 'Скопировано!'))
        paypal.configure(command=copy)
        paypal.pack(anchor='w', padx=inner, pady=(self.px(12), inner))

        more = tk.Frame(win, bg=PANEL)
        more.pack(fill='x', padx=pad, pady=(self.px(14), 0))
        tk.Label(more, text=_('No money to spare? A star on GitHub, a bug report or telling a friend helps too.',
                              'Нет лишних денег? Звезда на GitHub, сообщение об ошибке или рассказ другу тоже помогают.'),
                 bg=PANEL, fg=MUTED, font=self.font(UI_FONT, 9), wraplength=self.px(500), justify='left').pack(anchor='w')
        ttk.Button(more, text=_('Star on GitHub', 'Звезда на GitHub'), style='Link.TButton',
                   command=lambda: open_url(REPO_PAGE)).pack(anchor='w', pady=(self.px(2), 0))

        # Requests: they go to the maintainer's private channel (send_request).
        tk.Frame(win, bg=LINE, height=self.px(1)).pack(fill='x', padx=pad, pady=(self.px(14), 0))
        ask = tk.Frame(win, bg=PANEL)
        ask.pack(fill='x', padx=pad, pady=(self.px(12), 0))
        tk.Label(ask, text=_('Request a feature or report a bug', 'Попросить функцию или сообщить об ошибке'), bg=PANEL,
                 fg=TEXT, font=self.heading_font(14)).pack(anchor='w')
        tk.Label(ask, text=_('Donors first, and everyone is welcome: ask for a feature, or tell me about a bug you could '
                             'not report on GitHub. It comes straight to me.',
                             'Сначала для тех, кто поддержал проект, но писать могут все: попросите функцию или '
                             'расскажите об ошибке, о которой не смогли сообщить на GitHub. Сообщение придёт прямо мне.'),
                 bg=PANEL, fg=MUTED, font=self.font(UI_FONT, 9), wraplength=self.px(500), justify='left').pack(
            anchor='w', pady=(self.px(2), self.px(6)))
        request = tk.Text(ask, height=3, width=1, wrap='word', bg=CARD, fg=TEXT, insertbackground=TEXT,
                          relief='flat', font=self.font(UI_FONT, 10), highlightthickness=self.px(1),
                          highlightbackground=LINE, highlightcolor=ACCENT)
        request.pack(fill='x')
        row = tk.Frame(ask, bg=PANEL)
        row.pack(fill='x', pady=(self.px(6), 0))
        tk.Label(row, text=_('Your name or contact (optional; donors: the name you gave)',
                             'Имя или контакт (необязательно; если вы донатили: имя, которое вы указали)'),
                 bg=PANEL, fg=MUTED, font=self.font(UI_FONT, 9)).pack(anchor='w')
        contact = ttk.Entry(row)
        contact.pack(fill='x', pady=(self.px(2), 0))

        tk.Frame(win, bg=LINE, height=self.px(1)).pack(fill='x', padx=pad, pady=(self.px(14), 0))
        bottom = tk.Frame(win, bg=PANEL)
        bottom.pack(fill='x', padx=pad, pady=(self.px(12), self.px(20)))
        ttk.Button(bottom, text=_('Close', 'Закрыть'), command=close).pack(side='right')
        ttk.Checkbutton(bottom, text=_("Don't show this again", 'Больше не показывать'), variable=hide).pack(side='left')
        send = ttk.Button(bottom, text=_('Send request', 'Отправить'))
        send.pack(side='right', padx=(0, self.px(8)))
        status = tk.Label(bottom, text='', bg=PANEL, fg=MUTED, font=self.font(UI_FONT, 9), wraplength=self.px(300),
                          justify='left')
        status.pack(side='left')

        def show(text, color=MUTED, again=True):  # the box may be closed by the time an answer comes
            with contextlib.suppress(tk.TclError):
                status.configure(text=text, fg=color)
                send.configure(state='normal' if again else 'disabled')

        def submit():
            text = request.get('1.0', 'end').strip()
            if not text:
                show(_('Write your request first.', 'Сначала напишите запрос.'))
                return
            show(_('Sending…', 'Отправка…'), again=False)

            def work(who=contact.get().strip()):
                try:
                    send_request(text, who)
                except OSError as error:
                    self.ui_calls.put(lambda e=error: show(
                        _('Could not send it ({}). Try again later.', 'Не удалось отправить ({}). Попробуйте позже.')
                        .format(e), CONFLICT))
                    return

                def sent():
                    show(_('Sent. Thank you!', 'Отправлено. Спасибо!'), ACCENT_HI, again=False)
                    with contextlib.suppress(tk.TclError):
                        request.delete('1.0', 'end')
                        win.after(60000, lambda: show(''))  # one request a minute
                self.ui_calls.put(sent)
            threading.Thread(target=work, daemon=True).start()
        send.configure(command=submit)

        win.update_idletasks()  # in the middle of the launcher
        root = self.root
        x = root.winfo_rootx() + max(0, (root.winfo_width() - win.winfo_reqwidth()) // 2)
        y = root.winfo_rooty() + max(0, (root.winfo_height() - win.winfo_reqheight()) // 2)
        win.geometry(f'+{x}+{y}')
        win.lift()
        kofi.focus_set()

        def hold():  # the launcher behind takes no clicks until the box is closed
            with contextlib.suppress(tk.TclError):
                win.grab_set()
        win.after(50, hold)

    def build_dlss_row(self, f):
        """NVIDIA DLSS on the Graphics page: installed, a download button, or why it is not offered."""
        holder = self.ttk.Frame(f)
        self.dlss_button = self.ttk.Button(holder, text=_('Download NVIDIA DLSS ({} MB)').format(DLSS_RUNTIME_MB),
                                           command=self.download_dlss)
        self.dlss_status = self.ttk.Label(holder, text='', style='Muted.TLabel')
        self.dlss_status.pack(side='right', padx=self.px((8, 0)))
        self.row(f, _('NVIDIA DLSS'), holder,
                 _("DLAA needs NVIDIA's DLSS file, nvngx_dlss.dll. The launcher downloads it from NVIDIA's own "
                   'GitHub (DLSS {}) and checks it before using it. Needs an NVIDIA RTX graphics card.').format(
                     DLSS_SDK_VERSION))
        self.refresh_dlss_row()

    def refresh_dlss_row(self, busy=None):
        """The DLSS row's button and status for the current state; busy: a download message."""
        if busy is not None:
            self.dlss_button.configure(state='disabled')
            self.dlss_status.configure(text=busy)
            return
        if not dlss_bridge_installed():
            offer, text = False, _('Not in this build.')
        elif dlss_installed():
            offer, text = False, _('Installed.')
        elif rtx_gpu(list_gpus()) is False:
            offer, text = False, _('No NVIDIA RTX graphics card found.')
        else:
            offer, text = True, ''
        self.dlss_button.configure(state='normal')
        if offer:
            self.dlss_button.pack(side='left')
        else:
            self.dlss_button.pack_forget()
        self.dlss_status.configure(text=text)

    def download_dlss(self):
        """Downloads NVIDIA's runtime (three tries on a network drop), then selects DLAA."""
        directory = dlss_directory()
        self.refresh_dlss_row(_('Downloading…'))

        def progress(done, total):
            text = _('Downloading… {} of {} MB').format(done >> 20, (total or DLSS_RUNTIME_MB << 20) >> 20)
            self.ui_calls.put(lambda t=text: self.refresh_dlss_row(t))

        def work():
            error = None
            for _attempt in range(3):
                try:
                    download_dlss_runtime(directory, progress)
                    error = None
                    break
                except ValueError as failure:  # a wrong file: trying again would not help
                    error = failure
                    break
                except OSError as failure:
                    error = failure
                    time.sleep(3)

            def finished(error=error):
                self.refresh_dlss_row()
                if error:
                    self.messagebox.showerror(APP_NAME, _('Could not download NVIDIA DLSS: {}').format(error))
                    return
                # DLAA needs the temporal anti-aliasing switch: both are set, Save keeps them.
                self.var('experimental_upscaler', 'app').set(True)
                self.var('upscaler', 'ini').set('dlss')
                self.dlss_preset_visible()
                self.messagebox.showinfo(APP_NAME, _('NVIDIA DLSS is installed. Temporal anti-aliasing is on with '
                                                     'DLAA: click Save, then PLAY.'))
            self.ui_calls.put(finished)
        threading.Thread(target=work, daemon=True).start()

    def update_progress(self, text=None, percent=0):
        """The download's progress in the pop-up and the side box; None: back to the offer."""
        busy = text is not None
        if self.update_box:
            self.update_button.configure(state='disabled' if busy else 'normal')
            self.update_label.configure(text=f'{percent}%' if busy else
                                        _('Version {} is available.', 'Доступна версия {}.').format(self.pending_update[0]))
        if self.update_window and self.update_window.winfo_exists():
            status, bar, now, later = self.update_parts
            for button in (now, later):
                button.configure(state='disabled' if busy else 'normal')
            # The window cannot be closed while the download runs; it closes with the launcher.
            self.update_window.protocol('WM_DELETE_WINDOW', (lambda: None) if busy else self.update_window.destroy)
            status.configure(text=text or _('Your saves, settings, mods and music stay.'), fg=TEXT if busy else MUTED)
            if busy:
                bar.pack(fill='x', padx=self.px(22), pady=(self.px(8), 0), before=now.master)
                bar.configure(value=percent)
            else:
                bar.pack_forget()

    def install_update(self, version, url, page):
        if self.process:
            self.messagebox.showinfo(APP_NAME, _('Close the game before updating.', 'Закройте игру перед обновлением.'))
            return
        if not FROZEN or not can_update():  # a source tree updates with git
            open_url(page)
            return
        if not url:
            # The release was offered before its zip was built (#61): ask GitHub again.
            try:
                version, url, page, _notes = latest_release()
            except (OSError, ValueError, KeyError):
                url = None
            if not url:
                self.messagebox.showinfo(APP_NAME, _('The download of version {} is still being prepared. '
                                                     'Try again in a few minutes.').format(version))
                return
        self.update_progress(_('Downloading version {}…').format(version))

        def work():
            try:
                shutil.rmtree(UPDATE_DIR, ignore_errors=True)
                UPDATE_DIR.mkdir(parents=True, exist_ok=True)
                archive = UPDATE_DIR / 'update.zip'

                def progress(done, total):
                    text = _('Downloading version {}… {} of {} MB').format(version, done >> 20, total >> 20)
                    self.ui_calls.put(lambda t=text, p=done * 100 // total if total else 0: self.update_progress(t, p))
                appimage = None if WINDOWS else Path(os.environ['APPIMAGE'])
                if appimage:  # Knack #28: the new AppImage next to the running one, then in its place
                    archive = appimage.with_name(appimage.name + '.part')
                for attempt in range(3):  # #191: a dropped connection left a cut zip ("not a zip file")
                    try:
                        download_update(url, archive, progress, whole_zip=not appimage)
                        break
                    except OSError:
                        if attempt == 2:
                            raise
                        time.sleep(3)
                if appimage:
                    install_appimage(archive, appimage)
                    self.ui_calls.put(lambda: self.update_progress(
                        _('Installing… the launcher opens again in a few seconds.'), 100))
                    self.ui_calls.put(lambda: self.root.after(1500, self.root.destroy))
                    return
                self.ui_calls.put(lambda: self.update_progress(_('Unpacking…'), 100))
                with zipfile.ZipFile(archive) as package:
                    package.extractall(UPDATE_DIR / 'new')
                archive.unlink()
                new = next((p.parent for p in (UPDATE_DIR / 'new').rglob('WipEout.exe')), None)
                if not new:
                    raise OSError('WipEout.exe is missing from the download')
                # The new launcher copies itself over this installation once this one has closed.
                subprocess.Popen([str(new / 'WipEout.exe'), '--install-update', str(PORT_DIR), str(os.getpid())],
                                 cwd=str(new), stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
                self.ui_calls.put(lambda: self.update_progress(
                    _('Installing… the launcher opens again in a few seconds.'), 100))
                self.ui_calls.put(lambda: self.root.after(1500, self.root.destroy))
            except (OSError, zipfile.BadZipFile) as failure:
                def failed(error=failure):
                    self.update_progress()
                    self.messagebox.showerror(APP_NAME, _('Update failed: {}', 'Не удалось обновить: {}').format(error))
                self.ui_calls.put(failed)
        threading.Thread(target=work, daemon=True).start()

    def clear_cache(self):
        """Shader and pipeline caches; they are rebuilt while playing."""
        if self.process:
            return
        import shutil
        cache = Path(self.app['user_dir'] or DATA_DIR / 'user') / 'cache'
        shutil.rmtree(cache, ignore_errors=True)
        self.messagebox.showinfo(APP_NAME, _('Shader cache cleared. The next start stutters for a few minutes while '
                                                 'it is rebuilt.', 'Кэш шейдеров очищен. Следующий запуск несколько '
                                                 'минут будет подтормаживать, пока кэш собирается заново.'))

    def shortcut(self):
        """<APP_NAME>.lnk on the desktop (a .desktop entry in the menu and on the desktop on Linux)."""
        if not WINDOWS:
            self.linux_shortcut()
            return
        if FROZEN:
            target, arguments, icon = sys.executable, '', f'{sys.executable},0'
        else:  # a source tree: the launcher script with the windowless Python, the game's icon (set_icon)
            pythonw = Path(sys.executable).with_name('pythonw.exe')
            target = str(pythonw if pythonw.exists() else sys.executable)
            icon = CONFIG_DIR / 'game_icon.ico'
            arguments, icon = Path(__file__).resolve(), icon if icon.is_file() else PORT_DIR / 'launcher' / 'gow3.ico'
        script = ('$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath("Desktop")'
                  f'+"\\{APP_NAME}.lnk");'
                  f'$s.TargetPath="{target}";$s.WorkingDirectory="{PORT_DIR}";$s.IconLocation="{icon}";'
                  + (f"$s.Arguments='\"{arguments}\"';" if arguments else '') + '$s.Save()')
        result = subprocess.run(['powershell', '-NoProfile', '-Command', script], capture_output=True,
                                creationflags=NO_WINDOW)
        if result.returncode == 0:
            self.messagebox.showinfo(APP_NAME, _('Shortcut created on the desktop.', 'Ярлык создан на рабочем столе.'))
        else:
            self.messagebox.showerror(APP_NAME, result.stderr.decode(errors='replace')[:400])

    def linux_shortcut(self):
        launcher = os.environ.get('APPIMAGE') or (sys.executable if FROZEN else '')
        command = f'"{launcher}"' if launcher else f'python3 "{Path(__file__).resolve()}"'
        try:
            desktop = subprocess.run(['xdg-user-dir', 'DESKTOP'], capture_output=True, text=True,
                                     env=host_environment()).stdout.strip()
        except OSError:
            desktop = ''
        try:
            created = write_linux_shortcut(command, launcher, PORT_DIR / 'launcher' / 'gow3.png',
                                           Path(desktop) if desktop else Path.home() / 'Desktop')
        except OSError as error:
            self.messagebox.showerror(APP_NAME, str(error))
            return
        self.messagebox.showinfo(APP_NAME, _('Shortcut created:', 'Ярлык создан:') + '\n' + '\n'.join(created))

    def add_to_steam(self):
        """A non-Steam shortcut with the game's icon, capsules, hero and logo (scripts/steam_shortcut.py)."""
        if not self.collect():
            return
        game = self.var('game_dir', 'app').get()
        if not game_info(game):
            self.messagebox.showerror(APP_NAME, _('Choose the game folder with eboot.bin (CUSA07671 / CUSA05670).',
                                                  'Выберите папку игры с eboot.bin (CUSA07671 / CUSA05670).'))
            return
        self.root.configure(cursor='watch')
        self.root.update_idletasks()
        try:
            result = steam_shortcut.add_to_steam(game, steam_launch_command(), steam_icon(game))
        except steam_shortcut.SteamError as error:
            text = {'running': _('Steam is open. Close it completely (Steam > Exit) and click again: Steam '
                                 'rewrites its shortcuts when it closes.'),
                    'no_steam': _('Steam was not found for this user.'),
                    'no_art': _('The game folder has no sce_sys/pic1.png for the pictures.')}
            self.messagebox.showerror(APP_NAME, text.get(error.code, str(error)))
        except (OSError, ValueError, ImportError) as error:
            self.messagebox.showerror(APP_NAME, str(error))
        else:
            text = (_('The shortcut "{}" was updated in Steam (accounts: {}), with its icon, capsules, background '
                      'and logo. Open Steam to see it in the library.') if result['updated'] else
                    _('The shortcut "{}" was added to Steam (accounts: {}), with its icon, capsules, background '
                      'and logo. Open Steam to see it in the library.'))
            self.messagebox.showinfo(APP_NAME, text.format(steam_shortcut.APP_NAME, result['accounts']))
        finally:
            self.root.configure(cursor=ARROW)

    def close(self):
        if not self.collect():
            return
        with contextlib.suppress(OSError, self.tk.TclError):
            if self.root.state() == 'normal':
                WINDOW_POSITION.write_text(json.dumps({'x': self.root.winfo_x(), 'y': self.root.winfo_y()}))
        self.root.destroy()


class GameJob:
    """A Windows job holding run.py and everything it starts: gow3-probe.exe and the launches made
    by the in-game restart (no longer descendants of the first process)."""

    def __init__(self, process):
        if not WINDOWS:
            self.group = process.pid  # started with start_new_session: its own process group
            self.handle = None
            return
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        self.handle = kernel32.CreateJobObjectW(None, None)
        if self.handle:
            kernel32.AssignProcessToJobObject(ctypes.c_void_p(self.handle), ctypes.c_void_p(int(process._handle)))

    def terminate(self):
        if not WINDOWS:
            self.signal_group(signal.SIGTERM)
            threading.Timer(3, self.signal_group, args=(signal.SIGKILL,)).start()
            return
        if self.handle:
            ctypes.windll.kernel32.TerminateJobObject(ctypes.c_void_p(self.handle), 1)

    def signal_group(self, number):
        try:
            os.killpg(self.group, number)
        except (ProcessLookupError, PermissionError):
            pass

    def close(self):
        if self.handle:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self.handle))
            self.handle = None


def run_log_path(settings):
    """<saves folder>/last_run.log: the game's output, written by both launch paths."""
    return Path(settings.get('user_dir') or DATA_DIR / 'user') / 'last_run.log'


class _NullLog:
    """Stands in for the run log when its folder cannot be written: the game still starts."""
    def write(self, text):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def open_run_log(settings):
    """The run log, truncated, line-buffered; a null log when the folder is unusable."""
    path = run_log_path(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return open(path, 'w', encoding='utf-8', buffering=1)
    except (OSError, ValueError):
        return _NullLog()


def open_play_log(settings):
    """The PLAY log stays open while the game runs, including with a hidden launcher."""
    return open_run_log(settings)


def exit_hint(line):
    """Advice for an output line that explains why the game closed, or None."""
    if 'of guest memory (error ' in line:
        return _('Windows could not reserve the memory the game needs. Close other programs, or let the '
                 'Windows page file grow (for example 16384 MB initial, 32768 MB maximum), and start again.',
                 'Windows не смог выделить память для игры. Закройте другие программы или дайте файлу '
                 'подкачки Windows расти (например, 16384 МБ исходный, 32768 МБ максимальный) и запустите снова.')
    if 'ErrorOutOfDeviceMemory' in line:
        return _('The graphics card ran out of video memory. Choose a lower Graphics > Render resolution '
                 '(900p or 720p), turn off PS4 Pro mode, and close other programs.',
                 'Видеокарте не хватило видеопамяти. Выберите меньшее значение в «Графика > Разрешение '
                 'рендера» (900p или 720p), выключите режим PS4 Pro и закройте другие программы.')
    if 'guest raised debug exception code=0xa0020001' in line:
        return _('The game stopped while reading its files: the game dump may be incomplete. Extract the pkg '
                 'again and check that the game folder is about 40 GB.',
                 'Игра остановилась при чтении своих файлов: дамп игры может быть неполным. Распакуйте pkg '
                 'заново и проверьте, что папка игры занимает около 40 ГБ.')
    return None


def _close_quietly(log):
    try:
        log.close()
    except (OSError, ValueError):
        pass


def write_deck_defaults():
    """The Steam Deck's output default (load_ini) written into gow3.ini when it has no value: the
    game reads the file itself, and --play never opens the window whose Play and Save write it."""
    if not steam_deck():
        return
    values, lines = load_ini()
    keys = {line.split('=', 1)[0].strip() for line in lines if '=' in line and not line.lstrip().startswith('#')}
    if 'output_res' not in keys:
        save_ini({'output_res': values['output_res']}, lines)


def online_ready_settings(settings):
    """--play with the Online switch on: the same work as the window's PLAY, without questions. The
    session closes the router's port at exit (online_host.py)."""
    if not settings.get('online_enabled'):
        return settings
    try:
        if settings.get('online_role') == 'join':
            candidates = online_host.join_candidates(settings.get('online_code', ''))
            return {**settings, 'online_address': online_host.reachable_address(candidates) or candidates[-1]}
        session = online_host.HostSession(int(settings.get('online_port') or online_host.DEFAULT_PORT)).start()
        print(f'Hosting on port {session.port}. Join code: {session.code} ({session.status})', flush=True)
        return {**settings, 'online_host_port': session.port}
    except (OSError, ValueError) as error:
        print(f'Online play is not set up: {error}', flush=True)
        return settings



def play_without_window(settings):
    """--play: the game with the saved settings (shortcuts, Steam). Output goes to the console
    when there is one and to <saves folder>/last_run.log."""
    attach_stdio()
    write_deck_defaults()
    settings = online_ready_settings(settings)
    with open_run_log(settings) as log:
        process = subprocess.Popen(run_command(), cwd=PORT_DIR, env=game_environment(settings),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        for raw in iter(process.stdout.readline, b''):
            text = raw.decode('utf-8', errors='replace')
            log.write(text)
            try:
                sys.stdout.write(text)
            except (OSError, ValueError):
                pass
        return process.wait()


def version_tuple(text):
    return tuple(int(number) for number in re.findall(r'\d+', text or ''))


def whats_new(body):
    """The "What's new" part of a release note as plain text (the whole note without one)."""
    parts = re.split(r"(?im)^##\s*what.s new\s*$", body, maxsplit=1)
    text = re.split(r'(?m)^## ', parts[-1], maxsplit=1)[0]
    return re.sub(r'\*\*|`', '', text).strip()


def latest_release():
    """(version, zip URL, page URL, what's new) of the newest GitHub release."""
    request = urllib.request.Request(RELEASES_API, headers={'Accept': 'application/vnd.github+json',
                                                            'User-Agent': 'gow3-launcher'})
    with urllib.request.urlopen(request, timeout=15) as response:
        release = json.load(response)
    version = '.'.join(re.findall(r'\d+', release['tag_name']))
    kind = '.zip' if WINDOWS else '.appimage'  # Linux: the AppImage that replaces the running one
    url = next((asset['browser_download_url'] for asset in release.get('assets', [])
                if asset.get('name', '').lower().endswith(kind)), None)
    return version, url, release.get('html_url') or RELEASES_PAGE, whats_new(release.get('body') or '')


def send_request(text, contact, opener=urllib.request.urlopen):
    """Posts a request from the support box to the maintainer's channel (REQUESTS_HOOK). Raises
    OSError when it does not arrive."""
    embed = {'title': f'{APP_NAME} {VERSION} · {"Windows" if WINDOWS else "Linux"}', 'description': text[:4000],
             'fields': [{'name': 'Contact', 'value': contact[:1000] or '-'}]}
    body = json.dumps({'username': 'Port launcher', 'embeds': [embed], 'allowed_mentions': {'parse': []}})
    request = urllib.request.Request(REQUESTS_HOOK, data=body.encode('utf-8'), headers={
        'Content-Type': 'application/json', 'User-Agent': 'wipeout-launcher'})  # Discord refuses urllib's own agent
    with opener(request, timeout=20):
        pass


def download_update(url, archive, progress=None, opener=urllib.request.urlopen, whole_zip=True):
    """Downloads the release zip to `archive`; progress(done, total) per MiB. Raises OSError when
    the connection ends early or the file is not a whole zip (#191)."""
    request = urllib.request.Request(url, headers={'User-Agent': 'wipeout-launcher'})
    with opener(request, timeout=60) as response, open(archive, 'wb') as out:
        total, done, shown = int(response.headers.get('Content-Length') or 0), 0, -1
        while chunk := response.read(1 << 20):
            out.write(chunk)
            done += len(chunk)
            if progress and done >> 20 != shown:
                shown = done >> 20
                progress(done, total)
    if (total and done != total) or (whole_zip and not zipfile.is_zipfile(archive)):
        raise OSError(f'the download stopped early ({done >> 20} of {total >> 20} MB)')


def install_appimage(new, running):
    """Linux: the downloaded AppImage takes the running one's place (the running launcher keeps its
    open copy) and starts; the old one exits."""
    os.chmod(new, 0o755)
    os.replace(new, running)
    subprocess.Popen([str(running)], env=host_environment(), stdin=subprocess.DEVNULL, start_new_session=True)


def install_update(target, wait_pid):
    """--install-update TARGET PID, run by the downloaded version from its temporary folder:
    waits for the old launcher to close, copies this version over TARGET (never the saves,
    settings or mods) and starts it."""
    target = Path(target)
    kernel = ctypes.windll.kernel32
    handle = kernel.OpenProcess(0x00100000, False, int(wait_pid))  # SYNCHRONIZE
    if handle:
        kernel.WaitForSingleObject(handle, 60000)
        kernel.CloseHandle(handle)
    ignore = shutil.ignore_patterns(*USER_FILES)
    for attempt in range(30):
        try:
            shutil.copytree(PORT_DIR, target, dirs_exist_ok=True, ignore=ignore)
            break
        except OSError:  # a file still in use: the old launcher is closing
            time.sleep(1)
    else:
        ctypes.windll.user32.MessageBoxW(None, _(
            'Could not install the update. Download it from the releases page.',
            'Не удалось установить обновление. Скачайте его со страницы релизов.'), APP_NAME, 0x10)
        open_url(RELEASES_PAGE)
        return 1
    subprocess.Popen([str(target / 'WipEout.exe')], cwd=str(target))
    return 0


def main():
    global LANG, FONT_LOADED
    args = sys.argv[1:]
    if args and args[0] in ('--run', '--script'):
        sys.exit(run_role(args))
    settings = {**APP_DEFAULTS, **migrate_controls(load_json(CONFIG_FILE, {}))}
    LANG = settings.get('ui_language') or windows_language()
    if not WINDOWS:
        integrate_desktop(settings.get('desktop_integration', True), os.environ.get('APPIMAGE'),
                          PORT_DIR / 'launcher' / 'gow3.png', DATA_DIR)
    if WINDOWS and args[:1] == ['--install-update'] and len(args) == 3:
        sys.exit(install_update(args[1], args[2]))
    if WINDOWS and FROZEN and UPDATE_DIR not in PORT_DIR.parents:
        shutil.rmtree(UPDATE_DIR, ignore_errors=True)  # what a finished update left behind
    # Without a usable game folder there is nothing to play yet: open the launcher instead.
    if '--play' in args and ready_to_play(settings['game_dir'], settings.get('update_dir') or ''):
        sys.exit(play_without_window(settings))
    if WINDOWS:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on scaled displays
        except (AttributeError, OSError):
            pass
    FONT_LOADED = register_font(FONT_FILE)  # titles keep the usual serif without it
    import tkinter as tk
    from tkinter import filedialog, font, messagebox, ttk
    root = tk.Tk() if WINDOWS else tk.Tk(className='gow3')
    if root.tk.call('tk', 'windowingsystem') == 'x11':
        root.configure(cursor=ARROW)
        for window in ('Toplevel', 'Dialog', 'TkFDialog', 'TkChooseDir'):  # dialogs: tk_messageBox, file pickers
            root.option_add(f'*{window}.cursor', ARROW)
    pick_fonts(font.families(root))
    try:
        load_mods()
    except RuntimeError as error:
        messagebox.showerror(APP_NAME, str(error), parent=root)
        root.destroy()
        return 1
    app = Launcher(root, tk, ttk, filedialog, messagebox)
    if app.app['support_popup']:
        root.after(300, app.support_popup)
    root.mainloop()


if __name__ == '__main__':
    main()
