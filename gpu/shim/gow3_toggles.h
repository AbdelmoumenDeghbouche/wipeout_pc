// gow3: optimizations that can be switched off while the game runs (GOW3_TOGGLE_FILE,
// see runtime_memory.c), to find which one changes rendering without restarting.
#pragma once
#include <atomic>
#include <csetjmp>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#ifdef _WIN32
// gow3 (Windows): no signals. The loader's exception handler resumes the faulting thread
// in gow3_longjmp (src/compat_win.c: no unwinding through the faulting frames).
typedef unsigned long long sigjmp_buf[32];
extern "C" __attribute__((returns_twice)) int gow3_setjmp(sigjmp_buf buffer);
#define sigsetjmp(buffer, save) gow3_setjmp(buffer)
#endif

extern "C" std::uint64_t runtime_disabled_optimizations;
/// Recovery point for speculative guest memory reads on this thread (runtime_memory.c).
extern "C" __thread sigjmp_buf* runtime_fault_recover;

namespace Gow3Toggle {
enum : std::uint64_t {
    RegionCache = 1,
    FetchShaderCache = 2,
    PageTrackingEarlyExit = 4,
    PendingPollLimit = 8,
    ThreadedRecording = 16,
    ImageDescCache = 32,
    LockFreeUploadCheck = 64,
    FindImageCache = 128,
    DeferredUploads = 256,
    AccessMemo = 512,
    TextureBindingMemo = 1024,
    CoarseReadTracking = 2048,
    PreparedResources = 4096,
    DrawPreparation = 8192,
    DeferredStreamCopies = 16384,
    HotPages = 32768,
    FaultWindow = 65536,
    ParallelCopies = 131072,
    AsyncFences = 262144,
    PoolSmallCopies = 524288,
    RecordPrefetch = 1ull << 32,
    TextureViewMemo = 1ull << 33,
    TextureBindHelper = 1ull << 34,
    EarlyDrawInputs = 1ull << 35,
    ConstantRing = 1ull << 36,
    DrawPipeline = 1ull << 37,
    PipelinedTasks = 1ull << 38,
    PendingFenceWaits = 1ull << 39,
    PipelinedDispatch = 1ull << 40,
    RecorderFences = 1ull << 41,
    PipelinedMemoryWrites = 1ull << 42,
    MultiCopyShader = 1ull << 43,
    RenderStateMemo = 1ull << 44,
    TextureSetMemo = 1ull << 45,
    PipelinedIndirectDraws = 1ull << 46,
    SceneAttachmentsOnly = 1ull << 47,
    SampleSceneProxies = 1ull << 48,
    OrderedGuestWrites = 1ull << 49,
    SceneHalfRes = 1ull << 50, ///< live scaling also reduces the 960x540 post targets
    UpdateImageFastPath = 1u << 30,
    /// TAA shortcuts that keep the image (vk_temporal_upscaler.cpp RecordTaa): the resolve built
    /// without the A/B switches below while all of them are at their default, and the sharpen pass
    /// writing the scene color itself instead of an image a third pass copies into it. Bit set:
    /// both off (the old passes).
    TaaFastPaths = 1ull << 31,
    // TAA A/B in one run: optional techniques, off by default (no measured gain, 2026-10-02).
    TaaTonemapBlend = 1ull << 51,
    TaaClip = 1ull << 52,
    TaaVariance = 1ull << 53,
    TaaFilter = 1ull << 54,
    // On by default (bit set: off): history of a thin feature this jitter phase missed is kept
    // when nothing moves. Static-camera flicker of railings/window bars p99.9 -45% (2026-10-03).
    TaaKeepNearerHistory = 1ull << 55,
    /// WipEout's three-target scene pass starts the reduced-size scene; bit set: off, for A/B runs.
    WipeoutSceneRaster = 1ull << 56,
    SceneMipBias = 1ull << 57, ///< negative LOD bias of G-buffer samplers at reduced scene sizes
    /// A texture/storage request for the top rows of a cached image (same address and layout)
    /// uses that image, instead of creating and uploading a new one (texture_cache.cpp).
    PartialHeightViews = 1ull << 58,
    /// An image only the CPU writes, written again in the flip it was re-uploaded in (a texture
    /// the game streams into while draws bind it), stays unprotected until the next flip instead
    /// of being re-protected and re-uploaded whole at every bind (TextureCache::InvalidateMemory).
    /// Also: a texture sampled from a base level above 0 (a top level still streaming) is
    /// uploaded from that level; the levels above wait for a view that needs them (RefreshImage).
    DeferStreamedImageTracking = 1ull << 59,
    /// Up to 512 GPU readbacks pending instead of 64; when full, only the oldest is waited for
    /// instead of the whole GPU (TextureCache::ProcessDownloadImages).
    DeepReadbackQueue = 1ull << 60,
    /// An end-of-pipe/-shader event with no image queued for download does not wait for the
    /// Vulkan recording thread (TextureCache::ProcessDownloadImages).
    EmptyDownloadNoWait = 1ull << 61,
    /// End-of-shader fences (EOS) on the draw recording thread are written by the Vulkan
    /// recording thread after the copies before them, as RecorderFences does for EOP.
    RecorderEos = 1ull << 62,
    /// On-demand pipeline startup reads saved shader permutations from the store instead of
    /// translating them again, and skips rewriting saved pipeline keys (vk_pipeline_cache.cpp).
    DiskShaders = 1ull << 63,
    // Bits 20-29 are used as raw debug toggles by the camera/object motion and the upscaler.
};
inline bool Disabled(std::uint64_t bit) {
    return (__atomic_load_n(&runtime_disabled_optimizations, __ATOMIC_RELAXED) & bit) != 0;
}
} // namespace Gow3Toggle

namespace Gow3Stats {
/// Guest writes caught by page protection, and pages currently left unprotected as hot.
inline std::atomic<std::uint64_t> tracker_faults{0};
inline std::atomic<std::int64_t> hot_pages{0};
/// Stall diagnostics (GOW3_FRAME_STATS): per-frame deltas printed for frames over 40 ms.
inline std::atomic<std::uint64_t> images_registered{0};
inline std::atomic<std::uint64_t> image_upload_bytes{0};
inline std::atomic<std::uint64_t> buffer_upload_bytes{0};
inline std::atomic<int> gpu_thread_clock{-1}; ///< clockid_t of the GPU command thread
inline std::atomic<unsigned long> gpu_thread_id{0}; ///< Windows thread id of the GPU command thread
/// Windows thread id of the draw recording thread (DrawPipe stage B), for GOW3_CPU_PROFILE.
inline std::atomic<unsigned long> draw_rec_thread_id{0};
/// Windows thread id of the scheduler's Vulkan recording thread (GOW3_CPU_PROFILE).
inline std::atomic<unsigned long> vk_recorder_thread_id{0};
/// TSC cycles the GPU command thread waited in DrawPipe::Drain for stage B (all time).
inline std::atomic<std::uint64_t> pipe_drain_cycles{0};
/// TSC cycles the draw recording thread (DrawPipe stage B) spent running packets (all time).
inline std::atomic<std::uint64_t> pipe_busy_cycles{0};
inline std::atomic<std::uint64_t> draws{0}, dispatches{0}, submissions{0};
/// Graphics memory by owner (GOW3_FRAME_STATS prints them once a second): images (bytes and
/// count), device memory backing guest buffers, staging buffers.
inline std::atomic<std::int64_t> image_bytes{0}, image_count{0}, resident_bytes{0}, staging_bytes{0};
/// Staging by type (device, upload, download) and kind (ring blocks, large buffers), in MiB.
inline std::atomic<std::int64_t> staging_mib[3][2]{};
/// ProcessDownloadImages calls that waited for the recording thread, and those skipped (none queued).
inline std::atomic<std::uint64_t> download_waits{0}, download_waits_skipped{0};
/// End-of-shader events: handed to the recording thread, GDS stores (waited), others waited.
inline std::atomic<std::uint64_t> eos_deferred{0}, eos_gds{0}, eos_waited{0};
/// Frames the GPU command thread has started (display pass), for per-frame diagnostics.
inline std::atomic<std::uint64_t> gpu_frames{0};
/// Wall time spent in operations suspected of stalls (ns, all threads).
inline std::atomic<std::uint64_t> t_resident{0}, t_protect{0}, t_image_create{0}, t_refresh{0},
    t_staging{0}, t_host_wait{0}, t_copy{0}, copy_bytes{0}, t_read_faults{0}, read_faults{0},
    t_write_faults{0}, t_copy_cpu{0}, copy_sys_us{0}, copy_minflt{0}, t_gc{0}, t_readback_wait{0};
/// Diagnostics are collected only with GOW3_FRAME_STATS=1.
inline const bool enabled = [] {
    const char* env = std::getenv("GOW3_FRAME_STATS");
    return env && env[0] == '1';
}();
struct Timer {
    std::atomic<std::uint64_t>& total;
    std::chrono::steady_clock::time_point start =
        enabled ? std::chrono::steady_clock::now() : std::chrono::steady_clock::time_point{};
    ~Timer() {
        if (!enabled) {
            return;
        }
        total.fetch_add(std::chrono::duration_cast<std::chrono::nanoseconds>(
                            std::chrono::steady_clock::now() - start)
                            .count(),
                        std::memory_order_relaxed);
    }
};
/// Wall time the GPU command thread waited for guest submissions (ns).
inline std::atomic<std::uint64_t> gpu_idle_ns{0};
/// Draws recorded into the reduced scene targets, and draws after the scene started.
inline std::atomic<std::uint64_t> reduced_draws{0}, scene_draws{0};
/// Wall time spent blocked in the scheduler (ns): waiting for the recording thread to drain,
/// for host copies before a submission or fence, and for GPU ticks.
inline std::atomic<std::uint64_t> sync_recording_ns{0}, host_copies_wait_ns{0}, tick_wait_ns{0},
    copy_threads_wait_ns{0}, host_copy_waits{0};
struct WaitTimer {
    std::atomic<std::uint64_t>& total;
    std::chrono::steady_clock::time_point start = std::chrono::steady_clock::now();
    ~WaitTimer() {
        total.fetch_add(std::chrono::duration_cast<std::chrono::nanoseconds>(
                            std::chrono::steady_clock::now() - start).count(),
                        std::memory_order_relaxed);
    }
};
/// GPU thread rusage, refreshed after each graphics submission.
inline std::atomic<std::uint64_t> gpu_sys_us{0}, gpu_user_us{0}, gpu_invol_switches{0},
    gpu_vol_switches{0}, gpu_minor_faults{0};
/// Protection faults (signals) taken by the GPU thread itself.
inline std::atomic<std::uint64_t> gpu_signal_faults{0};
/// Protection changes: calls and pages, those removing write access (TLB shootdowns) apart.
inline std::atomic<std::uint64_t> protect_calls{0}, protect_pages{0}, protect_revoke_calls{0},
    protect_revoke_pages{0};
} // namespace Gow3Stats
