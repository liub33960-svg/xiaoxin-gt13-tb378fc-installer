# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for per-tablet hardware identity generation, ADT/NVRAM injection, and Mode C preservation."""
from __future__ import annotations

import struct
import sys
import tomllib
import unittest
import uuid
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(V2 / "src" / "installer"))
sys.path.insert(0, str(V2 / "boot" / "adt"))

from foxshuo import boot_pack as bp, tablet_identity as tid  # noqa: E402
from unixnu import devicetree as dt  # noqa: E402


def _make_adt(*, ecid: bytes, wifi_mac: bytes, serial: str | None = None, mlb: str | None = None) -> bytes:
    chosen_props = [
        ("unique-chip-id", ecid),
        ("mac-address-wifi0", wifi_mac),
        *dt.empty_nvram_proxy(),
    ]
    root_props = [
        ("model", b"Mac17,11\x00"),
    ]
    if serial is not None:
        root_props.append(("serial-number", serial.encode("ascii") + b"\x00"))
    if mlb is not None:
        root_props.append(("mlb-serial-number", mlb.encode("ascii") + b"\x00"))
    return dt.node("device-tree", root_props, [dt.node("chosen", chosen_props)])


def _read_v3_nvram(nv: bytes) -> dict[tuple[bytes, str], bytes]:
    sig, sz, _gen, _st, _fl, ver, _r1, sys_cap, com_raw = struct.unpack_from("<IIIBBBBII", nv, 0)
    assert sig == 0x4E565633
    assert sz == len(nv)
    assert ver == 1
    assert sys_cap + com_raw == sz
    out: dict[tuple[bytes, str], bytes] = {}
    off = 24
    while off < sz and nv[off] != 0xFF:
        v_sig, v_st = struct.unpack_from("<HB", nv, off)
        assert v_sig == 0x55AA and v_st == 0x7F
        nlen, dlen = struct.unpack_from("<II", nv, off + 8)
        guid = nv[off + 16:off + 32]
        crc = struct.unpack_from("<I", nv, off + 32)[0]
        name = nv[off + 36:off + 36 + nlen].rstrip(b"\x00").decode("ascii")
        data = nv[off + 36 + nlen:off + 36 + nlen + dlen]
        assert (zlib.crc32(data) & 0xFFFFFFFF) == crc
        out[(guid, name)] = data
        off += 36 + nlen + dlen
    assert all(b == 0xFF for b in nv[off:])
    return out


def _make_fake_boot_a(adt: bytes) -> bytes:
    kernel = bytearray(bp.PAGE)
    kernel[0x38:0x3C] = bp.ARM64_IMAGE_MAGIC
    zhyb = bp.build_zhyb(b"KC", adt, compress=False, debug=False)
    shim = bytearray(bp.PAGE)
    shim[0x38:0x3C] = bp.ARM64_IMAGE_MAGIC
    stage0 = bytearray(bp.STAGE0_META_IN_BLOB + bp.STAGE0_META_SIZE)
    stage0[bp.STAGE0_META_IN_BLOB:bp.STAGE0_META_IN_BLOB + len(bp.STAGE0_MAGIC)] = bp.STAGE0_MAGIC
    region = bp.build_kernel_region(
        bytes(kernel),
        stage0_blob=bytes(stage0),
        frame_macos=b"\x00" * bp.FRAME_BYTES,
        frame_android=b"\x00" * bp.FRAME_BYTES,
        payload=bytes(shim) + zhyb,
    )
    image = bytearray(bp.PAGE + len(region))
    struct.pack_into("<8s2I", image, 0, bp.BOOT_MAGIC, len(region), 0)
    struct.pack_into("<I", image, 20, bp.BOOT_HEADER_SIZE)
    struct.pack_into("<I", image, 40, bp.BOOT_HEADER_VERSION)
    image[bp.PAGE:] = region
    return bytes(image)


class TabletIdentityTests(unittest.TestCase):
    def test_generate_random_identity_is_unique_and_non_placeholder(self):
        a = tid.generate_random_identity()
        b = tid.generate_random_identity()
        self.assertNotEqual(a, b)
        self.assertFalse(a.is_placeholder)
        self.assertFalse(b.is_placeholder)
        self.assertEqual(len(a.ecid), 8)
        self.assertEqual(len(a.wifi_mac), 6)
        self.assertEqual(a.wifi_mac[0] & 0x03, 0x02)  # locally-administered unicast
        self.assertEqual(len(a.serial), 10)
        self.assertEqual(len(a.mlb), 17)

    def test_patch_identity_toml_against_real_board_toml(self):
        ident = tid.generate_random_identity()
        board_toml = (V2 / "boards/zhiyu/board.toml").read_text(encoding="utf-8")
        patched = tid.patch_identity_toml(board_toml, ident)
        parsed = tomllib.loads(patched)
        self.assertEqual(parsed["adt"]["root"]["string"]["serial-number"], ident.serial)
        self.assertEqual(parsed["adt"]["root"]["string"]["mlb-serial-number"], ident.mlb)
        self.assertEqual(parsed["adt"]["chosen"]["bytes"]["mac-address-wifi0"], ident.wifi_mac_hex)

    def test_adt_nvram_patch_and_boot_a_roundtrip_preserve(self):
        ident = tid.generate_random_identity()
        raw_adt = _make_adt(ecid=ident.ecid, wifi_mac=ident.wifi_mac, serial=ident.serial, mlb=ident.mlb)
        patched_adt = tid.patch_adt_nvram(raw_adt, ident)
        self.assertEqual(len(patched_adt), len(raw_adt))

        nv_off, nv_len, _ = tid._find_nvram_proxy_span(patched_adt)
        self.assertIsNotNone(nv_off)
        nv_vars = _read_v3_nvram(patched_adt[nv_off:nv_off + nv_len])
        efi_guid = uuid.UUID(tid.EFI_GLOBAL_GUID).bytes
        self.assertEqual(nv_vars[(efi_guid, "MLB")], ident.mlb.encode("ascii"))
        self.assertEqual(nv_vars[(efi_guid, "ROM")], ident.wifi_mac)

        boot_a = _make_fake_boot_a(patched_adt)
        recovered, src = tid.resolve_tablet_identity(boot_a)
        self.assertEqual(src, "preserved")
        self.assertEqual(recovered, ident)

    def test_placeholder_boot_a_and_stock_boot_a_regenerate_random_identity(self):
        placeholder_adt = _make_adt(
            ecid=tid.PLACEHOLDER_ECID_BYTES,
            wifi_mac=tid.PLACEHOLDER_WIFI_MAC,
            serial=None,
            mlb=None,
        )
        placeholder_boot = _make_fake_boot_a(placeholder_adt)
        self.assertIsNone(tid.extract_identity_from_boot_a(placeholder_boot))
        gen1, src1 = tid.resolve_tablet_identity(placeholder_boot)
        self.assertEqual(src1, "generated")
        self.assertFalse(gen1.is_placeholder)

        gen2, src2 = tid.resolve_tablet_identity(b"STOCK")
        self.assertEqual(src2, "generated")
        self.assertNotEqual(gen1.serial, gen2.serial)


if __name__ == "__main__":
    unittest.main()
