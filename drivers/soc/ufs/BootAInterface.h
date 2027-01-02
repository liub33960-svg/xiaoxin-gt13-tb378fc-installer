// SPDX-License-Identifier: BSD-2-Clause-Patent
// Wire contract between NativeUfs (machdep.foxshuo_boot_a sysctl) and the root-only foxshuo-boot-flash tool.
// A single sysctl call carries a request in newptr and receives a response in oldptr:
//   INFO  : newptr = req (op=INFO), oldptr = resp
//   READ  : newptr = req (op=READ), oldptr = resp followed by length data bytes
//   WRITE : newptr = req followed by length data bytes (WRITE requires FOXSHUO_BOOT_A_FLAG_FUA), oldptr = resp
#pragma once
#include <stdint.h>

#define FOXSHUO_BOOT_A_SYSCTL "machdep.foxshuo_boot_a"
#define FOXSHUO_BOOT_A_MAGIC 0x46425841U /* "AXBF" */
#define FOXSHUO_BOOT_A_VERSION 1U
#define FOXSHUO_BOOT_A_BYTES (96ULL * 1024ULL * 1024ULL)
#define FOXSHUO_BOOT_A_BLOCKS 24576U
#define FOXSHUO_BOOT_A_BLOCK_SIZE 4096U
#define FOXSHUO_BOOT_A_LUN 4U
#define FOXSHUO_BOOT_A_MAX_XFER (256U * 1024U)
#define FOXSHUO_BOOT_A_FLAG_FUA 0x1U

enum {
  FOXSHUO_BOOT_A_OP_INFO = 1,
  FOXSHUO_BOOT_A_OP_READ = 2,
  FOXSHUO_BOOT_A_OP_WRITE = 3,
};

struct foxshuo_boot_a_req {
  uint32_t magic;
  uint16_t version;
  uint16_t op;
  uint32_t offset;
  uint32_t length;
  uint32_t flags;
  uint32_t status;
  uint64_t total_bytes;
  uint32_t total_blocks;
  uint32_t block_size;
  uint32_t lun;
  uint32_t reserved;
};

_Static_assert(sizeof(struct foxshuo_boot_a_req) == 48, "foxshuo_boot_a_req layout");
