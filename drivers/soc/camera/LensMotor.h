// SPDX-License-Identifier: BSD-2-Clause-Patent
// The rear lens's voice-coil motor, a ChipNext CN3927 on the rear sensor's bus. A higher position is a higher coil current.
// The set-up words and the word-wide position write are the stock camera's (com.qti.sensormodule.erhaimain.bin, actuatorDriver).
// What the words mean is the data sheet of the register-compatible Awinic AW86017: 0x84 is ringing control "VRC3", and 1 and
// 0x6f a lens period of 14.3 ms. A move takes 3/4 of the period, and the chip ignores every write until it ends.
#pragma once
#include <stddef.h>
#include <stdint.h>
#ifndef ERHAI_CAMERA_REAR_LENS_IS_DW9807
#define ERHAI_CAMERA_REAR_LENS_IS_DW9807 0u
#endif

namespace sm8750camera {

constexpr uint8_t kLensSetup[][2] = {{0xed, 0xab}, {0x06, 0x84}, {0x07, 0x01}, {0x08, 0x6f}};
constexpr uint8_t kDw9807Setup[][2] = {{0x02, 0x01}, {0x02, 0x00}, {0x02, 0x02}, {0x06, 0x40}, {0x07, 0x60}};
constexpr uint8_t kLensPosition = 0x03;
constexpr unsigned kLensMax = 1023;
constexpr unsigned kDw9807Max = 400;                          // TB378FC dongwoon,focus-range = <0 400>
constexpr unsigned kDw9807DefaultNear = 285;                  // coarse=(285-85)/5=40 -> 9-step scan 45..365 inside 0..400
constexpr unsigned kDw9807DefaultFar = 85;                    // satisfies far >= 2*coarse (85 >= 80) for ErhaiCameraFocus.h
constexpr unsigned kLensMoveUs = 11000;                       // AW86017 data sheet, registers 0x06 to 0x08: 0.75 x 14.28 ms
constexpr unsigned kLensPowerUs = 10000;                      // actuatorDriver's power-up: the I/O supply 1 ms, the motor's 10 ms
constexpr unsigned kLensSetupUs = 100;                        // actuatorDriver's wait after each word
constexpr unsigned kLensRest = 125;                           // from here the stock driver cuts the supply
constexpr uint16_t kLensStored = 0x40;                        // the module EEPROM's three factory positions, 16 bits each

// Ops: rail(on), write(bytes, count) to the motor, stored(offset, out, count) from the EEPROM, delay(us), nowUs().
template <class Ops>
class LensMotor {
 public:
  explicit LensMotor(Ops ops) : io(ops) {}
  bool ready() const { return ready_; }
  unsigned position() const { return position_; }
  unsigned moves() const { return moves_; }
  const uint8_t *stored() const { return stored_; }

  // The supply, before anything on the bus is addressed; start() once the bus is up.
  void powerOn()
  {
    position_ = moves_ = 0;
    for (uint8_t &b : stored_) b = 0;
    on_ = io.rail(true);
    readyUs_ = io.nowUs() + kLensPowerUs;
    if (!on_) cut();
  }
  void start()
  {
    if (!on_) return;
    settle();
    if (ERHAI_CAMERA_REAR_LENS_IS_DW9807) {
      for (unsigned i = 0; i < sizeof kDw9807Setup / sizeof kDw9807Setup[0]; ++i) {
        if (!io.write(kDw9807Setup[i], 2)) return cut();
        io.delay(i < 2u ? 1000u : kLensSetupUs);
      }
    } else {
      for (const auto &w : kLensSetup) {
        if (!io.write(w, 2)) return cut();
        io.delay(kLensSetupUs);
      }
    }
    ready_ = true;
    if (!io.stored(kLensStored, stored_, sizeof stored_))
      for (uint8_t &b : stored_) b = 0;
    if (ERHAI_CAMERA_REAR_LENS_IS_DW9807) {
      const unsigned near = unsigned(stored_[0]) | (unsigned(stored_[1]) << 8);
      const unsigned far = unsigned(stored_[2]) | (unsigned(stored_[3]) << 8);
      const unsigned coarse = near > far ? (near - far) / 5u : 0u;
      if (coarse < 10u || far < 2u * coarse || near + 2u * coarse > kDw9807Max) {
        stored_[0] = uint8_t(kDw9807DefaultNear & 0xffu);
        stored_[1] = uint8_t((kDw9807DefaultNear >> 8) & 0xffu);
        stored_[2] = uint8_t(kDw9807DefaultFar & 0xffu);
        stored_[3] = uint8_t((kDw9807DefaultFar >> 8) & 0xffu);
        stored_[4] = stored_[5] = 0;
      }
    }
  }
  // A motor that does not answer loses its supply until the next power-up: the lens rests and the video goes on.
  bool move(unsigned position)
  {
    if (!ready_ || position > kLensMax) return false;
    if (ERHAI_CAMERA_REAR_LENS_IS_DW9807 && position > kDw9807Max) position = kDw9807Max;
    if (set(position)) return true;
    cut();
    return false;
  }
  // The lens is let down in steps: cutting the current at once knocks it against its stop.
  void off()
  {
    while (ready_ && position_ > kLensRest && set(position_ / 2)) {}
    if (ready_) settle();
    if (ready_ && ERHAI_CAMERA_REAR_LENS_IS_DW9807) {
      const uint8_t pd[2] = {0x02, 0x01};
      (void)io.write(pd, 2);
      io.delay(1000);
    }
    if (on_) cut();
  }

 private:
  void settle()
  {
    const uint64_t now = io.nowUs();
    if (now < readyUs_) io.delay(unsigned(readyUs_ - now));
  }
  void cut()
  {
    io.rail(false);
    on_ = ready_ = false;
    position_ = 0;
  }
  bool set(unsigned position)
  {
    settle();
    if (ERHAI_CAMERA_REAR_LENS_IS_DW9807) {
      // GT9772B/DW9807 requires two separate 2-byte I2C transfers for MSB (0x03) and LSB (0x04).
      const uint8_t msb[2] = {0x03, uint8_t((position >> 8) & 0x03u)};
      const uint8_t lsb[2] = {0x04, uint8_t(position & 0xffu)};
      if (!io.write(msb, 2) || !io.write(lsb, 2)) return false;
    } else {
      const uint8_t w[3] = {kLensPosition, uint8_t(position >> 8), uint8_t(position)};
      if (!io.write(w, 3)) return false;
    }
    position_ = position;
    ++moves_;
    readyUs_ = io.nowUs() + kLensMoveUs;
    return true;
  }

  Ops io;
  bool on_ = false, ready_ = false;
  unsigned position_ = 0, moves_ = 0;
  uint64_t readyUs_ = 0;
  uint8_t stored_[6] = {};
};

}  // namespace sm8750camera
