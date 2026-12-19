// SPDX-FileCopyrightText: Copyright 2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

// gow3 (GOW3_PRECOMPILE_LIST with <list>.files): the program code of a list that holds none,
// read out of the player's own game files, so the list that ships holds no game code. The index
// names the files that hold the list's programs, one line each: eboot.bin, or the archive's file
// name, a TAB and the path inside the archive (ReadGameCode below says how they are read). A
// tool that writes it: tools/deck/precompile-list-info.py --write-index.
// Standard library, zlib, the basic types and vk_precompile_list.h (the program code layout and
// its crc32) only, so host tests build it alone.

#pragma once

#include <array>
#include <filesystem>
#include <functional>
#include <map>
#include <set>
#include <span>
#include <string>
#include <string_view>
#include <vector>
#include "common/types.h"

namespace Vulkan::Precompile {

/// An archive entry's unpacked size, and an archive's block size and table of contents, at most.
constexpr u64 MaxGameEntryBytes = 64ull << 20;
/// An eboot.bin read whole, at most.
constexpr u64 MaxEbootBytes = 256ull << 20;

struct GameCode {
    /// Program hash -> its code, from the start token through its OrbShdr header (or through the
    /// length the header gives when that is longer): every wanted program (any without a filter)
    /// the files read hold whose code passes its crc32, the first found kept.
    std::map<u64, std::vector<u32>> by_program;
    u32 files_read = 0; ///< eboot.bin files and archive entries read
    /// Each file of the index that was needed but not read, and why: a file in none of the
    /// folders or that cannot be read, an archive that is not one or is cut off, an entry not in
    /// the archive or cut off. A file left unread because all wanted programs were found, or a
    /// later eboot.bin after one was read, is not listed.
    std::vector<std::string> missing;
};

/// The code the files `index` names hold, read from `dirs` (the first first: the update folder,
/// then the game's): the first eboot.bin that can be read (the one the game runs; a later
/// folder's only when the earlier cannot be), then the archives, the highest dataNN first. An
/// archive entry is found by the MD5 of its name (upper-cased when the archive ignores case) in
/// the table of contents, never by position; the first readable entry with that hash is read.
/// An archive name must be a plain file name; an index over 1 MiB is refused.
/// Only the programs `wanted` names are decoded and kept (every program when it is empty), and
/// once all of them are found no further file, archive copy or entry is read.
/// `progress(done, total)`: once at the start, after each file and at the end; `total` is the
/// eboot.bin files found plus the archive entries indexed, per archive file found.
[[nodiscard]] GameCode ReadGameCode(std::span<const std::filesystem::path> dirs,
                                    const std::filesystem::path& index,
                                    const std::function<void(u32 done, u32 total)>& progress,
                                    const std::set<u64>& wanted = {});

/// MD5 (RFC 1321) of `bytes`.
[[nodiscard]] std::array<u8, 16> Md5(std::string_view bytes);

} // namespace Vulkan::Precompile
