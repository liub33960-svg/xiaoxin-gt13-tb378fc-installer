// SPDX-License-Identifier: BSD-2-Clause-Patent
// Dongwoon DW9807 / GT9772B voice-coil focus motor driver for Lenovo TB378FC rear OV13B10.
// Hardware verified against tb378fc-ubuntu patch 0007 (dw9807-vcm.c & sm8750-lenovo-tb378fc-camera.dtsi):
//   - I2C address 0x0c on CCI0 bus 0 (shared with OV13B10 @ 0x36), supply ldob16 (2.8V)
//   - Focus range clamped to [0, 400] (dongwoon,focus-range = <0 400>)
//   - CRITICAL: MSB (0x03) and LSB (0x04) MUST be written in two separate 2-byte I2C transfers;
//     a 3-byte burst write is silently ignored by the GT9772B/DW9807 actuator on TB378FC.
//   - Soft ramp-down on power-off prevents audible lens click during sleep.
#pragma once
#include <stddef.h>
#include <stdint.h>

namespace sm8750camera {

constexpr uint8_t kDw9807CtlAddr = 0x02u;
constexpr uint8_t kDw9807MsbAddr = 0x03u;
constexpr uint8_t kDw9807LsbAddr = 0x04u;
constexpr uint8_t kDw9807StatusAddr = 0x05u;
constexpr uint8_t kDw9807ModeAddr = 0x06u;
constexpr uint8_t kDw9807ResonanceAddr = 0x07u;

constexpr uint8_t kDw9807CtlPowerDown = 0x01u;
constexpr uint8_t kDw9807CtlActive = 0x00u;
constexpr uint8_t kDw9807CtlRingEnable = 0x02u;
constexpr uint8_t kDw9807StatusBusy = 0x01u;

constexpr unsigned kDw9807FocusMin = 0u;
constexpr unsigned kDw9807FocusMax = 400u;
constexpr unsigned kDw9807ParkStep = 16u;
constexpr unsigned kDw9807CtrlDelayUs = 1000u;
constexpr unsigned kDw9807PowerOnUs = 10000u;
constexpr unsigned kDw9807MaxRetries = 10u;

// Ops concept:
//   bool rail(bool on);
//   bool write(const uint8_t *bytes, size_t count);
//   bool read(uint8_t reg, uint8_t &val);
//   void delay(unsigned us);
template <class Ops>
class Dw9807Vcm {
  public:
    explicit Dw9807Vcm(Ops ops, unsigned minPos = kDw9807FocusMin, unsigned maxPos = kDw9807FocusMax)
        : io_(ops), minPos_(minPos), maxPos_(maxPos) {}

    bool ready() const { return ready_; }
    unsigned position() const { return pos_; }
    unsigned moves() const { return moves_; }

    bool powerOn() {
        pos_ = 0;
        moves_ = 0;
        if (!io_.rail(true)) return false;
        on_ = true;
        io_.delay(kDw9807PowerOnUs);
        const uint8_t wake[2] = {kDw9807CtlAddr, kDw9807CtlActive};
        const uint8_t ring[2] = {kDw9807CtlAddr, kDw9807CtlRingEnable};
        const uint8_t mode[2] = {kDw9807ModeAddr, 0x40u};      // SAC3 mode
        const uint8_t presc[2] = {kDw9807ResonanceAddr, 0x60u};
        if (!io_.write(wake, 2) || !io_.write(ring, 2) ||
            !io_.write(mode, 2) || !io_.write(presc, 2)) {
            cut();
            return false;
        }
        ready_ = true;
        return true;
    }

    bool move(unsigned target) {
        if (!ready_) return false;
        if (target < minPos_) target = minPos_;
        if (target > maxPos_) target = maxPos_;
        if (!waitIdle()) return false;
        // Separate 2-byte I2C transfers for MSB then LSB (required by TB378FC actuator).
        const uint8_t txMsb[2] = {kDw9807MsbAddr, uint8_t((target >> 8) & 0x03u)};
        const uint8_t txLsb[2] = {kDw9807LsbAddr, uint8_t(target & 0xffu)};
        if (!io_.write(txMsb, 2) || !io_.write(txLsb, 2)) {
            cut();
            return false;
        }
        pos_ = target;
        ++moves_;
        return true;
    }

    void powerOff() {
        if (ready_) {
            while (pos_ > minPos_) {
                const unsigned next = (pos_ > minPos_ + kDw9807ParkStep) ? (pos_ - kDw9807ParkStep) : minPos_;
                if (!move(next)) break;
                io_.delay(kDw9807CtrlDelayUs);
            }
            const uint8_t pd[2] = {kDw9807CtlAddr, kDw9807CtlPowerDown};
            (void)io_.write(pd, 2);
            io_.delay(kDw9807CtrlDelayUs);
        }
        cut();
    }

  private:
    bool waitIdle() {
        for (unsigned i = 0; i < kDw9807MaxRetries; ++i) {
            uint8_t status = 0;
            if (!io_.read(kDw9807StatusAddr, status)) return false;
            if ((status & kDw9807StatusBusy) == 0u) return true;
            io_.delay(kDw9807CtrlDelayUs);
        }
        return false;
    }

    void cut() {
        if (on_) io_.rail(false);
        on_ = false;
        ready_ = false;
        pos_ = 0;
    }

    Ops io_;
    unsigned minPos_, maxPos_;
    bool on_ = false, ready_ = false;
    unsigned pos_ = 0, moves_ = 0;
};

} // namespace sm8750camera
