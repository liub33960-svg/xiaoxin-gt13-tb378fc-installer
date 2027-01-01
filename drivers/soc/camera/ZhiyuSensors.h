// SPDX-License-Identifier: GPL-2.0-only
// SensorChip definitions for Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu):
//   - Rear:  OmniVision OV13B10 (13 MP, 2104x1560 RAW10 GRBG 2x2 binned, 19.2 MHz MCLK, 560 MHz 4-lane D-PHY)
//   - Front: GalaxyCore GC08A8  (8 MP,  3264x2448 RAW10 RGGB, 19.2 MHz MCLK, 336 MHz 4-lane D-PHY)
// Register tables live in Ov13b10Tables.h (Linux v6.12 ov13b10.c) and Gc08a8Regs.h (Linux gc08a8.c).
#pragma once
#include "SensorChip.h"
#include "Sm8750CameraABI.h"
#include "Ov13b10Tables.h"
#include "Gc08a8Regs.h"

namespace erhaicamera {

inline bool ov13b10ConfigureChip(const RegisterBus &bus) {
    if (!bus.write(0x0103u, 1, 1u)) return false;
    bus.delay(11000);
    return bus.table(ov13b10_init_1120mbps) &&
           bus.table(ov13b10_mode_2104x1560) &&
           bus.write(0x380eu, 2, 3196u);
}

inline bool ov13b10ControlsChip(const RegisterBus &bus, unsigned exposure, unsigned gain) {
    // Convert Q10 (1024 = 1x) to OV13B10 0x3508 Q8 (0x0100 = 1x .. 0x0f80 = 15.5x, LSB 0 per Linux ctrl->val << 1).
    unsigned regGain = (gain >> 2) & ~1u;
    if (regGain < 0x0100u) regGain = 0x0100u;
    if (regGain > 0x0f80u) regGain = 0x0f80u;
    return bus.write(0x3500u, 3, exposure) &&
           bus.write(0x3508u, 2, regGain);
}

inline bool gc08a8ConfigureChip(const RegisterBus &bus) {
    for (const auto &r : eldengc08a8::kGc08a8InitRegs)
        if (!bus.write(r.reg, 1, r.val)) return false;
    for (const auto &r : eldengc08a8::kGc08a8Mode3264x2448Regs)
        if (!bus.write(r.reg, 1, r.val)) return false;
    return true;
}

inline bool gc08a8ControlsChip(const RegisterBus &bus, unsigned exposure, unsigned gain) {
    return bus.write(0x0202u, 2, exposure) &&
           bus.write(0x0204u, 2, gain);
}

constexpr SensorChip OV13B10 = {
    .name = "OV13B10",
    .idRegister = 0x300au,
    .id = 0x560d42u,
    .idBytes = 3,
    .mclkHz = 19200000u,
    .powerOn = {{Supply::dovdd, 1500}, {Supply::dvdd, 1500}, {Supply::avdd, 1500}},
    .width = 2104u,
    .height = 1560u,
    .lines = 3196u,
    .linkHz = 560000000u,
    .bayer = kSm8750CameraGRBG,
    .exposure = {.minimum = 4u, .margin = 8u, .step = 1u},
    .gainMax = 15872u,
    .configure = ov13b10ConfigureChip,
    .controls = ov13b10ControlsChip,
};

constexpr SensorChip GC08A8 = {
    .name = "GC08A8",
    .idRegister = 0x03f0u,
    .id = 0x08a8u,
    .idBytes = 2,
    .mclkHz = 19200000u,
    .powerOn = {{Supply::dovdd, 1500}, {Supply::dvdd, 1500}, {Supply::avdd, 1500}},
    .width = 3264u,
    .height = 2448u,
    .lines = 2548u,
    .linkHz = 336000000u,
    .bayer = kSm8750CameraRGGB,
    .exposure = {.minimum = 4u, .margin = 16u, .step = 1u},
    .gainMax = 16384u,
    .configure = gc08a8ConfigureChip,
    .controls = gc08a8ControlsChip,
};

} // namespace erhaicamera
