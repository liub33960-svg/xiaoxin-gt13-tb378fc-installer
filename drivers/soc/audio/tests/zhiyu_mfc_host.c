/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Host test for 4-slot TB378FC (zhiyu) AudioReach MFC mixing table (0x0800101f) and TDM config. */
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include "ErhaiAudioBoard.h"
#include "Sm8750AudioReach.h"
#include "Sm8750Gpr.h"

static uint16_t le16(const uint8_t *p) { return (uint16_t)(p[0] | ((uint16_t)p[1] << 8)); }
static uint32_t le32(const uint8_t *p) { return le16(p) | ((uint32_t)le16(p + 2) << 16); }

static unsigned parseBlocks(const uint8_t *pkt, uint32_t len, uint32_t iid[8], uint32_t id[8],
                            uint32_t off[8], uint32_t sz[8])
{
    GprPacket g;
    assert(gpr_decode(pkt, len, &g) == GprOk && g.size == len && len <= GPR_MAX_PACKET);
    assert(g.payload_bytes >= 16u && le32(g.payload + 12) == g.payload_bytes - 16u);
    const uint32_t payloadOff = (uint32_t)(g.payload - pkt);
    unsigned n = 0;
    for (uint32_t pos = 16u; pos < g.payload_bytes; ) {
        assert(n < 8u && pos + 16u <= g.payload_bytes);
        const uint32_t s = le32(g.payload + pos + 8);
        assert(pos + 16u + s <= g.payload_bytes && le32(g.payload + pos + 12) == 0u);
        assert(s % 8u == 0u || pos + 16u + s == g.payload_bytes);
        iid[n] = le32(g.payload + pos);
        id[n] = le32(g.payload + pos + 4);
        off[n] = payloadOff + pos + 16u;
        sz[n] = s;
        ++n;
        pos += 16u + s;
    }
    return n;
}

int main(void)
{
    uint8_t buf[512];
    uint32_t iid[8], id[8], off[8], sz[8];

    /* 1. Verify 4-slot TDM interface & 6.144 MHz bit clock. */
    ArLink t;
    ar_sm8750_link(&t);
    assert(t.lpaif_type == 0u && t.intf_idx == 1u && t.slots == 4u && t.slot_width == 32u);
    assert(t.slot_mask == 0x0fu);
    assert(AR_LINK_BIT_CLOCK == 48000u * 4u * 32u);

    const ArFormat devFmt = {48000u, 32u, 4u};
    uint32_t n = ar_config_speaker_link(buf, sizeof buf, AR_PORT_APM, 1u, &t, &devFmt);
    assert(n > 0u);

    /* 2. Verify MFC output media format + 0x0800101f channel mixer coefficient rule. */
    n = ar_config_playback_mfc(buf, sizeof buf, AR_PORT_APM, 2u, &ar_speaker, &devFmt);
    assert(n > 0u);
    assert(parseBlocks(buf, n, iid, id, off, sz) == 2u);

    /* Block 0: PARAM_MFC_OUTPUT (0x08001024), 4 channels FL(1) FR(2) LS(4) RS(5). */
    assert(iid[0] == AR_IID_SPK_MFC && id[0] == 0x08001024u && sz[0] == 16u);
    assert(le32(buf + off[0]) == 48000u && le16(buf + off[0] + 4) == 32u && le16(buf + off[0] + 6) == 4u);
    const uint16_t wantMap[4] = {AR_CH_FL, AR_CH_FR, AR_CH_LS, AR_CH_RS};
    for (unsigned i = 0; i < 4u; ++i) assert(le16(buf + off[0] + 8u + 2u * i) == wantMap[i]);

    /* Block 1: PARAM_ID_CHMIXER_COEFF (0x0800101f):
     *   u32 num_rules (=1)
     *   u16 num_out_ch (=4), u16 num_in_ch (=4)
     *   u16 out_ch_map[4], u16 in_ch_map[4]
     *   i16 coeff[4][4] (Q14, 0x4000 = 1.0)
     * Total = 4 + 4 + 8 + 8 + 32 = 56 bytes. */
    assert(iid[1] == AR_IID_SPK_MFC && id[1] == 0x0800101fu);
    const uint8_t *mix = buf + off[1];
    assert(sz[1] >= 8u);
    const uint32_t numRules = le32(mix + 0);
    const uint16_t numOut = le16(mix + 4);
    const uint16_t numIn = le16(mix + 6);
    assert(numRules == 1u && numOut == 4u && numIn == 4u);
    const uint32_t expectedBytes = 4u + 4u + 2u * numOut + 2u * numIn + 2u * numOut * numIn;
    assert(sz[1] == expectedBytes);

    for (unsigned i = 0; i < 4u; ++i) {
        assert(le16(mix + 8u + 2u * i) == wantMap[i]);       /* out_ch_map matches MFC output */
        assert(le16(mix + 16u + 2u * i) == wantMap[i]);      /* in_ch_map matches 4ch stream */
    }
    for (unsigned r = 0; r < 4u; ++r) {
        for (unsigned c = 0; c < 4u; ++c) {
            const uint16_t coeff = le16(mix + 24u + 2u * (r * 4u + c));
            assert(coeff == (r == c ? 0x4000u : 0x0000u));
        }
    }

    printf("PASS: zhiyu_mfc_host\n");
    return 0;
}
