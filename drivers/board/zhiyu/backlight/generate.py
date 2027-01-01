#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Generate dual-AW99706B board constants from board.toml [display.backlight]."""
from pathlib import Path
import sys
import tomllib

cfg = tomllib.loads(Path(sys.argv[1]).read_text())['display']['backlight']
pins = cfg['i2c_pins']
if len(pins) != 2 or any(len(p) != 2 for p in pins):
    raise SystemExit('[display.backlight] i2c_pins must list [[master_sda, master_scl], [slave_sda, slave_scl]]')
lines = [
    '// SPDX-License-Identifier: BSD-2-Clause-Patent',
    '// Generated from board.toml [display.backlight]; do not edit.',
    '#pragma once',
    '#include <stdint.h>',
    'namespace zhiyubacklight::board {',
    f'constexpr uint64_t kTlmm = {int(cfg["tlmm"]):#x}ULL;',
    f'constexpr uint8_t kAddress = {int(cfg["address"]):#x}u;',
    f'constexpr unsigned kPins[2][2] = {{{{{pins[0][0]}u, {pins[0][1]}u}}, {{{pins[1][0]}u, {pins[1][1]}u}}}};',
    f'constexpr unsigned kHwenGpio = {int(cfg["hwen_gpio"])}u;',
    f'constexpr uint16_t kMinCode = {int(cfg["min_brightness"])}u;',
    f'constexpr uint16_t kDefaultCode = {int(cfg["default_brightness"])}u;',
    f'constexpr uint16_t kMaxCode = {int(cfg["max_brightness"])}u;',
    '} // namespace zhiyubacklight::board',
    '',
]
Path(sys.argv[2]).parent.mkdir(parents=True, exist_ok=True)
Path(sys.argv[2]).write_text('\n'.join(lines))
