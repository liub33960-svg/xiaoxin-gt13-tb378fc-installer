// SPDX-License-Identifier: GPL-2.0-only
// Host unit tests for QUP1 SE2 GCC clock/vote math (KeyboardClock.h) and
// MT2 trackpad feature negotiation & palm/detach handling (TrackpadFeatures.h).
#include <assert.h>
#include <stdio.h>
#include "../KeyboardClock.h"
#include "../TrackpadFeatures.h"

using namespace erhaiuart;
using namespace erhaimt;

static void test_qup1_vote_release_preserves_pcie()
{
    // 0x52008 baseline: PCIe0 bits (0x7f) + I2C-hub bits + QUP1 wrapper bits (18..21) + s2 (24).
    const uint32_t pcieAndHub = 0x0000007fu | 0x00000780u;
    const uint32_t wrap1 = wrapperVoteMask(18u);
    const uint32_t s2 = 1u << 24;
    const uint32_t s4Touch = 1u << 26;

    // Only s2 active on QUP1, PCIe0/I2C-hub also active: releasing s2 MUST release
    // wrapper bits we added while preserving every unrelated PCIe0/I2C-hub bit.
    const uint32_t cur1 = pcieAndHub | wrap1 | s2;
    const uint32_t rel1 = voteRelease(cur1, wrap1 | s2, 18u, 24u);
    assert(rel1 == pcieAndHub);

    // Another QUP1 SE (s4 touch, bit 26) is also voted: wrapper bits MUST stay set.
    const uint32_t cur2 = pcieAndHub | wrap1 | s2 | s4Touch;
    const uint32_t rel2 = voteRelease(cur2, wrap1 | s2, 18u, 24u);
    assert(rel2 == (pcieAndHub | wrap1 | s4Touch));

    // If wrapper bits were already set before us (not in votesAdded), never clear them.
    const uint32_t rel3 = voteRelease(cur1, s2, 18u, 24u);
    assert(rel3 == (pcieAndHub | wrap1));

    // Even if UEFI pre-voted s2 (bit 24 absent from votesAdded), s2 belongs solely to
    // ZhiyuKeyboard and MUST still be released on stop() while preserving pre-voted wrapper bits.
    const uint32_t rel4 = voteRelease(cur1, 0u, 18u, 24u);
    assert(rel4 == (pcieAndHub | wrap1));
}

static void test_qup1_s2_rcg_and_postdiv()
{
    // Verify postdiv = 1 and postdiv = 2 both yield exact 14.7456 MHz (921600 * 16)
    // and 29.4912 MHz (921600 * 32) after dividing by postdiv.
    const unsigned postdivs[] = {1u, 2u, 4u};
    const unsigned samplings[] = {16u, 32u};
    for (unsigned postdiv : postdivs) {
        for (unsigned sampling : samplings) {
            FractionalRcgPlan plan{};
            assert(planFractionalRcg(921600u, sampling, postdiv, plan));
            const uint32_t rcgHz = rcgRate(plan.cfgBits, plan.m, plan.negNMinusM);
            const uint32_t effHz = effectiveRate(rcgHz, postdiv);
            assert(effHz == 921600u * sampling);
        }
    }
    // GPLL7 (parent 2) has no fixed frequency in gcc-sm8750.c -> unknown (0 Hz).
    assert(rcgRate((2u << 8) | 1u, 0u, 0u) == 0u);
    // Reject invalid postdiv=0 or overflow where m >= n.
    FractionalRcgPlan bad{};
    assert(!planFractionalRcg(921600u, 16u, 0u, bad));
    assert(!planFractionalRcg(921600u, 32u, 11u, bad));
    assert(postdivValue(0x00u) == 1u);
    assert(postdivValue(0x01u) == 2u);
    assert(postdivValue(0xf3u) == 4u);
}

static void test_trackpad_features_and_palm_release()
{
    Features f{0, true};
    FeatureReport r{};
    // D9 geometry report must match board.toml 3211x1879 @ 32 counts/mm.
    assert(f.get(0xd9u, surface, sizeof(r.bytes), r) == GetResult::success);
    assert(r.length == 17u && r.bytes[0] == 0xd9u);
    // DB compound feature report must succeed when buffer is large enough and fail on short buffer.
    assert(f.get(0xdbu, surface, 16u, r) == GetResult::shortBuffer);
    assert(f.get(0xdbu, surface, sizeof(r.bytes), r) == GetResult::success);
    assert(r.length > 50u && r.bytes[0] == 0xdbu);

    // Selector report 0x01 set + get report-info length.
    const uint8_t sel[2] = {0x01u, 0xd9u};
    assert(f.set(0x01u, sel, 2u, surface));
    assert(f.get(0x01u, surface, sizeof(r.bytes), r) == GetResult::success);
    assert(r.length == 5u && r.bytes[1] == 0xd9u && r.bytes[3] == 16u);
    // Reject oversized/malformed feature set.
    const uint8_t badSet[2] = {0x01u, 0x00u};
    assert(!f.set(0x01u, badSet, 2u, surface));
    assert(!f.set(0x01u, sel, 1u, surface));

    // Trackpad palm rejection & clean detach release.
    Trackpad pad{};
    unsigned sends = 0;
    erhaiwire::Contacts lastSent{};
    auto sink = [&](const erhaiwire::Contacts &, const erhaiwire::Contacts &next) {
        ++sends;
        lastSent = next;
        return true;
    };

    // Valid finger down -> delivered.
    erhaiwire::Contacts finger{};
    finger.slots[0] = {1000u, 800u, 3u};
    pad.publish(finger, sink);
    assert(sends == 1u && lastSent.occupied());

    // Finger turns into palm -> active touch cancelled cleanly.
    erhaiwire::Contacts palm{};
    palm.slots[0] = {1000u, 800u, 2u};
    pad.publish(palm, sink);
    assert(sends == 2u && !lastSent.occupied());

    // Lift all -> clears palm block; new finger down -> delivered; detach release -> cleared.
    erhaiwire::Contacts empty{};
    pad.publish(empty, sink);
    pad.publish(finger, sink);
    assert(sends == 3u && lastSent.occupied());
    pad.release(sink);
    assert(sends == 4u && !lastSent.occupied());
}

int main()
{
    test_qup1_vote_release_preserves_pcie();
    test_qup1_s2_rcg_and_postdiv();
    test_trackpad_features_and_palm_release();
    printf("PASS: test_keyboard_clock_and_tp\n");
    return 0;
}
