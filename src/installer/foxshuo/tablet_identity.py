# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Per-tablet Darwin hardware identity generation, ADT/NVRAM injection, and preservation.

Because TB378FC boots via `boot_a` (embedded ZHYB + ADT) without an ESP partition holding
`EFI/DARWIN/IDENTITY.BIN`, `foxshuoInstaller` injects a unique randomized identity directly into
the generated Apple Device Tree (`zhiyu-26c91.adt`) and preserves it across Mode B / Mode C
rebuilds by reading the previous `boot_a` image:

  * `/serial-number` (ADT root, NUL-terminated 10-char Apple Silicon serial)
  * `/mlb-serial-number` (ADT root, NUL-terminated 17-char MLB)
  * `/chosen/unique-chip-id` (8-byte LE nonzero ECID, not placeholder `1`)
  * `/chosen/mac-address-wifi0` (6-byte locally-administered unicast MAC, not placeholder `02:50:49:41:4e:01`)
  * `/chosen/nvram-proxy-data` V3 store:
      - `4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14:MLB` (17 ASCII bytes)
      - `4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14:ROM` (6 bytes = Wi-Fi MAC)
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import secrets
import struct
import uuid
import zlib

from . import boot_pack as bp

SERIAL_LEN = 10
MLB_LEN = 17
ECID_LEN = 8
MAC_LEN = 6
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_VALID_BYTES = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")

PLACEHOLDER_ECID_BYTES = b"\x01" + b"\x00" * 7
PLACEHOLDER_ECID_HEX = "0000000000000001"
PLACEHOLDER_WIFI_MAC = bytes((0x02, 0x50, 0x49, 0x41, 0x4E, 0x01))

EFI_GLOBAL_GUID = "4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14"
APPLE_SYSTEM_GUID = uuid.UUID("40A0DDD2-77F8-4392-B4A3-1E7304206516").bytes
APPLE_COMMON_GUID = uuid.UUID("7C436110-AB2A-4BBB-A880-FE41995C9F82").bytes

_NVRAM_V3_SIG = 0x4E565633  # 'NVV3'
_NVRAM_V3_VER = 1
_NVRAM_V3_STORE_HDR = 24
_NVRAM_V3_VAR_DATA = 0x55AA
_NVRAM_V3_VAR_ADDED = 0x7F
_NVRAM_V3_VAR_HDR = 36

# Mirrors XNU IONVRAMSystemVariableList (DarwinBundle.c:darwin_is_system_var)
_SYSTEM_VARS = frozenset({
    "allow-root-hash-mismatch", "auto-boot", "auto-boot-halt-stage", "base-system-path",
    "boot-args", "boot-command", "boot-image", "bootdelay", "com.apple.System.boot-nonce",
    "darkboot", "emu", "one-time-boot-command", "policy-nonce-digests", "prevent-restores",
    "prev-lang:kbd", "root-live-fs", "sep-debug-args", "StartupMute", "SystemAudioVolume",
    "SystemAudioVolumeExtension", "SystemAudioVolumeSaved",
})


class IdentityError(ValueError):
    pass


@dataclass(frozen=True)
class TabletIdentity:
    ecid: bytes
    wifi_mac: bytes
    serial: str
    mlb: str

    def __post_init__(self) -> None:
        if len(self.ecid) != ECID_LEN or not any(self.ecid):
            raise IdentityError("ECID must be 8 nonzero bytes")
        if len(self.wifi_mac) != MAC_LEN or (self.wifi_mac[0] & 1) or not any(self.wifi_mac):
            raise IdentityError("Wi-Fi MAC must be a 6-byte nonzero unicast address")
        _check_token(self.serial, SERIAL_LEN, "serial")
        _check_token(self.mlb, MLB_LEN, "MLB")

    @property
    def ecid_hex(self) -> str:
        return f"{int.from_bytes(self.ecid, 'little'):016x}"

    @property
    def wifi_mac_hex(self) -> str:
        return self.wifi_mac.hex()

    @property
    def is_placeholder(self) -> bool:
        return self.ecid == PLACEHOLDER_ECID_BYTES or self.wifi_mac == PLACEHOLDER_WIFI_MAC


def _check_token(value: str, length: int, label: str) -> bytes:
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise IdentityError(f"{label} must be ASCII") from exc
    if len(raw) != length or any(b not in _VALID_BYTES for b in raw):
        raise IdentityError(f"{label} must be {length} uppercase ASCII alphanumeric characters")
    return raw


def _random_token(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def generate_random_identity() -> TabletIdentity:
    """Generate a unique randomized ECID, locally-administered unicast Wi-Fi MAC, serial, and MLB."""
    while True:
        ecid = secrets.token_bytes(ECID_LEN)
        if any(ecid) and ecid != PLACEHOLDER_ECID_BYTES:
            break
    while True:
        mac = bytearray(secrets.token_bytes(MAC_LEN))
        mac[0] = (mac[0] | 0x02) & ~0x01
        wifi_mac = bytes(mac)
        if any(wifi_mac) and wifi_mac != PLACEHOLDER_WIFI_MAC:
            break
    return TabletIdentity(
        ecid=ecid,
        wifi_mac=wifi_mac,
        serial=_random_token(SERIAL_LEN),
        mlb=_random_token(MLB_LEN),
    )


def _walk_adt(adt: bytes, pos: int = 0, depth: int = 0) -> tuple[dict[str, bytes], dict[str, bytes], int]:
    """Parse ADT node recursively; return (node_props, chosen_props, next_pos)."""
    if depth > 16 or pos + 8 > len(adt):
        raise IdentityError("truncated ADT node")
    n_props, n_children = struct.unpack_from("<II", adt, pos)
    pos += 8
    props: dict[str, bytes] = {}
    chosen: dict[str, bytes] = {}
    for _ in range(n_props):
        if pos + 36 > len(adt):
            raise IdentityError("truncated ADT property")
        key_raw = adt[pos:pos + 32]
        vlen = struct.unpack_from("<I", adt, pos + 32)[0]
        pad = (vlen + 3) & ~3
        if pos + 36 + pad > len(adt):
            raise IdentityError("truncated ADT property value")
        key = key_raw.split(b"\x00", 1)[0].decode("ascii", "replace")
        val_off = pos + 36
        props[key] = adt[val_off:val_off + vlen]
        pos += 36 + pad
    for _ in range(n_children):
        c_props, c_chosen, pos = _walk_adt(adt, pos, depth + 1)
        name = c_props.get("name", b"").split(b"\x00", 1)[0].decode("ascii", "replace")
        if depth == 0 and name == "chosen":
            chosen = c_props
        elif c_chosen:
            chosen = c_chosen
    return props, chosen, pos


def extract_identity_from_adt(adt: bytes) -> TabletIdentity | None:
    """Extract a valid non-placeholder TabletIdentity from an ADT blob, or None."""
    try:
        root_props, chosen_props, end_pos = _walk_adt(adt)
    except IdentityError:
        return None
    if end_pos != len(adt) or not chosen_props:
        return None
    ecid = chosen_props.get("unique-chip-id", b"")
    wifi_mac = chosen_props.get("mac-address-wifi0", b"")
    serial_raw = root_props.get("serial-number", b"")
    mlb_raw = root_props.get("mlb-serial-number", b"")
    if not (serial_raw and mlb_raw):
        return None
    try:
        serial = serial_raw.split(b"\x00", 1)[0].decode("ascii")
        mlb = mlb_raw.split(b"\x00", 1)[0].decode("ascii")
        ident = TabletIdentity(ecid=ecid, wifi_mac=wifi_mac, serial=serial, mlb=mlb)
    except (UnicodeDecodeError, IdentityError):
        return None
    if ident.is_placeholder:
        return None
    return ident


def extract_identity_from_boot_a(boot_a: bytes) -> TabletIdentity | None:
    """Extract an existing non-placeholder TabletIdentity from a previously built macOS `boot_a`."""
    if not boot_a or len(boot_a) < bp.PAGE + bp.MACOS_KERNEL_OFFSET:
        return None
    try:
        head = bp.parse_boot_header(boot_a[:bp.PAGE])
        kernel_size = int(head["kernel_size"])
        if kernel_size <= bp.MACOS_KERNEL_OFFSET or bp.PAGE + kernel_size > len(boot_a):
            return None
        payload = boot_a[bp.PAGE + bp.MACOS_KERNEL_OFFSET:bp.PAGE + kernel_size]
        zhyb = bp.find_zhyb(payload)
    except (bp.BootPackError, KeyError, TypeError, ValueError):
        return None
    return extract_identity_from_adt(zhyb.adt)


def resolve_tablet_identity(stock_boot_a: bytes | None) -> tuple[TabletIdentity, str]:
    """Return `(identity, source)` preserving existing non-placeholder identity when present."""
    if stock_boot_a:
        existing = extract_identity_from_boot_a(stock_boot_a)
        if existing is not None:
            return existing, "preserved"
    return generate_random_identity(), "generated"


def _set_toml_key(text: str, section: str, key: str, value_toml: str) -> str:
    header = f"[{section}]\n"
    idx = text.find(header)
    if idx < 0:
        return text.rstrip("\n") + f"\n\n[{section}]\n{key} = {value_toml}\n"
    start = idx + len(header)
    next_sec = re.search(r"^\[", text[start:], re.M)
    end = start + next_sec.start() if next_sec else len(text)
    body = text[start:end]
    pat = re.compile(rf"^(?P<indent>[ \t]*){re.escape(key)}[ \t]*=.*$", re.M)
    if pat.search(body):
        body = pat.sub(rf"\g<indent>{key} = {value_toml}", body, count=1)
    else:
        if body and not body.endswith("\n"):
            body += "\n"
        body = f"{key} = {value_toml}\n" + body
    return text[:start] + body + text[end:]


def patch_identity_toml(toml_text: str, identity: TabletIdentity) -> str:
    """Inject per-tablet serial-number, mlb-serial-number, and mac-address-wifi0 into board-identity TOML."""
    out = _set_toml_key(toml_text, "adt.root.string", "serial-number", json.dumps(identity.serial))
    out = _set_toml_key(out, "adt.root.string", "mlb-serial-number", json.dumps(identity.mlb))
    out = _set_toml_key(out, "adt.chosen.bytes", "mac-address-wifi0", json.dumps(identity.wifi_mac_hex))
    return out


def nvram_set_v3_var(nv: bytearray, name: str, val: bytes) -> None:
    """Mirror `darwin_nvram_set_var()` on a V3 NVRAM bank (`nvram-proxy-data`)."""
    sz = len(nv)
    if sz < _NVRAM_V3_STORE_HDR:
        raise IdentityError("NVRAM buffer too small")
    sig, hdr_sz = struct.unpack_from("<II", nv, 0)
    ver = nv[14]
    sys_cap, com_raw = struct.unpack_from("<II", nv, 16)
    if sig != _NVRAM_V3_SIG or hdr_sz != sz or ver != _NVRAM_V3_VER or com_raw < _NVRAM_V3_STORE_HDR or sys_cap + com_raw != sz:
        raise IdentityError("invalid V3 NVRAM header")
    com_cap = com_raw - _NVRAM_V3_STORE_HDR

    if ":" in name and len(name.split(":", 1)[0]) == 36:
        guid_str, var_name = name.split(":", 1)
        raw_guid = uuid.UUID(guid_str).bytes
    else:
        raw_guid = APPLE_COMMON_GUID
        var_name = name
    if not var_name or "=" in var_name:
        raise IdentityError(f"invalid NVRAM variable name: {name!r}")
    name_bytes = var_name.encode("ascii") + b"\x00"
    is_sys = (raw_guid == APPLE_SYSTEM_GUID) or (var_name in _SYSTEM_VARS)
    dest_guid = APPLE_SYSTEM_GUID if (sys_cap and is_sys) else (APPLE_COMMON_GUID if is_sys else raw_guid)
    dest_is_sys = bool(sys_cap) and is_sys

    off = _NVRAM_V3_STORE_HDR
    match_off = 0
    match_len = 0
    sys_used = 0
    com_used = 0
    found = False
    while off < sz:
        if nv[off] == 0xFF:
            if any(b != 0xFF for b in nv[off:]):
                raise IdentityError("corrupt V3 NVRAM free tail")
            break
        if sz - off <= _NVRAM_V3_VAR_HDR:
            raise IdentityError("truncated V3 NVRAM variable header")
        v_sig, v_state = struct.unpack_from("<HB", nv, off)
        if v_sig != _NVRAM_V3_VAR_DATA or v_state != _NVRAM_V3_VAR_ADDED:
            raise IdentityError("corrupt V3 NVRAM variable entry")
        e_nlen, e_dlen = struct.unpack_from("<II", nv, off + 8)
        e_guid = bytes(nv[off + 16:off + 32])
        e_crc = struct.unpack_from("<I", nv, off + 32)[0]
        if e_nlen < 2 or _NVRAM_V3_VAR_HDR + e_nlen + e_dlen > sz - off:
            raise IdentityError("V3 NVRAM variable bounds error")
        e_name = bytes(nv[off + _NVRAM_V3_VAR_HDR:off + _NVRAM_V3_VAR_HDR + e_nlen])
        e_data = bytes(nv[off + _NVRAM_V3_VAR_HDR + e_nlen:off + _NVRAM_V3_VAR_HDR + e_nlen + e_dlen])
        if (zlib.crc32(e_data) & 0xFFFFFFFF) != e_crc:
            raise IdentityError("V3 NVRAM variable CRC mismatch")
        e_len = _NVRAM_V3_VAR_HDR + e_nlen + e_dlen
        if sys_cap and e_guid == APPLE_SYSTEM_GUID:
            sys_used += e_len
        else:
            com_used += e_len
        if e_guid == dest_guid and e_name == name_bytes:
            found = True
            match_off = off
            match_len = e_len
        off += e_len

    used_end = off
    new_len = _NVRAM_V3_VAR_HDR + len(name_bytes) + len(val)
    region_cap = sys_cap if dest_is_sys else com_cap
    region_used = sys_used if dest_is_sys else com_used
    if new_len > region_cap - (region_used - match_len):
        raise IdentityError("V3 NVRAM region full")

    write_at = match_off if found else used_end
    if found and new_len != match_len:
        tail = bytes(nv[match_off + match_len:used_end])
        nv[match_off + new_len:match_off + new_len + len(tail)] = tail

    nv[write_at:write_at + _NVRAM_V3_VAR_HDR] = b"\x00" * _NVRAM_V3_VAR_HDR
    struct.pack_into("<HB", nv, write_at, _NVRAM_V3_VAR_DATA, _NVRAM_V3_VAR_ADDED)
    struct.pack_into("<II", nv, write_at + 8, len(name_bytes), len(val))
    nv[write_at + 16:write_at + 32] = dest_guid
    struct.pack_into("<I", nv, write_at + 32, zlib.crc32(val) & 0xFFFFFFFF)
    nv[write_at + _NVRAM_V3_VAR_HDR:write_at + _NVRAM_V3_VAR_HDR + len(name_bytes)] = name_bytes
    if val:
        nv[write_at + _NVRAM_V3_VAR_HDR + len(name_bytes):write_at + new_len] = val
    new_used_end = used_end - match_len + new_len
    nv[new_used_end:] = b"\xFF" * (sz - new_used_end)


def _find_nvram_proxy_span(adt: bytes, pos: int = 0, depth: int = 0) -> tuple[int | None, int | None, int]:
    if depth > 16 or pos + 8 > len(adt):
        raise IdentityError("truncated ADT node")
    n_props, n_children = struct.unpack_from("<II", adt, pos)
    pos += 8
    is_chosen = False
    nv_span: tuple[int, int] | None = None
    for _ in range(n_props):
        if pos + 36 > len(adt):
            raise IdentityError("truncated ADT property")
        key = adt[pos:pos + 32].split(b"\x00", 1)[0].decode("ascii", "replace")
        vlen = struct.unpack_from("<I", adt, pos + 32)[0]
        pad = (vlen + 3) & ~3
        if pos + 36 + pad > len(adt):
            raise IdentityError("truncated ADT property value")
        if key == "name" and adt[pos + 36:pos + 36 + vlen].split(b"\x00", 1)[0] == b"chosen":
            is_chosen = True
        elif key == "nvram-proxy-data":
            nv_span = (pos + 36, vlen)
        pos += 36 + pad
    if depth == 1 and is_chosen and nv_span is not None:
        return nv_span[0], nv_span[1], pos
    for _ in range(n_children):
        hit_off, hit_len, pos = _find_nvram_proxy_span(adt, pos, depth + 1)
        if hit_off is not None:
            return hit_off, hit_len, pos
    return None, None, pos


def patch_adt_nvram(adt: bytes, identity: TabletIdentity) -> bytes:
    """Write `MLB` and `ROM` under `4D1EDE05-...` into `/chosen/nvram-proxy-data` inside an ADT blob."""
    nv_off, nv_len, _ = _find_nvram_proxy_span(adt)
    if nv_off is None or nv_len is None:
        raise IdentityError("ADT missing /chosen/nvram-proxy-data")
    nv = bytearray(adt[nv_off:nv_off + nv_len])
    nvram_set_v3_var(nv, f"{EFI_GLOBAL_GUID}:MLB", identity.mlb.encode("ascii"))
    nvram_set_v3_var(nv, f"{EFI_GLOBAL_GUID}:ROM", identity.wifi_mac)
    out = bytearray(adt)
    out[nv_off:nv_off + nv_len] = nv
    return bytes(out)
