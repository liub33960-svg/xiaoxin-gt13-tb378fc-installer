// SPDX-License-Identifier: BSD-2-Clause-Patent
// The controlled LUN 4 boot_a whitelist of NativeUfs (Pad local update). Pure C-compatible helpers shared by the driver
// and host unit tests: only a GPT partition named exactly "boot_a" whose length is exactly 96 MiB (24,576 x 4 KiB
// blocks) is ever writable. boot_b and every other partition stay refused.
#pragma once
#include <stddef.h>
#include <stdint.h>

static constexpr uint32_t kBootALun = 4;
static constexpr uint64_t kBootABytes = 96ULL * 1024 * 1024;      // 100,663,296
static constexpr uint32_t kBootABlockSize = 4096;
static constexpr uint32_t kBootABlocks = static_cast<uint32_t>(kBootABytes / kBootABlockSize);  // 24,576

struct BootAPartitionRange {
  uint64_t first, last;
};

static inline bool bootARangeValid(const BootAPartitionRange &range)
{
  return range.first && range.last >= range.first && range.last - range.first + 1 == kBootABlocks;
}

static inline bool bootAContains(const BootAPartitionRange &range, uint64_t lba, uint32_t blocks)
{
  return bootARangeValid(range) && blocks && lba >= range.first && lba <= range.last && blocks - 1 <= range.last - lba;
}

static inline uint32_t bootALe32(const uint8_t *at)
{
  return uint32_t(at[0]) | (uint32_t(at[1]) << 8) | (uint32_t(at[2]) << 16) | (uint32_t(at[3]) << 24);
}

static inline uint64_t bootALe64(const uint8_t *at)
{
  return uint64_t(bootALe32(at)) | (uint64_t(bootALe32(at + 4)) << 32);
}

// Parse a GPT entry array and return the single partition named "boot_a" when it fits the usable range and is exactly
// 96 MiB. A missing, duplicated, mis-sized or out-of-range boot_a fails; "boot_b" and every other name are ignored.
static bool bootAParseGptEntries(const uint8_t *entries, uint32_t count, uint32_t entrySize,
                                 uint64_t usableFirst, uint64_t usableLast, BootAPartitionRange *out)
{
  if (!entries || !out || !count || count > 128 || entrySize < 128 || entrySize > 512) return false;
  bool found = false;
  BootAPartitionRange result = { 0, 0 };
  for (uint32_t index = 0; index < count; ++index) {
    const uint8_t *entry = entries + size_t(index) * entrySize;
    bool used = false;
    for (unsigned i = 0; i < 16; ++i) used = used || entry[i] != 0;
    if (!used) continue;
    const uint64_t first = bootALe64(entry + 32);
    const uint64_t last = bootALe64(entry + 40);
    if (!first || last < first) return false;
    // GPT partition names are UTF-16LE. Compare the exact NUL-terminated C string "boot_a".
    static const uint8_t wanted[12] = { 'b', 0, 'o', 0, 'o', 0, 't', 0, '_', 0, 'a', 0 };
    bool namedBootA = true;
    for (unsigned i = 0; i < 12; ++i) namedBootA = namedBootA && entry[56 + i] == wanted[i];
    if (!namedBootA) continue;
    if (entry[56 + 12] != 0 || entry[57 + 12] != 0) return false;   // "boot_a..." is not boot_a
    if (usableFirst && usableLast < usableFirst) return false;
    if (first < usableFirst || last > usableLast) return false;
    if (last - first + 1 != kBootABlocks) return false;
    if (found) return false;                                      // ambiguous duplicate boot_a
    found = true;
    result = { first, last };
  }
  if (!found) return false;
  *out = result;
  return true;
}
