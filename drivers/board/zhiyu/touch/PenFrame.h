// SPDX-License-Identifier: BSD-2-Clause-Patent
// Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu) NT36526E-THP + AP501U active stylus frame decoder.
// Verified against tb378fc-ubuntu patch 0005 and zhiyu-macos NT36526E stylus capture:
//   - Raw panel axes: 35040 x 21900 (tenths of a pixel for 3504x2190 landscape panel)
//   - Pressure: 12-bit 0..4095 (AP501U), big-endian in rep[65..77]
//   - Types: 0x01 tip, 0x02 eraser, 0xf0 MAC / 0xf1 identity (control packets), 0xff release
//   - Battery percent: rep[77] (0..100)
#ifndef ERHAI_TOUCH_PEN_FRAME_H
#define ERHAI_TOUCH_PEN_FRAME_H

#include <stdint.h>
#include <stddef.h>

namespace erhaitouch::stylus {
constexpr int32_t kPanelW = 35040, kPanelH = 21900;
template<class T> constexpr T clamp(T x, T lo, T hi) { return x < lo ? lo : x > hi ? hi : x; }

constexpr uint8_t kTip = 1u << 0, kBarrel = 1u << 1, kEraser = 1u << 2;
constexpr int32_t kXMax = kPanelW - 1, kYMax = kPanelH - 1;
constexpr int32_t kPressureMax = 4095, kTiltMax = 60;

struct PenAxes {
  uint8_t flags = 0;
  int32_t pressure = 0, tiltX = 0, tiltY = 0;
};

struct PanelPoint { int32_t x = 0, y = 0; };

struct PenSample {
  PanelPoint point;
  PenAxes axes;
  uint8_t batteryPercent = 0;
  bool batteryValid = false;
};

inline PenSample mapPen(PenSample sample, uint32_t degrees)
{
  PenAxes &a = sample.axes;
  sample.point = {clamp(sample.point.y, int32_t{0}, kXMax), kYMax - clamp(sample.point.x, int32_t{0}, kYMax)};
  const int32_t tx = clamp(a.tiltY, -kTiltMax, kTiltMax);
  const int32_t ty = clamp(-a.tiltX, -kTiltMax, kTiltMax);
  switch (degrees) {
  case 90:  a.tiltX = -ty; a.tiltY = tx; break;
  case 180: a.tiltX = -tx; a.tiltY = -ty; break;
  case 270: a.tiltX = ty; a.tiltY = -tx; break;
  default:  a.tiltX = tx; a.tiltY = ty; break;
  }
  return sample;
}

inline bool checksum(const uint8_t *p, unsigned n) { uint8_t sum = 0; while (n--) sum += *p++; return sum == 0; }
enum class PenDecode : uint8_t { Ignore, Sample, Release };

inline PenDecode decodePen(const uint8_t *payload, size_t length, PenSample &sample)
{
  if (!payload || length < 78u) return PenDecode::Ignore;
  const uint8_t *p = payload + 65;
  const uint8_t type = p[0];
  if (type == 0xffu) return PenDecode::Release;
  if (type == 0xf0u || type == 0xf1u) return PenDecode::Ignore;
  if (type != 1u && type != 2u) return PenDecode::Ignore;

  auto be = [](const uint8_t *v) { return int32_t(v[0]) * 256 + v[1]; };
  const int rawX = be(p + 1);
  const int rawY = be(p + 3);
  if (rawX > kPanelH || rawY > kPanelW) return PenDecode::Ignore;

  const int pressure = clamp(be(p + 5), 0, kPressureMax);
  const int distance = be(p + 9);
  if (!pressure && !distance) return PenDecode::Release;

  sample.point = {rawX, rawY};
  const uint8_t btns = p[11];
  uint8_t flags = 0;
  if (pressure > 0) flags |= (type == 2u) ? kEraser : kTip;
  if (btns & 1u) flags |= kBarrel;
  if ((btns & 2u) || type == 2u) flags |= kEraser;
  sample.axes = {flags, pressure, clamp(int32_t(int8_t(p[7])), -kTiltMax, kTiltMax),
                 clamp(int32_t(int8_t(p[8])), -kTiltMax, kTiltMax)};
  sample.batteryValid = p[12] <= 100u;
  sample.batteryPercent = sample.batteryValid ? p[12] : 0u;
  return PenDecode::Sample;
}

// Only boost CPU/GPU on physical tip/eraser contact (never on hover) to avoid thermal spikes.
inline bool shouldBoostPen(const PenSample &sample)
{
  return (sample.axes.flags & (kTip | kEraser)) != 0u && sample.axes.pressure > 0;
}

constexpr uint32_t kPenGoneMs = 100;

struct PenRange {
  bool near = false;
  uint64_t lastMs = 0;
  uint32_t longestGapMs = 0, lost = 0;

  void frame(uint64_t nowMs) {
    if (near && nowMs - lastMs > longestGapMs) longestGapMs = uint32_t(nowMs - lastMs);
    near = true;
    lastMs = nowMs;
  }
  bool expire(uint64_t nowMs) {
    if (!near || nowMs - lastMs < kPenGoneMs) return false;
    near = false;
    ++lost;
    return true;
  }
  uint32_t waitMs(uint64_t nowMs, uint32_t idleMs) const {
    if (!near) return idleMs;
    const uint64_t past = nowMs - lastMs, left = past < kPenGoneMs ? kPenGoneMs - past : 1;
    return left < idleMs ? uint32_t(left) : idleMs;
  }
};

constexpr uint8_t kPenTypeOff = 0;
constexpr uint8_t kPenTypeMax = 2;

constexpr uint8_t penScanSubcmd(uint8_t penType) {
  switch (penType) {
  case 0: return 0x11;
  case 1: return 0x10;
  case 2: return 0x12;
  default: return 0;
  }
}

template<class Write, class Read, class Sleep>
bool scanModeCommand(uint8_t penType, Write write, Read read, Sleep sleep) {
  const uint8_t sub = penScanSubcmd(penType);
  if (!sub) return false;
  uint8_t state = 0;
  for (unsigned i = 0; i < 5; ++i) {
    if (state != 0x7f) write(uint16_t(0x7f) | (uint16_t(sub) << 8));
    sleep(20);
    state = read();
    if (!state) return true;
  }
  return false;
}
} // namespace erhaitouch::stylus
#endif
