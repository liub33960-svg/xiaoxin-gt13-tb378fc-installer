// SPDX-License-Identifier: BSD-2-Clause-Patent
// Portable Lenovo TB378FC magnetic Pogo UART byte-stream assembler, HID translator,
// and bidirectional MCU LED/FnLock command builder (host-testable, zero IOKit deps).
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include "LenovoPogoProtocol.h"
#include "KeyboardBoard.h"

namespace zhiyupogo {

// Stream-level PPP frame extractor (0x7e 0xff ... 0x7e) with automatic resync on noise.
class StreamFramer {
  public:
    template <class Callback>
    void feed(const uint8_t *bytes, size_t count, Callback &&onPlain) {
        for (size_t i = 0; i < count; ++i) feedByte(bytes[i], onPlain);
    }

    unsigned framesDecoded() const { return decoded_; }
    unsigned frameErrors() const { return errors_; }

    void reset() {
        inFrame_ = false;
        len_ = 0;
    }

  private:
    template <class Callback>
    void feedByte(uint8_t b, Callback &&onPlain) {
        if (b == kPppFlag) {
            if (inFrame_ && len_ >= 4u) {
                buf_[len_++] = kPppFlag;
                uint8_t plain[kMaxRawLen];
                const int n = decodeFrame(buf_, len_, plain, sizeof(plain));
                if (n > 0) {
                    ++decoded_;
                    onPlain(plain, static_cast<size_t>(n));
                } else {
                    ++errors_;
                }
            }
            inFrame_ = true;
            len_ = 0;
            buf_[len_++] = kPppFlag;
            return;
        }
        if (!inFrame_) return;
        if (len_ == 1u && b != kPppAddr) {
            // Spurious flag before non-0xff byte: drop until next flag.
            inFrame_ = false;
            len_ = 0;
            return;
        }
        if (len_ + 1u >= sizeof(buf_)) {
            ++errors_;
            inFrame_ = false;
            len_ = 0;
            return;
        }
        buf_[len_++] = b;
    }

    uint8_t buf_[kMaxFrameLen] = {};
    size_t len_ = 0;
    bool inFrame_ = false;
    unsigned decoded_ = 0;
    unsigned errors_ = 0;
};

// Map Windows-ordered modifiers (Alt/GUI) to macOS Command/Option using board.toml [keyboard.layout].
inline uint8_t remapModifiers(uint8_t raw) {
    uint8_t out = 0;
    for (unsigned bit = 0; bit < 8u; ++bit) {
        if (raw & (1u << bit)) out |= uint8_t(1u << erhaiboard::modifier_map[bit]);
    }
    return out;
}

inline uint16_t remapConsumerUsage(uint16_t usage) {
    for (const auto &entry : erhaiboard::consumer_map) {
        if (entry[0] == usage) return entry[1];
    }
    return usage;
}

// Build standard macOS HID Report ID 5 (9 bytes: [5, mods, fn, k0..k5]) from Lenovo 0x11 report.
// Returns false on HID ErrorRollOver (0x01) so stuck/corrupt packets are ignored.
inline bool buildMacKeyboardReport(const KbdReport &in, uint8_t out[9]) {
    for (size_t i = 0; i < 6u; ++i) {
        if (in.keys[i] == 0x01u) return false;
    }
    out[0] = 0x05u;
    out[1] = remapModifiers(in.modifiers);
    out[2] = 0x00u;
    size_t pos = 0;
    for (size_t i = 0; i < 6u; ++i) {
        const uint8_t k = in.keys[i];
        if (k == erhaiboard::fn_key) {
            out[2] = 0x01u; // Apple Vendor Top Case Fn / Globe
            continue;
        }
        if (pos < 6u) out[3u + pos++] = k;
    }
    while (pos < 6u) out[3u + pos++] = 0u;
    return true;
}

// Build standard macOS HID Report ID 6 (5 bytes: [6, u0_lo, u0_hi, u1_lo, u1_hi]) from Lenovo 0x12 report.
inline void buildMacConsumerReport(const CuskeyReport &in, uint8_t out[5]) {
    const uint16_t u0 = remapConsumerUsage(in.usages[0]);
    const uint16_t u1 = remapConsumerUsage(in.usages[1]);
    out[0] = 0x06u;
    out[1] = uint8_t(u0 & 0xffu);
    out[2] = uint8_t(u0 >> 8);
    out[3] = uint8_t(u1 & 0xffu);
    out[4] = uint8_t(u1 >> 8);
}

// Build host->MCU LED / power / FnLock command (plain 6 bytes: [0x6a, 0x04, subcmd, 0x02, val, 0x00]).
inline size_t buildHostLedCmd(uint8_t subcmd, bool on, uint8_t out[6]) {
    out[0] = kHostCmdHeader;
    out[1] = 0x04u;
    out[2] = subcmd;
    out[3] = 0x02u;
    out[4] = on ? 0x01u : 0x00u;
    out[5] = 0x00u;
    return 6u;
}

// Portable power & attach state machine for ZhiyuKeyboard (host-testable, zero IOKit deps).
// Sole owner of UART/power/attach state and held HID key flags across hot-plug and s2idle.
struct PowerMachine {
    bool uartUp = false;
    bool attached = false;
    bool powered = false;
    bool kbdDown = false;
    bool cusDown = false;

    void noteKbdReport(const KbdReport &r) {
        bool any = r.modifiers != 0u;
        for (size_t i = 0; i < 6u && !any; ++i) any = r.keys[i] != 0u;
        kbdDown = any;
    }

    void noteCuskeyReport(const CuskeyReport &r) {
        cusDown = (r.usages[0] != 0u) || (r.usages[1] != 0u);
    }

    template <class Ops>
    void releaseInput(Ops &ops) {
        ops.releaseInput(kbdDown, cusDown);
        kbdDown = false;
        cusDown = false;
    }

    template <class Ops>
    void syncAttach(Ops &ops, bool plugged) {
        if (!uartUp) {
            if (powered) {
                ops.setPower(false);
                powered = false;
            }
            if (attached) {
                releaseInput(ops);
                attached = false;
                ops.publishAttached(false);
            }
            return;
        }
        if (plugged) {
            if (!powered) {
                ops.setPower(true);
                powered = true;
                ops.initAttachedDevice();
            }
            if (!attached) {
                attached = true;
                ops.publishAttached(true);
            }
        } else {
            if (attached || powered) releaseInput(ops);
            if (powered) {
                ops.setPower(false);
                powered = false;
            }
            if (attached) {
                attached = false;
                ops.publishAttached(false);
            }
        }
    }

    // System sleep (kOff): disarm detect IRQ, stop UART (GIC SPI + DMA + clocks) before cutting
    // keyboard supply so power-down never injects a BREAK burst into live RX DMA, then release
    // only held inputs without publishing a spurious detach.
    template <class Ops>
    bool suspend(Ops &ops) {
        ops.disarmDetect();
        bool ok = true;
        if (uartUp) {
            ok = ops.stopUart();
            if (ok) uartUp = false;
        }
        if (powered) {
            ops.setPower(false);
            powered = false;
        }
        releaseInput(ops);
        return ok;
    }

    // System wake (kOn): bring UART back up, re-arm detect IRQ before sampling detect pin, then
    // reconcile attach/power state (re-initializing MCU if still plugged, or publishing detach
    // if unplugged during sleep or if UART failed to restart).
    template <class Ops>
    bool resume(Ops &ops) {
        uartUp = ops.startUart();
        ops.armDetect();
        syncAttach(ops, ops.detected());
        return uartUp;
    }
};

} // namespace zhiyupogo
