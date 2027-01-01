/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Novatek NT36526E / NT36536 cascade protocol for Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu).
 * Header only, C and C++, zero libc; shared by both ZhiyuTouch.kext and UniXNU boot menu touch.
 * Verified against tb378fc-ubuntu patch 0005 (trim ID {0x15, *, *, 0x23, 0x65, 0x03}) and
 * zhiyu-macos NT36526E-THP protocol (2190x3504 sensor -> 3504x2190 landscape panel). */
#ifndef ERHAI_NT36536_PROTOCOL_H
#define ERHAI_NT36536_PROTOCOL_H
#include "TouchSpiTiming.h"
#include "Nt36536FwHeader.h"

#define NT36536_SETTLE_MS       500u
#define NT36536_RESET_MS        5u

#define NT36536_REPORT          0x130900u
#define NT36536_HOST_COMMAND    0x130950u
#define NT36536_RESET_STATE     0x130960u
#define NT36536_FIRMWARE_INFO   0x130978u
#define NT36536_BOOTLOADER      0x1fb43eu
#define NT36536_AUTO_COPY       0x1fc825u

#define NT36536_INFO_BYTES      38u
#define NT36536_TOUCH_BYTES     65u
#define NT36536_MAX_CONTACTS    10u

struct nt36536_trim {
    uint8_t id[6];
    uint8_t address_rx, dummy_rx;
};

struct nt36536_reply {
    uint8_t bytes[NT36536_INFO_BYTES];
    unsigned length;
};

enum nt36536_step {
    NT36536_RESET, NT36536_IDENTIFY, NT36536_DESCRIBE, NT36536_UPLOAD, NT36536_COPY, NT36536_BOOT, NT36536_STARTED
};

/* How far nt36536_start_step() has got: all zero at first. */
struct nt36536_start {
    enum nt36536_step step;     /* the next one */
    unsigned part, count;       /* of the image; bytes of that part sent, or polls made */
    const char *failed;         /* the step that failed, with the answer it failed on in reply */
    struct nt36536_trim trim;
    struct touch_spi_levels levels;
    struct nt36536_reply reply; /* NT36536_FIRMWARE_INFO of a controller that has started */
    struct nt36536_fw_part parts[4]; /* parsed from Lenovo self-describing image */
};

struct nt36536_contact {
    uint8_t id;
    int32_t x, y;
};

static inline void nt36536_select_page(struct touch_spi *spi, uint32_t address)
{
    int mosi_high = 1;
    touch_spi_begin(spi);
    touch_spi_set(spi, TOUCH_SPI_MOSI, 1);
    touch_spi_write_byte(spi, 0xff, &mosi_high, 1);
    touch_spi_write_byte(spi, (uint8_t)(address >> 15), &mosi_high, 1);
    touch_spi_write_byte(spi, (uint8_t)(address >> 7), &mosi_high, 1);
    touch_spi_end(spi);
}

static inline void nt36536_write(struct touch_spi *spi, uint32_t address, const uint8_t *data, unsigned size)
{
    int mosi_high = 1;
    nt36536_select_page(spi, address);
    touch_spi_begin(spi);
    touch_spi_set(spi, TOUCH_SPI_MOSI, 1);
    touch_spi_write_byte(spi, (uint8_t)(0x80u | (address & 0x7fu)), &mosi_high, 1);
    for (unsigned n = 0; n < size; ++n) touch_spi_write_byte(spi, data[n], &mosi_high, 1);
    touch_spi_end(spi);
}

static inline void nt36536_write_word(struct touch_spi *spi, uint32_t address, uint32_t value, unsigned size)
{
    uint8_t data[4];
    for (unsigned i = 0; i < size; ++i) data[i] = (uint8_t)(value >> (8 * i));
    nt36536_write(spi, address, data, size);
}

static inline void nt36536_read(struct touch_spi *spi, uint32_t address, uint8_t *data, unsigned size)
{
    int mosi_high = 0;
    nt36536_select_page(spi, address);
    touch_spi_begin(spi);
    touch_spi_set(spi, TOUCH_SPI_MOSI, 0);
    touch_spi_write_byte(spi, (uint8_t)(address & 0x7fu), &mosi_high, 0);
    touch_spi_write_byte(spi, 0, &mosi_high, 0);
    touch_spi_pace(spi);
    for (unsigned n = 0; n < size; ++n) data[n] = touch_spi_read_byte(spi);
    touch_spi_end(spi);
}

/* After a reset; Lenovo TB378FC trim ID table: {0x15, *, *, 0x23, 0x65, 0x03} (mask {1, 0, 0, 1, 1, 1}). */
static inline int nt36536_read_trim(struct touch_spi *spi, struct nt36536_trim *trim, struct touch_spi_levels *levels)
{
    const uint8_t zeros[6] = {0, 0, 0, 0, 0, 0};
    nt36536_write(spi, 0x1fb104, zeros, sizeof(zeros));
    touch_spi_sample(spi, levels, 1u << TOUCH_SPI_CS);
    touch_spi_begin(spi);
    trim->address_rx = touch_spi_exchange_byte(spi, 0x04, levels);
    trim->dummy_rx = touch_spi_exchange_byte(spi, 0, 0);
    for (unsigned n = 0; n < sizeof(trim->id); ++n) trim->id[n] = touch_spi_exchange_byte(spi, 0, 0);
    touch_spi_end(spi);
    return trim->id[0] == 0x15 && trim->id[3] == 0x23 && trim->id[4] == 0x65 && trim->id[5] == 0x03;
}

static inline int nt36536_reset_complete(uint8_t state)
{
    return state >= 0xa0 && state <= 0xaf;
}

static inline unsigned nt36536_start_failed(struct nt36536_start *start, const char *step)
{
    start->failed = step;
    start->step = NT36536_STARTED;
    return 0;
}

/* Starts the controller, NT36536_SETTLE_MS after its power-up, with the self-describing Lenovo novatek_ts_fw.bin image:
 * one step per call, none longer than a block of the image takes. Returns ms to wait before the next call. */
static inline unsigned nt36536_start_step_sized(struct touch_spi *spi, const uint8_t *image, size_t image_bytes,
                                                struct nt36536_start *start)
{
    enum { BLOCK_BYTES = 1024 };
    uint8_t *state = start->reply.bytes;

    switch (start->step) {
    case NT36536_RESET:
        nt36536_write_word(spi, NT36536_BOOTLOADER, 0x69, 1);
        start->step = NT36536_IDENTIFY;
        return NT36536_RESET_MS;
    case NT36536_IDENTIFY:
        if (!nt36536_read_trim(spi, &start->trim, &start->levels)) return nt36536_start_failed(start, "trim");
        start->reply.length = 1;
        nt36536_read(spi, 0x1fb12c, state, 1);
        if (*state & 1) return nt36536_start_failed(start, "cascade");
        nt36536_write_word(spi, NT36536_BOOTLOADER, 0x69, 1);
        start->step = NT36536_DESCRIBE;
        return NT36536_RESET_MS;
    case NT36536_DESCRIBE:
        if (!nt36536_parse_fw_parts(image, image_bytes, start->parts))
            return nt36536_start_failed(start, "firmware header");
        for (unsigned i = 0; i < 2; ++i) {
            const uint32_t reg = 0x1fcc30 + 16 * i;
            nt36536_write_word(spi, reg, start->parts[i].address, 3);
            nt36536_write_word(spi, reg + 4, start->parts[i].size - 1, 3);
            nt36536_write_word(spi, reg + 8, start->parts[i].crc, 4);
        }
        nt36536_write_word(spi, NT36536_AUTO_COPY, 0x56, 1);
        start->step = NT36536_UPLOAD;
        return 0;
    case NT36536_UPLOAD: {
        const uint32_t sent = start->count, left = start->parts[start->part].size - sent;
        nt36536_write(spi, start->parts[start->part].address + sent, image + start->parts[start->part].offset + sent,
                      left < BLOCK_BYTES ? left : BLOCK_BYTES);
        start->count += BLOCK_BYTES;
        if (left <= BLOCK_BYTES) {
            start->count = 0;
            if (++start->part == 4) start->step = NT36536_COPY;
        }
        return 0;
    }
    case NT36536_COPY:
        nt36536_read(spi, NT36536_AUTO_COPY, state, 1);
        if (*state) return ++start->count < 200 ? 1 : nt36536_start_failed(start, "SRAM copy");
        nt36536_write_word(spi, NT36536_RESET_STATE, 0, 1);
        nt36536_write_word(spi, NT36536_HOST_COMMAND, 0xae, 1);
        nt36536_write_word(spi, 0x1fb50d, 1, 1);
        start->count = 0;
        start->step = NT36536_BOOT;
        return 10;
    case NT36536_BOOT:
        nt36536_read(spi, NT36536_RESET_STATE, state, 1);
        if (!nt36536_reset_complete(*state)) return ++start->count < 11 ? 10 : nt36536_start_failed(start, "boot state");
        start->reply.length = NT36536_INFO_BYTES;
        nt36536_read(spi, NT36536_FIRMWARE_INFO, state, NT36536_INFO_BYTES);
        if ((unsigned)state[0] + state[1] != 255) return nt36536_start_failed(start, "firmware info");
        start->step = NT36536_STARTED;
        return 0;
    case NT36536_STARTED:
        break;
    }
    return 0;
}

static inline unsigned nt36536_start_step(struct touch_spi *spi, const uint8_t *image, struct nt36536_start *start)
{
    return nt36536_start_step_sized(spi, image, 253952u, start);
}

static inline int nt36536_wide_contacts(const uint8_t *info)
{
    return info[12] == 0xf1;
}

static inline int nt36536_running(uint8_t reset_state, uint8_t version, uint8_t version_bar, uint8_t expected_version)
{
    if (!nt36536_reset_complete(reset_state)) return 0;
    if (!version || version == 0xff || (unsigned)version + version_bar != 255) return 0;
    return !expected_version || version == expected_version;
}

static inline int nt36536_recovery_report(const uint8_t *report)
{
    for (unsigned i = 0; i < 6; ++i)
        if (report[i] != 0x77) return 0;
    return 1;
}

#define NT36536_WATCHDOG_REPORTS 4
static inline int nt36536_watchdog_report(const uint8_t *report)
{
    for (unsigned i = 0; i < 6; ++i)
        if (report[i] != 0xfd && report[i] != 0xfe) return 0;
    return 1;
}

static inline int nt36536_touch_checksum_ok(const uint8_t *report)
{
    uint8_t sum = 0;
    for (unsigned i = 0; i < NT36536_TOUCH_BYTES; ++i) sum = (uint8_t)(sum + report[i]);
    return !sum;
}

static inline unsigned nt36536_contacts(const uint8_t *report, int wide, int32_t width, int32_t height,
                                        struct nt36536_contact out[NT36536_MAX_CONTACTS])
{
    unsigned count = 0, seen = 0;
    for (unsigned slot = 0; slot < NT36536_MAX_CONTACTS; ++slot) {
        const uint8_t *p = report + 6 * slot;
        const unsigned id = p[0] >> 3, status = p[0] & 7u;
        if (!id || id > NT36536_MAX_CONTACTS || (status != 1 && status != 2) || (seen & (1u << (id - 1)))) continue;
        const int32_t x = wide ? ((p[1] << 8) | p[2]) / 10 : (p[1] << 4) | (p[3] >> 4);
        const int32_t y = wide ? ((p[3] << 8) | p[4]) / 10 : (p[2] << 4) | (p[3] & 15);
        if (x >= width || y >= height) continue;
        seen |= 1u << (id - 1);
        out[count].id = (uint8_t)id;
        out[count].x = y;
        out[count].y = width - 1 - x;
        ++count;
    }
    return count;
}

#endif
