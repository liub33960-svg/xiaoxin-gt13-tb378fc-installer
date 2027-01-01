#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build the native frontend after the board's audio transport."""
import json
from pathlib import Path
import runpy

repo = Path('/project')
local = repo / 'drivers/soc/audio-output'
work = Path('/build/audio')
source = repo / 'drivers/soc/audio/Sm8750Audio'
stage = work / 'output-frontend'
stage.mkdir(exist_ok=True)
drivers = runpy.run_path(str(repo / 'tools/build-support/drivers.py'))
cfg = drivers['BOARD']['CONFIG']
channels = cfg['audio']['capture']['channels']
if channels != 2:
    raise SystemExit('The Erhai capture transport exposes interleaved stereo')
product_name = cfg.get('adt', {}).get('product', {}).get('string', {}).get('product-name', '')
board_model = cfg.get('board', {}).get('model', '')
manufacturer = cfg['audio'].get('manufacturer') or ('Lenovo' if 'Lenovo' in (product_name + ' ' + board_model) else 'OnePlus')
(stage/'ErhaiAudioFrontend.h').write_text(
    '// SPDX-License-Identifier: BSD-2-Clause-Patent\n'
    '#pragma once\n'
    'namespace erhai_frontend {\n'
    f'constexpr unsigned inputChannels = {channels};\n'
    f'constexpr const char *manufacturer = {json.dumps(manufacturer)};\n'
    '}\n')
drivers['compile_driver']('ErhaiAudioOutput',
    [local / 'ErhaiAudioOutput.cpp', source / 'Sm8750AudioDevice.cpp'],
    [stage, repo / 'drivers/soc/audio', source, drivers['INCLUDE']], descriptor=local / 'ErhaiAudioOutput.json')
