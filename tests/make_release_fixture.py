#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Create a fake release directory for host dry-run tests of install.sh / install.cmd.

The fixture mimics the real release layout (installer.img + 4 prebuilt archives + manifest + SUMS)
with tiny placeholder contents; it is never a real installer image.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ARCHIVES = (
    "zhiyu-prebuilt-kernel.tar.zst",
    "zhiyu-prebuilt-kexts.tar.zst",
    "zhiyu-prebuilt-userland.tar.zst",
    "zhiyu-prebuilt-boot.tar.zst",
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make(out: Path, version: str = "0.0.0-fixture") -> Path:
    out.mkdir(parents=True, exist_ok=True)
    sums: list[str] = []
    (out / "installer.img").write_bytes(b"ANDROID!" + b"\x00" * 4088)
    sums.append(f"{sha256((out / 'installer.img').read_bytes())}  installer.img")
    for name in ARCHIVES:
        (out / name).write_bytes(b"fixture-archive:" + name.encode() + b"\n")
        sums.append(f"{sha256((out / name).read_bytes())}  {name}")
    manifest = dict(schema=1, name="zhiyu-macos", target="TB378FC", macos_build="26C91",
                    version=version, commit="fixture", kext_count=0, kext_names=[],
                    packages={name.split("-")[2].split(".")[0]: dict(file=name,
                              bytes=(out / name).stat().st_size, sha256=sha256((out / name).read_bytes()))
                              for name in ARCHIVES})
    (out / "prebuilt-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    sums.append(f"{sha256((out / 'prebuilt-manifest.json').read_bytes())}  prebuilt-manifest.json")
    (out / "PREBUILT-SHA256SUMS").write_text("\n".join(sums) + "\n")
    return out


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "out/fixture-release")
    make(target)
    print(f"fixture release written to {target}")
