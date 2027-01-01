#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Print the devkit cache keys/paths/flags for GitHub Actions (`>> $GITHUB_OUTPUT`).

Usage:  python3 ci/keys.py [--pin-file pins/devkit.lock.toml] [--github-output]
"""
from __future__ import annotations

import argparse
import os
import sys
import tomllib
from pathlib import Path

DEFAULT_PIN = Path(__file__).resolve().parent.parent / "pins" / "devkit.lock.toml"


def load(pin_file: Path) -> dict:
    pin = tomllib.loads(Path(pin_file).read_text(encoding="utf-8"))
    return {
        "ios_key": pin["sdk_ios"]["cache_key"],
        "ios_dir": pin["sdk_ios"]["directory"],
        "ios_sha": pin["sdk_ios"]["settings_sha256"],
        "macos_key": pin["sdk_macos"]["cache_key"],
        "macos_dir": pin["sdk_macos"]["directory"],
        "macos_sha": pin["sdk_macos"]["settings_sha256"],
        "kdk_key": pin["kdk"]["cache_key"],
        "kdk_file": pin["kdk"]["filename"],
        "kdk_sha": pin["kdk"]["sha256"],
        "build_image": pin["image"]["build_container"],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pin-file", type=Path, default=DEFAULT_PIN)
    ap.add_argument("--github-output", action="store_true",
                    help="append key=value lines to $GITHUB_OUTPUT (also prints them without)")
    ap.add_argument("--get", help="print a single field (e.g. ios_dir, kdk_sha)")
    args = ap.parse_args(argv)
    values = load(args.pin_file)
    if args.get:
        if args.get not in values:
            print(f"unknown field {args.get!r}; known: {', '.join(sorted(values))}", file=sys.stderr)
            return 2
        print(values[args.get])
        return 0
    lines = [f"{key}={value}" for key, value in values.items()]
    print("\n".join(lines))
    out = os.environ.get("GITHUB_OUTPUT") if args.github_output else None
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
