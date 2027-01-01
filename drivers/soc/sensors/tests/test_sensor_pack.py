#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for TB378FC sensor config extraction and SSCPACK1 packing.

Uses only synthetic ext2 images and synthetic persist/soc0 fixtures (no vendor blobs).
"""
from pathlib import Path
import os
import runpy
import struct
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[4]
GENERATOR = REPO / 'drivers/soc/sensors/make-erhai-sensor-pack.py'
EXTRACTOR = REPO / 'tools/extract-zuxos-fw.py'
SOC_ATTRS = {
    'hw_platform': b'QRD\n',
    'platform_subtype': b'QRD\n',
    'platform_subtype_id': b'0\n',
    'platform_version': b'131072\n',
    'soc_id': b'639\n',
    'revision': b'2.0\n',
}


def _env_with_sbin():
    env = dict(os.environ)
    env['PATH'] = '/usr/sbin:/sbin:' + env.get('PATH', '')
    return env


def _parse_sscpack1(blob: bytes) -> dict[str, tuple[int, bytes]]:
    if len(blob) < 32 or blob[:8] != b'SSCPACK1':
        raise AssertionError('Invalid SSCPACK1 magic')
    count, names_bytes, total, checksum, reserved = struct.unpack_from('<IIQII', blob, 8)
    assert reserved == 0 and total == len(blob)
    head_end = 32 + 24 * count + names_bytes
    assert (sum(blob[32:head_end]) & 0xFFFFFFFF) == checksum
    names_area = blob[32 + 24 * count:head_end]
    entries = {}
    for i in range(count):
        off, size, name_off, flags = struct.unpack_from('<QQII', blob, 32 + 24 * i)
        end = names_area.index(b'\0', name_off)
        name = names_area[name_off:end].decode()
        body = b'' if (flags & 1) else blob[off:off + size]
        entries[name] = (flags, body)
    return entries


def _make_ext2_image(src_dir: Path, img_path: Path) -> None:
    subprocess.run(
        ['mke2fs', '-q', '-t', 'ext2', '-b', '4096', '-d', str(src_dir), str(img_path), '2M'],
        check=True,
        env=_env_with_sbin(),
    )


def _stage_persist_and_soc0(root: Path) -> tuple[Path, Path]:
    persist = root / 'persist'
    sensors = persist / 'sensors'
    reg_dir = sensors / 'registry/registry'
    reg_dir.mkdir(parents=True)
    (reg_dir / 'pakala_lsm6dsv_0.json.accel').write_bytes(b'{"accel":1}\n')
    (sensors / 'registry/sns_reg_version').write_bytes(b'1.0\n')
    (sensors / 'registry/parsed_file_list.csv').write_bytes(b'pakala_lsm6dsv_0.json.accel\n')
    soc0 = root / 'soc0'
    soc0.mkdir()
    for name, body in SOC_ATTRS.items():
        (soc0 / name).write_bytes(body)
    return persist, soc0


class SensorPackTests(unittest.TestCase):
    def test_extract_and_pack_tb378fc_layout(self):
        ext_mod = runpy.run_path(str(EXTRACTOR))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            vendor_root = tmp / 'vendor_tree'
            (vendor_root / 'etc/sensors/config').mkdir(parents=True)
            (vendor_root / 'etc/sensors/sns_reg_config').write_bytes(
                b'version=1\nfile=input=json.lst\nfile=output=/mnt/vendor/persist/sensors/registry/registry\n'
            )
            (vendor_root / 'etc/sensors/config/json.lst').write_bytes(b'pakala_lsm6dsv_0.json\n')
            (vendor_root / 'etc/sensors/config/pakala_lsm6dsv_0.json').write_bytes(b'{"config":{"soc_id":["639"]}}\n')

            vendor_img = tmp / 'super_7.img'
            _make_ext2_image(vendor_root, vendor_img)

            fw_out = tmp / 'fw'
            stale = fw_out / 'sensors/sm8750-sensors.pack'
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b'STALE')
            (fw_out / 'audio').mkdir()
            (fw_out / 'audio/aw882xx_acf.bin').write_bytes(b'ACF')

            old_path = os.environ.get('PATH', '')
            os.environ['PATH'] = '/usr/sbin:/sbin:' + old_path
            try:
                count = ext_mod['extract_sensors'](vendor_img, fw_out / 'sensors')
            finally:
                os.environ['PATH'] = old_path

            self.assertEqual(count, 3)
            self.assertFalse(stale.exists())
            self.assertTrue((fw_out / 'sensors/sns_reg_config').is_file())
            self.assertTrue((fw_out / 'sensors/config/json.lst').is_file())

            # pack_addon must exclude sensors/ so raw JSON files are not bundled into NGPUADD2.
            addon = tmp / 'zhiyu-fw.addon'
            ext_mod['pack_addon'](fw_out, addon)
            addon_blob = addon.read_bytes()
            self.assertEqual(addon_blob[:8], b'NGPUADD2')
            file_count = struct.unpack_from('<I', addon_blob, 8)[0]
            self.assertEqual(file_count, 1)
            self.assertNotIn(b'sensors/', addon_blob)

            # Pack extracted raw tree via single authoritative SSCPACK1 generator.
            persist, soc0 = _stage_persist_and_soc0(tmp)
            out_pack = tmp / 'out/zhiyu-sensors.pack'
            res = subprocess.run(
                [sys.executable, '-I', str(GENERATOR),
                 '--rom-config', str(fw_out / 'sensors'),
                 '--persist', str(persist),
                 '--soc0', str(soc0),
                 '--out', str(out_pack)],
                capture_output=True, text=True, check=True,
            )
            self.assertIn('Sensor pack:', res.stdout)
            entries = _parse_sscpack1(out_pack.read_bytes())
            self.assertIn('/vendor/etc/sensors/sns_reg_config', entries)
            self.assertIn('/vendor/etc/sensors/config/json.lst', entries)
            self.assertIn('/vendor/etc/sensors/config/pakala_lsm6dsv_0.json', entries)
            self.assertIn('/mnt/vendor/persist/sensors/registry/registry/pakala_lsm6dsv_0.json.accel', entries)
            self.assertIn('/sys/devices/soc0/soc_id', entries)
            self.assertFalse(any(k.startswith('/odm/') for k in entries))

    def test_generator_rejects_missing_json_lst(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rom = tmp / 'rom'
            (rom / 'config').mkdir(parents=True)
            (rom / 'sns_reg_config').write_bytes(b'version=1\n')
            (rom / 'config/other.json').write_bytes(b'{}\n')
            persist, soc0 = _stage_persist_and_soc0(tmp)
            res = subprocess.run(
                [sys.executable, '-I', str(GENERATOR),
                 '--rom-config', str(rom), '--persist', str(persist),
                 '--soc0', str(soc0), '--out', str(tmp / 'bad.pack')],
                capture_output=True, text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('Missing sensor configuration list', res.stderr + res.stdout)

    def test_generator_rejects_symlinks_and_repo_output(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rom = tmp / 'rom'
            (rom / 'config').mkdir(parents=True)
            (rom / 'sns_reg_config').write_bytes(b'version=1\n')
            (rom / 'config/json.lst').write_bytes(b'a.json\n')
            (rom / 'config/a.json').write_bytes(b'{}\n')
            (rom / 'config/link.json').symlink_to(rom / 'config/a.json')
            persist, soc0 = _stage_persist_and_soc0(tmp)
            res = subprocess.run(
                [sys.executable, '-I', str(GENERATOR),
                 '--rom-config', str(rom), '--persist', str(persist),
                 '--soc0', str(soc0), '--out', str(tmp / 'link.pack')],
                capture_output=True, text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('Symlinks are not accepted', res.stderr + res.stdout)

            # Remove symlink; repo-interior output must still be refused.
            (rom / 'config/link.json').unlink()
            res = subprocess.run(
                [sys.executable, '-I', str(GENERATOR),
                 '--rom-config', str(rom), '--persist', str(persist),
                 '--soc0', str(soc0), '--out', str(REPO / 'tmp-sensor-out.pack')],
                capture_output=True, text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('outside the project checkout', res.stderr + res.stdout)

    def test_extractor_rejects_missing_json_lst_and_symlinks(self):
        ext_mod = runpy.run_path(str(EXTRACTOR))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Case 1: missing json.lst
            v1 = tmp / 'v1'
            (v1 / 'etc/sensors/config').mkdir(parents=True)
            (v1 / 'etc/sensors/sns_reg_config').write_bytes(b'version=1\n')
            (v1 / 'etc/sensors/config/a.json').write_bytes(b'{}\n')
            img1 = tmp / 'v1.img'
            _make_ext2_image(v1, img1)

            # Case 2: symlink inside config/
            v2 = tmp / 'v2'
            (v2 / 'etc/sensors/config').mkdir(parents=True)
            (v2 / 'etc/sensors/sns_reg_config').write_bytes(b'version=1\n')
            (v2 / 'etc/sensors/config/json.lst').write_bytes(b'a.json\n')
            (v2 / 'etc/sensors/config/a.json').write_bytes(b'{}\n')
            (v2 / 'etc/sensors/config/sym.json').symlink_to('a.json')
            img2 = tmp / 'v2.img'
            _make_ext2_image(v2, img2)

            old_path = os.environ.get('PATH', '')
            os.environ['PATH'] = '/usr/sbin:/sbin:' + old_path
            try:
                with self.assertRaisesRegex(RuntimeError, 'json.lst'):
                    ext_mod['extract_sensors'](img1, tmp / 'out1')
                with self.assertRaisesRegex(RuntimeError, 'symlink'):
                    ext_mod['extract_sensors'](img2, tmp / 'out2')
            finally:
                os.environ['PATH'] = old_path


if __name__ == '__main__':
    unittest.main()
