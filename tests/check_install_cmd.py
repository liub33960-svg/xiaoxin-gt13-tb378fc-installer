#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Static structural check of src/scripts/install.cmd (Windows batch + embedded PowerShell).

Validates: CRLF line endings, ASCII-only batch wrapper, single #PS_BEGIN/#PS_END markers,
a sane extraction command, and the safety invariants of the embedded PowerShell (modes A/B/C,
device check, release checksum verification, dry-run, Deskflow guidance, never `fastboot flash`,
never `set_active`).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REQUIRED_PS = [
    "TB378FC",
    "Deskflow",
    "PREBUILT-SHA256SUMS",
    "Get-FileHash",
    "Get-DeviceProblems",
    "Test-Release",
    "Parse-Args",
    "dry-run",
    "sm8750-usb-shell",
    "fastboot",
    "python-embed",
    "host-run",
    "Find-BundledPython",
    "Find-FoxshuoPkg",
    "Invoke-HostRun",
    "--port",
    "--boot-image",
]
MODES = ["'A'", "'B'", "'C'"]


def check(path: Path) -> list[str]:
    errors: list[str] = []
    raw = path.read_bytes()
    if b"\r\n" not in raw:
        errors.append("file must use CRLF line endings for cmd.exe")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"not valid UTF-8: {exc}"]
    m_begin = list(re.finditer(r"(?m)^#PS_BEGIN[ \t]*\r?$", text))
    m_end = list(re.finditer(r"(?m)^#PS_END[ \t]*\r?$", text))
    if len(m_begin) != 1 or len(m_end) != 1:
        errors.append(f"expected exactly one #PS_BEGIN and one #PS_END line (got {len(m_begin)}/{len(m_end)})")
        return errors
    i, j = m_begin[0].start(), m_end[0].start()
    if j <= i:
        errors.append("#PS_END must come after #PS_BEGIN")
        return errors
    batch, ps = text[:i], text[m_begin[0].end():j]
    # batch wrapper: ASCII only, starts with @echo off, has the extractor + invocation + cleanup
    if not batch.encode("utf-8").isascii():
        errors.append("batch wrapper must be ASCII-only (cmd.exe codepage safety)")
    if not batch.lstrip("\ufeff").lower().startswith("@echo off"):
        errors.append("batch wrapper must start with @echo off")
    for needle in ("chcp 65001", "PSFILE", "IndexOf('#PS_BEGIN')",
                   "WriteAllText", "powershell.exe", "-ExecutionPolicy Bypass", "-File", "exit /b %RC%"):
        if needle not in batch and needle.lower() not in batch.lower():
            errors.append(f"batch wrapper missing {needle!r}")
    for line in batch.splitlines():
        if len(line) > 8000:
            errors.append(f"batch line exceeds cmd.exe 8191-char limit ({len(line)} chars)")
    # embedded PowerShell
    for needle in REQUIRED_PS:
        if needle not in ps:
            errors.append(f"embedded PowerShell missing {needle!r}")
    for m in MODES:
        if m not in ps:
            errors.append(f"mode {m} not handled")
    if "['A', 'B', 'C']" not in ps and '@("A", "B", "C")' not in ps and "@('A', 'B', 'C')" not in ps:
        errors.append("mode whitelist A/B/C not found")
    # safety invariants
    if re.search(r"@\(\s*['\"]flash['\"]", ps) or re.search(r"\bflash\s+boot", ps):
        errors.append("install.cmd must never call `fastboot flash`")
    if "set_active" in ps:
        errors.append("install.cmd must never call set_active")
    if "fastboot boot" not in ps and "'boot', $img" not in ps:
        errors.append("install.cmd must start installer.img with `fastboot boot`")
    # the bundled interpreter may only be used for `-m foxshuo host-run` (never for flashing)
    if "python-embed" not in ps or "host-run" not in ps:
        errors.append("install.cmd must prefer the bundled python-embed for host-run")
    if re.search(r"&\s*\$py\s+[^\r\n]*flash", ps):
        errors.append("bundled python must never be invoked for flashing")
    # count brackets on code lines only (comments / here-doc prose legitimately contain ')' in "1) ...")
    code_lines: list[str] = []
    in_here = False
    for line in ps.splitlines():
        st = line.strip()
        if in_here:
            if st.startswith("'@"):
                in_here = False
            continue
        if st.startswith("#") or st.startswith("rem "):
            continue
        if st == "@'":
            in_here = True
            continue
        code_lines.append(line)
    code = "\n".join(code_lines)
    # strip quoted string literals so brackets inside messages (e.g. "1) ...") don't count
    code = re.sub(r"'(?:[^']|'')*'", "''", code)
    code = re.sub(r'"(?:[^"`]|`.|"")*"', '""', code)
    if code.count("{") != code.count("}"):
        errors.append(f"unbalanced braces in embedded PowerShell ({code.count('{')} vs {code.count('}')})")
    if code.count("(") != code.count(")"):
        errors.append(f"unbalanced parentheses in embedded PowerShell ({code.count('(')} vs {code.count(')')})")
    if "Invoke-SelfTest" not in ps:
        errors.append("embedded PowerShell has no self-test")
    return errors


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    target = Path(argv[0]) if argv else Path(__file__).resolve().parents[1] / "src" / "scripts" / "install.cmd"
    errors = check(target)
    if errors:
        for e in errors:
            print(f"[FAIL] {e}", file=sys.stderr)
        return 1
    raw = target.read_text(encoding="utf-8")
    mb = re.search(r"(?m)^#PS_BEGIN[ \t]*\r?$", raw)
    me = re.search(r"(?m)^#PS_END[ \t]*\r?$", raw)
    ps = raw[mb.end():me.start()]
    print(f"[ok] {target}: batch wrapper ASCII + CRLF, {len(ps.splitlines())} lines of embedded PowerShell, "
          f"braces/parens balanced, safety invariants hold")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
