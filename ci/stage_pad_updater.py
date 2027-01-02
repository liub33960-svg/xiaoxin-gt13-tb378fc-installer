#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Stage the Pad-local boot_a updater package: pure-Python foxshuo modules, minimal upstream tree, bundled lz4 CLI."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REPO = HERE.parent
IGNORE_NAMES = {"__pycache__", ".DS_Store", ".pytest_cache"}


def _ignore(_directory, names):
    return {n for n in names if n in IGNORE_NAMES or n.endswith((".pyc", ".pyo"))}


def _copy_tree(src: Path, dst: Path) -> None:
    if not src.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, ignore=_ignore, dirs_exist_ok=True, symlinks=False)


def _copy_file(src: Path, dst: Path, mode: int | None = None) -> None:
    if not src.is_file():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if mode is not None:
        os.chmod(dst, mode)


def build_pad_updater(repo: Path, out: Path, *, lz4: Path | None = None) -> Path:
    """Create the runnable foxshuo-pad-update tree in OUT and return OUT.

    Layout:
        foxshuo-pad-update          executable wrapper (finds python3, adds bundled lz4 to PATH)
        foxshuo/*.py                pure-stdlib assembler package (boot_pack, boot_parts, tablet_assemble, ...)
        upstream/                   minimal repo tree used by collection.py / boot-build-kc.py / make-erhai-adt.py
        tools/lz4                   darwin-arm64 lz4 CLI (always bundled when available)
    """
    repo = Path(repo).resolve()
    out = Path(out).resolve()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    _copy_tree(repo / "src" / "installer" / "foxshuo", out / "foxshuo")
    wrapper = repo / "userland" / "pad-updater" / "foxshuo-pad-update"
    if not wrapper.is_file():
        raise FileNotFoundError(f"missing pad updater wrapper: {wrapper}")
    _copy_file(wrapper, out / "foxshuo-pad-update", 0o755)

    upstream = out / "upstream"
    upstream.mkdir(parents=True, exist_ok=True)
    for rel in ("VERSION", "NOTICE", "LICENSE"):
        _copy_file(repo / rel, upstream / rel)
    for rel in ("LICENSES", "tools", "boot/adt", "boards", "kernel/config", "pins", "resources"):
        _copy_tree(repo / rel, upstream / rel)

    # Driver metadata needed by collection.py (copyrights, descriptors) and kc/boot tools.
    driver_root = repo / "drivers"
    if driver_root.is_dir():
        for path in sorted(driver_root.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix == ".json" or path.name in ("ORIGIN.toml", "LICENSE", "NOTICE", "NOTICE.md"):
                rel = path.relative_to(repo)
                _copy_file(path, upstream / rel)
    for rel in ("drivers/board/zhiyu/gpu/StockFirmware.h",
                "drivers/soc/wifi/Sm8750Wifi/WifiSmmuWindow.h"):
        _copy_file(repo / rel, upstream / rel)
    _copy_tree(repo / "drivers/soc/usb/host/tooling/k27", upstream / "drivers/soc/usb/host/tooling/k27")

    tools = out / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    lz4_path = Path(lz4) if lz4 else None
    if lz4_path is None:
        env = os.environ.get("PAD_UPDATER_LZ4")
        if env:
            lz4_path = Path(env)
        else:
            for cand in (repo / "out" / "host-tools" / "darwin-arm64" / "lz4",
                         repo / "out" / "host-tools" / "linux-x86_64" / "lz4"):
                if cand.is_file():
                    lz4_path = cand
                    break
    if lz4_path and lz4_path.is_file():
        _copy_file(lz4_path, tools / "lz4", 0o755)

    (out / "README.txt").write_text(
        "foxshuo-pad-update: on-tablet Pad local boot_a updater\n"
        "\n"
        "Usage:\n"
        "  ./foxshuo-pad-update assemble --prebuilt-dir <dir> --apple-dir <dir> \\\n"
        "      --current-boot <backup_boot_a.img> --out <new_boot_a.img>\n"
        "\n"
        "The wrapper runs the bundled pure-Python foxshuo.pad_update package and puts tools/ (lz4) on PATH.\n"
        "It needs a Python 3 interpreter on the Pad (FOXSHUO_PYTHON can name one explicitly); no Xcode/KDK is required.\n",
        encoding="utf-8",
    )
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--lz4", type=Path)
    args = ap.parse_args(argv)
    build_pad_updater(args.repo, args.out, lz4=args.lz4)
    print(f"pad updater staged in {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
