// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "../ZhiyuSdhc.h"

using namespace zhiyusdhc;

int main() {
    // Rail guard: ONLY ldob9 allowed; ldob8 (rear camera AVDD) MUST be refused.
    assert(isRailAllowed("ldob9"));
    assert(!isRailAllowed("ldob8"));
    assert(!isRailAllowed("ldob10"));
    assert(!isRailAllowed(nullptr));

    // GPIO 55 active-high card detection
    assert(cardPresentFromGpio(0x1u));
    assert(!cardPresentFromGpio(0x0u));

    // External feedback clock bit 24 in HC_VENDOR_SPEC (0x260)
    const uint32_t vs = applyExternalFbClk(0x00000100u);
    assert((vs & kBitExternalFbClk) != 0u);
    assert((vs & 0x00000100u) != 0u);

    // Transfer chunk clamping to 256 KiB (512 sectors)
    assert(clampTransferSectors(0u) == 0u);
    assert(clampTransferSectors(64u) == 64u);
    assert(clampTransferSectors(512u) == 512u);
    assert(clampTransferSectors(2048u) == 512u);

    // BayHub BH201 safe policy
    Bh201Policy pol;
    assert(!pol.allowCmd6HighSpeed());
    assert(!pol.allowBh201VendorCmd());
    assert(pol.driveStrengthMa == 4u);
    assert(pol.clockHz == 25000000u);
    assert(pol.maxBlockBytes == 262144u);

    printf("PASS: zhiyu_sdhc_host\n");
    return 0;
}
