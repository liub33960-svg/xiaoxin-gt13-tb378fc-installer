#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Extract the GKI vendor kernel modules that light up USB CDC-ACM (/dev/ttyGS0) on TB378FC.

Background (real-device test 2027-01-02): the stock .278 GKI kernel has CONFIG_USB_CONFIGFS_ACM=y
but NO SoC USB controller driver built in (CONFIG_USB_DWC3_QCOM only matches qcom,dwc3 while the
TB378FC DTB describes qcom,dwc-usb3-msm).  The UDC is provided by vendor_boot's dwc3-msm.ko plus its
clock / PHY / regulator / interconnect / IOMMU providers.  This tool extracts the minimal closed set
from a stock vendor_boot image (or --all for the full 322-module fallback):

  1. parse VNDRBOOT (boot_v2.parse_vendor_boot) -> lz4-compressed vendor ramdisk
  2. decompress the vendor ramdisk (legacy lz4 frame; uses the `lz4` CLI when present, otherwise a
     pure-Python legacy LZ4 block decoder) and unpack the newc cpio
  3. select the TB378FC DTB (SunP tree) from the vendor_boot dtb section
  4. walk the DTB reference graph starting at the USB nodes (ssusb@a600000 + dwc3@a600000):
     clocks / resets / power-domains / phys / usb-phy / extcon / interconnects / interrupts-extended
     / pinctrl-* / *-supply, plus ancestor providers (e.g. rsc@16500000 for rpmh-rclk/regulators)
     and the few SoC base nodes that are referenced implicitly (aoss, cmd-db, smem, tlmm)
  5. map every provider compatible to vendor modules via the modules' `alias=of:...` modinfo
     strings, with explicit overrides for drivers that ship no MODULE_DEVICE_TABLE alias
     (qcom,gdsc -> gdsc-regulator, qcom,rpmh-{vrm,arc}-regulator -> rpmh-regulator).  The graph
     also follows `hwlocks` (smem -> /soc/hwlock -> qcom_hwspinlock) and the PMIC-glink node's
     `depends-on-supply` (qti_pmic_glink -> qcom,ipcc -> qcom-ipcc).
  6. close the set with the stock lib/modules/modules.dep dependency lists AND the stock
     lib/modules/modules.softdep "pre:" provider edges (smem -> qcom_hwspinlock,
     dwc3-msm -> phy-generic, pinctrl-msm -> qcom-pdc, ...); missing softdep tokens that are
     not shipped in this vendor ramdisk are ignored.
  7. always add qcom_dynamic_ramoops (binds qcom,ramoops and registers the builtin "ramoops"
     platform device) so the .278 kernel's PSTORE_RAM backend exposes /sys/fs/pstore and
     /dev/pmsg0 for post-reboot diagnostics; it is placed first in modules.load.
  8. write a deterministic, deps-first modules.load (hard deps + softdep pre: + DT supplier
     edges; init insmods in this order), MODULES.json (no timestamps, no host paths) and
     SHA256SUMS; optionally pack a deterministic .tar.zst.

Default TB378FC output: 57 modules (53 USB/USB-supplier closure + qcom_hwspinlock + qcom-ipcc +
phy-generic + qcom_dynamic_ramoops).

--all skips steps 4-6 and ships every .ko found in the vendor ramdisk (fallback if a minimal set
still fails to probe the UDC on hardware).

Compliance: extracted .ko files are stock vendor binaries.  They are written ONLY under out/
(git-ignored) or outside the repository, must never be committed, and must never be published in a
public artifact.  The script refuses any --out inside the repository that is not under out/.

Outputs (default):
  out/vendor-modules/*.ko, modules.load, MODULES.json, SHA256SUMS
  out/tb378fc-vendor-modules.tar.zst (+ .sha256)   (feed this to VENDOR_MODULES_URL)

Usage:
  ci/extract-vendor-modules.py --vendor-boot /path/to/vendor_boot_b.img [--out DIR]
                               [--all] [--archive FILE | --no-archive]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_DIR = REPO_ROOT / "installer-build"
if str(BUILD_DIR) not in sys.path:
    sys.path.insert(0, str(BUILD_DIR))

import boot_v2  # noqa: E402

LZ4_LEGACY_MAGIC = b"\x02\x21\x4c\x18"
LZ4_FRAME_MAGIC = b"\x04\x22\x4d\x18"
CPIO_MAGICS = (b"070701", b"070702")

# Modules without a MODULE_DEVICE_TABLE alias: compatible -> module name.
COMPAT_MODULE_OVERRIDES = {
    "qcom,gdsc": ("gdsc-regulator",),
    "qcom,rpmh-vrm-regulator": ("rpmh-regulator",),
    "qcom,rpmh-arc-regulator": ("rpmh-regulator",),
}
# TB378FC DTB compatibles of the USB controller nodes (the graph roots).
USB_ROOT_COMPATIBLES = ("qcom,dwc-usb3-msm", "snps,dwc3")
# SoC base nodes every provider stack needs but that are not phandle-referenced from USB nodes.
# qcom,qti-pmic-glink is the Type-C role/cable stack (its depends-on-supply points at qcom,ipcc).
BASE_COMPATIBLES = ("qcom,aoss-qmp", "qcom,cmd-db", "qcom,smem", "qcom,sun-tlmm",
                    "qcom,qti-pmic-glink")
# Diagnostics bridge: qcom_dynamic_ramoops binds qcom,ramoops and registers the builtin "ramoops"
# platform device so PSTORE_RAM exposes /sys/fs/pstore + /dev/pmsg0 for post-reboot log retention.
DIAGNOSTIC_COMPATIBLES = ("qcom,ramoops",)
DIAGNOSTIC_MODULES = ("qcom_dynamic_ramoops",)
# Fixed contract: never write extracted binaries anywhere inside the repo except out/.
OUTPUT_FILES = ("modules.load", "MODULES.json", "SHA256SUMS")


class ExtractError(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# legacy LZ4 + cpio
# ---------------------------------------------------------------------------------------------
def lz4_block_decompress(src: bytes) -> bytes:
    """Decompress one raw LZ4 block (the format used inside legacy frames)."""
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if i >= n:
                    raise ExtractError("truncated lz4 literal length")
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        if i + lit_len > n:
            raise ExtractError("truncated lz4 literals")
        out += src[i:i + lit_len]
        i += lit_len
        if i >= n:
            break
        if i + 2 > n:
            raise ExtractError("truncated lz4 match offset")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise ExtractError(f"invalid lz4 match offset {offset}")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if i >= n:
                    raise ExtractError("truncated lz4 match length")
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        if offset >= match_len:
            out += out[start:start + match_len]
        else:
            pattern = bytes(out[start:])
            reps, rem = divmod(match_len, offset)
            out += pattern * reps + pattern[:rem]
    return bytes(out)


def lz4_decompress_legacy(data: bytes) -> bytes:
    """Decompress an LZ4 legacy frame (magic 0x184C2102 + u32-size-prefixed blocks)."""
    if data[:4] != LZ4_LEGACY_MAGIC:
        raise ExtractError("not an LZ4 legacy frame")
    pos = 4
    out = bytearray()
    while pos < len(data):
        if pos + 4 > len(data):
            raise ExtractError("truncated LZ4 legacy block header")
        (size,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if size == 0:
            break
        if pos + size > len(data):
            raise ExtractError("truncated LZ4 legacy block")
        out += lz4_block_decompress(data[pos:pos + size])
        pos += size
    return bytes(out)


def lz4_compress_legacy_literals(payload: bytes, block_size: int = 1 << 20) -> bytes:
    """Build a valid LZ4 legacy frame using literal-only blocks (used by unit tests)."""
    def literal_block(chunk: bytes) -> bytes:
        n = len(chunk)
        head = bytearray()
        if n < 15:
            head.append(n << 4)
        else:
            head.append(0xF0)
            rem = n - 15
            while rem >= 255:
                head.append(255)
                rem -= 255
            head.append(rem)
        return bytes(head) + chunk

    out = bytearray(LZ4_LEGACY_MAGIC)
    for off in range(0, len(payload), block_size):
        block = literal_block(payload[off:off + block_size])
        out += struct.pack("<I", len(block)) + block
    return bytes(out)


def decompress_vendor_ramdisk(data: bytes) -> bytes:
    """Decompress the vendor ramdisk (legacy lz4 frame), preferring the lz4 CLI when available."""
    if data[:4] == LZ4_FRAME_MAGIC:
        raise ExtractError("modern LZ4 frame vendor ramdisk is not supported by the built-in decoder; "
                           "install the lz4 CLI")
    if data[:4] != LZ4_LEGACY_MAGIC:
        raise ExtractError(f"unexpected vendor ramdisk format (magic {data[:4].hex()})")
    cli = shutil.which("lz4")
    if cli:
        proc = subprocess.run([cli, "-dc"], input=data, capture_output=True)
        if proc.returncode == 0:
            return proc.stdout
        raise ExtractError(f"lz4 -dc failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return lz4_decompress_legacy(data)


def parse_cpio_newc(raw: bytes) -> dict[str, bytes]:
    """Parse a newc cpio archive into {name: data}."""
    entries: dict[str, bytes] = {}
    pos = 0
    n = len(raw)
    while pos + 110 <= n:
        magic = raw[pos:pos + 6]
        if magic not in CPIO_MAGICS:
            if not entries:
                raise ExtractError(f"unexpected cpio magic {magic!r}")
            break
        try:
            fields = [int(raw[pos + 6 + 8 * i:pos + 14 + 8 * i], 16) for i in range(13)]
        except ValueError as exc:
            raise ExtractError(f"bad cpio header at 0x{pos:x}: {exc}") from None
        size, namesize = fields[6], fields[11]
        name = raw[pos + 110:pos + 110 + namesize - 1].decode("utf-8", "replace")
        pos = (pos + 110 + namesize + 3) & ~3
        data = raw[pos:pos + size]
        pos = (pos + size + 3) & ~3
        if name == "TRAILER!!!":
            break
        entries[name] = data
    return entries


# ---------------------------------------------------------------------------------------------
# FDT parser + USB provider graph
# ---------------------------------------------------------------------------------------------
def parse_fdt_nodes(dtb: bytes) -> list[dict]:
    if len(dtb) < 40 or dtb[:4] != b"\xd0\x0d\xfe\xed":
        raise ExtractError("not a flattened device tree")
    (magic, total, off_struct, off_strings, _off_rsv, _ver, _last, _cpuid,
     size_strings, size_struct) = struct.unpack_from(">10I", dtb, 0)
    if magic != 0xD00DFEED or off_struct + size_struct > total or off_strings + size_strings > total:
        raise ExtractError("invalid FDT header")
    strings = dtb[off_strings:off_strings + size_strings]
    sb = dtb[off_struct:off_struct + size_struct]

    def prop_name(off: int) -> str:
        end = strings.find(b"\x00", off)
        if end < 0:
            raise ExtractError("unterminated FDT property name")
        return strings[off:end].decode("utf-8", "replace")

    nodes: list[dict] = []
    stack: list[dict] = []
    pos = 0
    while pos + 4 <= len(sb):
        (tag,) = struct.unpack_from(">I", sb, pos)
        if tag == 1:  # FDT_BEGIN_NODE
            end = sb.find(b"\x00", pos + 4)
            if end < 0:
                raise ExtractError("unterminated FDT node name")
            name = sb[pos + 4:end].decode("utf-8", "replace")
            parent = stack[-1] if stack else None
            node = dict(name=name, parent=parent, props={},
                        path=(parent["path"] + "/" if parent else "") + name)
            nodes.append(node)
            stack.append(node)
            pos = (end + 4) & ~3
        elif tag == 2:  # FDT_END_NODE
            if stack:
                stack.pop()
            pos += 4
        elif tag == 3:  # FDT_PROP
            (length, nameoff) = struct.unpack_from(">II", sb, pos + 4)
            if not stack:
                raise ExtractError("FDT property outside a node")
            stack[-1]["props"][prop_name(nameoff)] = sb[pos + 12:pos + 12 + length]
            pos += 12 + ((length + 3) // 4) * 4
        elif tag == 4:  # FDT_NOP
            pos += 4
        elif tag == 9:  # FDT_END
            break
        else:
            raise ExtractError(f"unknown FDT token 0x{tag:x} at 0x{pos:x}")
    return nodes


def _compatible(node: dict | None) -> list[str]:
    if node is None:
        return []
    raw = node["props"].get("compatible", b"")
    return [c.decode("utf-8", "replace") for c in raw.split(b"\x00") if c]


def _u32(raw: bytes) -> int | None:
    if raw and len(raw) >= 4:
        return struct.unpack_from(">I", raw)[0]
    return None


def usb_provider_graph(dtb: bytes) -> tuple[set[str], list[str], list[str]]:
    """Walk the DTB from the USB nodes (plus base SoC nodes) and return
    (provider compatibles, visited node paths, root compatibles found)."""
    nodes = parse_fdt_nodes(dtb)
    by_phandle: dict[int, dict] = {}
    for node in nodes:
        ph = _u32(node["props"].get("phandle", b""))
        if ph is not None:
            by_phandle[ph] = node

    def refs(node: dict) -> list[dict]:
        out: list[dict] = []
        for prop, cells_key in (("clocks", "#clock-cells"), ("resets", "#reset-cells"),
                                ("power-domains", "#power-domain-cells"), ("phys", "#phy-cells"),
                                ("interconnects", "#interconnect-cells"),
                                ("interrupts-extended", "#interrupt-cells")):
            raw = node["props"].get(prop)
            if not raw:
                continue
            i = 0
            while i + 4 <= len(raw):
                (ph,) = struct.unpack_from(">I", raw, i)
                tgt = by_phandle.get(ph)
                if tgt is not None:
                    out.append(tgt)
                i += 4
                cells = _u32(tgt["props"].get(cells_key, b"")) if tgt is not None else 0
                i += 4 * (cells if cells is not None else 0)
        for prop in ("usb-phy", "extcon"):
            raw = node["props"].get(prop)
            if raw:
                for i in range(0, len(raw) - 3, 4):
                    tgt = by_phandle.get(struct.unpack_from(">I", raw, i)[0])
                    if tgt is not None:
                        out.append(tgt)
        for key, raw in node["props"].items():
            if key.startswith("pinctrl-") and key != "pinctrl-names" and len(raw) >= 4:
                tgt = by_phandle.get(struct.unpack_from(">I", raw, 0)[0])
                if tgt is not None:
                    out.append(tgt)
            if key.endswith("-supply") and len(raw) >= 4:
                tgt = by_phandle.get(struct.unpack_from(">I", raw, 0)[0])
                if tgt is not None:
                    out.append(tgt)
        return out

    roots = [n for n in nodes if any(c in USB_ROOT_COMPATIBLES for c in _compatible(n))]
    if not roots:
        raise ExtractError("DTB has no USB controller node (compatible " +
                           " / ".join(USB_ROOT_COMPATIBLES) + ")")
    roots += [n for n in nodes if any(c in BASE_COMPATIBLES for c in _compatible(n))]
    roots += [n for n in nodes if any(c in DIAGNOSTIC_COMPATIBLES for c in _compatible(n))]

    seen: dict[str, dict] = {}
    providers: set[str] = set()
    queue = list(roots)
    while queue:
        node = queue.pop(0)
        if node["path"] in seen:
            continue
        seen[node["path"]] = node
        parent = node
        while parent is not None:
            for compat in _compatible(parent):
                providers.add(compat)
            parent = parent["parent"]
        queue.extend(refs(node))
    # removable nodes are matched by compatible; keep paths sorted for deterministic metadata
    return providers, sorted(seen), sorted({c for n in roots for c in _compatible(n)
                                           if (c in USB_ROOT_COMPATIBLES or c in BASE_COMPATIBLES
                                               or c in DIAGNOSTIC_COMPATIBLES)})


# ---------------------------------------------------------------------------------------------
# module selection
# ---------------------------------------------------------------------------------------------
def module_modinfo(data: bytes) -> dict:
    """Minimal .modinfo parsing: of: aliases and depends=."""
    info = {"aliases": [], "depends": ""}
    for match in re.finditer(rb"(alias|depends)=([^\x00]+)\x00", data):
        key, value = match.group(1).decode(), match.group(2).decode("utf-8", "replace")
        if key == "alias":
            if value.startswith("of:"):
                info["aliases"].append(value)
        elif key == "depends":
            info["depends"] = value
    return info


def module_compat_map(modules: dict[str, bytes]) -> dict[str, set[str]]:
    """compatible string -> {module names} from MODULE_DEVICE_TABLE(of, ...) aliases."""
    mapping: dict[str, set[str]] = {}
    for name, data in modules.items():
        for alias in module_modinfo(data)["aliases"]:
            # alias shape: of:N<name>T<type>C<compatible> (sometimes a trailing C* variant)
            m = re.match(r"of:N[^T]*T[^C]*C(.+)$", alias)
            if not m:
                continue
            compat = m.group(1)
            if compat.endswith("C*"):
                compat = compat[:-2]
            mapping.setdefault(compat, set()).add(name)
    for compat, names in COMPAT_MODULE_OVERRIDES.items():
        mapping.setdefault(compat, set()).update(names)
    return mapping


def parse_modules_softdep(data: bytes) -> dict[str, list[str]]:
    """Parse stock lib/modules/modules.softdep: module -> names required before it ("pre:")."""
    out: dict[str, list[str]] = {}
    for line in data.decode("utf-8", "replace").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line.startswith("softdep "):
            continue
        tokens = line.split()
        if len(tokens) < 4:
            continue
        name, mode = tokens[1], None
        for tok in tokens[2:]:
            if tok == "pre:":
                mode = "pre"
            elif tok == "post:":
                mode = None
            elif mode == "pre":
                out.setdefault(name, []).append(tok)
    return out


def resolve_module_token(token: str, modules: dict[str, bytes]) -> str | None:
    """Map a softdep token (module name uses _ or -) to an actual .ko stem in the ramdisk."""
    for cand in (token, token.replace("_", "-"), token.replace("-", "_")):
        if cand in modules:
            return cand
    return None


def build_module_softpre(modules: dict[str, bytes],
                         softdep_blob: bytes | None) -> dict[str, list[str]]:
    """Resolved hard ordering edges from MODULE_SOFTDEP pre: entries present in the ramdisk.

    Stock modules.dep only lists symbol dependencies, so provider drivers loaded via softdep
    (smem -> qcom_hwspinlock, dwc3-msm -> phy-generic, pinctrl-msm -> qcom-pdc, ...) must be
    inserted explicitly before their consumers; missing tokens (not shipped in this vendor
    ramdisk, e.g. phy-msm-snps-hs) are ignored."""
    raw = parse_modules_softdep(softdep_blob) if softdep_blob else {}
    entries: dict[str, list[str]] = {}
    for raw_name, tokens in raw.items():
        name = resolve_module_token(raw_name, modules)
        if name is None:
            continue
        entries.setdefault(name, []).extend(tokens)
    for name, data in modules.items():
        if name in entries:
            continue
        for match in re.finditer(rb"softdep=([^\x00]+)\x00", data):
            value = match.group(1).decode("utf-8", "replace")
            tokens = []
            mode = None
            for tok in value.split():
                if tok == "pre:":
                    mode = "pre"
                elif tok == "post:":
                    mode = None
                elif mode == "pre":
                    tokens.append(tok)
            if tokens:
                entries.setdefault(name, []).extend(tokens)
    resolved: dict[str, list[str]] = {}
    for name, tokens in entries.items():
        deps: list[str] = []
        for tok in tokens:
            dep = resolve_module_token(tok, modules)
            if dep is not None and dep not in deps:
                deps.append(dep)
        if deps:
            resolved[name] = deps
    return resolved


def dt_module_ordering(dtb: bytes, modules: dict[str, bytes]) -> dict[str, list[str]]:
    """Extra pre-load edges from DT suppliers (hwlocks, depends-on-supply) between modules."""
    nodes = parse_fdt_nodes(dtb)
    by_phandle: dict[int, dict] = {}
    for node in nodes:
        ph = _u32(node["props"].get("phandle", b""))
        if ph is not None:
            by_phandle[ph] = node
    compat_to_mod = module_compat_map(modules)

    def modules_for(node: dict) -> list[str]:
        out: list[str] = []
        for compat in _compatible(node):
            for mod in sorted(compat_to_mod.get(compat, ())):
                if mod in modules and mod not in out:
                    out.append(mod)
        return out

    edges: dict[str, list[str]] = {}
    for node in nodes:
        consumers = modules_for(node)
        if not consumers:
            continue
        for prop, cells_key in (("depends-on-supply", None), ("hwlocks", "#hwlock-cells")):
            raw = node["props"].get(prop)
            if not raw:
                continue
            i = 0
            while i + 4 <= len(raw):
                tgt = by_phandle.get(struct.unpack_from(">I", raw, i)[0])
                i += 4
                if tgt is None:
                    continue
                if cells_key is None:
                    cells = 0
                else:
                    cells = _u32(tgt["props"].get(cells_key, b"")) or 0
                    i += 4 * cells
                for consumer in consumers:
                    for provider in modules_for(tgt):
                        if provider == consumer:
                            continue
                        lst = edges.setdefault(consumer, [])
                        if provider not in lst:
                            lst.append(provider)
    return edges


def merge_pre_edges(*maps: dict[str, list[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for mapping in maps:
        for name, deps in mapping.items():
            lst = out.setdefault(name, [])
            for dep in deps:
                if dep not in lst:
                    lst.append(dep)
    return out


def parse_modules_dep(data: bytes) -> dict[str, list[str]]:
    deps: dict[str, list[str]] = {}
    for line in data.decode("utf-8", "replace").splitlines():
        if ":" not in line:
            continue
        left, right = line.split(":", 1)
        name = left.strip().rsplit("/", 1)[-1]
        if not name.endswith(".ko"):
            continue
        deps[name[:-3]] = [p.strip().rsplit("/", 1)[-1][:-3] for p in right.split() if p.strip()]
    return deps


def topo_order(selected: set[str], deps: dict[str, list[str]],
               softpre: dict[str, list[str]] | None = None) -> list[str]:
    """Dependencies first (hard modules.dep deps and softdep pre: edges); deterministic."""
    order: list[str] = []
    state: dict[str, int] = {}

    def visit(name: str) -> None:
        if state.get(name):
            return
        state[name] = 1
        for dep in deps.get(name, []):
            if dep in selected:
                visit(dep)
        for dep in (softpre or {}).get(name, []):
            if dep in selected:
                visit(dep)
        state[name] = 2
        order.append(name)

    for name in sorted(selected):
        visit(name)
    return order


def prioritize_diagnostics(order: list[str]) -> list[str]:
    """Load the pstore bridge first so kernel probe output of later modules is captured too."""
    front = [n for n in DIAGNOSTIC_MODULES if n in order]
    return front + [n for n in order if n not in front]


def select_modules(modules: dict[str, bytes], deps: dict[str, list[str]],
                   providers: set[str], *, all_modules: bool,
                   softpre: dict[str, list[str]] | None = None) -> tuple[list[str], set[str]]:
    softpre = softpre or {}
    if all_modules:
        return prioritize_diagnostics(topo_order(set(modules), deps, softpre)), set()
    compatible_to_modules = module_compat_map(modules)
    seeds: set[str] = set()
    for compat in sorted(providers):
        for mod in compatible_to_modules.get(compat, ()):  # exact alias / override match
            if mod in modules:
                seeds.add(mod)
    if not seeds:
        raise ExtractError("no vendor module matches any USB provider compatible")
    selected: set[str] = set()
    queue = list(seeds)
    while queue:
        name = queue.pop()
        if name in selected:
            continue
        if name not in modules:
            raise ExtractError(f"modules.dep closure needs {name}.ko which is missing from the vendor ramdisk")
        selected.add(name)
        queue.extend(d for d in deps.get(name, []) if d not in selected)
        queue.extend(d for d in softpre.get(name, []) if d not in selected)
    missing_deps = sorted({d for n in selected for d in deps.get(n, []) if d not in selected})
    if missing_deps:
        raise ExtractError(f"modules.dep closure unresolved: {missing_deps}")
    return prioritize_diagnostics(topo_order(selected, deps, softpre)), seeds


# ---------------------------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------------------------
def guard_out(out: Path) -> Path:
    resolved = out.resolve()
    repo = REPO_ROOT.resolve()
    out_root = (repo / "out").resolve()
    if resolved == repo or resolved == Path(resolved.anchor):
        raise ExtractError(f"refusing --out {out}")
    if repo in resolved.parents and resolved != out_root and out_root not in resolved.parents:
        raise ExtractError(
            f"refusing --out {out}: extracted stock .ko files may only go under {out_root} or outside the "
            "repository (they must never be committed)")
    return resolved


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_outputs(out: Path, modules: dict[str, bytes], order: list[str], meta_base: dict) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    for item in out.iterdir():
        if item.is_file() and (item.suffix == ".ko" or item.name in OUTPUT_FILES):
            item.unlink()
    for name in order:
        (out / f"{name}.ko").write_bytes(modules[name])
    load_lines = ["# foxshuo TB378FC vendor modules: dependencies first (generated by ci/extract-vendor-modules.py)"]
    load_lines += [f"{name}.ko" for name in order]
    (out / "modules.load").write_text("\n".join(load_lines) + "\n", encoding="utf-8")

    module_entries = [{"name": f"{name}.ko", "bytes": len(modules[name]),
                       "sha256": sha256_bytes(modules[name])} for name in order]
    meta = dict(meta_base)
    meta.update({
        "schema": 1,
        "module_count": len(order),
        "total_bytes": sum(len(modules[n]) for n in order),
        "modules": module_entries,
    })
    (out / "MODULES.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    sums = []
    for name in sorted([f"{n}.ko" for n in order] + ["modules.load", "MODULES.json"]):
        sums.append(f"{sha256_bytes((out / name).read_bytes())}  {name}")
    (out / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return meta


def make_archive(archive: Path, out: Path, names: list[str]) -> tuple[str, int]:
    zstd = shutil.which("zstd")
    if not zstd:
        raise ExtractError("zstd CLI not found (install zstd or pass --no-archive)")
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="foxshuo_modules_tar_") as tmp:
        tar_path = Path(tmp) / "modules.tar"
        with tarfile.open(tar_path, "w", format=tarfile.GNU_FORMAT) as tf:
            for name in sorted(names):
                data = (out / name).read_bytes()
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                ti.mtime = 0
                ti.mode = 0o644
                ti.uid = ti.gid = 0
                ti.uname = ti.gname = ""
                tf.addfile(ti, io.BytesIO(data))
        if archive.exists():
            archive.unlink()
        proc = subprocess.run([zstd, "-19", "-T0", "-q", "-f", "-o", str(archive), str(tar_path)],
                              capture_output=True, text=True)
        if proc.returncode != 0 or not archive.is_file():
            raise ExtractError(f"zstd failed: {proc.stderr.strip()}")
    digest = sha256_bytes(archive.read_bytes())
    (archive.parent / (archive.name + ".sha256")).write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8")
    return digest, archive.stat().st_size


def run(args) -> dict:
    vendor_boot = Path(args.vendor_boot)
    if not vendor_boot.is_file():
        raise ExtractError(f"--vendor-boot file not found: {vendor_boot}")
    data = vendor_boot.read_bytes()
    try:
        vb = boot_v2.parse_vendor_boot(data)
    except boot_v2.BootV2Error as exc:
        raise ExtractError(str(exc)) from None
    dtb, dtb_info = boot_v2.extract_dtb_from_vendor_boot(data)
    ramdisk_cpio = decompress_vendor_ramdisk(vb["vendor_ramdisk"])
    entries = parse_cpio_newc(ramdisk_cpio)
    modules: dict[str, bytes] = {}
    for path, blob in entries.items():
        if path.startswith("lib/modules/") and path.endswith(".ko"):
            modules[path.rsplit("/", 1)[-1][:-3]] = blob
    if not modules:
        raise ExtractError("no lib/modules/*.ko found in the vendor ramdisk")
    dep_blob = entries.get("lib/modules/modules.dep")
    if dep_blob is None and not args.all:
        raise ExtractError("vendor ramdisk has no lib/modules/modules.dep (needed for the dependency closure)")
    deps = parse_modules_dep(dep_blob) if dep_blob is not None else {}
    softpre = merge_pre_edges(
        build_module_softpre(modules, entries.get("lib/modules/modules.softdep")),
        dt_module_ordering(dtb, modules))

    if args.all:
        order, seeds = select_modules(modules, deps, set(), all_modules=True, softpre=softpre)
        mode = "all"
        providers: list[str] = []
        nodes: list[str] = []
    else:
        providers_set, nodes, roots = usb_provider_graph(dtb)
        order, seeds = select_modules(modules, deps, providers_set, all_modules=False,
                                      softpre=softpre)
        mode = "usb-minimal"
        providers = sorted(providers_set)

    out = guard_out(Path(args.out) if args.out else REPO_ROOT / "out" / "vendor-modules")
    meta_base = {
        "mode": mode,
        "source": vendor_boot.name,
        "vendor_boot_sha256": sha256_bytes(data),
        "dtb": {
            "sha256": dtb_info["sha256"],
            "model": dtb_info["selected_model"],
            "selected_index": dtb_info["selected_index"],
            "dtb_count": dtb_info["dtb_count"],
        },
        "closure": ("all lib/modules/*.ko from the vendor ramdisk (softdep pre: ordering)"
                    if args.all else
                    "DTB USB provider graph (incl. hwlocks / PMIC-glink supplier) + stock "
                    "modules.dep + softdep pre: closure + qcom_dynamic_ramoops pstore bridge"),
        "seed_modules": sorted(seeds),
        "diagnostic_modules": [n for n in DIAGNOSTIC_MODULES if n in order],
        "ordering_pre": {n: [d for d in softpre.get(n, []) if d in set(order)]
                         for n in order if any(d in set(order) for d in softpre.get(n, []))},
        "provider_compatibles": providers,
        "graph_nodes": nodes,
    }
    meta = write_outputs(out, modules, order, meta_base)

    names = sorted([f"{n}.ko" for n in order] + list(OUTPUT_FILES))
    result = dict(out=str(out), mode=mode, module_count=len(order), total_bytes=meta["total_bytes"],
                  archive=None, archive_bytes=0, archive_sha256=None, seeds=sorted(seeds))
    if not args.no_archive:
        archive = Path(args.archive) if args.archive else REPO_ROOT / "out" / "tb378fc-vendor-modules.tar.zst"
        digest, size = make_archive(archive, out, names)
        result.update(archive=str(archive), archive_bytes=size, archive_sha256=digest)
    return result


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--vendor-boot", help="stock vendor_boot_b.img (TB378FC DTB + vendor .ko ramdisk)")
    p.add_argument("--out", help="output directory (default out/vendor-modules; never inside the repo "
                   "outside out/)")
    p.add_argument("--all", action="store_true",
                   help="ship all vendor modules (fallback if the minimal USB set still gives no UDC)")
    p.add_argument("--archive", help=".tar.zst output path (default out/tb378fc-vendor-modules.tar.zst)")
    p.add_argument("--no-archive", action="store_true", help="write only the extracted directory")
    return p


def main(argv=None) -> int:
    args = make_parser().parse_args(argv)
    if not args.vendor_boot:
        print("error: --vendor-boot is required", file=sys.stderr)
        return 2
    try:
        result = run(args)
    except ExtractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    print(f"\nwrote {result['module_count']} modules ({result['total_bytes']} B) to {result['out']}")
    if result["archive"]:
        print(f"archive: {result['archive']} ({result['archive_bytes']} B, sha256={result['archive_sha256']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
