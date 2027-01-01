#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host-side helper tools (apfsprogs, lzfse, lz4): pinned lock reader, manifest writer, verifier.

`ci/build-host-tools.sh` compiles the open-source tools into `out/host-tools/<platform>/` and calls
`manifest` to write `manifest.json` next to them.  `prebuilt.yml` merges the three platform
artifacts and calls `verify` before `ci/build-prebuilt.sh` copies them into the userland package
(archive path `host-tools/<platform>/...`).

Sub-commands
------------
get LOCK SECTION KEY             print a pinned value (git / commit / tag / schema)
patches LOCK SECTION             print the pinned patch paths, one per line
identity LOCK SECTION REPO_ROOT  sha256 identity over the pinned commit + patch file contents
manifest STAGE --platform P      validate STAGE, write STAGE/manifest.json
verify ROOT [--platforms P ...]  verify ROOT/<platform>/{manifest.json,files} (default: all platforms)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tomllib
from pathlib import Path

SCHEMA = 1
PLATFORMS = ("linux-x86_64", "darwin-arm64", "darwin-x86_64")

# apfsprogs (mkapfs/apfsck) needs glibc's <linux/types.h>/<linux/fs.h>; it is built on the ubuntu
# runner for linux-x86_64 only.  macOS runners build lzfse + lz4 for both architectures.
EXPECTED_KINDS: dict[str, dict[str, str]] = {
    "linux-x86_64": {
        "mkapfs": "elf-x86_64", "apfsck": "elf-x86_64", "lzfse": "elf-x86_64", "lz4": "elf-x86_64",
        "liblzfse.a": "ar-archive", "lzfse.h": "lzfse-header",
    },
    "darwin-arm64": {
        "lzfse": "macho-arm64", "lz4": "macho-arm64",
        "liblzfse.a": "ar-archive", "lzfse.h": "lzfse-header",
    },
    "darwin-x86_64": {
        "lzfse": "macho-x86_64", "lz4": "macho-x86_64",
        "liblzfse.a": "ar-archive", "lzfse.h": "lzfse-header",
    },
}
REQUIRED: dict[str, tuple[str, ...]] = {p: tuple(v) for p, v in EXPECTED_KINDS.items()}
PINS_BY_PLATFORM: dict[str, tuple[str, ...]] = {
    "linux-x86_64": ("apfsprogs", "lzfse", "lz4"),
    "darwin-arm64": ("lzfse", "lz4"),
    "darwin-x86_64": ("lzfse", "lz4"),
}


class HostToolsError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_lock(lock: Path) -> dict:
    lock = Path(lock)
    if not lock.is_file():
        raise HostToolsError(f"missing pin file: {lock}")
    try:
        return tomllib.loads(lock.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise HostToolsError(f"unreadable pin file {lock}: {exc}") from exc


def lock_section(data: dict, section: str) -> dict:
    entry = data.get(section)
    if not isinstance(entry, dict):
        raise HostToolsError(f"pin file has no [{section}] table (known: {', '.join(k for k, v in data.items() if isinstance(v, dict))})")
    return entry


def lock_value(lock: Path, section: str, key: str) -> str:
    entry = lock_section(load_lock(lock), section)
    if key not in entry:
        raise HostToolsError(f"[{section}] has no {key!r}")
    value = entry[key]
    if isinstance(value, list):
        raise HostToolsError(f"[{section}].{key} is a list; use the `patches` sub-command")
    return str(value)


def lock_patches(lock: Path, section: str) -> list[str]:
    entry = lock_section(load_lock(lock), section)
    value = entry.get("patches", [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HostToolsError(f"[{section}].patches must be a list of paths")
    return list(value)


def lock_identity(lock: Path, section: str, repo_root: Path) -> str:
    """Same identity scheme as upstream apfs_vm.Tools._pin_identity: commit + patch digests."""
    entry = lock_section(load_lock(lock), section)
    commit = entry.get("commit")
    if not isinstance(commit, str) or len(commit) != 40:
        raise HostToolsError(f"[{section}].commit must be a 40-hex commit")
    h = hashlib.sha256()
    h.update(commit.encode("ascii") + b"\n")
    for rel in lock_patches(lock, section):
        p = Path(repo_root) / rel
        if not p.is_file():
            raise HostToolsError(f"[{section}] patch missing under {repo_root}: {rel}")
        h.update(rel.encode("utf-8") + b"\n")
        h.update(sha256_file(p).encode("ascii") + b"\n")
    return h.hexdigest()


def detect_kind(path: Path) -> str:
    data = Path(path).read_bytes()
    if len(data) >= 20 and data[:4] == b"\x7fELF" and data[4] == 2 and data[5] == 1:
        machine = int.from_bytes(data[18:20], "little")
        return {0x3E: "elf-x86_64", 0xB7: "elf-aarch64"}.get(machine, f"elf-machine-{machine:#x}")
    if len(data) >= 8 and data[:4] == b"\xcf\xfa\xed\xfe":
        cpu = int.from_bytes(data[4:8], "little")
        return {0x0100000C: "macho-arm64", 0x01000007: "macho-x86_64"}.get(cpu, f"macho-cpu-{cpu:#x}")
    if data[:8] == b"!<arch>\n":
        return "ar-archive"
    if b"lzfse_decode_buffer" in data:
        return "lzfse-header"
    return "data"


def build_manifest(stage: Path, platform: str, *, repo_root: Path) -> dict:
    if platform not in REQUIRED:
        raise HostToolsError(f"unknown platform {platform!r}; expected one of {', '.join(PLATFORMS)}")
    stage = Path(stage)
    missing = [name for name in REQUIRED[platform] if not (stage / name).is_file()]
    if missing:
        raise HostToolsError(f"{platform}: required host tool(s) missing in {stage}: {', '.join(missing)}")
    files: dict[str, dict] = {}
    for name in sorted(REQUIRED[platform]):
        p = stage / name
        kind = detect_kind(p)
        want = EXPECTED_KINDS[platform][name]
        if kind != want:
            raise HostToolsError(f"{platform}/{name}: expected {want}, got {kind}")
        files[name] = {"sha256": sha256_file(p), "bytes": p.stat().st_size, "kind": kind}
    lock = Path(repo_root) / "pins" / "host-tools.lock.toml"
    data = load_lock(lock)
    pins: dict[str, dict] = {}
    for section in PINS_BY_PLATFORM[platform]:
        entry = lock_section(data, section)
        rec = {k: entry[k] for k in ("git", "commit", "tag") if k in entry}
        if entry.get("patches"):
            rec["patches"] = [{"path": rel, "sha256": sha256_file(Path(repo_root) / rel)}
                              for rel in lock_patches(lock, section)]
        pins[section] = rec
    manifest = {"schema": SCHEMA, "platform": platform, "files": files, "pins": pins}
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def verify_platform(pdir: Path, platform: str) -> tuple[dict | None, list[str]]:
    pdir = Path(pdir)
    problems: list[str] = []
    if not pdir.is_dir():
        return None, [f"{platform}: platform directory missing ({pdir})"]
    manifest_path = pdir / "manifest.json"
    if not manifest_path.is_file():
        return None, [f"{platform}: manifest.json missing ({manifest_path})"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, [f"{platform}: unreadable manifest.json: {exc}"]
    if manifest.get("schema") != SCHEMA:
        problems.append(f"{platform}: manifest schema {manifest.get('schema')!r} != {SCHEMA}")
    if manifest.get("platform") != platform:
        problems.append(f"{platform}: manifest platform is {manifest.get('platform')!r}")
    files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    for name in REQUIRED[platform]:
        info = files.get(name)
        if not isinstance(info, dict):
            problems.append(f"{platform}: manifest does not list required {name}")
            continue
        p = pdir / name
        if not p.is_file():
            problems.append(f"{platform}: required file missing: {name}")
            continue
        if p.stat().st_size != info.get("bytes"):
            problems.append(f"{platform}/{name}: size {p.stat().st_size} != manifest {info.get('bytes')}")
        if sha256_file(p) != info.get("sha256"):
            problems.append(f"{platform}/{name}: sha256 mismatch")
        kind = detect_kind(p)
        if kind != EXPECTED_KINDS[platform][name]:
            problems.append(f"{platform}/{name}: expected {EXPECTED_KINDS[platform][name]}, got {kind}")
    actual = {p.name for p in pdir.iterdir() if p.is_file()}
    listed = set(files) | {"manifest.json"}
    for extra in sorted(actual - listed):
        problems.append(f"{platform}: unlisted file in host-tools dir: {extra}")
    for absent in sorted(set(files) - actual):
        problems.append(f"{platform}: manifest lists missing file: {absent}")
    summary = {
        "files": len(files),
        "bytes": sum(int(i.get("bytes", 0)) for i in files.values() if isinstance(i, dict)),
    }
    return summary, problems


def verify(root: Path, platforms=None) -> dict:
    """Verify the named platform dirs (default: all three).

    `build-prebuilt` only hard-depends on linux-x86_64; the darwin directories come either from the
    optional macOS job or from the private mac bundle, so CI can verify them selectively.
    """
    root = Path(root)
    wanted = tuple(platforms) if platforms else PLATFORMS
    unknown = [p for p in wanted if p not in REQUIRED]
    if unknown:
        raise HostToolsError(f"unknown platform(s) {', '.join(unknown)}; expected one of {', '.join(PLATFORMS)}")
    problems: list[str] = []
    summary_by_platform: dict[str, dict] = {}
    for platform in wanted:
        summary, found = verify_platform(root / platform, platform)
        problems.extend(found)
        if summary is not None:
            summary_by_platform[platform] = summary
    return {"ok": not problems, "problems": problems, "platforms": summary_by_platform}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("get")
    p.add_argument("lock", type=Path)
    p.add_argument("section")
    p.add_argument("key")
    p = sub.add_parser("patches")
    p.add_argument("lock", type=Path)
    p.add_argument("section")
    p = sub.add_parser("identity")
    p.add_argument("lock", type=Path)
    p.add_argument("section")
    p.add_argument("repo_root", type=Path)
    p = sub.add_parser("manifest")
    p.add_argument("stage", type=Path)
    p.add_argument("--platform", required=True)
    p.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    p = sub.add_parser("verify")
    p.add_argument("root", type=Path)
    p.add_argument("--platforms", nargs="+", default=None,
                   help="only verify these platform dirs (default: linux-x86_64 darwin-arm64 darwin-x86_64)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("verify-one")
    p.add_argument("pdir", type=Path, help="a single out/host-tools/<platform> directory")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "get":
            print(lock_value(args.lock, args.section, args.key))
            return 0
        if args.cmd == "patches":
            for rel in lock_patches(args.lock, args.section):
                print(rel)
            return 0
        if args.cmd == "identity":
            print(lock_identity(args.lock, args.section, args.repo_root))
            return 0
        if args.cmd == "manifest":
            manifest = build_manifest(args.stage, args.platform, repo_root=args.repo_root)
            print(f"manifest {args.platform}: {len(manifest['files'])} files -> {args.stage / 'manifest.json'}")
            return 0
        if args.cmd == "verify-one":
            platform = args.pdir.name
            if platform not in REQUIRED:
                print(f"error: {args.pdir} is not one of {', '.join(PLATFORMS)}", file=sys.stderr)
                return 2
            summary, problems = verify_platform(args.pdir, platform)
            if summary is not None:
                print(f"  {platform:14} {summary['files']} files, {summary['bytes']} B")
            print("HOST-TOOLS", "OK" if not problems else "FAIL")
            for problem in problems:
                print("  problem:", problem)
            return 0 if not problems else 1
        report = verify(args.root, args.platforms)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            for platform, info in report["platforms"].items():
                print(f"  {platform:14} {info['files']} files, {info['bytes']} B")
            print("HOST-TOOLS", "OK" if report["ok"] else "FAIL")
            for problem in report["problems"]:
                print("  problem:", problem)
        return 0 if report["ok"] else 1
    except HostToolsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
