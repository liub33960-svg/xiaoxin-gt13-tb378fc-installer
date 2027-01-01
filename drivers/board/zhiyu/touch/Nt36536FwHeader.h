/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Self-describing Novatek NT36526E / NT36536 cascade firmware header parser (C & C++, zero libc).
 * Parses the 4 SRAM download partitions directly from novatek_ts_fw.bin so all Lenovo TB378FC
 * ZUXOS firmware revisions work without hardcoded per-release CRC tables. */
#ifndef ZHIYU_NT36536_FW_HEADER_H
#define ZHIYU_NT36536_FW_HEADER_H

#include <stddef.h>
#include <stdint.h>

#define NT36536_FW_MIN_BYTES  0x250u
#define NT36536_FW_MAX_BYTES  (512u * 1024u)

struct nt36536_fw_part {
    uint32_t address;
    uint32_t offset;
    uint32_t size;
    uint32_t crc;
};

static inline uint32_t nt36536_read_le32(const uint8_t *p)
{
    return (uint32_t)p[0]
         | ((uint32_t)p[1] << 8)
         | ((uint32_t)p[2] << 16)
         | ((uint32_t)p[3] << 24);
}

static inline int nt36536_parse_fw_parts(
    const uint8_t *image,
    size_t image_bytes,
    struct nt36536_fw_part out[4])
{
    if (!image || !out || image_bytes < NT36536_FW_MIN_BYTES || image_bytes > NT36536_FW_MAX_BYTES)
        return 0;

    for (unsigned i = 0; i < 0x20u; ++i) {
        if (image[i] != image[0x100u + i])
            return 0;
    }

    const uint32_t p0_off   = nt36536_read_le32(image + 0x000u);
    const uint32_t p0_addr  = nt36536_read_le32(image + 0x004u);
    const uint32_t p0_szm1  = nt36536_read_le32(image + 0x008u);
    const uint32_t p1_off   = nt36536_read_le32(image + 0x00cu);
    const uint32_t p1_addr  = nt36536_read_le32(image + 0x010u);
    const uint32_t p1_szm1  = nt36536_read_le32(image + 0x014u);
    const uint32_t p0_crc   = nt36536_read_le32(image + 0x018u);
    const uint32_t p1_crc   = nt36536_read_le32(image + 0x01cu);

    const uint32_t p2_addr  = nt36536_read_le32(image + 0x0f0u);
    const uint32_t p2_szm1  = nt36536_read_le32(image + 0x0f4u);
    const uint32_t p2_off   = nt36536_read_le32(image + 0x0f8u);

    const uint32_t p3_addr  = nt36536_read_le32(image + 0x1f0u);
    const uint32_t p3_szm1  = nt36536_read_le32(image + 0x1f4u);
    const uint32_t p3_off   = nt36536_read_le32(image + 0x1f8u);

    if (p0_szm1 == 0xffffffffu || p1_szm1 == 0xffffffffu ||
        p2_szm1 == 0xffffffffu || p3_szm1 == 0xffffffffu)
        return 0;

    const uint32_t p0_size = p0_szm1 + 1u;
    const uint32_t p1_size = p1_szm1 + 1u;
    const uint32_t p2_size = p2_szm1 + 1u;
    const uint32_t p3_size = p3_szm1 + 1u;

    if (p0_addr != 0u || p0_off != 0x250u || p0_size < 0x1000u || p0_crc == 0u)
        return 0;
    if (p1_addr != 0x100000u || p1_size < 0x1000u || p1_crc == 0u)
        return 0;
    if (p1_off < p0_off || p1_off - p0_off < p0_size)
        return 0;
    if (p2_off != 0u || p2_size != 0x100u || p2_addr != p1_addr + p1_size)
        return 0;
    if (p3_off != 0x100u || p3_size != 0x100u || p3_addr != p2_addr + p2_size)
        return 0;

    out[0].address = p0_addr; out[0].offset = p0_off; out[0].size = p0_size; out[0].crc = p0_crc;
    out[1].address = p1_addr; out[1].offset = p1_off; out[1].size = p1_size; out[1].crc = p1_crc;
    out[2].address = p2_addr; out[2].offset = p2_off; out[2].size = p2_size; out[2].crc = 0u;
    out[3].address = p3_addr; out[3].offset = p3_off; out[3].size = p3_size; out[3].crc = 0u;

    for (unsigned i = 0; i < 4u; ++i) {
        if ((size_t)out[i].offset > image_bytes || (size_t)out[i].size > image_bytes - (size_t)out[i].offset)
            return 0;
    }
    return 1;
}

#endif
