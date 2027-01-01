// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../Dw9807Vcm.h"
#include "../Ov13b10.h"
#include "CameraHw.h"
#include "CameraLease.h"
#include "CameraPower.h"
#include "CameraStream.h"
#include "CciMaster.h"
#include "LensMotor.h"

using namespace sm8750camera;

struct MockVcmOps {
    bool railOn = false;
    uint8_t regs[16] = {};
    unsigned twoByteWrites = 0;
    unsigned burstWrites = 0;
    unsigned busyPollsLeft = 2;

    bool rail(bool on) { railOn = on; return true; }
    bool write(const uint8_t *b, size_t n) {
        if (n == 2 && b[0] < sizeof(regs)) {
            regs[b[0]] = b[1];
            ++twoByteWrites;
            return true;
        }
        ++burstWrites;
        return false; // Simulate TB378FC GT9772B/DW9807 ignoring 3-byte bursts
    }
    bool read(uint8_t reg, uint8_t &val) {
        if (reg == kDw9807StatusAddr && busyPollsLeft > 0) {
            --busyPollsLeft;
            val = kDw9807StatusBusy;
            return true;
        }
        val = (reg < sizeof(regs)) ? regs[reg] : 0u;
        return true;
    }
    void delay(unsigned) {}
};

struct MockOv13Io {
    uint8_t chipId[3] = {0x56u, 0x0du, 0x42u};
    uint8_t lastMode = 0xffu;
    uint8_t exp[3] = {};
    uint8_t gain[2] = {};
    unsigned writes = 0;

    bool read8(uint16_t reg, uint8_t &val) {
        if (reg == kOv13b10RegChipIdH) { val = chipId[0]; return true; }
        if (reg == kOv13b10RegChipIdM) { val = chipId[1]; return true; }
        if (reg == kOv13b10RegChipIdL) { val = chipId[2]; return true; }
        val = 0;
        return true;
    }
    bool write8(uint16_t reg, uint8_t val) {
        ++writes;
        if (reg == kOv13b10RegModeSelect) lastMode = val;
        if (reg == kOv13b10RegExposureH) exp[0] = val;
        if (reg == kOv13b10RegExposureM) exp[1] = val;
        if (reg == kOv13b10RegExposureL) exp[2] = val;
        if (reg == kOv13b10RegGainH) gain[0] = val;
        if (reg == kOv13b10RegGainL) gain[1] = val;
        return true;
    }
    void delayUs(unsigned) {}
};

int main() {
    MockVcmOps vcmOps;
    Dw9807Vcm<MockVcmOps &> vcm(vcmOps);
    assert(vcm.powerOn());
    assert(vcm.ready() && vcmOps.railOn);
    assert(vcm.move(320u));
    assert(vcm.position() == 320u);
    assert(vcmOps.burstWrites == 0u);
    assert(vcmOps.regs[kDw9807MsbAddr] == ((320u >> 8) & 0x03u));
    assert(vcmOps.regs[kDw9807LsbAddr] == (320u & 0xffu));
    // Clamp above TB378FC max (400)
    assert(vcm.move(999u));
    assert(vcm.position() == kDw9807FocusMax);
    vcm.powerOff();
    assert(!vcm.ready() && !vcmOps.railOn && vcm.position() == 0u);

    MockOv13Io ov;
    uint32_t id = 0;
    assert(ov13b10Identify(ov, id) && id == kOv13b10ChipId);
    assert(ov13b10Configure(ov));
    assert(ov13b10SetExposure(ov, 1500u));
    assert(((uint32_t(ov.exp[0]) << 16) | (uint32_t(ov.exp[1]) << 8) | ov.exp[2]) == 1500u);
    assert(ov13b10SetGain(ov, 0x200u));
    assert(ov13b10SetStream(ov, true) && ov.lastMode == 1u);
    assert(ov13b10SetStream(ov, false) && ov.lastMode == 0u);

    // Verify TB378FC live Sm8750Camera wiring (OV13B10 + GC08A8 + DW9807 + CCI0 M0 + TLMM rear reset + 19.2 MHz MCLK + 24 MiB arena).
    static_assert(ERHAI_CAMERA_REAR_LENS_IS_DW9807 == 1u);
    static_assert(kCciMaster == 0u);
    static_assert(kSensorCount == 2u);
    static_assert(kSensors[0].position == kSm8750CameraRear && kSensors[0].resetPin == 11u && kSensors[0].resetPpid == 0u);
    static_assert(kSensors[0].chip == &erhaicamera::OV13B10);
    static_assert(kSensors[1].position == kSm8750CameraFront && kSensors[1].resetPin == 7u && kSensors[1].resetPpid == 0u);
    static_assert(kSensors[1].chip == &erhaicamera::GC08A8);
    static_assert(kSensors[0].chip->idRegister == 0x300au && kSensors[0].chip->id == 0x560d42u && kSensors[0].chip->idBytes == 3u);
    static_assert(kSensors[1].chip->idRegister == 0x03f0u && kSensors[1].chip->id == 0x08a8u && kSensors[1].chip->idBytes == 2u);
    static_assert(kSensors[0].mclk == 3u && kSensors[0].chip->mclkHz == kXoHz);
    static_assert(kSensors[1].mclk == 4u && kSensors[1].chip->mclkHz == kXoHz);
    static_assert(kMaxCameraArenaBytes == (24u << 20));
    static_assert(cciResetMaster(0u) == kCciResetM0 && cciResetMaster(1u) == kCciResetM1);

    // Verify Bayer orders and ping-pong DMA layouts for both live sensors.
    assert(kSensors[0].chip->bayer == kSm8750CameraGRBG);
    assert(kSensors[1].chip->bayer == kSm8750CameraRGGB);
    PairLayout rearPair{}, frontPair{};
    assert(pairLayout(2104u, 1560u, rearPair) && rearPair.arena <= kMaxCameraArenaBytes);
    assert(pairLayout(3264u, 2448u, frontPair) && frontPair.arena == (20u << 20));

    // Verify live SensorDevice<Ops> dispatch for TB378FC rear OV13B10 and front GC08A8.
    struct LiveSensorMock {
        uint32_t expectedId = 0;
        uint16_t expectedIdReg = 0;
        unsigned expectedIdBytes = 0;
        unsigned writeCount = 0;
        uint16_t lastReg = 0;
        uint32_t lastVal = 0;
        uint32_t vtsWritten = 0;
        uint32_t gainWritten = 0;
        uint32_t expWritten = 0;
        bool supply(erhaicamera::Supply, bool) { return true; }
        bool reset(bool) { return true; }
        bool clock(bool) { return true; }
        void delay(unsigned) {}
        bool read(unsigned reg, unsigned bytes, uint32_t &val) {
            assert(reg == expectedIdReg && bytes == expectedIdBytes);
            val = expectedId;
            return true;
        }
        bool write(unsigned reg, unsigned, unsigned val) {
            ++writeCount;
            lastReg = uint16_t(reg);
            lastVal = val;
            if (reg == 0x380eu) vtsWritten = val;
            if (reg == 0x3508u || reg == 0x0204u) gainWritten = val;
            if (reg == 0x3500u || reg == 0x0202u) expWritten = val;
            return true;
        }
    };
    {
        LiveSensorMock rm{0x560d42u, 0x300au, 3u};
        erhaicamera::SensorDevice<LiveSensorMock> rear(rm, *kSensors[0].chip);
        assert(rear.powerOn() && rear.identify() && rear.configure());
        assert(rm.vtsWritten == 3196u);
        assert(rm.expWritten == 1000u && rm.gainWritten == 0x0100u);
        assert(rear.controls(1501u, 15872u)); // odd exposure allowed on OV13B10; 15.5x -> 0x0f80
        assert(rm.expWritten == 1501u && rm.gainWritten == 0x0f80u);
        assert(rear.start() && rm.lastReg == 0x0100u && rm.lastVal == 1u);
        assert(rear.stop() && rm.lastReg == 0x0100u && rm.lastVal == 0u);
        assert(rear.powerOff());
    }
    {
        LiveSensorMock fm{0x08a8u, 0x03f0u, 2u};
        erhaicamera::SensorDevice<LiveSensorMock> front(fm, *kSensors[1].chip);
        assert(front.powerOn() && front.identify() && front.configure());
        assert(fm.writeCount == 265u + 173u + 2u);
        assert(fm.expWritten == 1000u && fm.gainWritten == 1024u);
        assert(front.controls(2000u, 4096u));
        assert(fm.expWritten == 2000u && fm.gainWritten == 4096u);
        assert(front.start() && fm.lastReg == 0x0100u && fm.lastVal == 1u);
        assert(front.stop() && fm.lastReg == 0x0100u && fm.lastVal == 0u);
        assert(front.powerOff());
    }

    // Verify LensMotor DW9807 wiring sends only 2-byte I2C writes and clamps to 400.
    struct LiveLensMock {
        unsigned twoByteWrites = 0, burstWrites = 0;
        uint8_t regs[16] = {};
        bool rail(bool) { return true; }
        bool write(const uint8_t *b, unsigned n) {
            if (n == 2u) { ++twoByteWrites; if (b[0] < sizeof regs) regs[b[0]] = b[1]; return true; }
            ++burstWrites;
            return false;
        }
        bool stored(uint16_t, uint8_t *, unsigned) { return false; }
        void delay(unsigned) {}
        uint64_t nowUs() { return 100000u; }
    };
    LiveLensMock lm;
    LensMotor<LiveLensMock &> lens(lm);
    lens.powerOn();
    lens.start();
    assert(lens.ready() && lm.burstWrites == 0u);
    assert(lens.move(600u) && lens.position() == kDw9807Max);
    assert(lm.regs[3] == ((kDw9807Max >> 8) & 3u) && lm.regs[4] == (kDw9807Max & 0xffu));
    lens.off();
    assert(!lens.ready() && lm.burstWrites == 0u);

    printf("PASS: zhiyu_camera_host\n");
    return 0;
}
