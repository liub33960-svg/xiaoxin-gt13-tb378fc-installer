// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <vector>

#include "../GeniSpi.h"
#include "../TouchDmaSmmu.h"

using namespace erhaitouch::genispi;
using namespace erhaitouch::dmasmmu;

static void test_dma_smmu_plan_apply_detach() {
    std::vector<uint32_t> regs(kAppsSmmuSize / 4u, 0u);
    auto rd = [&](uint32_t off) -> uint32_t { return regs[off >> 2]; };
    auto wr = [&](uint32_t off, uint32_t v) { regs[off >> 2] = v; };

    // Simulate SMMUv2 with 64 SMR groups, 16 banks, 64 pages, 36-bit OAS, Stage-1 4 KiB supported.
    regs[kScr0 >> 2] = 0u;
    regs[kIdr0 >> 2] = kIdr0S1ts | 64u;
    regs[kIdr1 >> 2] = (5u << 28) | (1u << 16) | 16u;  // 64 pages, first S1 bank=1, 16 banks
    regs[kIdr2 >> 2] = kIdr2Ptfs4k | (1u << 4);        // 36-bit OAS

    // Simulate CB0 occupied and active; slot 2 pointing to CB2.
    regs[smrOffset(2) >> 2] = kSmrValid | 0x0010u;
    regs[s2crOffset(2) >> 2] = 2u;
    regs[((64u + 0u) * kPageSize + kCbSctlr) >> 2] = kSctlrM;
    regs[((64u + 2u) * kPageSize + kCbSctlr) >> 2] = kSctlrM;

    alignas(4096) uint8_t dmaMem[kAllocBytes]{};
    const uint64_t allocPa = 0x100000000ULL;  // 4 GiB, within 36-bit OAS
    auto *pt = reinterpret_cast<uint64_t *>(dmaMem);
    assert(buildPageTables(pt, allocPa, 36u));

    Plan p = plan(kTouchSeDmaSid, kAppsSmmuSize, rd);
    assert(p.ok());
    assert(p.bank == 15u);
    assert(p.slot == 63u);

    ApplyState st{};
    const char *err = apply(p, kTouchSeDmaSid, allocPa, rd, wr, []() { return false; }, st);
    assert(err == nullptr);
    assert(st.installed);
    assert(verifyRoute(p, kTouchSeDmaSid, allocPa, rd));
    assert(classifyRouteState(p, kTouchSeDmaSid, allocPa, rd) == RouteState::Intact);

    assert(detach(p, kTouchSeDmaSid, allocPa, rd, wr, []() { return false; }, st));
    assert(!st.installed);
    assert((regs[smrOffset(p.slot) >> 2] & kSmrValid) == 0u);
    assert((regs[(p.cbOffset + kCbSctlr) >> 2] & kSctlrM) == 0u);
}

static void test_geni_sedma_clock_and_xfer() {
    const uint32_t levels[8] = {19200000u, 100000000u, 0, 0, 0, 0, 0, 0};
    ClockChoice c = chooseFastDmaSpiClock(kDmaTargetSpiHz, levels, 8u, true);
    assert(c.ok);
    assert(c.sourceHz == kTcxoHz);
    assert(c.divider == 2u);
    assert(c.actualHz == 9600000u);

    uint32_t se[0x1000 >> 2]{};
    auto rd = [&](uint32_t off) -> uint32_t {
        if (off == kDmaTxIrqStat && se[kDmaTxLen >> 2] != 0u) return kDmaDone | kDmaEot;
        if (off == kDmaRxIrqStat && se[kDmaRxLen >> 2] != 0u) return kDmaDone | kDmaEot;
        return se[off >> 2];
    };
    uint8_t txShadow[128]{};
    uint8_t rxShadow[128]{};
    uint64_t ticks = 0;
    uint32_t lastTxLen = 0, lastRxLen = 0;
    auto wr = [&](uint32_t off, uint32_t v) {
        if (off == kDmaTxLen) {
            lastTxLen = v;
            se[kDmaTxIrqStat >> 2] = kDmaDone | kDmaEot;
        } else if (off == kDmaRxLen) {
            lastRxLen = v;
            se[kDmaRxIrqStat >> 2] = kDmaDone | kDmaEot;
        } else if (off == kDmaTxFsmRst) {
            se[kDmaTxIrqStat >> 2] = kDmaResetDone;
        } else if (off == kDmaRxFsmRst) {
            se[kDmaRxIrqStat >> 2] = kDmaResetDone;
        } else if (off == kDmaTxIrqClr) {
            se[kDmaTxIrqStat >> 2] &= ~v;
        } else if (off == kDmaRxIrqClr) {
            se[kDmaRxIrqStat >> 2] &= ~v;
        } else {
            se[off >> 2] = v;
        }
    };

    assert(dmaConfigureSe(rd, wr, [&]() { return ++ticks; }, [](uint32_t) {}, c, 16u));

    const uint8_t hdr[2] = {0x00u, 0x00u};
    uint8_t out[65]{};
    for (unsigned i = 0; i < sizeof(out); ++i) rxShadow[2u + i] = uint8_t(0xa0u ^ i);
    DmaDiag diag{};
    assert(dmaTransfer(
        rd, wr, [&]() { return ++ticks; }, [](uint32_t) {},
        [](void *, size_t) {}, [](void *, size_t) {}, [](void *, size_t) {},
        txShadow, kTxIovaBase, rxShadow, kRxIovaBase, 128u,
        hdr, 2u, nullptr, 0u, out, 2u, sizeof(out), &diag, 50000u, c.actualHz, false));
    assert(lastTxLen == 67u && lastRxLen == 67u);
    for (unsigned i = 0; i < sizeof(out); ++i) assert(out[i] == uint8_t(0xa0u ^ i));
}

int main() {
    test_dma_smmu_plan_apply_detach();
    test_geni_sedma_clock_and_xfer();
    printf("PASS: test_geni_sedma\n");
    return 0;
}
