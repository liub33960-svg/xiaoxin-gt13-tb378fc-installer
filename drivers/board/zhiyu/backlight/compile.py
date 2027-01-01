#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compile the Lenovo TB378FC dual-AW99706B backlight driver."""
from pathlib import Path
import runpy
import subprocess
import sys

here = Path(__file__).resolve().parent
drivers = runpy.run_path('/project/tools/build-support/drivers.py')
include = drivers['INCLUDE']
include.mkdir(parents=True, exist_ok=True)
subprocess.run([sys.executable, here / 'generate.py', drivers['BOARD']['TOML'], include / 'ZhiyuBacklightBoard.h'], check=True)
drivers['compile_driver']('ZhiyuBacklight', [here / 'ZhiyuBacklight.cpp'], [include], descriptor=here / 'ZhiyuBacklight.json')
