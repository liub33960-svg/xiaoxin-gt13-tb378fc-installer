// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "../ZhiyuChargeLimit.h"

using namespace zhiyucharge;

int main() {
    assert(isAllowedBattmgrWrite(kPbmOpBatterySet, kPbmPropChargeCtrlLimit));
    assert(!isAllowedBattmgrWrite(kPbmOpBatterySet, 99u));
    assert(!isAllowedBattmgrWrite(0x32u, kPbmPropChargeCtrlLimit));

    ChargeLimitController ctl;
    assert(ctl.restoreLimitUa == 9400000u);

    // Full-charge 2 A trickle MUST NOT overwrite the 9.4 A restore ceiling.
    ctl.observeFirmwareLimit(2000000u);
    assert(ctl.restoreLimitUa == 9400000u);

    // Out-of-range Y700 13 A value MUST be ignored.
    ctl.observeFirmwareLimit(13000000u);
    assert(ctl.restoreLimitUa == 9400000u);

    // 80% limit hysteresis (pause at >=80%, resume at <=75%)
    ctl.mode = ChargeMode::Limit80;
    assert(ctl.evaluate(79u, 300, true, false) == 9400000u);
    assert(ctl.evaluate(80u, 300, true, false) == 0u);
    assert(ctl.evaluate(76u, 300, true, false) == 0u);
    assert(ctl.evaluate(75u, 300, true, false) == 9400000u);

    // Pure bypass pauses charging immediately, unless SoC <= 10% safety override
    ctl.mode = ChargeMode::PureBypass;
    assert(ctl.evaluate(50u, 300, true, false) == 0u);
    assert(ctl.evaluate(10u, 300, true, false) == 9400000u);

    // Over-temperature (>=45 C) pauses even in Normal mode
    ctl.mode = ChargeMode::Normal;
    assert(ctl.evaluate(50u, 450, true, false) == 0u);

    // Shutdown always restores 9.4 A stock limit
    ctl.mode = ChargeMode::PureBypass;
    assert(ctl.evaluate(60u, 300, true, true) == 9400000u);

    // Arbitrary macOS charge limit percentage (e.g. 80% with 5% hysteresis, 0/100 unlimited)
    ctl = ChargeLimitController{};
    assert(ctl.evaluatePercent(0u, 90u, 300, true, false) == 9400000u && !ctl.chargingPaused);
    assert(ctl.evaluatePercent(100u, 100u, 300, true, false) == 9400000u && !ctl.chargingPaused);
    assert(ctl.evaluatePercent(80u, 79u, 300, true, false) == 9400000u && !ctl.chargingPaused);
    assert(ctl.evaluatePercent(80u, 80u, 300, true, false) == 0u && ctl.chargingPaused);
    assert(ctl.evaluatePercent(80u, 76u, 300, true, false) == 0u && ctl.chargingPaused);
    assert(ctl.evaluatePercent(80u, 75u, 300, true, false) == 9400000u && !ctl.chargingPaused);
    // Low-battery override & shutdown restore
    assert(ctl.evaluatePercent(60u, 60u, 300, true, false) == 0u && ctl.chargingPaused);
    assert(ctl.evaluatePercent(60u, 10u, 300, true, false) == 9400000u && !ctl.chargingPaused);
    assert(ctl.evaluatePercent(60u, 60u, 300, true, false) == 0u && ctl.chargingPaused);
    assert(ctl.evaluatePercent(60u, 60u, 300, true, true) == 9400000u && !ctl.chargingPaused);

    printf("PASS: zhiyu_charge_limit\n");
    return 0;
}
