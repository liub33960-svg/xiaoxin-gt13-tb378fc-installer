// SPDX-License-Identifier: BSD-2-Clause-Patent
// Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu) battery protection & pure bypass controller.
// Hardware verified against live TB378FC qcom_battmgr telemetry:
//   - Stock FirmwareChargeLimitUA = 9,400,000 uA (9.4 A) — NEVER use Y700's 13 A limit!
//   - Allowlisted Qualcomm PMIC GLINK write: PBM_OP_BATTERY_SET (0x31), prop = 10 (CHARGE_CTRL_LIMIT)
//   - Guards against full-charge 2 A trickle overwriting stock restore limit, enforces 10% low-battery
//     safety override, 45 C over-temperature guard, and restores stock 9.4 A limit on shutdown/disconnect.
#pragma once

#include <stdint.h>

namespace zhiyucharge {

constexpr uint32_t kStockChargeLimitUa = 9400000u; // 9.4 A verified TB378FC factory ceiling
constexpr uint32_t kMinValidRestoreUa = 4000000u;  // Ignore 2 A full-charge trickle readings
constexpr uint32_t kBypassChargeUa = 0u;           // 0 uA = pure AC bypass (system runs off adapter)
constexpr uint32_t kLowBatteryOverridePct = 10u;   // Force charging on if SoC <= 10%
constexpr int32_t  kOverTempDeciC = 450;           // 45.0 C over-temperature pause threshold
constexpr int32_t  kColdTempDeciC = 0;             // 0.0 C cold-temperature pause threshold

// Qualcomm PMIC GLINK battmgr allowlist constants
constexpr uint32_t kPbmOpBatterySet = 0x31u;
constexpr uint32_t kPbmPropChargeCtrlLimit = 10u;

enum class ChargeMode : uint8_t {
    Normal = 0,     // Full charge to 100% (stock 9.4 A)
    Limit80 = 1,    // Hold between 75%..80%
    Protect4060 = 2,// Hold between 40%..60%
    PureBypass = 3, // Immediate 0 uA battery charge current (AC powers system directly)
};

inline bool isAllowedBattmgrWrite(uint32_t opcode, uint32_t prop) {
    return opcode == kPbmOpBatterySet && prop == kPbmPropChargeCtrlLimit;
}

struct ChargeLimitController {
    ChargeMode mode = ChargeMode::Normal;
    uint32_t restoreLimitUa = kStockChargeLimitUa;
    bool chargingPaused = false;

    // Record firmware-reported stock limit without letting 2 A full-charge trickle clobber it.
    void observeFirmwareLimit(uint32_t fwLimitUa) {
        if (fwLimitUa >= kMinValidRestoreUa && fwLimitUa <= kStockChargeLimitUa) {
            restoreLimitUa = fwLimitUa;
        }
    }

    // Compute target charge current limit (uA) for PBM_OP_BATTERY_SET prop=10 from an arbitrary
    // macOS charge limit percentage (0 or >=100 = unlimited, 55..99 = hold with 5% hysteresis).
    uint32_t evaluatePercent(uint32_t limitPct, uint32_t socPct, int32_t battTempDeciC,
                             bool adapterPresent, bool shuttingDown) {
        if (shuttingDown || !adapterPresent) {
            chargingPaused = false;
            return restoreLimitUa;
        }
        if (battTempDeciC >= kOverTempDeciC || battTempDeciC < kColdTempDeciC) {
            chargingPaused = true;
            return kBypassChargeUa;
        }
        if (socPct <= kLowBatteryOverridePct) {
            chargingPaused = false;
            return restoreLimitUa;
        }
        if (limitPct == 0u || limitPct >= 100u) {
            chargingPaused = false;
            return restoreLimitUa;
        }
        const uint32_t resumePct = limitPct > 5u ? (limitPct - 5u) : 0u;
        if (socPct >= limitPct) chargingPaused = true;
        else if (socPct <= resumePct) chargingPaused = false;
        return chargingPaused ? kBypassChargeUa : restoreLimitUa;
    }

    // Compute target charge current limit (uA) for PBM_OP_BATTERY_SET prop=10.
    uint32_t evaluate(uint32_t socPct, int32_t battTempDeciC, bool adapterPresent, bool shuttingDown) {
        if (shuttingDown || !adapterPresent) {
            chargingPaused = false;
            return restoreLimitUa;
        }
        // Thermal guard takes precedence over charging.
        if (battTempDeciC >= kOverTempDeciC || battTempDeciC < kColdTempDeciC) {
            chargingPaused = true;
            return kBypassChargeUa;
        }
        // Emergency low-battery override keeps device alive even in PureBypass / Limit modes.
        if (socPct <= kLowBatteryOverridePct) {
            chargingPaused = false;
            return restoreLimitUa;
        }
        switch (mode) {
        case ChargeMode::Normal:
            chargingPaused = false;
            return restoreLimitUa;
        case ChargeMode::PureBypass:
            chargingPaused = true;
            return kBypassChargeUa;
        case ChargeMode::Limit80:
            if (socPct >= 80u) chargingPaused = true;
            else if (socPct <= 75u) chargingPaused = false;
            return chargingPaused ? kBypassChargeUa : restoreLimitUa;
        case ChargeMode::Protect4060:
            if (socPct >= 60u) chargingPaused = true;
            else if (socPct <= 40u) chargingPaused = false;
            return chargingPaused ? kBypassChargeUa : restoreLimitUa;
        }
        return restoreLimitUa;
    }
};

} // namespace zhiyucharge
