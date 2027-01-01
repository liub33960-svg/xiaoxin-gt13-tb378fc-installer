// SPDX-License-Identifier: GPL-2.0-only
// Multitouch touchpad contact slot structure shared by TrackpadMT.h and ZhiyuKeyboard.
#pragma once
#include <stdint.h>

namespace erhaiwire {
static inline uint16_t little16(const uint8_t *p) {
    return uint16_t(p[0]) | (uint16_t(p[1]) << 8);
}

struct Contact {
    uint16_t x, y;
    uint8_t flags;
    bool down() const { return flags & 2; }
    bool palm() const { return (flags & 3) == 2; }
};

struct Contacts {
    static constexpr unsigned slotCount = 5;
    Contact slots[slotCount];
    uint8_t buttons;

    Contacts released() const {
        Contacts result = *this;
        result.buttons = 0;
        for (auto &s : result.slots) s.flags = 0;
        return result;
    }

    bool occupied() const {
        for (const auto &s : slots)
            if (s.down()) return true;
        return buttons & 3;
    }

    template<class Publish>
    bool update(const uint8_t *p, unsigned length, Publish publish) {
        if (length < 2) return false;
        unsigned records = p[length - 2];
        if (records > slotCount || length < 5 * records + 2) return false;
        buttons = p[length - 1];
        unsigned transitions = 0;
        for (unsigned i = 0; i < records; ++i, p += 5) {
            unsigned id = p[0] >> 4;
            if (id >= slotCount) continue;
            auto &s = slots[id];
            bool down = p[0] & 2;
            if (s.down() != down) {
                if (transitions & (1u << id)) {
                    publish(*this);
                    transitions = 0;
                }
                transitions |= 1u << id;
            }
            if (down) {
                s.x = little16(p + 1);
                s.y = little16(p + 3);
            }
            s.flags = p[0] & 15;
        }
        publish(*this);
        return true;
    }
};
}
