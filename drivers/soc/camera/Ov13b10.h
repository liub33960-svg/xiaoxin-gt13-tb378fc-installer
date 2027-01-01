// SPDX-License-Identifier: BSD-2-Clause-Patent
// OmniVision OV13B10 (13MP rear camera) portable sensor driver for Lenovo TB378FC (zhiyu).
// Hardware verified against tb378fc-ubuntu patch 0007 (ov13b10.c & sm8750-lenovo-tb378fc-camera.dtsi):
//   - CCI0 bus 0, I2C addr 0x36, MCLK3 (GPIO 92) @ 19.2 MHz, reset GPIO 11 (active-low), CSIPHY5 @ 560 MHz
//   - Regulators: VAF ldob16 (2.8V), AVDD ldob8 (2.8V), DOVDD ldob10 (1.8V), DVDD ldob11 (1.2V)
//   - Power-on order: RST low (1ms) -> VAF (5ms) -> AVDD -> DOVDD -> DVDD -> RST high (5ms) -> MCLK (1ms)
#pragma once
#include <stddef.h>
#include <stdint.h>

namespace sm8750camera {

constexpr uint32_t kOv13b10ChipId = 0x560d42u;
constexpr uint16_t kOv13b10RegChipIdH = 0x300au;
constexpr uint16_t kOv13b10RegChipIdM = 0x300bu;
constexpr uint16_t kOv13b10RegChipIdL = 0x300cu;
constexpr uint16_t kOv13b10RegModeSelect = 0x0100u;
constexpr uint16_t kOv13b10RegSoftReset = 0x0103u;
constexpr uint16_t kOv13b10RegExposureH = 0x3500u;
constexpr uint16_t kOv13b10RegExposureM = 0x3501u;
constexpr uint16_t kOv13b10RegExposureL = 0x3502u;
constexpr uint16_t kOv13b10RegGainH = 0x3508u;
constexpr uint16_t kOv13b10RegGainL = 0x3509u;
constexpr uint16_t kOv13b10RegVtsH = 0x380eu;
constexpr uint16_t kOv13b10RegVtsL = 0x380fu;

constexpr uint16_t kOv13b10FullWidth = 4208u;
constexpr uint16_t kOv13b10FullHeight = 3120u;
constexpr uint16_t kOv13b10BinWidth = 2104u;
constexpr uint16_t kOv13b10BinHeight = 1560u;
constexpr uint32_t kOv13b10DefaultVts = 3220u;
constexpr uint16_t kOv13b10MinGain = 0x80u;  // 1x (Q7)
constexpr uint16_t kOv13b10MaxGain = 0x7c0u; // 15.5x (Q7)

struct Ov13b10Reg {
    uint16_t addr;
    uint8_t val;
};

// Minimal verified core setup registers for 4-lane 560 MHz MIPI CSI-2 RAW10 @ 19.2 MHz MCLK.
constexpr Ov13b10Reg kOv13b10CoreInit[] = {
    {0x0103u, 0x01u}, // Software reset
    {0x0303u, 0x01u}, // PLL1 prediv
    {0x0305u, 0x46u}, // PLL1 mult -> 560 MHz link freq from 19.2 MHz MCLK
    {0x3022u, 0x01u}, // MIPI 4-lane enable
    {0x3800u, 0x00u}, {0x3801u, 0x00u}, // X start = 0
    {0x3802u, 0x00u}, {0x3803u, 0x08u}, // Y start = 8
    {0x3804u, 0x10u}, {0x3805u, 0x7fu}, // X end = 4223
    {0x3806u, 0x0cu}, {0x3807u, 0x47u}, // Y end = 3143
    {0x3808u, 0x08u}, {0x3809u, 0x38u}, // Output width = 2104 (2x2 bin preview)
    {0x380au, 0x06u}, {0x380bu, 0x18u}, // Output height = 1560 (2x2 bin preview)
    {0x380cu, 0x04u}, {0x380du, 0x98u}, // HTS = 1176
    {0x380eu, 0x0cu}, {0x380fu, 0x94u}, // VTS = 3220
    {0x3820u, 0x01u}, {0x3821u, 0x01u}, // 2x2 binning
};

// Io concept:
//   bool read8(uint16_t reg, uint8_t &val);
//   bool write8(uint16_t reg, uint8_t val);
//   void delayUs(unsigned us);
template <class Io>
inline bool ov13b10Identify(Io &io, uint32_t &idOut)
{
    uint8_t h = 0, m = 0, l = 0;
    if (!io.read8(kOv13b10RegChipIdH, h) ||
        !io.read8(kOv13b10RegChipIdM, m) ||
        !io.read8(kOv13b10RegChipIdL, l)) {
        return false;
    }
    idOut = (uint32_t(h) << 16) | (uint32_t(m) << 8) | uint32_t(l);
    return idOut == kOv13b10ChipId;
}

template <class Io>
inline bool ov13b10Configure(Io &io)
{
    for (const auto &r : kOv13b10CoreInit) {
        if (!io.write8(r.addr, r.val)) return false;
        if (r.addr == kOv13b10RegSoftReset) io.delayUs(5000u);
    }
    return true;
}

template <class Io>
inline bool ov13b10SetExposure(Io &io, uint32_t lines, uint32_t vts = kOv13b10DefaultVts)
{
    if (lines < 4u) lines = 4u;
    if (vts > 8u && lines > vts - 8u) lines = vts - 8u;
    return io.write8(kOv13b10RegExposureH, uint8_t((lines >> 16) & 0x0fu)) &&
           io.write8(kOv13b10RegExposureM, uint8_t((lines >> 8) & 0xffu)) &&
           io.write8(kOv13b10RegExposureL, uint8_t(lines & 0xffu));
}

template <class Io>
inline bool ov13b10SetGain(Io &io, uint16_t gain)
{
    if (gain < kOv13b10MinGain) gain = kOv13b10MinGain;
    if (gain > kOv13b10MaxGain) gain = kOv13b10MaxGain;
    return io.write8(kOv13b10RegGainH, uint8_t((gain >> 8) & 0x1fu)) &&
           io.write8(kOv13b10RegGainL, uint8_t(gain & 0xf8u));
}

template <class Io>
inline bool ov13b10SetStream(Io &io, bool on)
{
    return io.write8(kOv13b10RegModeSelect, on ? 0x01u : 0x00u);
}

} // namespace sm8750camera
