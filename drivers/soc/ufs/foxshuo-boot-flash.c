// SPDX-License-Identifier: BSD-2-Clause-Patent
// foxshuo-boot-flash: root-only Pad local-update tool for the controlled 96 MiB LUN 4 "boot_a" partition.
//
//   foxshuo-boot-flash --backup <out.img>
//   foxshuo-boot-flash --flash <new.img> [--allow-stage0-update]
//   foxshuo-boot-flash --info
//
// It talks to NativeUfs through the root-only machdep.foxshuo_boot_a sysctl (BootAInterface.h). The kernel enforces the
// LUN 4 / exact 96 MiB "boot_a" whitelist (gAllowedBootA), FUA writes and root; this tool adds image format validation
// (Android boot v4 header + AVB RSA-4096 footer), the boot-menu guardrail and the post-write read-back check.
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/types.h>
#include <unistd.h>

#include "BootAInterface.h"

#define BOOT_A_BYTES FOXSHUO_BOOT_A_BYTES
#define BOOT_A_BLOCKS FOXSHUO_BOOT_A_BLOCKS
#define BOOT_A_GUARD_END 0x2c00000ULL /* boot_a[0 .. 0x2c00000): stock Android kernel + stage0 + frames + shim head */
#define BOOT_A_PAGE 4096ULL
#define BOOT_A_HDR_SIZE_OFF 8U       /* boot_img_hdr_v4: kernel_size (u32) + ramdisk_size (u32) */
#define BOOT_A_HDR_SIZE_LEN 8U
#define STAGE0_MAGIC_OFFSET (0x1000ULL + 0x2360000ULL + 0x90ULL)
#define STAGE0_MAGIC_SIZE 16U

static const uint8_t kStage0Magic[STAGE0_MAGIC_SIZE] = {
  'Z', 'H', 'I', 'Y', 'U', '-', 'B', 'E', 'N', 'T', 'O', '-', 'V', '1', 0, 0
};

/* -------------------------------------------------------------------------------------------------
 * SHA-256 (self-contained; CommonCrypto is not linked into utilities)
 * ------------------------------------------------------------------------------------------------ */
struct Sha256 {
  uint32_t h[8];
  uint64_t bytes;
  uint8_t block[64];
  size_t used;
};

static uint32_t rotr32(uint32_t x, unsigned n) { return (x >> n) | (x << (32 - n)); }

static void sha256_block(struct Sha256 *ctx, const uint8_t *p)
{
  static const uint32_t k[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  };
  uint32_t w[64];
  for (int i = 0; i < 16; ++i)
    w[i] = ((uint32_t)(p[4 * i]) << 24) | ((uint32_t)(p[4 * i + 1]) << 16) | ((uint32_t)(p[4 * i + 2]) << 8) | p[4 * i + 3];
  for (int i = 16; i < 64; ++i) {
    uint32_t s0 = rotr32(w[i - 15], 7) ^ rotr32(w[i - 15], 18) ^ (w[i - 15] >> 3);
    uint32_t s1 = rotr32(w[i - 2], 17) ^ rotr32(w[i - 2], 19) ^ (w[i - 2] >> 10);
    w[i] = w[i - 16] + s0 + w[i - 7] + s1;
  }
  uint32_t a = ctx->h[0], b = ctx->h[1], c = ctx->h[2], d = ctx->h[3];
  uint32_t e = ctx->h[4], f = ctx->h[5], g = ctx->h[6], h = ctx->h[7];
  for (int i = 0; i < 64; ++i) {
    uint32_t S1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
    uint32_t ch = (e & f) ^ (~e & g);
    uint32_t t1 = h + S1 + ch + k[i] + w[i];
    uint32_t S0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
    uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
    uint32_t t2 = S0 + maj;
    h = g; g = f; f = e; e = d + t1;
    d = c; c = b; b = a; a = t1 + t2;
  }
  ctx->h[0] += a; ctx->h[1] += b; ctx->h[2] += c; ctx->h[3] += d;
  ctx->h[4] += e; ctx->h[5] += f; ctx->h[6] += g; ctx->h[7] += h;
}

static void sha256_init(struct Sha256 *ctx)
{
  static const uint32_t iv[8] = {
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  };
  memcpy(ctx->h, iv, sizeof iv);
  ctx->bytes = 0;
  ctx->used = 0;
}

static void sha256_update(struct Sha256 *ctx, const void *data, size_t len)
{
  const uint8_t *p = data;
  ctx->bytes += len;
  while (len) {
    size_t take = 64 - ctx->used;
    if (take > len) take = len;
    memcpy(ctx->block + ctx->used, p, take);
    ctx->used += take; p += take; len -= take;
    if (ctx->used == 64) {
      sha256_block(ctx, ctx->block);
      ctx->used = 0;
    }
  }
}

static void sha256_final(struct Sha256 *ctx, uint8_t out[32])
{
  uint64_t bits = ctx->bytes * 8;
  uint8_t pad[72] = { 0x80 };
  size_t padLen = (ctx->used < 56) ? (56 - ctx->used) : (120 - ctx->used);
  for (int i = 0; i < 8; ++i) pad[padLen + i] = (uint8_t)(bits >> (56 - 8 * i));
  sha256_update(ctx, pad, padLen + 8);
  for (int i = 0; i < 8; ++i) {
    out[4 * i] = (uint8_t)(ctx->h[i] >> 24);
    out[4 * i + 1] = (uint8_t)(ctx->h[i] >> 16);
    out[4 * i + 2] = (uint8_t)(ctx->h[i] >> 8);
    out[4 * i + 3] = (uint8_t)(ctx->h[i]);
  }
  memset(ctx, 0, sizeof *ctx);
}

static void sha256_buf(const void *data, size_t len, uint8_t out[32])
{
  struct Sha256 ctx;
  sha256_init(&ctx);
  sha256_update(&ctx, data, len);
  sha256_final(&ctx, out);
}

static void hex_encode(const uint8_t *data, size_t len, char *out)
{
  static const char digits[] = "0123456789abcdef";
  for (size_t i = 0; i < len; ++i) {
    out[2 * i] = digits[data[i] >> 4];
    out[2 * i + 1] = digits[data[i] & 15];
  }
  out[2 * len] = 0;
}

/* -------------------------------------------------------------------------------------------------
 * Big-endian helpers + AVB RSA-4096 verification
 * ------------------------------------------------------------------------------------------------ */
static uint32_t be32(const uint8_t *p)
{
  return ((uint32_t)(p[0]) << 24) | ((uint32_t)(p[1]) << 16) | ((uint32_t)(p[2]) << 8) | p[3];
}
static uint64_t be64(const uint8_t *p)
{
  return ((uint64_t)(be32(p)) << 32) | be32(p + 4);
}

#define MP_LIMBS 128
static int mp_cmp(const uint32_t *a, const uint32_t *b, int limbs)
{
  for (int i = limbs - 1; i >= 0; --i) {
    if (a[i] != b[i]) return a[i] > b[i] ? 1 : -1;
  }
  return 0;
}

static void mp_sub(uint32_t *a, const uint32_t *b, int limbs)
{
  uint64_t borrow = 0;
  for (int i = 0; i < limbs; ++i) {
    int64_t d = (int64_t)a[i] - b[i] - (int64_t)borrow;
    if (d < 0) { d += (1LL << 32); borrow = 1; } else borrow = 0;
    a[i] = (uint32_t)d;
  }
}

static void mp_double_mod(uint32_t *a, const uint32_t *n)
{
  uint32_t carry = 0;
  for (int i = 0; i < MP_LIMBS; ++i) {
    uint32_t next = a[i] >> 31;
    a[i] = (a[i] << 1) | carry;
    carry = next;
  }
  if (carry || mp_cmp(a, n, MP_LIMBS) >= 0) mp_sub(a, n, MP_LIMBS);
}

static void mont_mul(uint32_t *r, const uint32_t *a, const uint32_t *b, const uint32_t *n, uint32_t n0inv)
{
  uint32_t t[MP_LIMBS + 2] = { 0 };
  for (int i = 0; i < MP_LIMBS; ++i) {
    uint64_t carry = 0;
    for (int j = 0; j < MP_LIMBS; ++j) {
      uint64_t uv = (uint64_t)a[j] * b[i] + t[j] + carry;
      t[j] = (uint32_t)uv;
      carry = uv >> 32;
    }
    uint64_t uv = (uint64_t)t[MP_LIMBS] + carry;
    t[MP_LIMBS] = (uint32_t)uv;
    t[MP_LIMBS + 1] = (uint32_t)(uv >> 32);
    uint32_t m = t[0] * n0inv;
    uv = (uint64_t)m * n[0] + t[0];
    carry = uv >> 32;
    for (int j = 1; j < MP_LIMBS; ++j) {
      uv = (uint64_t)m * n[j] + t[j] + carry;
      t[j - 1] = (uint32_t)uv;
      carry = uv >> 32;
    }
    uv = (uint64_t)t[MP_LIMBS] + carry;
    t[MP_LIMBS - 1] = (uint32_t)uv;
    t[MP_LIMBS] = (uint32_t)((uv >> 32) + t[MP_LIMBS + 1]);
    t[MP_LIMBS + 1] = 0;
  }
  if (t[MP_LIMBS] || mp_cmp(t, n, MP_LIMBS) >= 0) mp_sub(t, n, MP_LIMBS);
  memcpy(r, t, MP_LIMBS * sizeof(uint32_t));
}

static uint32_t mont_n0inv(const uint32_t *n)
{
  uint32_t inv = n[0];
  for (int i = 0; i < 5; ++i) inv *= 2U - n[0] * inv;
  return 0U - inv;
}

static void limbs_from_be(const uint8_t *be, size_t len, uint32_t *limbs)
{
  memset(limbs, 0, MP_LIMBS * sizeof(uint32_t));
  for (size_t i = 0; i < len && i < MP_LIMBS * 4; ++i) {
    size_t fromEnd = len - 1 - i;
    limbs[i / 4] |= (uint32_t)(be[fromEnd]) << (8 * (i % 4));
  }
}
static void limbs_to_be(const uint32_t *limbs, uint8_t *be, size_t len)
{
  for (size_t i = 0; i < len; ++i) {
    size_t fromEnd = len - 1 - i;
    be[i] = (uint8_t)(limbs[fromEnd / 4] >> (8 * (fromEnd % 4)));
  }
}

// RSA-4096 public operation (e = 65537) with the key embedded in the AVB auxiliary block.
static int rsa4096_verify_pkcs1_sha256(const uint8_t *pk, size_t pk_len, const uint8_t *sig, size_t sig_len,
                                       const uint8_t digest[32], char *err, size_t err_cap)
{
  if (pk_len < 8 + 512 || sig_len != 512) {
    snprintf(err, err_cap, "AVB RSA-4096 public key/signature size invalid");
    return 0;
  }
  const uint32_t bits = be32(pk);
  if (bits != 4096) {
    snprintf(err, err_cap, "AVB public key is %u bits, expected RSA-4096", bits);
    return 0;
  }
  // n is big-endian at pk+8 (512 bytes); rr follows and is not needed for verification.
  uint32_t n[MP_LIMBS], x[MP_LIMBS], r2[MP_LIMBS], one[MP_LIMBS], base[MP_LIMBS], acc[MP_LIMBS], tmp[MP_LIMBS];
  limbs_from_be(pk + 8, 512, n);
  if ((n[0] & 1U) == 0 || n[MP_LIMBS - 1] == 0) {
    snprintf(err, err_cap, "AVB RSA modulus is not an odd 4096-bit integer");
    return 0;
  }
  const uint32_t n0inv = mont_n0inv(n);
  memset(r2, 0, sizeof r2); r2[0] = 1;
  for (unsigned i = 0; i < 8192; ++i) mp_double_mod(r2, n); /* R^2 mod n */
  memset(one, 0, sizeof one); one[0] = 1;
  mont_mul(one, one, r2, n, n0inv);                          /* R mod n */
  limbs_from_be(sig, sig_len, x);
  mont_mul(base, x, r2, n, n0inv);                           /* x*R mod n */
  memcpy(acc, one, sizeof acc);
  for (unsigned bit = 0; bit < 17; ++bit) {
    if ((65537U >> bit) & 1U) mont_mul(acc, acc, base, n, n0inv);
    mont_mul(base, base, base, n, n0inv);
  }
  memset(tmp, 0, sizeof tmp); tmp[0] = 1;
  mont_mul(acc, acc, tmp, n, n0inv);                         /* back to normal form */
  uint8_t em[512], expected[512];
  limbs_to_be(acc, em, sizeof em);
  static const uint8_t digestInfo[19] = {
    0x30, 0x31, 0x30, 0x0d, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01, 0x05,
    0x00, 0x04, 0x20,
  };
  memset(expected, 0xff, sizeof expected);
  expected[0] = 0x00; expected[1] = 0x01;
  const size_t tLen = sizeof digestInfo + 32;
  const size_t zeroAt = sizeof expected - tLen - 1;
  expected[zeroAt] = 0x00;
  memcpy(expected + zeroAt + 1, digestInfo, sizeof digestInfo);
  memcpy(expected + zeroAt + 1 + sizeof digestInfo, digest, 32);
  if (memcmp(em, expected, sizeof expected) != 0) {
    snprintf(err, err_cap, "AVB RSA-4096 signature invalid");
    return 0;
  }
  return 1;
}

static int verify_android_boot_header(const uint8_t *img, size_t len, char *err, size_t err_cap)
{
  if (len != BOOT_A_BYTES) {
    snprintf(err, err_cap, "image is %zu bytes, expected %llu (96 MiB)", len, (unsigned long long)BOOT_A_BYTES);
    return 0;
  }
  if (memcmp(img, "ANDROID!", 8) != 0) {
    snprintf(err, err_cap, "missing ANDROID! boot header magic");
    return 0;
  }
  const uint32_t kernel_size = (uint32_t)img[8] | ((uint32_t)(img[9]) << 8) | ((uint32_t)(img[10]) << 16) | ((uint32_t)(img[11]) << 24);
  const uint32_t header_size = (uint32_t)img[20] | ((uint32_t)(img[21]) << 8) | ((uint32_t)(img[22]) << 16) | ((uint32_t)(img[23]) << 24);
  const uint32_t header_version = (uint32_t)img[40] | ((uint32_t)(img[41]) << 8) | ((uint32_t)(img[42]) << 16) | ((uint32_t)(img[43]) << 24);
  if (header_version != 4 || header_size != 1584) {
    snprintf(err, err_cap, "Android boot header is v%u (%u bytes), expected v4 (1584 bytes)", header_version, header_size);
    return 0;
  }
  if (!kernel_size || kernel_size > BOOT_A_BYTES - 4096ULL) {
    snprintf(err, err_cap, "Android boot header kernel_size out of range");
    return 0;
  }
  if (kernel_size < BOOT_A_GUARD_END) {
    snprintf(err, err_cap, "Android boot header kernel_size 0x%x ends before the boot-menu guard region", kernel_size);
    return 0;
  }
  return 1;
}

/* Compare the protected pre-macOS region.  Everything from the Android kernel to the end of the stage0 frames is
 * compared byte for byte; only the boot header's kernel_size/ramdisk_size fields (offsets 8..16) are excluded because
 * kernel_size covers the whole macOS payload (whose TrustCache / KernelCollection size legitimately changes on every
 * update).  The header magic/version/layout fields above stay part of the comparison. */
static int boot_a_guard_diff(const uint8_t *image, const uint8_t *current)
{
  if (memcmp(image, current, BOOT_A_HDR_SIZE_OFF) != 0) return 1;
  if (memcmp(image + BOOT_A_HDR_SIZE_OFF + BOOT_A_HDR_SIZE_LEN,
             current + BOOT_A_HDR_SIZE_OFF + BOOT_A_HDR_SIZE_LEN,
             (size_t)(BOOT_A_PAGE - BOOT_A_HDR_SIZE_OFF - BOOT_A_HDR_SIZE_LEN)) != 0) return 1;
  return memcmp(image + BOOT_A_PAGE, current + BOOT_A_PAGE, (size_t)(BOOT_A_GUARD_END - BOOT_A_PAGE)) != 0;
}

static int verify_avb_footer(const uint8_t *img, size_t len, char *err, size_t err_cap)
{
  if (len < 64 + 256) {
    snprintf(err, err_cap, "image too small for AVB footer");
    return 0;
  }
  const uint8_t *footer = img + len - 64;
  if (memcmp(footer, "AVBf", 4) != 0) {
    snprintf(err, err_cap, "missing AVBf footer magic");
    return 0;
  }
  if (be32(footer + 4) != 1) {
    snprintf(err, err_cap, "unsupported AVB footer version");
    return 0;
  }
  const uint64_t original_size = be64(footer + 12);
  const uint64_t vb_offset = be64(footer + 20);
  const uint64_t vb_size = be64(footer + 28);
  if (!original_size || original_size > len - 64 || vb_offset < original_size || vb_offset > len - 64) {
    snprintf(err, err_cap, "AVB footer original image size / vbmeta offset invalid");
    return 0;
  }
  if (vb_size < 256 || vb_size > len - 64 - vb_offset) {
    snprintf(err, err_cap, "AVB vbmeta blob outside image bounds");
    return 0;
  }
  const uint8_t *vb = img + vb_offset;
  if (memcmp(vb, "AVB0", 4) != 0) {
    snprintf(err, err_cap, "bad vbmeta magic");
    return 0;
  }
  if (be32(vb + 4) != 1) {
    snprintf(err, err_cap, "unsupported vbmeta required major version");
    return 0;
  }
  const uint64_t auth_size = be64(vb + 12);
  const uint64_t aux_size = be64(vb + 20);
  const uint32_t algorithm = be32(vb + 28);
  const uint64_t hash_off = be64(vb + 32);
  const uint64_t hash_size = be64(vb + 40);
  const uint64_t sig_off = be64(vb + 48);
  const uint64_t sig_size = be64(vb + 56);
  const uint64_t pk_off = be64(vb + 64);
  const uint64_t pk_size = be64(vb + 72);
  const uint64_t desc_off = be64(vb + 96);
  const uint64_t desc_size = be64(vb + 104);
  if (algorithm != 2) {
    snprintf(err, err_cap, "vbmeta algorithm %u is not SHA256_RSA4096", algorithm);
    return 0;
  }
  if (auth_size < 64 || aux_size == 0 || 256 + auth_size + aux_size > vb_size) {
    snprintf(err, err_cap, "vbmeta auth/aux size out of bounds");
    return 0;
  }
  if (hash_off + hash_size > auth_size || sig_off + sig_size > auth_size || hash_size != 32) {
    snprintf(err, err_cap, "vbmeta hash/signature offsets out of bounds");
    return 0;
  }
  const uint8_t *auth = vb + 256;
  const uint8_t *aux = auth + auth_size;
  const uint8_t *header = vb;
  uint8_t computed[32];
  struct Sha256 ctx;
  sha256_init(&ctx);
  sha256_update(&ctx, header, 256);
  sha256_update(&ctx, aux, (size_t)aux_size);
  sha256_final(&ctx, computed);
  if (memcmp(computed, auth + hash_off, 32) != 0) {
    snprintf(err, err_cap, "vbmeta self hash mismatch");
    return 0;
  }
  if (pk_off + pk_size > aux_size) {
    snprintf(err, err_cap, "vbmeta public key outside auxiliary block");
    return 0;
  }
  if (!rsa4096_verify_pkcs1_sha256(aux + pk_off, (size_t)pk_size, auth + sig_off, (size_t)sig_size,
                                   computed, err, err_cap))
    return 0;
  if (desc_off + desc_size > aux_size) {
    snprintf(err, err_cap, "vbmeta descriptors outside auxiliary block");
    return 0;
  }
  const uint8_t *desc = aux + desc_off;
  int checked_hashes = 0;
  for (size_t pos = 0; pos + 16 <= desc_size;) {
    const uint64_t tag = be64(desc + pos);
    const uint64_t nbf = be64(desc + pos + 8);
    if (nbf < 16 || pos + 16 + nbf > desc_size) break;
    const uint8_t *body = desc + pos;
    if (tag == 2) {
      if (nbf < 16 + 56 + 60) {
        snprintf(err, err_cap, "truncated AVB hash descriptor");
        return 0;
      }
      const uint64_t image_size = be64(body + 16);
      const uint32_t name_len = be32(body + 16 + 40);
      const uint32_t salt_len = be32(body + 16 + 44);
      const uint32_t dig_len = be32(body + 16 + 48);
      const size_t p = 16 + 56 + 60;
      if (dig_len != 32 || image_size > original_size || p + (uint64_t)(name_len) + salt_len + dig_len > 16 + nbf) {
        snprintf(err, err_cap, "invalid AVB hash descriptor");
        return 0;
      }
      const uint8_t *salt = body + p + name_len;
      const uint8_t *digest = body + p + name_len + salt_len;
      struct Sha256 h;
      sha256_init(&h);
      sha256_update(&h, salt, salt_len);
      sha256_update(&h, img, (size_t)image_size);
      uint8_t actual[32];
      sha256_final(&h, actual);
      if (memcmp(actual, digest, 32) != 0) {
        snprintf(err, err_cap, "AVB hash descriptor digest mismatch");
        return 0;
      }
      checked_hashes++;
    }
    pos += 16 + (size_t)nbf;
  }
  if (!checked_hashes) {
    snprintf(err, err_cap, "AVB vbmeta has no hash descriptor");
    return 0;
  }
  return 1;
}

/* -------------------------------------------------------------------------------------------------
 * Kernel sysctl transport
 * ------------------------------------------------------------------------------------------------ */
static int boot_a_call(uint32_t op, uint32_t offset, uint32_t length, uint32_t flags, uint8_t *data,
                       struct foxshuo_boot_a_req *out, char *err, size_t err_cap)
{
  struct foxshuo_boot_a_req req;
  memset(&req, 0, sizeof req);
  req.magic = FOXSHUO_BOOT_A_MAGIC;
  req.version = FOXSHUO_BOOT_A_VERSION;
  req.op = (uint16_t)op;
  req.offset = offset;
  req.length = length;
  req.flags = flags;
  uint8_t *inbuf = NULL;
  size_t inlen = sizeof req;
  if (op == FOXSHUO_BOOT_A_OP_WRITE) {
    inbuf = malloc(sizeof req + length);
    if (!inbuf) { snprintf(err, err_cap, "out of memory"); return 0; }
    memcpy(inbuf, &req, sizeof req);
    memcpy(inbuf + sizeof req, data, length);
    inlen = sizeof req + length;
  } else {
    inbuf = (uint8_t *)&req;
  }
  size_t outlen = sizeof(struct foxshuo_boot_a_req) + (op == FOXSHUO_BOOT_A_OP_READ ? length : 0);
  uint8_t *outbuf = malloc(outlen);
  if (!outbuf) {
    if (op == FOXSHUO_BOOT_A_OP_WRITE) free(inbuf);
    snprintf(err, err_cap, "out of memory");
    return 0;
  }
  int rc = sysctlbyname(FOXSHUO_BOOT_A_SYSCTL, outbuf, &outlen, inbuf, inlen);
  if (rc != 0) {
    snprintf(err, err_cap, "machdep.foxshuo_boot_a %s failed: %s",
             op == FOXSHUO_BOOT_A_OP_INFO ? "info" : op == FOXSHUO_BOOT_A_OP_READ ? "read" : "write", strerror(errno));
    free(outbuf);
    if (op == FOXSHUO_BOOT_A_OP_WRITE) free(inbuf);
    return 0;
  }
  if (outlen < sizeof(struct foxshuo_boot_a_req)) {
    snprintf(err, err_cap, "short sysctl response");
    free(outbuf);
    if (op == FOXSHUO_BOOT_A_OP_WRITE) free(inbuf);
    return 0;
  }
  struct foxshuo_boot_a_req resp;
  memcpy(&resp, outbuf, sizeof resp);
  if (resp.magic != FOXSHUO_BOOT_A_MAGIC || resp.status != 0) {
    snprintf(err, err_cap, "kernel refused request (status %u)", resp.status);
    free(outbuf);
    if (op == FOXSHUO_BOOT_A_OP_WRITE) free(inbuf);
    return 0;
  }
  if (op == FOXSHUO_BOOT_A_OP_READ) {
    if (outlen < sizeof resp + length) {
      snprintf(err, err_cap, "short sysctl read response");
      free(outbuf);
      return 0;
    }
    memcpy(data, outbuf + sizeof resp, length);
  }
  if (out) *out = resp;
  free(outbuf);
  if (op == FOXSHUO_BOOT_A_OP_WRITE) free(inbuf);
  return 1;
}

static int boot_a_query(struct foxshuo_boot_a_req *info, char *err, size_t err_cap)
{
  return boot_a_call(FOXSHUO_BOOT_A_OP_INFO, 0, 0, 0, NULL, info, err, err_cap);
}

static int boot_a_read_all(uint8_t *buf, size_t len, char *err, size_t err_cap)
{
  for (size_t offset = 0; offset < len;) {
    uint32_t chunk = (uint32_t)((len - offset) > FOXSHUO_BOOT_A_MAX_XFER ? FOXSHUO_BOOT_A_MAX_XFER : (len - offset));
    if (!boot_a_call(FOXSHUO_BOOT_A_OP_READ, (uint32_t)offset, chunk, 0, buf + offset, NULL, err, err_cap)) return 0;
    offset += chunk;
  }
  return 1;
}

static int boot_a_write_all(const uint8_t *buf, size_t len, char *err, size_t err_cap)
{
  for (size_t offset = 0; offset < len;) {
    uint32_t chunk = (uint32_t)((len - offset) > FOXSHUO_BOOT_A_MAX_XFER ? FOXSHUO_BOOT_A_MAX_XFER : (len - offset));
    if (!boot_a_call(FOXSHUO_BOOT_A_OP_WRITE, (uint32_t)offset, chunk, FOXSHUO_BOOT_A_FLAG_FUA,
                     (uint8_t *)buf + offset, NULL, err, err_cap))
      return 0;
    offset += chunk;
  }
  return 1;
}

/* -------------------------------------------------------------------------------------------------
 * Commands
 * ------------------------------------------------------------------------------------------------ */
static int read_file_exact(const char *path, uint8_t *buf, size_t len, char *err, size_t err_cap)
{
  int fd = open(path, O_RDONLY | O_CLOEXEC);
  if (fd < 0) { snprintf(err, err_cap, "open %s: %s", path, strerror(errno)); return 0; }
  struct stat st;
  if (fstat(fd, &st) != 0) { snprintf(err, err_cap, "stat %s: %s", path, strerror(errno)); close(fd); return 0; }
  if (!S_ISREG(st.st_mode) || (uint64_t)st.st_size != len) {
    snprintf(err, err_cap, "%s is %lld bytes, expected %llu", path, (long long)st.st_size, (unsigned long long)len);
    close(fd); return 0;
  }
  size_t done = 0;
  while (done < len) {
    ssize_t got = read(fd, buf + done, len - done);
    if (got < 0 && errno == EINTR) continue;
    if (got <= 0) { snprintf(err, err_cap, "read %s: %s", path, got < 0 ? strerror(errno) : "short read"); close(fd); return 0; }
    done += (size_t)got;
  }
  close(fd);
  return 1;
}

static int write_file_all(const char *path, const uint8_t *buf, size_t len, char *err, size_t err_cap)
{
  int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
  if (fd < 0) { snprintf(err, err_cap, "open %s: %s", path, strerror(errno)); return 0; }
  size_t done = 0;
  while (done < len) {
    ssize_t put = write(fd, buf + done, len - done);
    if (put < 0 && errno == EINTR) continue;
    if (put <= 0) { snprintf(err, err_cap, "write %s: %s", path, put < 0 ? strerror(errno) : "short write"); close(fd); unlink(path); return 0; }
    done += (size_t)put;
  }
  if (fsync(fd) != 0) { snprintf(err, err_cap, "fsync %s: %s", path, strerror(errno)); close(fd); unlink(path); return 0; }
  if (close(fd) != 0) { snprintf(err, err_cap, "close %s: %s", path, strerror(errno)); unlink(path); return 0; }
  return 1;
}

static void usage(FILE *out)
{
  fputs("usage:\n"
        "  foxshuo-boot-flash --backup <out.img>\n"
        "  foxshuo-boot-flash --flash <new.img> [--allow-stage0-update]\n"
        "  foxshuo-boot-flash --info\n"
        "The tool must run as root. Writes require LUN 4 boot_a (exactly 96 MiB), valid Android boot v4 + AVB RSA-4096,\n"
        "an unchanged Android kernel / stage0 / boot-menu region (0x1000..0x2c00000 + header identity) unless\n"
        "--allow-stage0-update (with ZHIYU-BENTO-V1), FUA and SHA-256 read-back.\n", out);
}

int main(int argc, char **argv)
{
  const char *backup_path = NULL;
  const char *flash_path = NULL;
  int allow_stage0 = 0;
  int info_only = 0;
  for (int i = 1; i < argc; ++i) {
    if (!strcmp(argv[i], "--backup")) {
      if (i + 1 >= argc || backup_path) { usage(stderr); return 2; }
      backup_path = argv[++i];
    } else if (!strcmp(argv[i], "--flash")) {
      if (i + 1 >= argc || flash_path) { usage(stderr); return 2; }
      flash_path = argv[++i];
    } else if (!strcmp(argv[i], "--allow-stage0-update")) {
      allow_stage0 = 1;
    } else if (!strcmp(argv[i], "--info")) {
      info_only = 1;
    } else if (!strcmp(argv[i], "-h") || !strcmp(argv[i], "--help")) {
      usage(stdout);
      return 0;
    } else {
      usage(stderr);
      return 2;
    }
  }
  if ((int)!!backup_path + (int)!!flash_path + (int)info_only != 1 || (allow_stage0 && !flash_path)) {
    usage(stderr);
    return 2;
  }
  if (geteuid() != 0) {
    fputs("foxshuo-boot-flash: root required (run with sudo)\n", stderr);
    return 1;
  }
  char err[256] = "";
  struct foxshuo_boot_a_req info;
  if (!boot_a_query(&info, err, sizeof err)) {
    fprintf(stderr, "foxshuo-boot-flash: %s\n", err);
    return 1;
  }
  if (info.lun != FOXSHUO_BOOT_A_LUN || info.total_bytes != BOOT_A_BYTES || info.total_blocks != BOOT_A_BLOCKS) {
    fputs("foxshuo-boot-flash: kernel reported unexpected boot_a geometry\n", stderr);
    return 1;
  }
  if (info_only) {
    printf("info: boot_a\n");
    printf("lun: %u\n", info.lun);
    printf("bytes: %llu\n", (unsigned long long)info.total_bytes);
    printf("blocks: %u\n", info.total_blocks);
    printf("block_size: %u\n", info.block_size);
    return 0;
  }
  uint8_t *current = malloc((size_t)BOOT_A_BYTES);
  if (!current) { fputs("foxshuo-boot-flash: out of memory\n", stderr); return 1; }
  if (!boot_a_read_all(current, (size_t)BOOT_A_BYTES, err, sizeof err)) {
    fprintf(stderr, "foxshuo-boot-flash: read current boot_a: %s\n", err);
    free(current);
    return 1;
  }

  if (backup_path) {
    uint8_t digest[32];
    char hex[65];
    sha256_buf(current, (size_t)BOOT_A_BYTES, digest);
    hex_encode(digest, sizeof digest, hex);
    if (!write_file_all(backup_path, current, (size_t)BOOT_A_BYTES, err, sizeof err)) {
      fprintf(stderr, "foxshuo-boot-flash: backup failed: %s\n", err);
      free(current);
      return 1;
    }
    printf("backup: %s\n", backup_path);
    printf("lun: %u\n", info.lun);
    printf("bytes: %llu\n", (unsigned long long)BOOT_A_BYTES);
    printf("sha256: %s\n", hex);
    free(current);
    return 0;
  }

  if (flash_path) {
    uint8_t *image = malloc((size_t)BOOT_A_BYTES);
    if (!image) { fputs("foxshuo-boot-flash: out of memory\n", stderr); free(current); return 1; }
    if (!read_file_exact(flash_path, image, (size_t)BOOT_A_BYTES, err, sizeof err)) {
      fprintf(stderr, "foxshuo-boot-flash: %s\n", err);
      free(image); free(current); return 1;
    }
    if (!verify_android_boot_header(image, (size_t)BOOT_A_BYTES, err, sizeof err) ||
        !verify_avb_footer(image, (size_t)BOOT_A_BYTES, err, sizeof err)) {
      fprintf(stderr, "foxshuo-boot-flash: refusing %s: %s\n", flash_path, err);
      free(image); free(current); return 1;
    }
    int guard_diff = boot_a_guard_diff(image, current);
    if (guard_diff) {
      if (!allow_stage0) {
        fprintf(stderr, "foxshuo-boot-flash: refusing: the protected region (Android kernel / stage0 / boot menu, "
                        "0x1000..0x%llx and header fields) differs from the online boot_a "
                        "(pass --allow-stage0-update to update stage0)\n",
                (unsigned long long)BOOT_A_GUARD_END);
        free(image); free(current); return 1;
      }
      if (memcmp(image + STAGE0_MAGIC_OFFSET, kStage0Magic, STAGE0_MAGIC_SIZE) != 0) {
        fprintf(stderr, "foxshuo-boot-flash: refusing --allow-stage0-update: ZHIYU-BENTO-V1 magic missing at 0x%llx\n",
                (unsigned long long)STAGE0_MAGIC_OFFSET);
        free(image); free(current); return 1;
      }
    }
    uint8_t digest[32], readback_digest[32];
    char hex[65], back_hex[65];
    sha256_buf(image, (size_t)BOOT_A_BYTES, digest);
    hex_encode(digest, sizeof digest, hex);
    if (!boot_a_write_all(image, (size_t)BOOT_A_BYTES, err, sizeof err)) {
      fprintf(stderr, "foxshuo-boot-flash: write failed: %s\n", err);
      free(image); free(current); return 1;
    }
    if (!boot_a_read_all(current, (size_t)BOOT_A_BYTES, err, sizeof err)) {
      fprintf(stderr, "foxshuo-boot-flash: readback failed: %s\n", err);
      free(image); free(current); return 1;
    }
    sha256_buf(current, (size_t)BOOT_A_BYTES, readback_digest);
    hex_encode(readback_digest, sizeof readback_digest, back_hex);
    if (memcmp(digest, readback_digest, 32) != 0 || memcmp(image, current, (size_t)BOOT_A_BYTES) != 0) {
      fprintf(stderr, "foxshuo-boot-flash: readback mismatch: wrote %s, read %s\n", hex, back_hex);
      free(image); free(current); return 1;
    }
    printf("flash: verified\n");
    printf("lun: %u\n", info.lun);
    printf("bytes: %llu\n", (unsigned long long)BOOT_A_BYTES);
    printf("sha256: %s\n", hex);
    printf("stage0_update: %s\n", guard_diff ? "allowed" : "unchanged");
    free(image); free(current);
    return 0;
  }
  free(current);
  return 2;
}
