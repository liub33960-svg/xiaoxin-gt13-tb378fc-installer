#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Package the public TB378FC prebuilt archives, manifest and SHA256SUMS (pure Python + zstd CLI).

Sub-commands
------------
package           --stage DIR --dist DIR [--version V] [--commit SHA]
append-installer  --dist DIR --installer path/installer.img
selfcheck         --dist DIR

Stage layout (input of `package`):
    STAGE/kernel/kernel.macho
    STAGE/kexts/native-kexts/<Name> + <Name>.json   (kext count is auto-detected, never hardcoded)
    STAGE/userland/...                               (TurnipMetal, foxshuoControl/Camera, osk, dsp, rotate, host-tools)
    STAGE/boot/                                      (shim, dtb, stage0_bento, menu frames, avbtool.py, test AVB key)

Outputs (dist): zhiyu-prebuilt-{kernel,kexts,userland,boot}.tar.zst, prebuilt-manifest.json,
PREBUILT-SHA256SUMS.  Every archive is checked by compliance_check before the command succeeds.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import compliance_check  # noqa: E402

SCHEMA = 1
DEFAULT_EPOCH = 1794009600  # 2026-11-07T00:00:00Z — fixed mtime like the upstream build
DEFAULT_VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"
DEFAULT_TARGET_BUILD = "26C91"

PACKAGES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # key, archive file, required relative paths inside the stage subdirectory
    ("kernel", "zhiyu-prebuilt-kernel.tar.zst", ("kernel.macho",)),
    ("kexts", "zhiyu-prebuilt-kexts.tar.zst", ("native-kexts",)),
    ("userland", "zhiyu-prebuilt-userland.tar.zst", ()),
    ("boot", "zhiyu-prebuilt-boot.tar.zst", (
        "stage0_bento_zhiyu.bin", "zhiyu-xnu-shim.bin", "zhiyu.hw.dtb", "avbtool.py",
        "avb_testkey_rsa4096.pem", "menu_macos.rgb565", "menu_android.rgb565")),
)

BOOT_FILES_OPTIONAL = ("zhiyu.hw.dtb",)


class PackageError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _zstd() -> str:
    exe = os.environ.get("ZSTD") or shutil.which("zstd")
    if not exe:
        raise PackageError("zstd CLI not found on PATH (required for .tar.zst archives)")
    return exe


def _tarinfo(rel: str, st: os.stat_result, mtime: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(rel)
    info.size = st.st_size
    info.mtime = mtime
    info.mode = 0o755 if (st.st_mode & 0o111) else 0o644
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def make_tar_zst(src_dir: Path, archive: Path, *, mtime: int = DEFAULT_EPOCH) -> None:
    """Deterministic tar.zst of SRC_DIR's contents (sorted, fixed mtime/owner/mode, no xattrs)."""
    src_dir = Path(src_dir)
    if not src_dir.is_dir():
        raise PackageError(f"missing stage directory: {src_dir}")
    files: list[tuple[str, Path]] = []
    dirs: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames.sort()
        rel_dir = Path(dirpath).relative_to(src_dir)
        if str(rel_dir) != ".":
            dirs.add(rel_dir.as_posix())
        for fn in sorted(filenames):
            if fn == ".DS_Store":
                continue
            p = Path(dirpath) / fn
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(src_dir).as_posix()
            files.append((rel, p))
            parent = Path(rel).parent
            while str(parent) not in (".", ""):
                dirs.add(parent.as_posix())
                parent = parent.parent
    zstd = _zstd()
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="foxshuo_pkg_") as td:
        tar_path = Path(td) / "payload.tar"
        with tarfile.open(tar_path, "w", format=tarfile.GNU_FORMAT) as tf:
            for d in sorted(dirs):
                ti = tarfile.TarInfo(d)
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755
                ti.mtime = mtime
                ti.uid = ti.gid = 0
                ti.uname = ti.gname = ""
                tf.addfile(ti)
            for rel, p in sorted(files):
                st = p.stat()
                with open(p, "rb") as fh:
                    tf.addfile(_tarinfo(rel, st, mtime), fh)
        with open(tar_path, "rb") as src, open(archive, "wb") as dst:
            proc = subprocess.run([zstd, "-T0", "-19", "-q", "--no-progress", "-c"], stdin=src,
                                  stdout=dst, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise PackageError(f"zstd failed: {proc.stderr.decode('utf-8', 'replace')}")


def discover_kexts(stage_kexts: Path) -> dict:
    """Count kexts from the build products (json descriptor + matching object), never hardcoded.

    Accepts both layouts:
      * flat file modules  native-kexts/<Name> | <Name>.o | <Name>.kext beside <Name>.json
      * upstream voiddel   native-kexts/<Name>/*.o beside native-kexts/<Name>.json, plus
                           persistent-kexts/NativeUfs/*.o beside persistent-kexts/NativeUfs.json
                           (written by tools/build _driver_artifacts(..., persistent=True))
    """
    stage_kexts = Path(stage_kexts)
    roots: list[Path] = []
    nk = stage_kexts / "native-kexts"
    if nk.is_dir():
        roots.append(nk)
    elif stage_kexts.is_dir() and any(stage_kexts.glob("*.json")):
        roots.append(stage_kexts)
    else:
        raise PackageError(f"kexts stage has no native-kexts directory: {stage_kexts}")
    pers = stage_kexts / "persistent-kexts"
    if pers.is_dir():
        roots.append(pers)
    pairs: set[str] = set()
    unlinked: set[str] = set()
    for root in roots:
        for js in sorted(root.glob("*.json")):
            stem = js.stem
            module_dir = root / stem
            has_object = any((root / cand).is_file() for cand in (stem, stem + ".o", stem + ".kext")) or (
                module_dir.is_dir() and any(module_dir.rglob("*.o")))
            if has_object:
                pairs.add(stem)
            else:
                unlinked.add(stem)
    unlinked -= pairs
    if not pairs:
        raise PackageError(f"no kext objects found under {roots[0]}")
    names = sorted(pairs)
    return dict(count=len(names), names=names, descriptors=len(names) + len(unlinked),
                unlinked_json=sorted(unlinked))


def _check_stage(stage: Path) -> None:
    for key, _archive, required in PACKAGES:
        d = stage / key
        if not d.is_dir():
            raise PackageError(f"stage is missing the {key}/ directory ({d})")
        for rel in required:
            if rel in BOOT_FILES_OPTIONAL and key == "boot":
                continue
            if not (d / rel).exists():
                raise PackageError(f"stage/{key}/ is missing required entry {rel!r}")


def package(stage: Path, dist: Path, *, version: str | None = None, commit: str | None = None,
            macos_build: str = DEFAULT_TARGET_BUILD, mtime: int = DEFAULT_EPOCH,
            forbidden_text: tuple[bytes, ...] = ()) -> dict:
    """Build the four archives + manifest + PREBUILT-SHA256SUMS under DIST and run the compliance gate."""
    stage, dist = Path(stage), Path(dist)
    _check_stage(stage)
    dist.mkdir(parents=True, exist_ok=True)
    if version is None:
        version = (DEFAULT_VERSION_FILE.read_text(encoding="utf-8").strip()
                   if DEFAULT_VERSION_FILE.is_file() else "0.0.0-dev")
    kext_info = discover_kexts(stage / "kexts")
    packages: dict[str, dict] = {}
    for key, archive_name, _required in PACKAGES:
        archive = dist / archive_name
        make_tar_zst(stage / key, archive, mtime=mtime)
        packages[key] = dict(file=archive_name, bytes=archive.stat().st_size, sha256=sha256_file(archive))
    manifest = dict(
        schema=SCHEMA,
        name="zhiyu-macos",
        target="TB378FC",
        macos_build=macos_build,
        version=version,
        commit=commit,
        source_date_epoch=mtime,
        kext_count=kext_info["count"],
        kext_names=kext_info["names"],
        kext_descriptors=kext_info["descriptors"],
        kext_unlinked_json=kext_info["unlinked_json"],
        packages=packages,
    )
    manifest_path = dist / "prebuilt-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    sums_path = dist / "PREBUILT-SHA256SUMS"
    lines = [f"{packages[k]['sha256']}  {packages[k]['file']}"
             for k, _a, _r in PACKAGES]
    lines.append(f"{sha256_file(manifest_path)}  {manifest_path.name}")
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = selfcheck(dist, forbidden_text=forbidden_text)
    if not report["ok"]:
        raise PackageError("compliance gate FAILED:\n" + compliance_check.summarize(report["compliance"]))
    return manifest


def parse_sums(sums_path: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in Path(sums_path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64 or any(c not in "0123456789abcdef" for c in parts[0].lower()):
            raise PackageError(f"malformed line in {sums_path}: {line!r}")
        out.append((parts[0].lower(), parts[1].lstrip("*").strip()))
    return out


def selfcheck(dist: Path, *, forbidden_text: tuple[bytes, ...] = ()) -> dict:
    """Verify PREBUILT-SHA256SUMS <-> files <-> manifest, then run the compliance gate on archives."""
    dist = Path(dist)
    problems: list[str] = []
    sums_path = dist / "PREBUILT-SHA256SUMS"
    manifest_path = dist / "prebuilt-manifest.json"
    if not sums_path.is_file():
        return dict(ok=False, problems=["missing PREBUILT-SHA256SUMS"],
                    compliance=dict(ok=False, results=[], violations=[]))
    entries = parse_sums(sums_path)
    listed = {name: digest for digest, name in entries}
    for name, digest in listed.items():
        p = dist / name
        if not p.is_file():
            problems.append(f"listed in SUMS but missing: {name}")
        elif sha256_file(p) != digest:
            problems.append(f"sha256 mismatch: {name}")
    archives = [a for _k, a, _r in PACKAGES]
    for a in archives + ["prebuilt-manifest.json"]:
        if a not in listed:
            problems.append(f"not listed in PREBUILT-SHA256SUMS: {a}")
    manifest = None
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for key, archive in zip((k for k, _a, _r in PACKAGES), archives):
            info = manifest.get("packages", {}).get(key)
            if not info:
                problems.append(f"manifest has no package {key!r}")
                continue
            if info.get("file") != archive:
                problems.append(f"manifest file name mismatch for {key}")
            if archive in listed and listed[archive] != info.get("sha256"):
                problems.append(f"manifest sha256 disagrees with SUMS for {key}")
            if (dist / archive).is_file() and (dist / archive).stat().st_size != info.get("bytes"):
                problems.append(f"manifest byte size disagrees with file for {key}")
        if not isinstance(manifest.get("kext_count"), int) or manifest.get("kext_count", 0) <= 0:
            problems.append("manifest kext_count must be a positive integer")
        if manifest.get("kext_count") != len(manifest.get("kext_names", [])):
            problems.append("manifest kext_count does not match kext_names")
    else:
        problems.append("missing prebuilt-manifest.json")
    results = []
    violations = []
    for a in archives:
        target = dist / a
        if not target.is_file():
            continue
        try:
            res = compliance_check.scan_path(target, forbidden_text=forbidden_text)
        except Exception as exc:  # noqa: BLE001 — unreadable/corrupt archive is a gate failure, not a crash
            res = dict(ok=False, files=0, bytes=0,
                       violations=[compliance_check.Violation("UNREADABLE", a, str(exc))])
        res["path"] = str(target)
        results.append(res)
        violations.extend(res["violations"])
    comp = dict(ok=bool(results) and all(r["ok"] for r in results), results=results, violations=violations)
    ok = not problems and comp["ok"]
    return dict(ok=ok, problems=problems, manifest=manifest, compliance=comp)


def append_installer(dist: Path, installer: Path) -> None:
    """Append installer.img to PREBUILT-SHA256SUMS (after it was built with the embedded SUMS)."""
    installer = Path(installer)
    if not installer.is_file():
        raise PackageError(f"installer image not found: {installer}")
    sums_path = Path(dist) / "PREBUILT-SHA256SUMS"
    entries = parse_sums(sums_path)
    entries = [(d, n) for d, n in entries if n != "installer.img"]
    entries.append((sha256_file(installer), "installer.img"))
    sums_path.write_text("\n".join(f"{d}  {n}" for d, n in entries) + "\n", encoding="utf-8")


def embed_sums_text(dist: Path) -> str:
    """The exact bytes of PREBUILT-SHA256SUMS (without installer.img line) to embed in installer.img."""
    entries = [(d, n) for d, n in parse_sums(Path(dist) / "PREBUILT-SHA256SUMS") if n != "installer.img"]
    return "\n".join(f"{d}  {n}" for d, n in entries) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("package")
    p.add_argument("--stage", type=Path, required=True)
    p.add_argument("--dist", type=Path, required=True)
    p.add_argument("--version")
    p.add_argument("--commit")
    p.add_argument("--macos-build", default=DEFAULT_TARGET_BUILD)
    p.add_argument("--epoch", type=int, default=DEFAULT_EPOCH)
    p.add_argument("--forbid", action="append", default=[])
    p = sub.add_parser("append-installer")
    p.add_argument("--dist", type=Path, required=True)
    p.add_argument("--installer", type=Path, required=True)
    p = sub.add_parser("selfcheck")
    p.add_argument("--dist", type=Path, required=True)
    p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "package":
            manifest = package(args.stage, args.dist, version=args.version, commit=args.commit,
                               macos_build=args.macos_build, mtime=args.epoch,
                               forbidden_text=tuple(s.encode() for s in args.forbid if s))
            print(f"packaged {args.dist}: version={manifest['version']} kext_count={manifest['kext_count']} "
                  f"packages={len(manifest['packages'])}")
            for key, info in manifest["packages"].items():
                print(f"  {key:8} {info['bytes']:>10} B  {info['sha256']}  {info['file']}")
            return 0
        if args.cmd == "append-installer":
            append_installer(args.dist, args.installer)
            print("appended installer.img to PREBUILT-SHA256SUMS")
            return 0
        report = selfcheck(args.dist)
        if args.json:
            print(json.dumps(dict(ok=report["ok"], problems=report["problems"],
                                  compliance_ok=report["compliance"]["ok"]), indent=2))
        else:
            print("selfcheck:", "PASS" if report["ok"] else "FAIL")
            for prob in report["problems"]:
                print("  problem:", prob)
            print(compliance_check.summarize(report["compliance"]))
        return 0 if report["ok"] else 1
    except (PackageError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
