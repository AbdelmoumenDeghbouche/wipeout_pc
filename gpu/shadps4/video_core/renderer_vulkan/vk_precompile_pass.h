// SPDX-FileCopyrightText: Copyright 2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

// gow3 (GOW3_PRECOMPILE_BOOT): the decisions and counts of the start-up rebuild's pipeline
// pass (vk_precompile_boot.cpp), which selects the pipeline of each entry the rebuild built and
// hands it to the compile workers.

#pragma once

#include <optional>
#include "common/types.h"

namespace Vulkan {

namespace Precompile {

/// The start-up rebuild's progress on the loading screen: one count for all its phases.
struct BootProgress {
    u32 done, total;
};

/// Of a list of `entries` whose code is read from `files` game files first (0 when the list
/// holds it): the files read (`files_read`), then the rebuild's entries passed (`translated`)
/// and the pipeline pass's (`pipelines_done`), each half `entries` long.
[[nodiscard]] constexpr BootProgress BootProgressOf(u32 files, u32 entries, u32 files_read,
                                                    u32 translated, u32 pipelines_done) {
    return {files_read + translated + pipelines_done, files + 2 * entries};
}

/// Permutations a program takes: IndexDiskShaders reads indices below it.
constexpr size_t MaxPermutations = 64;

} // namespace Precompile

} // namespace Vulkan
