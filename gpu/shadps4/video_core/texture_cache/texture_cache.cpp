// SPDX-FileCopyrightText: Copyright 2024-2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#include <bit>
#include <cmath>
#include <filesystem>
#include <map>
#include <xxhash.h>
#include "video_core/amdgpu/liverpool.h"

#include "gow3_toggles.h"
#include "common/assert.h"
#include "common/debug.h"
#include "common/div_ceil.h"
#include "common/hash.h"
#include "common/scope_exit.h"
#include "core/emulator_settings.h"
#include "core/memory.h"
#include "video_core/buffer_cache/buffer_cache.h"
#include "video_core/page_manager.h"
#include "video_core/renderer_vulkan/vk_frame_capture.h"
#include "video_core/renderer_vulkan/vk_instance.h"
#include "video_core/renderer_vulkan/vk_runtime.h"
#include "video_core/renderer_vulkan/vk_scheduler.h"
#include "video_core/renderer_vulkan/vk_wait_diagnostics.h"
#include "video_core/texture_cache/aliasing.h"
#include "video_core/texture_cache/host_compatibility.h"
#include "video_core/texture_cache/texture_cache.h"
#include "video_core/texture_cache/trace_range.h"

#include <vk_mem_alloc.h>
#include <vulkan/vulkan_format_traits.hpp>
#include "video_core/texture_cache/tile_manager.h"
#include "video_core/texture_cache/tile.h"

namespace VideoCore {

static constexpr u64 PageShift = 12;
static constexpr u64 NumFramesBeforeRemoval = 32;

// gow3: GOW3_TC_TRACE=0xlo-0xhi (#109). While a frame capture records, the cache logs its
// decisions ("tc-trace:" lines) for images and requests that intersect this guest range.
static const std::optional<TraceRange> trace_range = [] {
    return ParseTraceRange(std::getenv("GOW3_TC_TRACE"));
}();

bool IsTraced(u64 address, u64 size) {
    return trace_range && trace_range->Contains(address, size) &&
           Vulkan::FrameCapture::IsRecording();
}

static void TraceRegistration(const char* what, ImageId image_id, const Image& image) {
    if (IsTraced(image.info.guest_address, image.info.guest_size)) {
        LOG_INFO(Render_Vulkan, "tc-trace: {} image {} {:#x} {}x{} levels {} is_target {}", what,
                 image_id.index, image.info.guest_address, image.info.size.width,
                 image.info.size.height, image.info.resources.levels, +image.binding.is_target);
    }
}

void LimitTextureSize(ImageInfo& info, ImageViewInfo& view) {
    static const u32 limit = [] {
        const char* value = std::getenv("GOW3_TEXTURE_LIMIT");
        return value ? u32(std::strtoul(value, nullptr, 10)) : 0u;
    }();
    if (!limit || !info.props.is_block || info.type != AmdGpu::ImageType::Color2D ||
        info.resources.layers != 1 || info.guest_samples > 1) {
        return;
    }
    u32 skip = 0;
    while (skip + 1 < info.resources.levels &&
           std::max(info.size.width, info.size.height) >> skip > limit) {
        ++skip;
    }
    if (skip == 0) {
        return;
    }
    // The smaller texture's own layout must be the guest's levels from `skip` on (block formats
    // are micro-tiled or linear: each level is laid out from its own size).
    ImageInfo small = info;
    small.size.width = std::max(info.size.width >> skip, 1u);
    small.size.height = std::max(info.size.height >> skip, 1u);
    small.pitch = std::max(info.pitch >> skip, 1u);
    small.resources.levels = info.resources.levels - skip;
    small.guest_address = info.guest_address + info.mips_layout[skip].offset;
    small.UpdateSize();
    for (u32 m = 0; m < small.resources.levels; ++m) {
        const auto& a = small.mips_layout[m];
        const auto& b = info.mips_layout[m + skip];
        if (a.size != b.size || a.pitch != b.pitch || a.height != b.height ||
            a.offset != b.offset - info.mips_layout[skip].offset) {
            return;
        }
    }
    info = small;
    view.range.base.level = view.range.base.level > skip ? view.range.base.level - skip : 0;
    view.range.extent.levels =
        std::max(1u, std::min(view.range.extent.levels, small.resources.levels - view.range.base.level));
    view.min_lod = view.min_lod > skip * 256 ? view.min_lod - skip * 256 : 0;
}

TextureCache::TextureCache(const Vulkan::Instance& instance_, Vulkan::Scheduler& scheduler_,
                           Vulkan::Runtime& runtime_, AmdGpu::Liverpool* liverpool_,
                           BufferCache& buffer_cache_, PageManager& tracker_)
    : instance{instance_}, scheduler{scheduler_}, runtime{runtime_}, liverpool{liverpool_},
      buffer_cache{buffer_cache_}, tracker{tracker_}, blit_helper{instance, scheduler},
      tile_manager{instance, scheduler, runtime, buffer_cache.GetStreamBuffer()},
      readback_linear_images{EmulatorSettings.IsReadbackLinearImagesEnabled()} {

    std::printf("GPU: deferred image readback %s (64 copies, 64 MiB pending limit)%s\n",
                deferred_readbacks ? "enabled" : "disabled",
                stale_readbacks ? "; CPU reads use the previous frame's copy" : "");

    u32 max_samplers = instance.GetMaxSamplerAllocationCount();
    trigger_gc_samplers = max_samplers * 3 / 4;
    pressure_gc_samplers = max_samplers * 7 / 8;
    critical_gc_samplers = max_samplers * 15 / 16;

    // Set up garbage collection parameters.
    if (!instance.CanReportMemoryUsage()) {
        trigger_gc_memory = 0;
        pressure_gc_memory = DEFAULT_PRESSURE_GC_MEMORY;
        critical_gc_memory = DEFAULT_CRITICAL_GC_MEMORY;
        return;
    }

    const s64 device_local_memory = static_cast<s64>(instance.GetTotalMemoryBudget());
    const s64 min_spacing_expected = device_local_memory - 1_GB;
    const s64 min_spacing_critical = device_local_memory - 512_MB;
    const s64 mem_threshold = std::min<s64>(device_local_memory, TARGET_GC_THRESHOLD);
    const s64 min_vacancy_expected = (6 * mem_threshold) / 10;
    const s64 min_vacancy_critical = (2 * mem_threshold) / 10;
    pressure_gc_memory = static_cast<u64>(
        std::max<u64>(std::min(device_local_memory - min_vacancy_expected, min_spacing_expected),
                      DEFAULT_PRESSURE_GC_MEMORY));
    critical_gc_memory = static_cast<u64>(
        std::max<u64>(std::min(device_local_memory - min_vacancy_critical, min_spacing_critical),
                      DEFAULT_CRITICAL_GC_MEMORY));
    trigger_gc_memory = static_cast<u64>((device_local_memory - mem_threshold) / 2);
}

TextureCache::~TextureCache() {
    if (deferred_readbacks) {
        scheduler.Finish();
        std::scoped_lock lock{readback_mutex};
        RetireReadbacks();
    }
}

template <bool track>
void TextureCache::WatchReadback(VAddr address, u64 size) {
    if (stale_readbacks) {
        tracker.UpdatePageWatchers<track, false>(address, size);
    } else {
        tracker.UpdatePageWatchers<track, true>(address, size);
    }
}

void TextureCache::RetireReadbacks() {
    pending_readbacks.Retire([this](u64 tick) { return scheduler.IsFree(tick); },
        [this](auto& entry) {
            if (entry.valid) {
                entry.payload.Invalidate();
                Core::Memory::Instance()->TryWriteBacking(std::bit_cast<u8*>(entry.address),
                    entry.payload.mapped, entry.size);
                if (entry.watched) WatchReadback<false>(entry.address, entry.size);
                ++readbacks_completed;
            }
            runtime.GetStagingPool().FreeDeferred(entry.payload);
        });
    has_pending_readbacks.store(pending_readbacks.Bytes() != 0, std::memory_order_release);
}

bool TextureCache::ResolveReadbacks(VAddr address, u64 size, bool assume_locks,
                                    ReadbackSource source) {
    if (!deferred_readbacks || !has_pending_readbacks.load(std::memory_order_acquire)) return false;
    {
        std::scoped_lock lock{readback_mutex};
        // Stale mode, byte rule: God of War III writes every frame to the page that holds a
        // 1x1 exposure copy, but not to its bytes. That write need not wait for the GPU: the
        // copy only stops protecting its page and is still published when the GPU is done.
        if (stale_readbacks && source == ReadbackSource::CpuWrite) {
            readbacks_released += pending_readbacks.ReleaseOutside(address, size, 64_KB,
                [this](auto& entry) { WatchReadback<false>(entry.address, entry.size); });
        }
        if (!pending_readbacks.RequiredTick(address, size)) return false;
    }
    const auto resolve = [this, address, size, source] {
        const bool diag = Vulkan::WaitDiagnostics::Enabled();
        std::scoped_lock lock{readback_mutex};
        bool waited = false;
        u64 wait_ns = 0;
        if (diag && (source == ReadbackSource::CpuRead || source == ReadbackSource::CpuWrite)) {
            // Which copied image the CPU touched while its copy was pending.
            for (auto& image : readback_images) {
                if (image.copies && address < image.address + image.Bytes() && image.address < address + size) {
                    ++image.cpu_accesses;
                }
            }
        }
        Gow3Stats::Timer readback_timer{Gow3Stats::t_readback_wait};
        if (const u64 tick = pending_readbacks.RequiredTick(address, size)) {
            ++readbacks_waited;
            waited = !scheduler.IsFree(tick);
            const auto start = diag ? std::chrono::steady_clock::now()
                                    : std::chrono::steady_clock::time_point{};
            scheduler.Wait(tick);
            if (diag) {
                wait_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                              std::chrono::steady_clock::now() - start).count();
            }
            RetireReadbacks();
        }
        if (diag) readback_sources.Record(source, waited, wait_ns, size);
    };
    if (assume_locks) resolve();
    else liverpool->SendCommand<true>(resolve);
    return true;
}

void TextureCache::CancelReadbacks(VAddr address, u64 size) {
    if (!deferred_readbacks) return;
    std::scoped_lock lock{readback_mutex};
    pending_readbacks.Cancel(address, size, [this](auto& entry) {
        if (entry.watched) WatchReadback<false>(entry.address, entry.size);
        ++readbacks_canceled;
    });
}

// gow3 (GOW3_PERF_DIAG): a request PartialHeightViews answered with a taller cached image.
void TextureCache::NotePartialView(const ImageInfo& request, const ImageInfo& used,
                                   BindingType binding) {
    ++partial_views;
    const auto same = [&](const PartialViewStat& s) {
        return s.address == request.guest_address && s.format == request.pixel_format &&
               s.used_format == used.pixel_format && s.used_height == used.size.height &&
               s.binding == binding;
    };
    auto slot = std::ranges::find_if(partial_view_stats, same);
    if (slot == partial_view_stats.end()) {
        slot = std::ranges::min_element(partial_view_stats, {}, &PartialViewStat::count);
        *slot = {request.guest_address, request.pixel_format, used.pixel_format, used.size.width,
                 used.size.height, request.size.height, request.size.height, 0, binding};
    }
    slot->min_height = std::min(slot->min_height, request.size.height);
    slot->max_height = std::max(slot->max_height, request.size.height);
    ++slot->count;
}

// gow3 (GOW3_PERF_DIAG): every 5 s, the images FindImage created most often. Takes `mutex`
// (held by FindImage), so it runs before ProcessDownloadImages takes readback_mutex.
void TextureCache::ReportImageCreates() {
    const auto now = std::chrono::steady_clock::now();
    if (now - create_report < std::chrono::seconds(5)) {
        return;
    }
    create_report = now;
    std::scoped_lock lock{mutex};
    static constexpr const char* bindings[] = {"texture", "storage", "render target",
                                               "depth target", "video out"};
    std::printf("Image creates: %llu in 5 s\n", static_cast<unsigned long long>(images_created));
    std::ranges::sort(create_stats, std::greater{}, &CreateStat::count);
    for (u32 i = 0; i < 8 && create_stats[i].count; ++i) {
        const auto& s = create_stats[i];
        std::printf("  %u x %#llx %ux%u %s pitch %u tile %u as %s%s: %s", s.count,
                    static_cast<unsigned long long>(s.address), s.width, s.height,
                    vk::to_string(s.format).c_str(), s.pitch, s.tile, bindings[u32(s.binding)],
                    s.needs_native ? "" : " (sampled)", s.reason);
        if (s.overlaps) {
            std::printf(" (%u cached; was %#llx %ux%u %s pitch %u tile %u)", s.overlaps,
                        static_cast<unsigned long long>(s.prev_address), s.prev_width,
                        s.prev_height, vk::to_string(s.prev_format).c_str(), s.prev_pitch,
                        s.prev_tile);
        }
        std::printf("\n");
    }
    create_stats = {};
    images_created = 0;
    std::printf("Partial height views: %llu in 5 s\n", static_cast<unsigned long long>(partial_views));
    std::ranges::sort(partial_view_stats, std::greater{}, &PartialViewStat::count);
    for (u32 i = 0; i < 8 && partial_view_stats[i].count; ++i) {
        const auto& s = partial_view_stats[i];
        std::printf("  %u x %#llx %s rows %u-%u as %s, on %ux%u %s\n", s.count,
                    static_cast<unsigned long long>(s.address), vk::to_string(s.format).c_str(),
                    s.min_height, s.max_height, bindings[u32(s.binding)], s.used_width,
                    s.used_height, vk::to_string(s.used_format).c_str());
    }
    partial_view_stats = {};
    partial_views = 0;
}

// gow3: every copy is recorded first and the GPU is waited for once. A wait per image (as
// before) left the GPU mostly idle in God of War III's gameplay, at about 2 FPS.
void TextureCache::ProcessDownloadImages() {
    if (Vulkan::WaitDiagnostics::Enabled()) {
        ReportImageCreates();
    }
    if (deferred_readbacks) {
        // gow3: images are queued for download by the thread that runs this (draw recording),
        // so with none queued no page is protected below and there is nothing to wait for.
        bool any_downloads = true;
        if (!Gow3Toggle::Disabled(Gow3Toggle::EmptyDownloadNoWait)) {
            std::scoped_lock lock{download_images_mutex};
            any_downloads = !download_images.empty();
        }
        // Upload workers must finish reading RAM before these pages become inaccessible.
        if (any_downloads) {
            Gow3Stats::download_waits.fetch_add(1, std::memory_order_relaxed);
            scheduler.WaitHostCopies();
        } else {
            Gow3Stats::download_waits_skipped.fetch_add(1, std::memory_order_relaxed);
        }
        std::scoped_lock readback_lock{readback_mutex};
        RetireReadbacks();
        const bool deep_queue = !Gow3Toggle::Disabled(Gow3Toggle::DeepReadbackQueue);
        // Each pending copy watches its pages, and a page counts its watchers in 8 bits (#101):
        // 192 stays under 255 with room for the images and buffers on the same page.
        pending_readbacks.SetMaxEntries(deep_queue ? 192 : 64);
        std::unique_lock lock{download_images_mutex};
        for (const ImageId image_id : download_images) {
            const auto& image = slot_images[image_id];
            if (False(image.flags & ImageFlagBits::GpuModified)) continue;
            const u64 size = u64{image.info.pitch} * image.info.size.height *
                image.info.size.depth * image.info.resources.layers * (image.info.num_bits / 8);
            if (!pending_readbacks.CanFit(size)) {
                ++readbacks_waited;
                if (deep_queue) {
                    // Only the oldest copies have to be done: the GPU keeps the newer work.
                    while (!pending_readbacks.CanFit(size) && !pending_readbacks.Empty()) {
                        scheduler.Wait(pending_readbacks.OldestTick());
                        RetireReadbacks();
                    }
                } else {
                    scheduler.Finish();
                    RetireReadbacks();
                }
            }
            if (auto copy = RecordImageDownload(image_id)) {
                if (!pending_readbacks.CanFit(copy->size)) {
                    scheduler.Finish();
                    RetireReadbacks();
                    copy->staging.Invalidate();
                    Core::Memory::Instance()->TryWriteBacking(
                        std::bit_cast<u8*>(copy->guest_address), copy->staging.mapped, copy->size);
                    runtime.GetStagingPool().FreeDeferred(copy->staging);
                } else {
                    WatchReadback<true>(copy->guest_address, copy->size);
                    if (Vulkan::WaitDiagnostics::Enabled()) {
                        // Which images go back to RAM each frame (the report lists the busiest).
                        auto* slot = std::ranges::find(readback_images, image.info.guest_address,
                                                       &ReadbackImageStat::address);
                        if (slot == readback_images.end()) {
                            slot = std::ranges::find(readback_images, VAddr{0}, &ReadbackImageStat::address);
                        }
                        if (slot != readback_images.end()) {
                            *slot = {image.info.guest_address, image.info.size.width,
                                     image.info.size.height, image.info.num_bits, slot->copies + 1,
                                     slot->cpu_accesses, image.info.pixel_format};
                        }
                    }
                    pending_readbacks.Push(copy->guest_address, copy->size,
                        scheduler.CurrentTick(), copy->staging);
                    has_pending_readbacks.store(true, std::memory_order_release);
                    ++readbacks_queued;
                    readbacks_peak_bytes = std::max(readbacks_peak_bytes, pending_readbacks.Bytes());
                }
            }
        }
        download_images.clear();
        if (Vulkan::WaitDiagnostics::Enabled()) {
            const auto now = std::chrono::steady_clock::now();
            if (now - readback_report >= std::chrono::seconds(5)) {
                std::printf("Readback profile: queued %llu, completed %llu, demand/budget waits %llu, canceled %llu, pending %.2f MiB, peak %.2f MiB\n",
                    static_cast<unsigned long long>(readbacks_queued),
                    static_cast<unsigned long long>(readbacks_completed),
                    static_cast<unsigned long long>(readbacks_waited),
                    static_cast<unsigned long long>(readbacks_canceled),
                    pending_readbacks.Bytes() / 1048576.0, readbacks_peak_bytes / 1048576.0);
                readbacks_queued = readbacks_completed = readbacks_waited = readbacks_canceled = 0;
                readbacks_peak_bytes = pending_readbacks.Bytes();
                readback_sources.Report(stdout);
                if (stale_readbacks) {
                    std::printf("Readback byte rule: %llu CPU writes went on without waiting\n",
                                static_cast<unsigned long long>(readbacks_released));
                    readbacks_released = 0;
                }
                std::ranges::sort(readback_images, std::greater{}, &ReadbackImageStat::copies);
                for (u32 i = 0; i < 4 && readback_images[i].copies; ++i) {
                    const auto& r = readback_images[i];
                    std::printf("Readback image %#llx: %ux%u, %u bits, %s, %u copies, %u CPU accesses "
                                "while pending\n",
                                static_cast<unsigned long long>(r.address), r.width, r.height, r.bits,
                                vk::to_string(r.format).c_str(), r.copies, r.cpu_accesses);
                }
                readback_images = {};
                readback_report = now;
            }
        }
        return;
    }
    std::unique_lock lk{download_images_mutex};
    boost::container::small_vector<PendingDownload, 16> pending;
    for (const ImageId image_id : download_images) {
        if (auto download = RecordImageDownload(image_id)) {
            pending.push_back(*download);
        }
    }
    download_images.clear();
    if (pending.empty()) {
        return;
    }
    scheduler.Finish();
    for (const PendingDownload& download : pending) {
        download.staging.Invalidate();
        Core::Memory::Instance()->TryWriteBacking(std::bit_cast<u8*>(download.guest_address),
                                                  download.staging.mapped, download.size);
        runtime.GetStagingPool().FreeDeferred(download.staging);
    }
}

std::optional<TextureCache::PendingDownload> TextureCache::RecordImageDownload(ImageId image_id) {
    Image& image = slot_images[image_id];
    if (False(image.flags & ImageFlagBits::GpuModified)) {
        return std::nullopt;
    }
    const auto [download, download_size] = RecordGuestLayoutDownload(image, true);
    return PendingDownload{image.info.guest_address, download_size, download};
}

// gow3: as upstream shadPS4 (TextureCache::DownloadImageMemory, 91e6afa6), every mip goes
// through TileManager::TileImage, which re-tiles tiled images and copies linear ones as they
// are. Written row by row, a tiled image's texels landed at the wrong guest addresses:
// WipEout's 3x1 auto-exposure texture (Thin2DThin, read by the CPU every frame) gave the game
// wrong exposure values and races came out overexposed (#9).
std::pair<Vulkan::StagingBufferRef, u32> TextureCache::RecordGuestLayoutDownload(Image& image,
                                                                                 bool deferred) {
    u32 copy_size = 0;
    boost::container::small_vector<vk::BufferImageCopy, 8> buffer_copies;
    for (u32 mip = 0; mip < image.info.resources.levels; ++mip) {
        const u32 width = std::max(image.info.size.width >> mip, 1u);
        const u32 height = std::max(image.info.size.height >> mip, 1u);
        const u32 depth =
            image.info.props.is_volume ? std::max(image.info.size.depth >> mip, 1u) : 1u;
        const auto [mip_size, mip_pitch, mip_height, mip_offset] = image.info.mips_layout[mip];
        buffer_copies.push_back(vk::BufferImageCopy{
            .bufferOffset = mip_offset,
            .bufferRowLength = mip_pitch,
            .bufferImageHeight = mip_height,
            .imageSubresource{
                .aspectMask = image.aspect_mask & ~vk::ImageAspectFlagBits::eStencil,
                .mipLevel = mip,
                .baseArrayLayer = 0,
                .layerCount = image.info.resources.layers,
            },
            .imageOffset = {0, 0, 0},
            .imageExtent = {mip_pitch ? std::min(mip_pitch, width) : width,
                            mip_height ? std::min(mip_height, height) : height, depth},
        });
        copy_size += mip_size;
    }
    ASSERT(copy_size <= image.info.guest_size);
    // The tiling shader writes the whole guest image range, at a storage buffer offset.
    const bool tiled = image.info.props.is_tiled;
    const auto download = runtime.GetStagingPool().Request(
        tiled ? u32(image.info.guest_size) : copy_size, MemoryType::HostCached,
        tiled ? u32(runtime.GetInstance().StorageMinAlignment()) : 16, deferred);
    tile_manager.TileImage(image, buffer_copies, download.buffer, download.offset);
    return {download, copy_size};
}

void TextureCache::DownloadImageMemory(ImageId image_id, bool sync) {
    Image& image = slot_images[image_id];
    ResolveReadbacks(image.info.guest_address, image.info.guest_size, true,
                     ReadbackSource::ImageDownload);
    if (False(image.flags & ImageFlagBits::GpuModified)) {
        return;
    }
    const auto [download, download_size] = RecordGuestLayoutDownload(image, !sync);
    if (sync) {
        scheduler.Finish();
        download.Invalidate();
        Core::Memory::Instance()->TryWriteBacking(std::bit_cast<u8*>(image.info.guest_address),
                                                  download.mapped, download_size);
    } else {
        scheduler.DeferPriorityOperation(
            [this, device_addr = image.info.guest_address, download, download_size] {
                download.Invalidate();
                Core::Memory::Instance()->TryWriteBacking(std::bit_cast<u8*>(device_addr),
                                                          download.mapped, download_size);
                runtime.GetStagingPool().FreeDeferred(download);
            });
    }
}

void TextureCache::DiagDumpImage(ImageId image_id, const char* tag) {
    Image& image = slot_images[image_id];
    const u32 bytes_per_pixel = image.info.num_bits / 8;
    if (image.info.props.is_depth || image.info.props.is_block || bytes_per_pixel == 0) {
        return;
    }
    const u32 size = image.info.pitch * image.info.size.height * bytes_per_pixel;
    const auto download = runtime.GetStagingPool().Request(size, MemoryType::HostCached, 16);
    const vk::BufferImageCopy copy = {
        .bufferOffset = download.offset,
        .bufferRowLength = image.info.pitch,
        .bufferImageHeight = image.info.size.height,
        .imageSubresource = {vk::ImageAspectFlagBits::eColor, 0, 0, 1},
        .imageOffset = {0, 0, 0},
        .imageExtent = {image.info.size.width, image.info.size.height, 1},
    };
    runtime.DownloadImage(&image, download.buffer, std::span{&copy, 1});
    scheduler.Finish();
    download.Invalidate();
    static int sequence = 0;
    const char* dir = std::getenv("GOW3_DIAG_DIR");
    const char* dir_path = dir && *dir ? dir : "out/diag";
    std::error_code ec;
    std::filesystem::create_directories(dir_path, ec);
    char path[512];
    std::snprintf(path, sizeof(path), "%s/%03d_%s_%llx_%ux%u_p%u_b%u_f%d.raw", dir_path, sequence++, tag,
                  static_cast<unsigned long long>(image.info.guest_address), image.info.size.width,
                  image.info.size.height, image.info.pitch, bytes_per_pixel,
                  static_cast<int>(image.info.pixel_format));
    if (FILE* f = std::fopen(path, "wb")) {
        std::fwrite(download.mapped, 1, size, f);
        std::fclose(f);
        std::printf("Diag: %s\n", path);
    } else {
        std::printf("Diag: cannot write %s\n", path);
    }
}

// gow3: images sharing guest memory (aliases), ported from cuesta4/shadPS4 (eltutz) commit
// 189ca3b6. A write to one is copied into the others before they are read, as on the PS4,
// where they are the same memory.
static bool Covers(const Extent3D& extent, const ImageInfo& info) {
    return extent.width == info.size.width && extent.height == info.size.height &&
           extent.depth == info.size.depth;
}

static bool CanAlias(const Image& lhs, const Image& rhs) {
    return GetAliasCopyExtent(lhs.info, rhs.info) || GetAliasCopyExtent(rhs.info, lhs.info);
}

template <typename Func>
void TextureCache::ForEachAlias(const Image& image, Func&& func) {
    const auto page = page_table.find(image.info.guest_address >> Traits::PageBits);
    if (page == nullptr) {
        return;
    }
    for (const ImageId candidate_id : *page) {
        Image& candidate = slot_images[candidate_id];
        if (&candidate != &image && candidate.info.guest_address == image.info.guest_address &&
            CanAlias(candidate, image)) {
            func(candidate_id, candidate);
        }
    }
}

void TextureCache::SynchronizeAlias(ImageId image_id) {
    Image& dst = slot_images[image_id];
    if (False(dst.flags & ImageFlagBits::Aliased)) {
        return;
    }
    const auto state_it = alias_states.find(dst.info.guest_address);
    if (state_it == alias_states.end()) {
        return;
    }
    AliasState& state = state_it.value();
    if (!IsLiveImage(state.backing, state.backing_uid)) {
        if (!IsLiveImage(state.writer, state.writer_uid)) {
            state.ResetAuthority();
            return;
        }
        state.backing = state.writer, state.backing_uid = state.writer_uid;
        state.writer = {}, state.writer_uid = 0;
    }
    if (state.writer == image_id && state.writer_uid == dst.image_uid) {
        return;
    }
    if (!CommitAliasWriter(state)) {
        state.ResetAuthority();
        return;
    }
    Image& current = slot_images[state.backing];
    const std::optional extent = GetAliasCopyExtent(current.info, dst.info);
    if (state.backing == image_id || current.alias_generation <= dst.alias_generation || !extent) {
        return;
    }
    CopyAlias(state.backing, image_id, *extent);
    dst.alias_generation = current.alias_generation;
    const std::optional reverse = GetAliasCopyExtent(dst.info, current.info);
    if (reverse && Covers(*reverse, current.info) && !Covers(*extent, dst.info)) {
        state.backing = image_id, state.backing_uid = dst.image_uid;
    }
}

bool TextureCache::CommitAliasWriter(AliasState& state) {
    if (!state.writer) {
        return true;
    }
    if (!IsLiveImage(state.writer, state.writer_uid) ||
        !IsLiveImage(state.backing, state.backing_uid)) {
        return false;
    }
    Image& writer = slot_images[state.writer];
    Image& backing = slot_images[state.backing];
    if (state.writer != state.backing && writer.alias_generation > backing.alias_generation) {
        const std::optional extent = GetAliasCopyExtent(writer.info, backing.info);
        if (!extent) {
            return false;
        }
        CopyAlias(state.writer, state.backing, *extent);
        backing.alias_generation = writer.alias_generation;
    }
    state.writer = {}, state.writer_uid = 0;
    return true;
}

void TextureCache::CopyAlias(ImageId src_id, ImageId dst_id, const Extent3D& extent) {
    Image& dst = slot_images[dst_id];
    runtime.CopyAliasImage(&slot_images[src_id], &dst, {extent.width, extent.height, extent.depth});
    dst.flags |= ImageFlagBits::GpuModified;
    dst.flags &= ~ImageFlagBits::Dirty;
}

void TextureCache::PublishAliasWrite(ImageId image_id) {
    Image& image = slot_images[image_id];
    image.alias_generation = ++alias_generation;
    if (False(image.flags & ImageFlagBits::Aliased)) {
        return;
    }
    std::scoped_lock lock{mutex};
    AliasState& state = alias_states[image.info.guest_address];
    if (IsLiveImage(state.backing, state.backing_uid) &&
        !CanAlias(image, slot_images[state.backing])) {
        state.ResetAuthority();
    }
    state.members = std::max(state.members, 2u);
    if (state.writer == image_id && state.writer_uid == image.image_uid) {
        return;
    }
    if (IsLiveImage(state.backing, state.backing_uid)) {
        const ImageInfo& backing = slot_images[state.backing].info;
        const std::optional extent = GetAliasCopyExtent(image.info, backing);
        if (extent && Covers(*extent, backing)) {
            state.backing = image_id, state.backing_uid = image.image_uid;
        } else {
            state.writer = image_id, state.writer_uid = image.image_uid;
        }
    } else {
        state.backing = image_id, state.backing_uid = image.image_uid;
    }
}

void TextureCache::InvalidateAlias(Image& image) {
    image.alias_generation = 0;
    if (True(image.flags & ImageFlagBits::Aliased)) {
        if (const auto it = alias_states.find(image.info.guest_address); it != alias_states.end()) {
            it.value().ResetAuthority();
        }
    }
}

void TextureCache::MarkAsMaybeDirty(ImageId image_id, Image& image) {
    if (image.hash == 0) {
        // Initialize hash
        const u8* addr = std::bit_cast<u8*>(image.info.guest_address);
        image.hash = XXH3_64bits(addr, image.info.guest_size);
    }
    image.flags |= ImageFlagBits::MaybeCpuDirty;
    UntrackImage(image_id);
}

void TextureCache::InvalidateMemory(VAddr addr, size_t size) {
    std::scoped_lock lock{mutex};
    const auto pages_start = PageManager::GetPageAddr(addr);
    const auto pages_end = PageManager::GetNextPageAddr(addr + size - 1);
    ForEachImageInRegion(pages_start, pages_end - pages_start, [&](ImageId image_id, Image& image) {
        const auto image_begin = image.info.guest_address;
        const auto image_end = image.info.guest_address + image.info.guest_size;
        if (image.Overlaps(addr, size)) {
            // Modified region overlaps image, so the image was definitely accessed by this fault.
            // Untrack the image, so that the range is unprotected and the guest can write freely.
            InvalidateAlias(image);
            image.flags |= ImageFlagBits::CpuDirty;
            // gow3: a second fault in one flip means the guest is still writing after the
            // re-upload. WipEout HD's grid intro streams ~42 MB into a bound 45 MB texture array:
            // re-protecting it at every bind cost a fault and a whole re-upload each time (114 in
            // two flips). Such an image stays unprotected until the next flip.
            const u64 flip = Vulkan::FrameCapture::Flips();
            if (image.cpu_dirty_flip == flip &&
                False(image.flags & (ImageFlagBits::GpuModified | ImageFlagBits::Aliased)) &&
                !Gow3Toggle::Disabled(Gow3Toggle::DeferStreamedImageTracking)) {
                image.track_deferred = true;
            }
            image.cpu_dirty_flip = flip;
            UntrackImage(image_id);
        } else if (pages_end < image_end) {
            // This page access may or may not modify the image.
            // We should not mark it as dirty now. If it really was modified
            // it will receive more invalidations on its other pages.
            // Remove tracking from this page only.
            UntrackImageHead(image_id);
        } else if (image_begin < pages_start) {
            // This page access does not modify the image but the page should be untracked.
            // We should not mark this image as dirty now. If it really was modified
            // it will receive more invalidations on its other pages.
            UntrackImageTail(image_id);
        } else {
            // Image begins and ends on this page so it can not receive any more invalidations.
            // We will check it's hash later to see if it really was modified.
            MarkAsMaybeDirty(image_id, image);
        }
    });
}

void TextureCache::NoteBackingWrite(VAddr address, u64 size) {
    std::scoped_lock lock{backing_writes_mutex};
    backing_writes.emplace_back(address, size);
    has_backing_writes.store(true, std::memory_order_release);
}

void TextureCache::NoteGuestFree(VAddr address, u64 size) {
    if (size == 0) {
        return;
    }
    std::scoped_lock lock{guest_frees_mutex};
    guest_frees.push_back({address, size, Image::LastUid()});
    has_guest_frees.store(true, std::memory_order_release);
}

void TextureCache::ApplyGuestFrees() {
    if (!has_guest_frees.load(std::memory_order_acquire)) {
        return;
    }
    std::vector<GuestFree> frees;
    {
        std::scoped_lock lock{guest_frees_mutex};
        frees.swap(guest_frees);
        has_guest_frees.store(false, std::memory_order_release);
    }
    ImageIds doomed;
    for (const GuestFree& free : frees) {
        const VAddr end = free.address + free.size;
        ForEachImageInRegion(free.address, free.size, [&](ImageId image_id, Image& image) {
            // Only images wholly inside the block: one reaching past it is another block's (or
            // an alias over several). Newer ones were made from what the game put there since.
            if (image.info.guest_address < free.address ||
                image.info.guest_address + image.info.guest_size > end ||
                image.image_uid > free.last_uid) {
                return;
            }
            doomed.push_back(image_id);
        });
    }
    for (const ImageId image_id : doomed) {
        Image& image = slot_images[image_id];
        // Listed twice (a block freed, given out again and freed within one tick): freed already.
        if (False(image.flags & ImageFlagBits::Registered)) {
            continue;
        }
        // The memory is the game's to reuse: a pending write-back of the old picture would land
        // over the block's next contents. Drop it instead of resolving it (FreeImage would).
        CancelReadbacks(image.info.guest_address, image.info.guest_size);
        for (const auto& backing : image.backing_images) {
            guest_free_bytes += backing.image.size_bytes;
        }
        ++guest_free_images;
        FreeImage(image_id);
    }
    if (Gow3Stats::enabled && !doomed.empty()) {
        static auto last = std::chrono::steady_clock::now();
        const auto now = std::chrono::steady_clock::now();
        if (now - last >= std::chrono::seconds(5)) {
            last = now;
            std::printf("Texture cache: %llu images (%llu MiB) over freed game heap released\n",
                        (unsigned long long)guest_free_images,
                        (unsigned long long)(guest_free_bytes >> 20));
            guest_free_images = guest_free_bytes = 0;
        }
    }
}

void TextureCache::ApplyBackingWrites() {
    if (!has_backing_writes.load(std::memory_order_acquire)) {
        return;
    }
    std::vector<std::pair<VAddr, u64>> writes;
    {
        std::scoped_lock lock{backing_writes_mutex};
        writes.swap(backing_writes);
        has_backing_writes.store(false, std::memory_order_release);
    }
    // God of War III streams textures with GPU copies through large storage images over the
    // texture pool; their readbacks put the new texels in memory without a fault. Textures
    // there kept the old contents (yellow ground #138, missing textures #194) until a restart.
    for (const auto& [address, size] : writes) {
        ForEachImageInRegion(address, size, [&](ImageId image_id, Image& image) {
            // Images sharing memory with a GPU writer are synchronized by SynchronizeAlias.
            if (True(image.flags & (ImageFlagBits::GpuModified | ImageFlagBits::Aliased))) {
                return;
            }
            image.flags |= ImageFlagBits::CpuDirty;
            UntrackImage(image_id);
        });
    }
}

// gow3: the colour a dword fill gives a 32-bit colour image, or nothing for other formats.
static std::optional<vk::ClearColorValue> FillColor(vk::Format format, u32 value) {
    const auto unorm = [&](u32 byte) { return float((value >> (byte * 8)) & 0xff) / 255.0f; };
    const auto srgb = [&](u32 byte) {
        const float c = unorm(byte);
        return c <= 0.04045f ? c / 12.92f : std::pow((c + 0.055f) / 1.055f, 2.4f);
    };
    switch (format) {
    case vk::Format::eR8G8B8A8Unorm:
    case vk::Format::eA8B8G8R8UnormPack32:
        return vk::ClearColorValue{std::array{unorm(0), unorm(1), unorm(2), unorm(3)}};
    case vk::Format::eR8G8B8A8Srgb:
    case vk::Format::eA8B8G8R8SrgbPack32:
        return vk::ClearColorValue{std::array{srgb(0), srgb(1), srgb(2), unorm(3)}};
    case vk::Format::eB8G8R8A8Unorm:
        return vk::ClearColorValue{std::array{unorm(2), unorm(1), unorm(0), unorm(3)}};
    case vk::Format::eB8G8R8A8Srgb:
        return vk::ClearColorValue{std::array{srgb(2), srgb(1), srgb(0), unorm(3)}};
    case vk::Format::eR32Uint:
        return vk::ClearColorValue{}.setUint32({value, 0, 0, 0});
    case vk::Format::eR32Sint:
        return vk::ClearColorValue{}.setInt32({s32(value), 0, 0, 0});
    case vk::Format::eR32Sfloat:
        return vk::ClearColorValue{std::array{std::bit_cast<float>(value), 0.0f, 0.0f, 0.0f}};
    default:
        return std::nullopt;
    }
}

void TextureCache::InvalidateMemoryFromGPU(VAddr address, size_t max_size,
                                           std::optional<u32> fill) {
    // Partial buffer writes still need the image's untouched bytes in guest memory.
    ResolveReadbacks(address, max_size, true, ReadbackSource::GpuPartialWrite);
    struct FillClear {
        ImageId image_id;
        vk::ClearColorValue color;
        u32 layers;
    };
    boost::container::small_vector<FillClear, 2> clears;
    {
        std::scoped_lock lock{mutex};
        ForEachImageInRegion(address, max_size, [&](ImageId image_id, Image& image) {
            // Only consider images that match base address.
            // TODO: Maybe also consider subresources
            if (image.info.guest_address != address) {
                return;
            }
            // gow3: WipEout clears its VR eyes every frame with the Gnmx dword fill (a compute
            // shader writing the eye's layer as a buffer). As a GPU write the 2-layer eye was
            // uploaded again from guest memory, both eyes every frame: ~94 MiB each at 3400x3468,
            // 11 GB/s. Whole layers of a plain 32-bit colour image are cleared in place instead.
            const auto& info = image.info;
            const u64 layer_size = info.resources.layers ? info.mips_layout[0].size /
                                                               info.resources.layers
                                                         : 0;
            if (fill && info.resources.levels == 1 && info.num_samples == 1 &&
                !info.props.is_depth && info.num_bits == 32 && layer_size != 0 &&
                max_size % layer_size == 0 && max_size / layer_size <= info.resources.layers &&
                False(image.flags & ImageFlagBits::Dirty)) {
                if (const auto color = FillColor(info.pixel_format, *fill)) {
                    clears.push_back({image_id, *color, u32(max_size / layer_size)});
                    return;
                }
            }
            // Ensure image is reuploaded when accessed again.
            InvalidateAlias(image);
            image.flags |= ImageFlagBits::GpuDirty;
        });
    }
    for (const FillClear& clear : clears) {
        Image& image = slot_images[clear.image_id];
        scheduler.EndRendering();
        const VideoCore::SubresourceRange range{.base = {0, 0}, .extent = {1, clear.layers}};
        if (runtime.Transit(&image, vk::ImageLayout::eTransferDstOptimal,
                            vk::PipelineStageFlagBits2::eClear,
                            vk::AccessFlagBits2::eTransferWrite, range)) {
            runtime.FlushBarriers();
        }
        scheduler.Record([handle = image.GetImage(), color = clear.color,
                          layers = clear.layers](vk::CommandBuffer cmdbuf) {
            cmdbuf.clearColorImage(handle, vk::ImageLayout::eTransferDstOptimal, color,
                                   vk::ImageSubresourceRange{vk::ImageAspectFlagBits::eColor, 0,
                                                             1, 0, layers});
        });
        image.flags |= ImageFlagBits::GpuModified;
        PublishAliasWrite(clear.image_id);
    }
}

void TextureCache::UnmapMemory(VAddr cpu_addr, size_t size) {
    CancelReadbacks(cpu_addr, size);
    std::scoped_lock lk{mutex};

    ImageIds deleted_images;
    ForEachImageInRegion(cpu_addr, size, [&](ImageId id, Image&) { deleted_images.push_back(id); });
    for (const ImageId id : deleted_images) {
        // TODO: Download image data back to host.
        FreeImage(id);
    }
}

ImageId TextureCache::ResolveDepthOverlap(const ImageInfo& requested_info, BindingType binding,
                                          ImageId cache_image_id) {
    auto& cache_image = slot_images[cache_image_id];

    if (!cache_image.info.props.is_depth && !requested_info.props.is_depth) {
        return {};
    }

    const bool stencil_match =
        requested_info.props.has_stencil == cache_image.info.props.has_stencil;
    const bool bpp_match = requested_info.num_bits == cache_image.info.num_bits;

    // If an image in the cache has less slices we need to expand it
    bool recreate = cache_image.info.resources < requested_info.resources;

    switch (binding) {
    case BindingType::Texture:
        // The guest requires a depth sampled texture, but cache can offer only Rxf. Need to
        // recreate the image.
        recreate |= requested_info.props.is_depth && !cache_image.info.props.is_depth;
        break;
    case BindingType::Storage:
        // If the guest is going to use previously created depth as storage, the image needs to be
        // recreated. (TODO: Probably a case with linear rgba8 aliasing is legit)
        recreate |= cache_image.info.props.is_depth;
        break;
    case BindingType::RenderTarget:
        // Render target can have only Rxf format. If the cache contains only Dx[S8] we need to
        // re-create the image.
        ASSERT(!requested_info.props.is_depth);
        recreate |= cache_image.info.props.is_depth;
        break;
    case BindingType::DepthTarget:
        // The guest has requested previously allocated texture to be bound as a depth target.
        // In this case we need to convert Rx float to a Dx[S8] as requested
        recreate |= !cache_image.info.props.is_depth;

        // The guest is trying to bind a depth target and cache has it. Need to be sure that aspects
        // and bpp match
        recreate |= cache_image.info.props.is_depth && !(stencil_match && bpp_match);
        break;
    default:
        break;
    }

    if (recreate) {
        auto new_info = requested_info;
        new_info.resources = std::max(requested_info.resources, cache_image.info.resources);
        new_info.UpdateSize();
        const auto new_image_id = slot_images.insert(instance, runtime, slot_image_views, new_info);
        RegisterImage(new_image_id);

        // Inherit image usage
        auto& new_image = slot_images[new_image_id];
        new_image.usage = cache_image.usage;
        new_image.flags &= ~ImageFlagBits::Dirty;
        // When creating a depth buffer through overlap resolution don't clear it on first use.
        new_image.info.meta_info.htile_clear_mask = 0;
        runtime.CopyColorAndDepth(&cache_image, &new_image);

        // Free the cache image.
        FreeImage(cache_image_id);
        return new_image_id;
    }

    // Will be handled by view
    return cache_image_id;
}

std::tuple<ImageId, int, int> TextureCache::ResolveOverlap(const ImageInfo& image_info,
                                                           BindingType binding,
                                                           ImageId cache_image_id,
                                                           ImageId merged_image_id,
                                                           bool native_reads) {
    auto& cache_image = slot_images[cache_image_id];
    const bool safe_to_delete =
        scheduler.CurrentTick() - cache_image.tick_accessed_last > NumFramesBeforeRemoval;

    // gow3 (GOW3_TC_TRACE): which branch decided, logged before it acts on the images.
    const bool traced =
        trace_range && (IsTraced(image_info.guest_address, image_info.guest_size) ||
                        IsTraced(cache_image.info.guest_address, cache_image.info.guest_size));
    const auto trace = [&](const char* branch) {
        if (traced) {
            LOG_INFO(Render_Vulkan, "tc-trace: resolve {} cache {} merged {}", branch,
                     cache_image_id.index, merged_image_id.index);
        }
    };

    // Equal address
    if (image_info.guest_address == cache_image.info.guest_address) {
        const u32 lhs_block_size = image_info.num_bits * image_info.guest_samples;
        const u32 rhs_block_size = cache_image.info.num_bits * cache_image.info.guest_samples;
        // gow3: the top rows of a cached image with the same layout. God of War III reads its
        // frame buffers as R8G8B8A8Uint with a height that changes every frame during Rage of
        // Sparta and weapon effects; as a "pool allocation" below, each read created and uploaded
        // a new ~8 MB image (FPS 120 -> 40).
        // - Only an integer view of another format: same-format requests here are real pool
        //   reuse (with them, normalized sampling read the wrong rows and blew out exposure).
        // - Only for shaders that read with integer coordinates (ImageResource::needs_native):
        //   normalized sampling of the taller image would read and clamp at the wrong rows.
        // - Known limit: the view keeps the cached size. A size query sees it, and accesses past
        //   the requested extent but inside the cached one reach the frame buffer instead of
        //   being dropped (robustImageAccess2 bounds by the taller image).
        const auto& a = image_info;
        const auto& b = cache_image.info;
        const auto is_integer = [](vk::Format format) {
            const std::string_view numeric = vk::componentNumericFormat(format, 0);
            return numeric == "UINT" || numeric == "SINT";
        };
        // Launcher: Performance, "Fast screen effects" (GOW3_PARTIAL_HEIGHT_VIEWS=0 turns it off).
        static const bool partial_views_enabled = [] {
            const char* value = std::getenv("GOW3_PARTIAL_HEIGHT_VIEWS");
            return !value || value[0] != '0';
        }();
        if (partial_views_enabled && !Gow3Toggle::Disabled(Gow3Toggle::PartialHeightViews) &&
            (binding == BindingType::Texture || binding == BindingType::Storage) && native_reads &&
            a.pixel_format != b.pixel_format && is_integer(a.pixel_format) &&
            lhs_block_size == rhs_block_size && a.pitch == b.pitch && a.tile_mode == b.tile_mode &&
            a.type == b.type && a.size.width <= b.size.width && a.size.height < b.size.height &&
            a.size.depth == 1 && b.size.depth == 1 && a.resources.levels == 1 &&
            a.resources.layers == 1 && b.resources.levels == 1 && b.resources.layers == 1 &&
            !a.props.is_block && !b.props.is_block && !a.props.is_depth && !b.props.is_depth &&
            IsVulkanFormatCompatible(b.pixel_format, a.pixel_format)) {
            // With partial images left from before at this address, FindImage's later iterations
            // compare the merged image against the taller ones, so the loop ends on the full
            // image (a taller non-integer image falls to the pool path and keeps the merged one).
            // Counted only on the request's own comparison (a is the merged image afterwards).
            if (Vulkan::WaitDiagnostics::Enabled() && !merged_image_id) {
                NotePartialView(a, b, binding);
            }
            trace("partial-view");
            return {cache_image_id, -1, -1};
        }
        if (image_info.BlockDim() != cache_image.info.BlockDim() ||
            lhs_block_size != rhs_block_size) {
            // Very likely this kind of overlap is caused by allocation from a pool.
            trace("pool-realloc");
            if (safe_to_delete) {
                FreeImage(cache_image_id);
            }
            return {merged_image_id, -1, -1};
        }

        if (const auto depth_image_id = ResolveDepthOverlap(image_info, binding, cache_image_id)) {
            trace("depth");
            return {depth_image_id, -1, -1};
        }

        // Compressed view of uncompressed image with same block size.
        if (image_info.props.is_block && !cache_image.info.props.is_block) {
            trace("block-view");
            return {ExpandImage(image_info, cache_image_id), -1, -1};
        }

        if (image_info.guest_size == cache_image.info.guest_size &&
            (image_info.type == AmdGpu::ImageType::Color3D ||
             cache_image.info.type == AmdGpu::ImageType::Color3D)) {
            trace("3d-expand");
            return {ExpandImage(image_info, cache_image_id), -1, -1};
        }

        const bool pow2_padding_only =
            image_info.props.is_pow2 != cache_image.info.props.is_pow2 &&
            image_info.tile_mode == cache_image.info.tile_mode &&
            image_info.size == cache_image.info.size &&
            image_info.pitch == cache_image.info.pitch && image_info.resources.levels == 1 &&
            cache_image.info.resources.levels == 1 && image_info.resources.layers == 1 &&
            cache_image.info.resources.layers == 1;

        // Size and resources are less than or equal, use image view.
        if (image_info.pixel_format != cache_image.info.pixel_format ||
            image_info.guest_size <= cache_image.info.guest_size || pow2_padding_only) {
            auto result_id = merged_image_id ? merged_image_id : cache_image_id;
            const auto& result_image = slot_images[result_id];
            const bool is_compatible =
                IsVulkanFormatCompatible(result_image.info.pixel_format, image_info.pixel_format);
            trace("view");
            return {is_compatible ? result_id : ImageId{}, -1, -1};
        }

        // Size and resources are greater, expand the image.
        if (image_info.type == cache_image.info.type &&
            image_info.resources > cache_image.info.resources) {
            trace("expand");
            return {ExpandImage(image_info, cache_image_id), -1, -1};
        }

        // Size is greater but resources are not, because the tiling mode is different.
        // Likely the address is reused for a image with a different tiling mode.
        if (image_info.tile_mode != cache_image.info.tile_mode) {
            trace("tile-realloc");
            if (safe_to_delete) {
                FreeImage(cache_image_id);
            }
            return {merged_image_id, -1, -1};
        }

        // gow3: same image, bigger guest footprint (seen in WipEout Pro mode after a frame-buffer
        // reallocation: dimensions, format, pitch and tile mode match, only the guest size grew).
        // Treat it the same as the tiling-mode mismatch above: free the cached image when safe
        // and let the caller allocate a fresh one at the new size.
        if (image_info.type == cache_image.info.type &&
            image_info.pixel_format == cache_image.info.pixel_format &&
            image_info.size == cache_image.info.size &&
            image_info.resources == cache_image.info.resources &&
            image_info.pitch == cache_image.info.pitch) {
            trace("grown");
            if (safe_to_delete) {
                FreeImage(cache_image_id);
            }
            return {merged_image_id, -1, -1};
        }

        // Enhanced debug logging for unreachable case
        // Calculate expected size based on format and dimensions
        u64 expected_size =
            (static_cast<u64>(image_info.size.width) * static_cast<u64>(image_info.size.height) *
             static_cast<u64>(image_info.size.depth) * static_cast<u64>(image_info.num_bits) / 8);
        LOG_ERROR(Render_Vulkan,
                  "Unresolvable image overlap with equal memory address:\n"
                  "=== OLD IMAGE (cached) ===\n"
                  "  Address:        {:#x}\n"
                  "  Size:           {:#x} bytes\n"
                  "  Format:         {}\n"
                  "  Type:           {}\n"
                  "  Width:          {}\n"
                  "  Height:         {}\n"
                  "  Depth:          {}\n"
                  "  Pitch:          {}\n"
                  "  Mip levels:     {}\n"
                  "  Array layers:   {}\n"
                  "  Samples:        {}\n"
                  "  Tile mode:      {:#x}\n"
                  "  Block size:     {} bits\n"
                  "  Is block-comp:  {}\n"
                  "  Guest size:     {:#x}\n"
                  "  Last accessed:  tick {}\n"
                  "  Safe to delete: {}\n"
                  "  isPow2:         {}\n"
                  "  Alt tile:       {}\n"
                  "\n"
                  "=== NEW IMAGE (requested) ===\n"
                  "  Address:        {:#x}\n"
                  "  Size:           {:#x} bytes\n"
                  "  Format:         {}\n"
                  "  Type:           {}\n"
                  "  Width:          {}\n"
                  "  Height:         {}\n"
                  "  Depth:          {}\n"
                  "  Pitch:          {}\n"
                  "  Mip levels:     {}\n"
                  "  Array layers:   {}\n"
                  "  Samples:        {}\n"
                  "  Tile mode:      {:#x}\n"
                  "  Block size:     {} bits\n"
                  "  Is block-comp:  {}\n"
                  "  Guest size:     {:#x}\n"
                  "  isPow2:         {}\n"
                  "  Alt tile:       {}\n"
                  "\n"
                  "=== COMPARISON ===\n"
                  "  Same format:           {}\n"
                  "  Same type:             {}\n"
                  "  Same tile mode:        {}\n"
                  "  Same block size:       {}\n"
                  "  Same BlockDim:         {}\n"
                  "  Same pitch:            {}\n"
                  "  Same pow2:             {}\n"
                  "  Same alt tile:         {}\n"
                  "  Old resources <= new:  {} (old: {}, new: {})\n"
                  "  Old size <= new size:  {}\n"
                  "  Expected size (calc):  {} bytes\n"
                  "  Size ratio (new/expected): {:.2f}x\n"
                  "  Size ratio (new/old):  {:.2f}x\n"
                  "  Old vs expected diff:  {} bytes ({:+.2f}%)\n"
                  "  New vs expected diff:  {} bytes ({:+.2f}%)\n"
                  "  Merged image ID:       {}\n"
                  "  Binding type:          {}\n"
                  "  Current tick:          {}\n"
                  "  Age (ticks since last access): {}",

                  // Old image details
                  cache_image.info.guest_address, cache_image.info.guest_size,
                  vk::to_string(cache_image.info.pixel_format),
                  static_cast<int>(cache_image.info.type), cache_image.info.size.width,
                  cache_image.info.size.height, cache_image.info.size.depth, cache_image.info.pitch,
                  cache_image.info.resources.levels, cache_image.info.resources.layers,
                  cache_image.info.num_samples, static_cast<u32>(cache_image.info.tile_mode),
                  cache_image.info.num_bits, +cache_image.info.props.is_block,
                  cache_image.info.guest_size, cache_image.tick_accessed_last, safe_to_delete,
                  bool(cache_image.info.props.is_pow2), cache_image.info.alt_tile,

                  // New image details
                  image_info.guest_address, image_info.guest_size,
                  vk::to_string(image_info.pixel_format), static_cast<int>(image_info.type),
                  image_info.size.width, image_info.size.height, image_info.size.depth,
                  image_info.pitch, image_info.resources.levels, image_info.resources.layers,
                  image_info.num_samples, static_cast<u32>(image_info.tile_mode),
                  image_info.num_bits, image_info.props.is_block, image_info.guest_size,
                  bool(image_info.props.is_pow2), image_info.alt_tile,

                  // Comparison
                  (image_info.pixel_format == cache_image.info.pixel_format),
                  (image_info.type == cache_image.info.type),
                  (image_info.tile_mode == cache_image.info.tile_mode),
                  (image_info.num_bits == cache_image.info.num_bits),
                  (image_info.BlockDim() == cache_image.info.BlockDim()),
                  (image_info.pitch == cache_image.info.pitch),
                  (image_info.props.is_pow2 == cache_image.info.props.is_pow2),
                  (image_info.alt_tile == cache_image.info.alt_tile),
                  (cache_image.info.resources <= image_info.resources),
                  cache_image.info.resources.levels, image_info.resources.levels,
                  (cache_image.info.guest_size <= image_info.guest_size), expected_size,

                  // Size ratios
                  static_cast<double>(image_info.guest_size) / expected_size,
                  static_cast<double>(image_info.guest_size) / cache_image.info.guest_size,

                  // Difference between actual and expected sizes with percentages
                  static_cast<s64>(cache_image.info.guest_size) - static_cast<s64>(expected_size),
                  (static_cast<double>(cache_image.info.guest_size) / expected_size - 1.0) * 100.0,

                  static_cast<s64>(image_info.guest_size) - static_cast<s64>(expected_size),
                  (static_cast<double>(image_info.guest_size) / expected_size - 1.0) * 100.0,

                  merged_image_id.index, static_cast<int>(binding), scheduler.CurrentTick(),
                  scheduler.CurrentTick() - cache_image.tick_accessed_last);

        UNREACHABLE_MSG("Encountered unresolvable image overlap with equal memory address.");
    }

    // Right overlap, the image requested is a possible subresource of the image from cache.
    if (image_info.guest_address > cache_image.info.guest_address) {
        if (auto mip = image_info.MipOf(cache_image.info); mip >= 0) {
            if (auto slice = image_info.SliceOf(cache_image.info, mip); slice >= 0) {
                trace("right:mip");
                return {cache_image_id, mip, slice};
            }
        }

        // Image isn't a subresource but a chance overlap.
        trace("right:chance");
        if (safe_to_delete) {
            FreeImage(cache_image_id);
        }

        return {{}, -1, -1};
    } else {
        // Left overlap, the image from cache is a possible subresource of the image requested
        if (auto mip = cache_image.info.MipOf(image_info); mip >= 0) {
            if (auto slice = cache_image.info.SliceOf(image_info, mip); slice >= 0) {
                // We have a larger image created and a separate one, representing a subres of it
                // bound as render target. In this case we need to rebind render target.
                if (cache_image.binding.is_target) {
                    trace("left:rebind");
                    cache_image.binding.needs_rebind = 1u;
                    if (merged_image_id) {
                        GetImage(merged_image_id).binding.is_target = 1u;
                    }

                    FreeImage(cache_image_id);
                    return {merged_image_id, -1, -1};
                }

                // We need to have a larger, already allocated image to copy this one into
                if (merged_image_id) {
                    trace("left:copymip");
                    auto& merged_image = slot_images[merged_image_id];
                    if (cache_image.stale_levels != 0) {
                        RefreshImage(cache_image); // gow3: all its levels are copied
                    }
                    runtime.CopyMip(&cache_image, &merged_image, mip, slice);
                    FreeImage(cache_image_id);
                    return {merged_image_id, -1, -1};
                }
                trace("left:no-merged");
                return {merged_image_id, -1, -1};
            }
        }
        trace("left:not-subresource");
    }

    return {merged_image_id, -1, -1};
}

ImageId TextureCache::ExpandImage(const ImageInfo& info, ImageId image_id) {
    auto& image = slot_images[image_id];
    if (image.CanGrowMipLevels(info)) {
        ResolveReadbacks(info.guest_address, info.guest_size, true, ReadbackSource::ImageRefresh);
        RefreshImage(image);
        const u32 first_mip = image.info.resources.levels;
        const VAddr old_end = image.guest_end;
        total_used_memory += Common::AlignUp(info.guest_size, 1024) -
                             Common::AlignUp(image.info.guest_size, 1024);
        image.info = info;
        image.guest_end = info.guest_address + info.guest_size;
        image.mip_hashes.resize(info.resources.levels);
        ++registry_generation;
        // Only register and protect the newly declared guest range, never the reserved capacity.
        const u64 first_page = ((old_end - 1) >> Traits::PageBits) + 1;
        const u64 last_page = (image.guest_end - 1) >> Traits::PageBits;
        for (u64 page = first_page; page <= last_page; ++page) {
            page_table[page].push_back(image_id);
        }
        image.flags |= ImageFlagBits::CpuDirty;
        TrackImage(image_id);
        RefreshImage(image, first_mip);
        if (image.binding.is_bound || image.binding.is_target) {
            image.binding.needs_rebind = 1;
        }
        return image_id;
    }
    // WipEout builds a mip chain one level at a time. Reserve host capacity on the first
    // expansion, keeping guest sizes, views and uploads limited to the declared levels.
    const u32 host_mips = info.type == AmdGpu::ImageType::Color2D &&
                                 !info.props.is_depth && !info.props.is_block &&
                                 info.resources.layers == 1 && info.num_samples == 1 &&
                                 info.guest_samples == 1 && info.size.depth == 1
                             ? std::bit_width(std::max(info.size.width, info.size.height)) : 0;
    const auto new_image_id = slot_images.insert(instance, runtime, slot_image_views, info, host_mips);
    RegisterImage(new_image_id);

    auto& src_image = slot_images[image_id];
    auto& new_image = slot_images[new_image_id];

    RefreshImage(new_image);
    if (src_image.stale_levels != 0) {
        RefreshImage(src_image); // gow3: all its levels are copied
    }
    runtime.CopyImage(&src_image, &new_image);

    if (src_image.binding.is_bound || src_image.binding.is_target) {
        src_image.binding.needs_rebind = 1u;
    }

    if (IsTraced(info.guest_address, info.guest_size)) {
        LOG_INFO(Render_Vulkan, "tc-trace: expand {} -> {} levels {} -> {}", image_id.index,
                 new_image_id.index, src_image.info.resources.levels, info.resources.levels);
    }

    FreeImage(image_id);
    TrackImage(new_image_id);
    return new_image_id;
}

ImageId TextureCache::FindImage(ImageDesc& desc, bool exact_fmt) {
    const auto& info = desc.info;
    ASSERT(info.guest_address != 0);

    std::scoped_lock lock{mutex};

    // gow3 (GOW3_TC_TRACE): the request and every decision below for it.
    const bool traced = IsTraced(info.guest_address, info.guest_size);
    if (traced) {
        LOG_INFO(Render_Vulkan,
                 "tc-trace: find binding {} {:#x} size {:#x} {}x{} {} levels {} pitch {} tile {} "
                 "exact_fmt {}",
                 static_cast<int>(desc.type), info.guest_address, info.guest_size,
                 info.size.width, info.size.height, vk::to_string(info.pixel_format),
                 info.resources.levels, info.pitch, static_cast<u32>(info.tile_mode), exact_fmt);
    }

    u64 key_hash = info.guest_address ^ info.guest_size << 17 ^ u64(info.pixel_format) << 40 ^
                   u64(info.size.width) << 24 ^ info.size.height ^ u64(desc.type) << 58 ^
                   u64(exact_fmt) << 63 ^ u64(desc.needs_native) << 62;
    key_hash = (key_hash ^ key_hash >> 33) * 0xFF51AFD7ED558CCDull;
    key_hash = (key_hash ^ key_hash >> 33) * 0xC4CEB9FE1A85EC53ull;
    key_hash ^= key_hash >> 33;
    auto& cached = find_image_cache[key_hash % find_image_cache.size()];
    // gow3 (#109): levels found before the image they belong to are merged into it once it
    // exists (after the overlap loop); left out, a level image stayed next to its chain. On the
    // Steam Deck this alone restored WipEout's sun glare. GOW3_MIP_TARGET_MERGE=0 turns it off.
    static const bool mip_target_merge = [] {
        const char* value = std::getenv("GOW3_MIP_TARGET_MERGE");
        return !value || value[0] != '0';
    }();
    // An exact match stays valid while that image is registered with the same description;
    // resolved overlaps (views into other images) only until any image registration changes.
    const auto still_exact = [&] {
        if (cached.view_mip >= 0 || cached.view_slice >= 0 || !cached.image_id) {
            return false;
        }
        const Image& image = slot_images[cached.image_id];
        return True(image.flags & ImageFlagBits::Registered) &&
               image.info.guest_address == info.guest_address &&
               image.info.guest_size == info.guest_size && image.info.size == info.size &&
               image.info.pixel_format == info.pixel_format;
    };
    if ((cached.generation == registry_generation.load(std::memory_order_relaxed) || still_exact()) &&
        cached.address == info.guest_address &&
        cached.size == info.guest_size && cached.extent == info.size &&
        cached.format == info.pixel_format && cached.type == info.type &&
        cached.exact_fmt == exact_fmt && cached.binding == desc.type &&
        cached.needs_native == desc.needs_native && cached.levels == info.resources.levels && cached.layers == info.resources.layers &&
        !Gow3Toggle::Disabled(Gow3Toggle::FindImageCache)) {
        Image& image = slot_images[cached.image_id];
        image.tick_accessed_last = scheduler.CurrentTick();
        TouchImage(image);
        if (cached.view_mip > 0) {
            desc.view_info.range.base.level = cached.view_mip;
        }
        if (cached.view_slice > 0) {
            desc.view_info.range.base.layer = cached.view_slice;
        }
        if (traced) {
            LOG_INFO(Render_Vulkan, "tc-trace: find memo hit image {} mip {}",
                     cached.image_id.index, cached.view_mip);
        }
        return cached.image_id;
    }

    ImageIds image_ids;
    ForEachImageInRegion(info.guest_address, info.guest_size,
                         [&](ImageId image_id, Image& image) { image_ids.push_back(image_id); });

    ImageId image_id{};

    // Check for a perfect match first
    for (const auto& cache_id : image_ids) {
        auto& cache_image = slot_images[cache_id];
        if (cache_image.info.guest_address != info.guest_address) {
            continue;
        }
        if (cache_image.info.guest_size != info.guest_size) {
            continue;
        }
        if (cache_image.info.size != info.size) {
            continue;
        }
        if (!IsVulkanFormatCompatible(cache_image.info.pixel_format, info.pixel_format) ||
            (cache_image.info.type != info.type && info.size != Extent3D{1, 1, 1})) {
            continue;
        }
        if (exact_fmt && info.pixel_format != cache_image.info.pixel_format) {
            continue;
        }
        image_id = cache_id;
    }
    if (traced) {
        LOG_INFO(Render_Vulkan, "tc-trace: find perfect match {}",
                 image_id ? fmt::format("image {}", image_id.index) : "none");
        for (const auto cache_id : image_ids) {
            const auto& candidate = slot_images[cache_id].info;
            LOG_INFO(Render_Vulkan, "tc-trace: find candidate {} {:#x} {}x{} levels {} size {:#x}",
                     cache_id.index, candidate.guest_address, candidate.size.width,
                     candidate.size.height, candidate.resources.levels, candidate.guest_size);
        }
    }

    // gow3 (GOW3_PERF_DIAG): what was cached here, read before overlap resolution may free it.
    const bool diag = Vulkan::WaitDiagnostics::Enabled();
    CreateStat created{info.guest_address, info.size.width, info.size.height, 1, info.pixel_format,
                       desc.type, image_ids.empty() ? "nothing cached" : "overlap unresolved"};
    if (diag && !image_id && !image_ids.empty()) {
        const auto same = std::ranges::find_if(image_ids, [&](ImageId id) {
            return slot_images[id].info.guest_address == info.guest_address;
        });
        const auto& prev = slot_images[same != image_ids.end() ? *same : image_ids.front()].info;
        created.prev_address = prev.guest_address;
        created.prev_width = prev.size.width;
        created.prev_height = prev.size.height;
        created.prev_format = prev.pixel_format;
        created.overlaps = static_cast<u32>(image_ids.size());
        created.prev_pitch = prev.pitch;
        created.prev_tile = static_cast<u32>(prev.tile_mode);
    }
    created.pitch = info.pitch;
    created.needs_native = desc.needs_native;
    created.tile = static_cast<u32>(info.tile_mode);

    // Try to resolve overlaps (if any)
    int view_mip{-1};
    int view_slice{-1};
    ImageIds unmerged_levels;
    if (!image_id) {
        for (const auto& cache_id : image_ids) {
            // gow3: once the request has a place (image_id, view_mip/slice), later rounds resolve
            // the merged image against the others, not the request: a merge returning that image
            // (mip -1) must not reset the request's mip. Reset, a mip render target found in an
            // earlier round became mip 0, and WipEout's menu blur drew a half-size copy over its
            // source after a race (#42, #45: the campaign cards, the menu background).
            const bool merging = bool(image_id);
            const auto& merged_info = image_id ? slot_images[image_id].info : info;
            auto [overlap_image_id, overlap_view_mip, overlap_view_slice] =
                ResolveOverlap(merged_info, desc.type, cache_id, image_id, desc.needs_native);
            if (!overlap_image_id) {
                // gow3 (#109): a mip level of the request met before the request has an image
                // ("left:no-merged") stays registered. Merged after the loop, once the image
                // exists; left alone, it shadowed that image's level from then on.
                if (mip_target_merge && !merging) {
                    const Image& level = slot_images[cache_id];
                    const bool left_level = True(level.flags & ImageFlagBits::Registered) &&
                                            level.info.guest_address > info.guest_address;
                    const s32 level_mip = left_level ? level.info.MipOf(info) : -1;
                    if (level_mip >= 0 && level.info.SliceOf(info, level_mip) >= 0) {
                        if (traced) {
                            LOG_INFO(Render_Vulkan, "tc-trace: mip-target defer {}",
                                     cache_id.index);
                        }
                        unmerged_levels.push_back(cache_id);
                    }
                }
                continue;
            }
            if (!merging) {
                view_mip = overlap_view_mip;
                view_slice = overlap_view_slice;
            } else if (overlap_view_mip >= 0) {
                // The merged image is itself a subresource of the image found.
                view_mip = std::max(view_mip, 0) + overlap_view_mip;
                view_slice = std::max(view_slice, 0) + std::max(overlap_view_slice, 0);
            }
            image_id = overlap_image_id;
        }
    }

    if (image_id) {
        Image& image_resolved = slot_images[image_id];
        if (exact_fmt && info.pixel_format != image_resolved.info.pixel_format) {
            // Cannot reuse this image as we need the exact requested format.
            image_id = {};
            created.reason = "exact format";
        } else if (image_resolved.info.resources < info.resources) {
            // The image was clearly picked up wrong.
            FreeImage(image_id);
            image_id = {};
            LOG_WARNING(Render_Vulkan, "Image overlap resolve failed");
            created.reason = "fewer resources";
        }
    }
    // Create and register a new image
    const bool is_new = !image_id;
    if (is_new) {
        image_id = slot_images.insert(instance, runtime, slot_image_views, info);
        RegisterImage(image_id);
        if (diag) {
            ++images_created;
            const auto same = [&](const CreateStat& s) {
                return s.address == created.address && s.width == created.width &&
                       s.height == created.height && s.format == created.format &&
                       s.binding == created.binding;
            };
            auto slot = std::ranges::find_if(create_stats, same);
            if (slot != create_stats.end()) {
                created.count = slot->count + 1;
            } else {
                // A free slot, else the least seen one.
                slot = std::ranges::min_element(create_stats, {}, &CreateStat::count);
            }
            *slot = created;
        }
    }

    // gow3 (#109): the levels set aside in the loop go into the image now, the way
    // ResolveOverlap merges a level into an image that already exists: it copies the level in
    // and frees it ("left:copymip"; a level bound as render target never gets here, it is freed
    // and re-resolved in the loop). The image is tracked and refreshed first, in UpdateImage's
    // order: CopyMip marks it clean, so its other levels would never be uploaded. Each level is
    // refreshed too, since CopyMip copies its GPU contents as they are. Pending backing writes
    // are applied first, as UpdateImage does.
    if (!unmerged_levels.empty()) {
        ApplyBackingWrites();
        TrackImageUnlessDeferred(image_id);
        RefreshImage(slot_images[image_id]);
        for (const auto level_id : unmerged_levels) {
            if (False(slot_images[level_id].flags & ImageFlagBits::Registered)) {
                continue;
            }
            RefreshImage(slot_images[level_id]);
            if (traced) {
                LOG_INFO(Render_Vulkan, "tc-trace: mip-target merge {} into {}", level_id.index,
                         image_id.index);
            }
            std::ignore = ResolveOverlap(slot_images[image_id].info, desc.type, level_id,
                                         image_id, desc.needs_native);
        }
    }

    Image& image = slot_images[image_id];
    image.tick_accessed_last = scheduler.CurrentTick();
    TouchImage(image);

    // If the image requested is a subresource of the image from cache record its location.
    if (view_mip > 0) {
        desc.view_info.range.base.level = view_mip;
    }
    if (view_slice > 0) {
        desc.view_info.range.base.layer = view_slice;
    }

    cached = FindImageCacheEntry{
        .address = info.guest_address,
        .size = info.guest_size,
        .extent = info.size,
        .format = info.pixel_format,
        .type = info.type,
        .exact_fmt = exact_fmt,
        .binding = desc.type,
        .needs_native = desc.needs_native,
        .levels = info.resources.levels,
        .layers = info.resources.layers,
        .generation = registry_generation.load(std::memory_order_relaxed),
        .image_id = image_id,
        .view_mip = view_mip,
        .view_slice = view_slice,
    };
    if (traced) {
        LOG_INFO(Render_Vulkan, "tc-trace: find result image {} mip {} slice {} created {}",
                 image_id.index, view_mip, view_slice, is_new);
    }
    return image_id;
}

ImageId TextureCache::FindImageFromRange(VAddr address, size_t size, bool ensure_valid) {
    // gow3: under the mutex, as UnmapMemory on a guest thread: both walk the page table and set
    // Picked; unlocked, an unmap during a race load could list an image twice and free it twice
    // ("Trying to unregister an already unregistered image", #100).
    std::scoped_lock lock{mutex};
    ImageIds image_ids;
    ForEachImageInRegion(address, size, [&](ImageId image_id, Image& image) {
        if (image.info.guest_address != address) {
            return;
        }
        if (ensure_valid && !image.SafeToDownload()) {
            return;
        }
        image_ids.push_back(image_id);
    });
    if (image_ids.size() == 1) {
        // Sometimes image size might not exactly match with requested buffer size
        // If we only found 1 candidate image use it without too many questions.
        return image_ids.back();
    }
    if (!image_ids.empty()) {
        for (s32 i = 0; i < image_ids.size(); ++i) {
            Image& image = slot_images[image_ids[i]];
            if (image.info.guest_size == size) {
                return image_ids[i];
            }
        }
        LOG_WARNING(Render_Vulkan,
                    "Failed to find exact image match for copy addr={:#x}, size={:#x}", address,
                    size);
    }
    return {};
}

ImageView& TextureCache::FindTexture(ImageId image_id, const ImageDesc& desc, ViewMemo* memo,
                                     bool refresh) {
    Image& image = slot_images[image_id];
    if (desc.type == BindingType::Storage) {
        image.flags |= ImageFlagBits::GpuModified;
        if (readback_linear_images && (!image.info.props.is_tiled || image.info.size.width <= 8) &&
            image.info.guest_address != 0) {
            std::unique_lock lk{download_images_mutex};
            download_images.emplace(image_id);
        }
    }
    if (refresh) {
        UpdateImage(image_id, desc.type == BindingType::Storage ? 0 : desc.view_info.range.base.level);
    }
    if (desc.type == BindingType::Storage) {
        PublishAliasWrite(image_id);
    }
    if (memo && !Gow3Toggle::Disabled(Gow3Toggle::TextureViewMemo)) {
        if (memo->image_id == image_id && memo->backing == image.backing && memo->view_id) {
            return slot_image_views[memo->view_id];
        }
        ImageView& view = image.FindView(desc.view_info);
        const auto& ids = image.backing->image_view_ids;
        const u32 last = image.backing->last_view;
        memo->image_id = image_id;
        memo->backing = image.backing;
        memo->view_id = last < ids.size() && &slot_image_views[ids[last]] == &view ? ids[last]
                                                                                    : ids.back();
        return view;
    }
    return image.FindView(desc.view_info);
}

ImageView& TextureCache::FindRenderTarget(ImageId image_id, const ImageDesc& desc) {
    Image& image = slot_images[image_id];
    const bool never_drawn = False(image.flags & ImageFlagBits::GpuModified); // gow3: below
    image.flags |= ImageFlagBits::GpuModified;
    if (readback_linear_images && (!image.info.props.is_tiled || image.info.size.width <= 8)) {
        std::unique_lock lk{download_images_mutex};
        download_images.emplace(image_id);
    }
    image.usage.render_target = 1u;
    UpdateImage(image_id);
    PublishAliasWrite(image_id);
    std::scoped_lock lock{mutex}; // gow3: metas, as FindImageFromRange (#100)

    // Register meta data for this color buffer
    if (desc.info.meta_info.cmask_addr) {
        // gow3: a target moving to another CMask drops the entry it owned: DeleteImage removes
        // only the address the image has last, and the old entry outlived the image.
        const VAddr old_cmask = image.info.meta_info.cmask_addr;
        if (old_cmask && old_cmask != desc.info.meta_info.cmask_addr) {
            if (const auto old = surface_metas.find(old_cmask);
                old != surface_metas.end() && old->second.image == image_id) {
                surface_metas.erase(old);
            }
        }
        auto [meta, inserted] = surface_metas.emplace(desc.info.meta_info.cmask_addr,
                                                      MetaDataInfo{.type = MetaType::CMask});
        // gow3: a target never drawn into that takes over another target's CMask starts
        // cleared (this bind clears it to the game's clear color). The game fast-clears a new
        // target through the CMask before binding it; that clear went to the entry's owner then,
        // the old target, and the new one showed what the last track left in its memory: black
        // patches over one eye's 3D view after some loads. Never drawn, it holds nothing to keep.
        if (!inserted && meta->second.image != image_id && never_drawn) {
            meta.value().clear_mask = -1;
        }
        meta.value().image = image_id;
        meta.value().image_uid = image.image_uid;
        image.info.meta_info.cmask_addr = desc.info.meta_info.cmask_addr;
    }

    if (desc.info.meta_info.fmask_addr) {
        auto [meta, _] = surface_metas.emplace(desc.info.meta_info.fmask_addr,
                                               MetaDataInfo{.type = MetaType::FMask});
        meta.value().image = image_id; // gow3: its owner (DeleteImage)
        meta.value().image_uid = image.image_uid;
        image.info.meta_info.fmask_addr = desc.info.meta_info.fmask_addr;
    }

    return image.FindView(desc.view_info, false);
}

ImageView& TextureCache::FindDepthTarget(ImageId image_id, const ImageDesc& desc) {
    Image& image = slot_images[image_id];
    image.flags |= ImageFlagBits::GpuModified;
    image.usage.depth_target = 1u;
    UpdateImage(image_id);
    std::scoped_lock lock{mutex}; // gow3: page table and metas, as FindImageFromRange (#100)

    // Register meta data for this depth buffer
    if (desc.info.meta_info.htile_addr) {
        auto [meta, _] = surface_metas.emplace(
            desc.info.meta_info.htile_addr,
            MetaDataInfo{.type = MetaType::HTile,
                         .clear_mask = image.info.meta_info.htile_clear_mask});
        meta.value().image = image_id; // gow3: its owner (DeleteImage)
        meta.value().image_uid = image.image_uid;
        image.info.meta_info.htile_addr = desc.info.meta_info.htile_addr;
    }

    // If there is a stencil attachment, link depth and stencil.
    if (desc.info.stencil_addr != 0) {
        ImageId stencil_id{};
        ForEachImageInRegion(desc.info.stencil_addr, desc.info.stencil_size,
                             [&](ImageId image_id, Image& image) {
                                 if (image.info.guest_address == desc.info.stencil_addr) {
                                     stencil_id = image_id;
                                 }
                             });
        if (!stencil_id) {
            ImageInfo info{};
            info.guest_address = desc.info.stencil_addr;
            info.guest_size = desc.info.stencil_size;
            info.size = desc.info.size;
            stencil_id = slot_images.insert(instance, runtime, slot_image_views, info);
            RegisterImage(stencil_id);
        }
        Image& stencil_image = slot_images[stencil_id];
        TouchImage(stencil_image);
        stencil_image.AssociateDepth(image_id, image.image_uid);
    }

    return image.FindView(desc.view_info, false);
}

void TextureCache::RefreshImage(Image& image, u32 first_mip, u32 view_base) {
    // gow3: levels left out of the last upload are read once a use needs them.
    if (image.stale_levels > view_base) {
        image.flags |= ImageFlagBits::CpuDirty;
    }
    if (False(image.flags & ImageFlagBits::Dirty) || image.info.guest_samples > 1) {
        return;
    }
    ResolveReadbacks(image.info.guest_address, image.info.guest_size, true,
                     ReadbackSource::ImageRefresh);
    Gow3Stats::Timer timer{Gow3Stats::t_refresh};

    RENDERER_TRACE;
    TRACE_HINT(fmt::format("{:x}:{:x}", image.info.guest_address, image.info.guest_size));

    if (True(image.flags & ImageFlagBits::MaybeCpuDirty) &&
        False(image.flags & ImageFlagBits::CpuDirty)) {
        // The image size should be less than page size to be considered MaybeCpuDirty
        // So this calculation should be very uncommon and reasonably fast
        // For now we'll just check up to 64 first pixels
        const auto addr = std::bit_cast<u8*>(image.info.guest_address);
        const u32 w = std::min(image.info.size.width, u32(8));
        const u32 h = std::min(image.info.size.height, u32(8));

        const u32 s_w = image.info.props.is_block ? Common::DivCeil(w, 4u) : w;
        const u32 s_h = image.info.props.is_block ? Common::DivCeil(h, 4u) : h;
        const u32 size = s_w * s_h * (image.info.num_bits / 8);
        const u64 hash = XXH3_64bits(addr, size);
        if (image.hash == hash) {
            image.flags &= ~ImageFlagBits::MaybeCpuDirty;
            return;
        }
        image.hash = hash;
    }

    const u32 num_layers = image.info.resources.layers;
    const u32 num_mips = image.info.resources.levels;
    const bool is_gpu_modified = True(image.flags & ImageFlagBits::GpuModified);
    const bool is_gpu_dirty = True(image.flags & ImageFlagBits::GpuDirty);

    // gow3 (DeferStreamedImageTracking): WipEout streams the top level of its big track textures (16-64
    // MB of 21-87 MB) during the race start, and samples them from level 1 or 2 until it is done.
    // Each streamed write re-uploaded the whole texture (up to 3 times a flip, 0.3-2 GB a flip).
    // A refresh for a view from level N > 0 uploads from N: levels above are read when a view
    // needs them. Only for images the GPU never wrote: their guest memory holds every level.
    u32 skip = 0;
    if (first_mip == 0 && view_base < num_mips &&
        False(image.flags & (ImageFlagBits::GpuModified | ImageFlagBits::Aliased)) &&
        !Gow3Toggle::Disabled(Gow3Toggle::DeferStreamedImageTracking)) {
        skip = view_base;
        first_mip = skip;
    }
    image.stale_levels = skip;
    boost::container::small_vector<vk::BufferImageCopy, 14> image_copies;
    for (u32 m = first_mip; m < num_mips; m++) {
        const u32 width = std::max(image.info.size.width >> m, 1u);
        const u32 height = std::max(image.info.size.height >> m, 1u);
        const u32 depth =
            image.info.props.is_volume ? std::max(image.info.size.depth >> m, 1u) : 1u;
        const auto [mip_size, mip_pitch, mip_height, mip_offset] = image.info.mips_layout[m];

        // Protect GPU modified resources from accidental CPU reuploads.
        if (is_gpu_modified && !is_gpu_dirty) {
            const u8* addr = std::bit_cast<u8*>(image.info.guest_address);
            const u64 hash = XXH3_64bits(addr + mip_offset, mip_size);
            if (first_mip == 0 && image.mip_hashes[m] == hash) {
                continue;
            }
            image.mip_hashes[m] = hash;
        }

        const u32 extent_width = mip_pitch ? std::min(mip_pitch, width) : width;
        const u32 extent_height = mip_height ? std::min(mip_height, height) : height;
        image_copies.push_back({
            .bufferOffset = mip_offset,
            .bufferRowLength = mip_pitch,
            .bufferImageHeight = mip_height,
            .imageSubresource{
                .aspectMask = image.aspect_mask & ~vk::ImageAspectFlagBits::eStencil,
                .mipLevel = m,
                .baseArrayLayer = 0,
                .layerCount = num_layers,
            },
            .imageOffset = {0, 0, 0},
            .imageExtent = {extent_width, extent_height, depth},
        });
    }

    if (image_copies.empty()) {
        image.flags &= ~ImageFlagBits::Dirty;
        return;
    }

    scheduler.EndRendering();

    ImageInfo upload_info = image.info;
    u32 source_offset = 0;
    bool compact = first_mip != 0 && image.info.resources.layers == 1 && image.info.size.depth == 1 &&
                   image.info.mips_layout[first_mip].offset % instance.StorageMinAlignment() == 0;
    if (compact && AmdGpu::IsMacroTiled(image.info.array_mode)) {
        const auto [macro_pitch, macro_height] =
            GetMacroTileExtents(image.info.tile_mode, image.info.num_bits, image.info.guest_samples,
                                image.info.alt_tile);
        const auto micro_mip = [&](u32 mip) {
            u32 w = std::max(image.info.pitch >> mip, 1u);
            u32 h = std::max(image.info.size.height >> mip, 1u);
            if (image.info.props.is_pow2) {
                w = std::bit_ceil(w);
                h = std::bit_ceil(h);
            }
            return w < macro_pitch || h < macro_height;
        };
        // A dispatch uses one tiling mode. A range that starts macro-tiled keeps the image's, as
        // the whole upload does for every level (gow3: also a mixed range).
        // Block formats keep it too: micro_mip counts pixels, the tile extents elements.
        if (!image.info.props.is_block && micro_mip(first_mip)) {
            switch (AmdGpu::GetMicroTileMode(image.info.tile_mode)) {
            case AmdGpu::MicroTileMode::Thin:
                upload_info.tile_mode = AmdGpu::TileMode::Thin1DThin;
                break;
            case AmdGpu::MicroTileMode::Display:
                upload_info.tile_mode = AmdGpu::TileMode::Display1DThin;
                break;
            case AmdGpu::MicroTileMode::Depth:
                upload_info.tile_mode = AmdGpu::TileMode::Depth1DThin;
                break;
            default:
                compact = false;
                break;
            }
            upload_info.array_mode = AmdGpu::GetArrayMode(upload_info.tile_mode);
        }
    }
    if (compact) {
        source_offset = image.info.mips_layout[first_mip].offset;
        upload_info.guest_address += source_offset;
        upload_info.guest_size -= source_offset;
        upload_info.resources.levels -= first_mip;
        upload_info.size.width = std::max(image.info.size.width >> first_mip, 1u);
        upload_info.size.height = std::max(image.info.size.height >> first_mip, 1u);
        upload_info.pitch = image.info.mips_layout[first_mip].pitch;
        // Preserve the guest's mip layout; recomputing it as a new mip 0 changes its padding.
        for (u32 mip = 0; mip < upload_info.resources.levels; ++mip) {
            upload_info.mips_layout[mip] = image.info.mips_layout[first_mip + mip];
            upload_info.mips_layout[mip].offset -= source_offset;
        }
    }
    Gow3Stats::image_upload_bytes.fetch_add(upload_info.guest_size, std::memory_order_relaxed);
    const u64 upload_charge = compact ? runtime.GetStagingPool().UploadReservationBytes(
                                            upload_info.guest_size, instance.StorageMinAlignment())
                                      : upload_info.guest_size;

    // gow3: a staging buffer is free again only once the GPU is done with the submission that
    // read it. A track load put all its uploads in one submission: 2-7 GB of upload buffers
    // at once. Past GOW3_UPLOAD_SUBMIT_MB (512) of uploads the work so far is submitted, so
    // the buffers of the first part are done (and freed or reused) while the rest uploads.
    // 0: off. (Tried once before and no help then: idle buffers of other sizes were kept;
    // the staging pool frees those now.)
    static const u64 submit_bytes = [] {
        const char* env = std::getenv("GOW3_UPLOAD_SUBMIT_MB");
        return (env ? std::strtoull(env, nullptr, 10) : 512) << 20;
    }();
    if (upload_tick != scheduler.CurrentTick()) {
        upload_tick = scheduler.CurrentTick();
        upload_tick_bytes = 0;
    }
    if (submit_bytes != 0 && upload_tick_bytes != 0 &&
        upload_tick_bytes + upload_charge > submit_bytes) {
        scheduler.Flush();
        ++early_submits;
        if (Gow3Stats::enabled) {
            static auto last = std::chrono::steady_clock::now();
            const auto now = std::chrono::steady_clock::now();
            if (now - last >= std::chrono::seconds(5)) {
                last = now;
                std::printf("Texture cache: %llu early submissions for uploads\n",
                            (unsigned long long)early_submits);
                early_submits = 0;
            }
        }
        upload_tick = scheduler.CurrentTick();
        upload_tick_bytes = 0;
    }
    upload_tick_bytes += upload_charge;

    const auto [in_buffer, in_offset] =
        buffer_cache.ObtainBufferForImage(upload_info.guest_address, upload_info.guest_size);
    const auto [buffer, offset] = tile_manager.DetileImage(in_buffer, in_offset, upload_info);
    for (auto& copy : image_copies) {
        copy.bufferOffset = copy.bufferOffset - source_offset + offset;
    }

    runtime.UploadImage(&image, buffer, image_copies);
}

vk::Sampler TextureCache::GetSampler(const AmdGpu::Sampler& sampler,
                                     AmdGpu::BorderColorBuffer border_color_base,
                                     const bool is_depth, float extra_lod_bias) {
    // Compare and plain uses of one S# need separate samplers; so do extra LOD biases.
    const u64 hash = HashCombine(HashCombine(XXH3_64bits(&sampler, sizeof(sampler)), is_depth),
                                 u64(std::bit_cast<u32>(extra_lod_bias)));

    std::scoped_lock lock{samplers_mutex};
    const auto [it, new_sampler] = samplers.try_emplace(hash, instance, sampler, border_color_base,
                                                        is_depth, extra_lod_bias);
    if (new_sampler) {
        samplers.at(hash).lru_id = sampler_lru_cache.Insert(hash, gc_tick);
    } else {
        sampler_lru_cache.Touch(it->second.lru_id, gc_tick);
    }

    return it->second.Handle();
}

void TextureCache::RegisterImage(ImageId image_id) {
    Gow3Stats::images_registered.fetch_add(1, std::memory_order_relaxed);
    Image& image = slot_images[image_id];
    ASSERT_MSG(False(image.flags & ImageFlagBits::Registered),
               "Trying to register an already registered image");
    image.flags |= ImageFlagBits::Registered;
    ++registry_generation;
    total_used_memory += Common::AlignUp(image.info.guest_size, 1024);
    image.lru_id = lru_cache.Insert(image_id, gc_tick);
    image.lru_touched_tick = gc_tick;

    AliasState* state{};
    u32 aliases{};
    bool inserted{};
    ForEachAlias(image, [&](ImageId candidate_id, Image& candidate) {
        if (!state) {
            auto result = alias_states.try_emplace(image.info.guest_address);
            state = std::addressof(result.first.value());
            inserted = result.second;
        }
        ++aliases;
        candidate.flags |= ImageFlagBits::Aliased;
        if (!IsLiveImage(state->backing, state->backing_uid) ||
            slot_images[state->backing].alias_generation < candidate.alias_generation) {
            state->backing = candidate_id, state->backing_uid = candidate.image_uid;
        }
    });
    if (state) {
        image.flags |= ImageFlagBits::Aliased;
        state->members = inserted ? aliases + 1 : state->members + 1;
    }

    ForEachPage(image.info.guest_address, image.info.guest_size,
                [this, image_id](u64 page) { page_table[page].push_back(image_id); });

    TraceRegistration("register", image_id, image);
}

void TextureCache::UnregisterImage(ImageId image_id) {
    Image& image = slot_images[image_id];
    ASSERT_MSG(True(image.flags & ImageFlagBits::Registered),
               "Trying to unregister an already unregistered image");
    image.flags &= ~ImageFlagBits::Registered;
    ++registry_generation;
    TraceRegistration("unregister", image_id, image);
    lru_cache.Free(image.lru_id);
    total_used_memory -= Common::AlignUp(image.info.guest_size, 1024);
    ForEachPage(image.info.guest_address, image.info.guest_size, [this, image_id](u64 page) {
        const auto page_it = page_table.find(page);
        if (page_it == nullptr) {
            UNREACHABLE_MSG("Unregistering unregistered page=0x{:x}", page << PageShift);
            return;
        }
        auto& image_ids = *page_it;
        const auto vector_it = std::ranges::find(image_ids, image_id);
        if (vector_it == image_ids.end()) {
            ASSERT_MSG(false, "Unregistering unregistered image in page=0x{:x}", page << PageShift);
            return;
        }
        image_ids.erase(vector_it);
    });
}

void TextureCache::TrackImageUnlessDeferred(ImageId image_id) {
    auto& image = slot_images[image_id];
    if (image.track_deferred) {
        // Deferral starts only on images no GPU work writes, so GpuModified here means a GPU
        // write bind (render target, depth or storage target, which set it before UpdateImage)
        // or a GPU copy into the image: that ends the deferral at once.
        if (image.cpu_dirty_flip == Vulkan::FrameCapture::Flips() &&
            False(image.flags & ImageFlagBits::GpuModified) &&
            !Gow3Toggle::Disabled(Gow3Toggle::DeferStreamedImageTracking)) {
            return; // Still the flip of the last write: the guest may still be writing.
        }
        image.track_deferred = false;
        // Writes made while unprotected took no fault: read the image again, before any GPU
        // write, as when each of those writes faulted and dirtied it.
        image.flags |= ImageFlagBits::CpuDirty;
    }
    TrackImage(image_id);
}

void TextureCache::TrackImage(ImageId image_id) {
    auto& image = slot_images[image_id];
    if (!(image.flags & ImageFlagBits::Registered)) {
        return;
    }
    const auto image_begin = image.info.guest_address;
    const auto image_end = image.info.guest_address + image.info.guest_size;
    if (image_begin == image.track_addr && image_end == image.track_addr_end) {
        return;
    }

    if (!image.IsTracked()) {
        // Re-track the whole image
        image.track_addr = image_begin;
        image.track_addr_end = image_end;
        tracker.UpdatePageWatchers<1>(image_begin, image.info.guest_size);
    } else {
        if (image_begin < image.track_addr) {
            TrackImageHead(image_id);
        }
        if (image.track_addr_end < image_end) {
            TrackImageTail(image_id);
        }
    }
}

void TextureCache::TrackImageHead(ImageId image_id) {
    auto& image = slot_images[image_id];
    if (!(image.flags & ImageFlagBits::Registered)) {
        return;
    }
    const auto image_begin = image.info.guest_address;
    if (image_begin == image.track_addr) {
        return;
    }
    ASSERT(image.track_addr != 0 && image_begin < image.track_addr);
    const auto size = image.track_addr - image_begin;
    image.track_addr = image_begin;
    tracker.UpdatePageWatchers<1>(image_begin, size);
}

void TextureCache::TrackImageTail(ImageId image_id) {
    auto& image = slot_images[image_id];
    if (!(image.flags & ImageFlagBits::Registered)) {
        return;
    }
    const auto image_end = image.info.guest_address + image.info.guest_size;
    if (image_end == image.track_addr_end) {
        return;
    }
    ASSERT(image.track_addr_end != 0 && image.track_addr_end < image_end);
    // The last page of the old range is already watched, even when only partly covered.
    const auto addr = tracker.GetNextPageAddr(image.track_addr_end - 1);
    image.track_addr_end = image_end;
    if (addr < image_end) {
        tracker.UpdatePageWatchers<1>(addr, image_end - addr);
    }
}

void TextureCache::UntrackImage(ImageId image_id) {
    auto& image = slot_images[image_id];
    if (!image.IsTracked()) {
        return;
    }
    const auto addr = image.track_addr;
    const auto size = image.track_addr_end - image.track_addr;
    image.track_addr = 0;
    image.track_addr_end = 0;
    if (size != 0) {
        tracker.UpdatePageWatchers<false>(addr, size);
    }
}

void TextureCache::UntrackImageHead(ImageId image_id) {
    auto& image = slot_images[image_id];
    const auto image_begin = image.info.guest_address;
    if (!image.IsTracked() || image_begin < image.track_addr) {
        return;
    }
    const auto addr = tracker.GetNextPageAddr(image_begin);
    const auto size = addr - image_begin;
    image.track_addr = addr;
    if (image.track_addr == image.track_addr_end) {
        // This image spans only 2 pages and both are modified,
        // but the image itself was not directly affected.
        // Cehck its hash later.
        MarkAsMaybeDirty(image_id, image);
    }
    tracker.UpdatePageWatchers<false>(image_begin, size);
}

void TextureCache::UntrackImageTail(ImageId image_id) {
    auto& image = slot_images[image_id];
    const auto image_end = image.info.guest_address + image.info.guest_size;
    if (!image.IsTracked() || image.track_addr_end < image_end) {
        return;
    }
    ASSERT(image.track_addr_end != 0);
    const auto addr = tracker.GetPageAddr(image_end);
    const auto size = image_end - addr;
    image.track_addr_end = addr;
    if (image.track_addr == image.track_addr_end) {
        // This image spans only 2 pages and both are modified,
        // but the image itself was not directly affected.
        // Cehck its hash later.
        MarkAsMaybeDirty(image_id, image);
    }
    tracker.UpdatePageWatchers<false>(addr, size);
}

void TextureCache::GarbageCollectImages() {
    Gow3Stats::Timer gc_timer{Gow3Stats::t_gc};
    if (instance.CanReportMemoryUsage()) {
        total_used_memory = instance.GetDeviceMemoryUsage();
        // gow3: the driver counts the memory held at start for images (vk_memory_reserve.h) as
        // used in full, and an image freed in it frees nothing the driver sees. Its free part
        // counts as free here, so the marks below see the same use as without it.
        if (Vulkan::image_reserve_pool) {
            VmaStatistics pool{};
            vmaGetPoolStatistics(instance.GetAllocator(), Vulkan::image_reserve_pool, &pool);
            total_used_memory -=
                std::min<u64>(total_used_memory, pool.blockBytes - pool.allocationBytes);
        }
        // gow3: on integrated GPUs (Steam Deck) the usage covers system-memory heaps holding
        // much more than images (buffers backing guest memory), and the startup budget left
        // ~1 GB after its 8 GB system reserve: usage stayed above the critical mark, so the
        // collector evicted images used two or three frames ago on every submission and wrote
        // GPU-written ones back. Compare with the driver's current budget instead.
        // gow3 (#116): on discrete cards too: other programs' video memory shrinks the budget.
        // The limits set at start (pressure at 19 GB of a 24 GB card) were never reached while
        // the budget ran out: out of memory loading the 8th race at 4K.
        // gow3 (#27, #103): the start limits also evicted far too early: ~90,000 images in one
        // 1080p 2048 race on 8 GB. On 4 GB cards they start the collector at 0 bytes and put
        // pressure at its 1.5 GB floor: a GTX 1650 evicted textures unused for 16 submissions
        // on every submission and ~200 more every 5 s under "pressure" with 2 GB of the card
        // free, and they popped in as they came back. Every card follows its budget now.
        // GOW3_GC_BUDGET_MB=N: a fixed budget in place of the driver's (tests on a desktop).
        static const u64 forced_budget = [] {
            const char* env = std::getenv("GOW3_GC_BUDGET_MB");
            return env ? std::strtoull(env, nullptr, 10) << 20 : 0;
        }();
        if (forced_budget || instance.IsIntegrated() || gc_tick % 64 == 0) {
            const u64 budget = forced_budget ? forced_budget : instance.GetDeviceMemoryBudgetNow();
            if (budget != 0) {
                trigger_gc_memory = budget / 10 * 7;
                pressure_gc_memory = budget / 100 * 85;
                critical_gc_memory = budget / 100 * 95;
            }
        }
    }
    runtime.GetStagingPool().SetLowMemory(total_used_memory >= pressure_gc_memory);
    if (Gow3Stats::enabled) {
        static auto last = std::chrono::steady_clock::now();
        const auto now = std::chrono::steady_clock::now();
        if (now - last >= std::chrono::seconds(1)) {
            last = now;
            // VMA's blocks against what lives in them, in the device-local heaps: blocks kept after
            // their images are gone show as blocks well above allocations.
            VmaBudget budgets[VK_MAX_MEMORY_HEAPS]{};
            vmaGetHeapBudgets(instance.GetAllocator(), budgets);
            const VkPhysicalDeviceMemoryProperties* heaps{};
            vmaGetMemoryProperties(instance.GetAllocator(), &heaps);
            u64 vma_blocks = 0, vma_allocations = 0;
            for (u32 heap = 0; heap < heaps->memoryHeapCount; ++heap) {
                if (heaps->memoryHeaps[heap].flags & VK_MEMORY_HEAP_DEVICE_LOCAL_BIT) {
                    vma_blocks += budgets[heap].statistics.blockBytes;
                    vma_allocations += budgets[heap].statistics.allocationBytes;
                }
            }
            std::printf("Memory: VMA device blocks %llu MiB, allocations %llu MiB\n",
                        (unsigned long long)(vma_blocks >> 20), (unsigned long long)(vma_allocations >> 20));
            std::printf("Memory: device %lld MiB (pressure %llu), images %lld MiB (%lld), resident "
                        "buffers %lld MiB, staging %lld MiB (device %lld+%lld, upload %lld+%lld, "
                        "download %lld+%lld)\n",
                        (long long)(instance.CanReportMemoryUsage() ? instance.GetDeviceMemoryUsage() >> 20 : 0),
                        (unsigned long long)(pressure_gc_memory >> 20),
                        (long long)(Gow3Stats::image_bytes.load() >> 20),
                        (long long)Gow3Stats::image_count.load(),
                        (long long)(Gow3Stats::resident_bytes.load() >> 20),
                        (long long)(Gow3Stats::staging_bytes.load() >> 20),
                        (long long)Gow3Stats::staging_mib[0][0].load(), (long long)Gow3Stats::staging_mib[0][1].load(),
                        (long long)Gow3Stats::staging_mib[1][0].load(), (long long)Gow3Stats::staging_mib[1][1].load(),
                        (long long)Gow3Stats::staging_mib[2][0].load(), (long long)Gow3Stats::staging_mib[2][1].load());
        }
        // GOW3_IMAGE_CENSUS=1: every 10 s, the images by kind, format and size (4 GB cards, #16).
        static const bool census = std::getenv("GOW3_IMAGE_CENSUS") != nullptr;
        static auto last_census = now;
        if (census && now - last_census >= std::chrono::seconds(10)) {
            last_census = now;
            std::scoped_lock lock{mutex};
            static constexpr const char* kinds[] = {"texture", "depth", "target", "storage"};
            std::map<std::string, std::pair<u64, u32>> groups;
            u64 by_kind[4]{}, stale = 0;
            const u64 tick = scheduler.CurrentTick();
            for (const Image& image : slot_images) {
                u64 bytes = 0;
                for (const auto& backing : image.backing_images) {
                    bytes += backing.image.size_bytes;
                }
                const int kind = image.usage.depth_target ? 1 : image.usage.render_target ? 2
                                 : image.usage.storage    ? 3 : 0;
                by_kind[kind] += bytes;
                stale += tick - image.tick_accessed_last > 1000 ? bytes : 0;
                auto& group = groups[fmt::format("{} {} {}x{}x{} mips {} samples {} backings {}", kinds[kind],
                                                 vk::to_string(image.info.pixel_format), image.info.size.width,
                                                 image.info.size.height, image.info.resources.layers,
                                                 image.info.resources.levels, image.info.num_samples,
                                                 image.backing_images.size())];
                group.first += bytes;
                ++group.second;
            }
            std::vector<std::pair<u64, std::string>> top;
            for (const auto& [name, group] : groups) {
                top.emplace_back(group.first, fmt::format("{} x{}", name, group.second));
            }
            std::sort(top.rbegin(), top.rend());
            std::printf("Image census: textures %llu MiB, depth %llu, targets %llu, storage %llu; not used "
                        "for 1000 submissions %llu MiB\n",
                        (unsigned long long)(by_kind[0] >> 20), (unsigned long long)(by_kind[1] >> 20),
                        (unsigned long long)(by_kind[2] >> 20), (unsigned long long)(by_kind[3] >> 20),
                        (unsigned long long)(stale >> 20));
            for (size_t i = 0; i < std::min<size_t>(top.size(), 20); ++i) {
                std::printf("  %6.1f MiB %s\n", top[i].first / 1048576.0, top[i].second.c_str());
            }
        }
    }
    if (total_used_memory < trigger_gc_memory) {
        return;
    }
    std::scoped_lock lock{mutex};
    bool pressured = false;
    bool aggresive = false;
    u64 ticks_to_destroy = 0;
    size_t num_deletions = 0;

    const auto configure = [&](bool allow_aggressive) {
        pressured = total_used_memory >= pressure_gc_memory;
        aggresive = allow_aggressive && total_used_memory >= critical_gc_memory;
        ticks_to_destroy = aggresive ? 160 : pressured ? 80 : 16;
        ticks_to_destroy = std::min(ticks_to_destroy, gc_tick);
        num_deletions = aggresive ? 40 : pressured ? 20 : 10;
    };
    const auto clean_up = [&](ImageId image_id) {
        if (num_deletions == 0) {
            return true;
        }
        auto& image = slot_images[image_id];
        const bool download = image.SafeToDownload();
        const bool tiled = image.info.IsTiled();
        // This is a workaround for now. We can't handle non-linear image downloads.
        const bool tiled_download = tiled && download;
        // gow3: a small picture the GPU drew that cannot be written back (its pages are marked
        // CPU-dirty) may be state the game keeps from frame to frame, like its auto exposure
        // chain (50x25 .. 3x1). Freed, it came back from guest memory as zeros: the race or the
        // menu stayed black after a race at high resolutions (#27, #42). They are tiny.
        const bool gpu_state = True(image.flags & ImageFlagBits::GpuModified) && !download &&
                               image.info.guest_size <= (2u << 20);
        if (tiled_download || (download && !pressured) || gpu_state) {
            // gow3: a kept image goes to the back of the list and is not a deletion. At the front
            // and counted, ~60 old render targets used up every pass: nothing else was freed,
            // and low-VRAM cards ran out of memory after a few races (#72, #16).
            lru_cache.Touch(image.lru_id, gc_tick);
            return false;
        }
        --num_deletions;
        ResolveReadbacks(image.info.guest_address, image.info.guest_size, true,
                         ReadbackSource::CacheCleanup);
        if (download) {
            // gow3: synchronously, while the image still protects its pages. A deferred
            // write-back landed after FreeImage had unprotected them, over whatever the game
            // had meanwhile stored there (e.g. its heap after unloading an area).
            DownloadImageMemory(image_id, true);
            ++gc_downloads;
        }
        ++gc_evictions;
        FreeImage(image_id);
        if (total_used_memory < critical_gc_memory) {
            if (aggresive) {
                num_deletions >>= 2;
                aggresive = false;
                return false;
            }
            if (pressured && total_used_memory < pressure_gc_memory) {
                num_deletions >>= 1;
                pressured = false;
            }
        }
        return false;
    };

    // Try to remove anything old enough and not high priority.
    configure(false);
    lru_cache.ForEachItemBelow(gc_tick - ticks_to_destroy, clean_up);

    if (total_used_memory >= critical_gc_memory) {
        // If we are still over the critical limit, run an aggressive GC
        configure(true);
        lru_cache.ForEachItemBelow(gc_tick - ticks_to_destroy, clean_up);
    }
    // gow3: evictions under memory pressure, at most every 5 s (GOW3_FRAME_STATS or not).
    if (pressured || gc_downloads != 0) {
        const auto now = std::chrono::steady_clock::now();
        if (now - gc_report_time >= std::chrono::seconds(5)) {
            std::printf("Texture cache: memory pressure, %llu of %llu MiB (critical %llu): "
                        "%llu images evicted, %llu written back since the last report\n",
                        (unsigned long long)(total_used_memory >> 20),
                        (unsigned long long)(pressure_gc_memory >> 20),
                        (unsigned long long)(critical_gc_memory >> 20),
                        (unsigned long long)gc_evictions, (unsigned long long)gc_downloads);
            gc_report_time = now;
            gc_evictions = gc_downloads = 0;
        }
    }
}

void TextureCache::GarbageCollectSamplers() {
    total_used_samplers = samplers.size();
    if (total_used_samplers < trigger_gc_samplers) {
        return;
    }
    std::scoped_lock lock{samplers_mutex};
    bool pressured = false;
    bool aggresive = false;
    u64 ticks_to_destroy = 0;
    size_t num_deletions = 0;

    const auto configure = [&](bool allow_aggressive) {
        pressured = total_used_samplers >= pressure_gc_samplers;
        aggresive = allow_aggressive && total_used_samplers >= critical_gc_samplers;
        ticks_to_destroy = aggresive ? 160 : pressured ? 80 : 16;
        ticks_to_destroy = std::min(ticks_to_destroy, gc_tick);
        num_deletions = aggresive ? 40 : pressured ? 20 : 10;
    };
    const auto clean_up = [&](u64 hash) {
        if (num_deletions == 0) {
            return true;
        }
        --num_deletions;
        const size_t lru_id = samplers.at(hash).lru_id;
        samplers.erase(hash);
        sampler_lru_cache.Free(lru_id);
        return false;
    };

    // Try to remove anything old enough and not high priority.
    configure(false);
    sampler_lru_cache.ForEachItemBelow(gc_tick - ticks_to_destroy, clean_up);

    if (total_used_samplers >= critical_gc_samplers) {
        // If we are still over the critical limit, run an aggressive GC
        configure(true);
        sampler_lru_cache.ForEachItemBelow(gc_tick - ticks_to_destroy, clean_up);
    }
}

void TextureCache::RunGarbageCollector() {
    SCOPE_EXIT {
        ++gc_tick;
    };
    {
        std::scoped_lock lock{mutex};
        ApplyBackingWrites();
        ApplyGuestFrees();
    }

    GarbageCollectImages();
    GarbageCollectSamplers();
}

void TextureCache::TouchImageSlow(const Image& image) {
    image.lru_touched_tick = gc_tick;
    // gow3: a freed image's LRU item is free as well (UnregisterImage); a touch through an id
    // freed since it was looked up (UpdateImage, GetImage) linked that item back into the list.
    // The collector then found the freed image every pass ("freed twice, skipped" ~150 times
    // in 30 s at a 3.7 GB budget), and the next image given the item linked it in twice.
    if (False(image.flags & ImageFlagBits::Registered)) {
        return;
    }
    lru_cache.Touch(image.lru_id, gc_tick);
}

void TextureCache::DeleteImage(ImageId image_id) {
    Image& image = slot_images[image_id];
    CancelReadbacks(image.info.guest_address, image.info.guest_size);
    ASSERT_MSG(!image.IsTracked(), "Image was not untracked");
    ASSERT_MSG(False(image.flags & ImageFlagBits::Registered), "Image was not unregistered");

    const auto alias_it = True(image.flags & ImageFlagBits::Aliased)
                              ? alias_states.find(image.info.guest_address)
                              : alias_states.end();
    if (alias_it != alias_states.end()) {
        AliasState& state = alias_it.value();
        // ponytail: no copy here (DeleteImage also runs on guest threads through UnmapMemory,
        // which must not record commands); the aliases then re-read guest memory.
        if ((state.writer == image_id && state.writer_uid == image.image_uid) ||
            (state.backing == image_id && state.backing_uid == image.image_uid)) {
            state.ResetAuthority();
        }
        if (state.members <= 2) {
            ForEachAlias(image, [](ImageId, Image& candidate) {
                candidate.flags &= ~ImageFlagBits::Aliased;
            });
            alias_states.erase(alias_it);
        } else {
            --state.members;
        }
    }

    // Remove any registered meta areas.
    // gow3: only those this image still owns. The game hands a metadata address on to its next
    // target (a track load's new eye targets); the old target's delete then erased the new
    // one's entry, its fast clears no longer matched, and it kept what the last track left in
    // its memory: black patches over one eye's 3D view.
    const auto& meta_info = image.info.meta_info;
    const auto erase_owned = [&](VAddr address) {
        const auto it = surface_metas.find(address);
        if (it == surface_metas.end()) {
            return;
        }
        if (it->second.image && !(it->second.image == image_id &&
                                  it->second.image_uid == image.image_uid)) {
            return; // another target owns it now
        }
        surface_metas.erase(it);
    };
    if (meta_info.cmask_addr) {
        erase_owned(meta_info.cmask_addr);
    }
    if (meta_info.fmask_addr) {
        erase_owned(meta_info.fmask_addr);
    }
    if (meta_info.htile_addr) {
        erase_owned(meta_info.htile_addr);
    }

    {
        std::unique_lock lk{download_images_mutex};
        if (download_images.contains(image_id)) {
            download_images.erase(image_id);
        }
    }

    // Reclaim image and any image views it references.
    scheduler.DeferOperation([this, image_id] {
        Image& image = slot_images[image_id];
        for (auto& backing : image.backing_images) {
            for (const ImageViewId image_view_id : backing.image_view_ids) {
                slot_image_views.erase(image_view_id);
            }
        }
        slot_images.erase(image_id);
    });
}

} // namespace VideoCore
