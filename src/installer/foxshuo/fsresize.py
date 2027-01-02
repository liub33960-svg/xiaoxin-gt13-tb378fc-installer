# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Offline userdata filesystem shrink for mode A, with a hard "must be unmounted" gate.

Runs on the tablet (inside installer.img) between the partition plan and the GPT rewrite:
`ext4` -> `e2fsck -f -y` then `resize2fs <node> <new_bytes>`;
`f2fs` -> `resize.f2fs -t <new_bytes> <node>`.
The filesystem must shrink *before* the GPT moves the partition end (agent applies the GPT only
after this returns).  Everything is injectable (runner, mount table) so the logic is unit tested
without a device.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

DEFAULT_NODE = "/dev/disk/by-partlabel/userdata"
DEFAULT_MOUNTS = "/proc/mounts"


class ResizeError(RuntimeError):
    """The userdata filesystem could not be resized (refused or tool failure)."""


class SubprocessRunner:
    """Default command runner: real subprocess, combined stdout/stderr, captured return code."""

    def __init__(self, timeout: float = 1800.0):
        self.timeout = float(timeout)

    def __call__(self, argv) -> tuple[int, str]:
        argv = list(argv)
        try:
            proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  errors="replace", timeout=self.timeout)
        except FileNotFoundError as exc:
            raise ResizeError(f"required tool not found: {argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ResizeError(f"{argv[0]} timed out after {self.timeout:.0f} s") from exc
        return proc.returncode, proc.stdout or ""


def _same_device(a: str, b: str) -> bool:
    if a == b:
        return True
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return False


def parse_mounts(text: str) -> list[tuple[str, str]]:
    """[(source, target)] from /proc/mounts style text (comments and blank lines ignored)."""
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) >= 2:
            out.append((fields[0], fields[1]))
    return out


def mount_problems(mounts_text: str, node: str, extra_nodes=()) -> list[str]:
    """Human-readable list of mounts that keep NODE (or its partition) busy; empty = unmounted."""
    candidates = [c for c in (node, *extra_nodes) if c]
    busy: list[str] = []
    for source, target in parse_mounts(mounts_text):
        for candidate in candidates:
            base = candidate.rstrip("/")
            if (source == candidate or _same_device(source, candidate)
                    or source.startswith(base + "p")
                    or (source.startswith(base) and source[len(base):len(base) + 1].isdigit())):
                busy.append(f"{source} on {target}")
                break
    return busy


def read_mounts(path: str | os.PathLike = DEFAULT_MOUNTS) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ResizeError(f"cannot read the mount table {path}: {exc}") from exc


def wipe_metadata_and_userdata(nodes: tuple[str | None, ...], *, mounts_text: str | None = None,
                               mounts_path: str = DEFAULT_MOUNTS, wipe_bytes: int = 16 << 20) -> dict:
    """Zero leading header blocks of unmounted userdata/metadata so Android reformats on next boot."""
    text = mounts_text if mounts_text is not None else read_mounts(mounts_path)
    targets: list[str] = []
    for node in nodes:
        if not node:
            continue
        busy = mount_problems(text, str(node))
        if busy:
            raise ResizeError("target is mounted (" + "; ".join(busy) + "): refusing to wipe")
        if str(node) not in targets:
            targets.append(str(node))
    if not targets:
        raise ResizeError("no userdata/metadata nodes available to wipe")
    chunk = b"\x00" * (1 << 20)
    wiped: list[dict] = []
    for target in targets:
        written = 0
        with open(target, "r+b") as fh:
            fh.seek(0, 2)
            total = fh.tell()
            limit = min(wipe_bytes, total) if total > 0 else wipe_bytes
            fh.seek(0)
            while written < limit:
                n = min(len(chunk), limit - written)
                fh.write(chunk[:n])
                written += n
            fh.flush()
            os.fsync(fh.fileno())
        wiped.append(dict(node=target, wiped_bytes=written))
    return dict(fs="wipe", wiped=wiped)


def resize_userdata(new_bytes: int, fs: str, *, node: str = DEFAULT_NODE, runner=None,
                    mounts_text: str | None = None, mounts_path: str = DEFAULT_MOUNTS,
                    extra_nodes=(), metadata_node: str | None = None) -> dict:
    """Shrink or wipe the userdata filesystem to NEW_BYTES bytes (fs = 'ext4' | 'f2fs' | 'wipe').

    Refuses when NODE (or its block device) appears mounted in the mount table.
    """
    if not isinstance(new_bytes, int) or new_bytes <= 0:
        raise ResizeError(f"invalid target size for userdata: {new_bytes!r}")
    text = mounts_text if mounts_text is not None else read_mounts(mounts_path)
    busy = mount_problems(text, node, extra_nodes)
    if busy:
        raise ResizeError("userdata is mounted (" + "; ".join(busy)
                          + "): unmount it before resizing — refusing")
    if fs == "wipe":
        if runner is not None:
            commands = [["wipefs", "-a", node]] + ([["wipefs", "-a", metadata_node]] if metadata_node else [])
        else:
            return wipe_metadata_and_userdata((node, metadata_node), mounts_text=text, mounts_path=mounts_path)
    elif fs == "ext4":
        commands = [["e2fsck", "-f", "-y", node], ["resize2fs", node, str(new_bytes)]]
    elif fs == "f2fs":
        commands = [["resize.f2fs", "-t", str(new_bytes), node]]
    else:
        raise ResizeError(f"unsupported userdata filesystem: {fs!r} (expected ext4, f2fs or wipe)")
    run = runner or SubprocessRunner()
    steps: list[dict] = []
    for argv in commands:
        rc, output = run(argv)
        steps.append(dict(argv=list(argv), rc=int(rc), output=(output or "")[-2000:]))
        if rc != 0:
            raise ResizeError(f"{argv[0]} failed (rc={rc}) on {node}: {(output or '').strip()[-400:]}")
    return dict(fs=fs, new_bytes=new_bytes, node=node, steps=steps)


def make_resizer(node: str = DEFAULT_NODE, *, runner=None, mounts_path: str = DEFAULT_MOUNTS,
                 extra_nodes=(), metadata_node: str | None = None):
    """Build the `(new_bytes, fs)` callable `TabletAgent` invokes before rewriting the GPT."""

    def resizer(new_bytes: int, fs: str) -> dict:
        return resize_userdata(new_bytes, fs, node=node, runner=runner, mounts_path=mounts_path,
                               extra_nodes=extra_nodes, metadata_node=metadata_node)

    return resizer
