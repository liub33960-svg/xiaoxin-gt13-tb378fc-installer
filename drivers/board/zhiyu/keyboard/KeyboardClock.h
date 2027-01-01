// SPDX-License-Identifier: BSD-2-Clause-Patent
// Portable SM8750 QUPv3 GCC clock & shared vote-register math for KeyboardUart.
// Hardware reference: Linux drivers/clk/qcom/gcc-sm8750.c (wrap1/wrap2 branches,
// gcc_qupv3_wrap1_qspi_ref_clk_src @ 0x188c0, gcc_qupv3_wrap1_s2_clk_src @ 0x1828c)
// and drivers/clk/qcom/clk-rcg2.c (M/N/D encoding).
#pragma once
#include <stdint.h>

namespace erhaiuart {

constexpr uint32_t wrapperVoteMask(unsigned shift) { return 0xfu << shift; }
constexpr uint32_t seVoteMask(unsigned shift) { return 0xffu << (shift + 4u); }

// Release this SE's GCC vote bit without disturbing unrelated bits (e.g. PCIe0/I2C-hub
// sharing 0x52008). SE2 belongs exclusively to this driver so engineVoteBit is always
// cleared; wrapper bits are released only if we added them and no SE on the same
// wrapper remains voted.
constexpr uint32_t voteRelease(uint32_t current, uint32_t votesAdded,
                               unsigned wrapperShift, unsigned engineVoteBit)
{
    uint32_t next = current & ~(1u << engineVoteBit);
    if ((next & seVoteMask(wrapperShift)) == 0u) {
        next &= ~(votesAdded & wrapperVoteMask(wrapperShift));
    }
    return next;
}

// Decode a GCC RCG2 output rate in Hz. Unknown parents (such as GPLL7, whose rate is
// not fixed in gcc-sm8750.c; see BtHw.h) return 0 so callers reprogram GPLL0_EVEN.
constexpr uint32_t rcgRate(uint32_t cfg, uint32_t m, uint32_t negN)
{
    const unsigned parent = (cfg >> 8) & 7u;
    const unsigned div = cfg & 31u;
    uint64_t hz = parent == 0u ? 19200000ULL :
                  parent == 1u ? 600000000ULL :
                  parent == 6u ? 300000000ULL : 0ULL;
    if (div) hz = hz * 2ULL / (1ULL + div);
    if ((cfg >> 12) & 3u) {
        const uint64_t num = m & 0xffffu;
        const uint64_t den = (~negN & 0xffffu) + num;
        hz = den ? (hz * num / den) : 0ULL;
    }
    return uint32_t(hz);
}

// Linux drivers/clk/qcom/clk-regmap-divider.c (clk_regmap_div_ro_ops): div = (reg & 0xf) + 1.
constexpr unsigned postdivValue(uint32_t regVal) { return (regVal & 0xfu) + 1u; }

constexpr uint32_t effectiveRate(uint32_t rcgHz, unsigned postdiv)
{
    return postdiv ? (rcgHz / postdiv) : 0u;
}

struct FractionalRcgPlan {
    uint32_t m;
    uint32_t negNMinusM;
    uint32_t negD;
    uint32_t cfgBits;
};

// Plan GPLL0_EVEN (300 MHz, parent 6, /1, dual-edge MND) for baud * sampling * postdiv.
// Exact for 921600 baud: sampling 16 -> m=768*postdiv, sampling 32 -> m=1536*postdiv, n=15625
// (ftbl_gcc_qupv3_wrap1_qspi_ref_clk_src, gcc-sm8750.c:643,645).
inline bool planFractionalRcg(uint32_t baud, unsigned sampling, unsigned postdiv,
                              FractionalRcgPlan &out)
{
    if (!postdiv || postdiv > 16u || (sampling != 16u && sampling != 32u)) return false;
    if (baud != 921600u) return false;
    const uint32_t n = 15625u;
    const uint32_t m = (sampling == 16u ? 768u : 1536u) * postdiv;
    if (m == 0u || m >= n) return false;
    // clk-rcg2.c: d = clamp(n, m, 2 * (n - m)), written as ~d & 0xffff.
    uint32_t d = n;
    const uint32_t twoNMinusM = 2u * (n - m);
    if (d < m) d = m;
    if (d > twoNMinusM) d = twoNMinusM;
    out.m = m & 0xffffu;
    out.negNMinusM = (~(n - m)) & 0xffffu;
    out.negD = (~d) & 0xffffu;
    out.cfgBits = (2u << 12) | (6u << 8) | 1u;
    return true;
}

} // namespace erhaiuart
