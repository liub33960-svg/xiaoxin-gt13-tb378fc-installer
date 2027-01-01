// SPDX-License-Identifier: BSD-2-Clause-Patent
// Portable Lenovo TB378FC (zhiyu) microSD (SM8750 SDHC2 + BayHub BH201) hardware contract & PIO logic.
// Verified against tb378fc-ubuntu patches 0020/0023/0024 and xiaoxin-gt13-tb378fc-macos live validation:
//   - Controller base: SM8750 SDHC2 @ 0x08804000
//   - Card detect:     TLMM GPIO 55 (active-high, bias-pull-up)
//   - Power rail:      ONLY ldob9 (vmmc 2.96 V) — NEVER touch ldob8 (reserved exclusively for rear OV13B10 AVDD!)
//   - External feedback clock: HC_VENDOR_SPEC (0x260) bit 24 (qcom,external-fb-clk)
//   - Pad drive strength: 4 mA (higher 6/16 mA causes ringing & Data CRC Error 0x208000 through BH201)
//   - Safe speed policy: skip 50 MHz CMD6 when DLL tuning is absent; run 4-bit 25 MHz with 256 KiB blocks (~10 MB/s, 0 errors).
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace zhiyusdhc {

constexpr uint64_t kSdhc2Base = 0x08804000ULL;
constexpr unsigned kCardDetectGpio = 55u;
constexpr bool kCardDetectActiveHigh = true;

// Qualcomm SDHCI vendor registers (drivers/mmc/host/sdhci-msm.c + tb378fc-ubuntu patch 0023).
constexpr uint32_t kRegHcVendorSpec = 0x260u;
constexpr uint32_t kBitExternalFbClk = 1u << 24;
constexpr uint32_t kBitCorePwrctlIrq = 1u << 16;

constexpr uint32_t kDriveStrengthMa = 4u;
constexpr uint32_t kSafeClockHz = 25000000u;
constexpr uint32_t kMaxBlockBytes = 256u * 1024u; // 256 KiB (512 sectors)
constexpr uint32_t kSectorBytes = 512u;
constexpr uint32_t kMaxSectorsPerTransfer = kMaxBlockBytes / kSectorBytes;

// Rail guard: TB378FC SDHC2 may ONLY vote ldob9 (2960 mV). Touching ldob8 corrupts rear camera AVDD.
constexpr const char *kAllowedVmmcRail = "ldob9";
constexpr unsigned kVmmcMv = 2960u;

inline bool isRailAllowed(const char *name) {
    if (!name) return false;
    const char *a = name;
    const char *b = kAllowedVmmcRail;
    while (*a && *b) {
        if (*a != *b) return false;
        ++a; ++b;
    }
    return *a == '\0' && *b == '\0';
}

// Evaluate card presence from raw TLMM GPIO 55 input bit (bit 0).
inline bool cardPresentFromGpio(uint32_t gpioInReg) {
    const bool high = (gpioInReg & 1u) != 0u;
    return kCardDetectActiveHigh ? high : !high;
}

// Configure HC_VENDOR_SPEC (0x260) to enable BayHub BH201 external feedback clock (bit 24).
inline uint32_t applyExternalFbClk(uint32_t vendorSpec) {
    return vendorSpec | kBitExternalFbClk;
}

// Clamp transfer sector count to BH201-verified 256 KiB maximum chunk.
inline uint32_t clampTransferSectors(uint32_t requested) {
    if (requested == 0u) return 0u;
    return requested > kMaxSectorsPerTransfer ? kMaxSectorsPerTransfer : requested;
}

struct Bh201Policy {
    bool skipHighSpeedCmd6 = true;
    bool externalFbClk = true;
    uint32_t driveStrengthMa = kDriveStrengthMa;
    uint32_t clockHz = kSafeClockHz;
    uint32_t maxBlockBytes = kMaxBlockBytes;

    // Never issue proprietary BH201 config commands or un-tuned 50 MHz CMD6 switches.
    bool allowCmd6HighSpeed() const { return !skipHighSpeedCmd6; }
    bool allowBh201VendorCmd() const { return false; }
};

} // namespace zhiyusdhc
