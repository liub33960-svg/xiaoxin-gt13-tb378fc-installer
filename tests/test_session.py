# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for the host<->tablet transaction layer: wire framing, boot_a assembly from parts,
TabletAgent state machine + gates, HostSession end-to-end (modes A/B/C) and CLI smoke tests."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(V2 / "src" / "installer"))

import disk_fixture  # noqa: E402
import test_boot_pack as tbp  # noqa: E402
from foxshuo import boot_pack as bp  # noqa: E402
from foxshuo import boot_parts  # noqa: E402
from foxshuo import wire  # noqa: E402
from foxshuo.agent import AgentError, TabletAgent  # noqa: E402
from foxshuo.board import load_board  # noqa: E402
from foxshuo.disk import Disk, FileDisk, open_disk  # noqa: E402
from foxshuo.gpt import Entry, read_table, write_table  # noqa: E402
from foxshuo.plan import plan_install  # noqa: E402
from foxshuo.session import HostSession, SessionError  # noqa: E402
from foxshuo.store import PAGE, StoreGeometry, verify_store  # noqa: E402

BOARD = load_board()
SECTOR = BOARD.sector_bytes
BOOT_BYTES = bp.PARTITION_BYTES
UUID_A = "11223344-5566-4777-8899-AABBCCDDEEFF"
UUID_B = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
USED_20G = 20 << 30


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

class MemDisk(Disk):
    """A block device held in memory (used for the 96 MiB boot_a / boot_b targets)."""

    def __init__(self, size: int, fill: bytes = b"\xa5\x5a\x3c\xc3"):
        self.size_bytes = size
        unit = (fill * (size // len(fill) + 1))[:size]
        self.buf = bytearray(unit)
        self.path = f"mem://{size}"
        self.flushes = 0

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.size_bytes:
            raise ValueError("read out of range")
        return bytes(self.buf[offset:offset + length])

    def write(self, offset: int, data: bytes) -> None:
        if offset < 0 or offset + len(data) > self.size_bytes:
            raise ValueError("write out of range")
        self.buf[offset:offset + len(data)] = data

    def flush(self) -> None:
        self.flushes += 1

    def close(self) -> None:
        pass


def synth_frames():
    pat_a = bytes((i * 7 + 3) & 0xFF for i in range(4096))
    pat_b = bytes((i * 13 + 5) & 0xFF for i in range(4096))
    fm = (pat_a * (bp.FRAME_BYTES // 4096 + 1))[:bp.FRAME_BYTES]
    fa = (pat_b * (bp.FRAME_BYTES // 4096 + 1))[:bp.FRAME_BYTES]
    return fm, fa


def synth_parts(*, compress: bool = False) -> dict:
    fm, fa = synth_frames()
    parts = {
        boot_parts.STAGE0: tbp.synth_stage0(),
        boot_parts.FRAME_MACOS: fm,
        boot_parts.FRAME_ANDROID: fa,
        boot_parts.SHIM: tbp.synth_shim(padded=0x4000),
        boot_parts.ADT: tbp.synth_adt(),
        boot_parts.SEED: b"DBRDISK1" + b"\x00" * 24,
        boot_parts.TRUST: b"TRUST" * 4,
    }
    if compress:
        return parts
    parts[boot_parts.KC_RAW] = b"\x11\x22\x33\x44" * 512
    return parts


def lz4_path():
    return shutil.which("lz4")


def shutdown_pair(left, right, threads, channels):
    """Unblock reader threads by shutting the sockets down, then join and close everything."""
    for sock in (left, right):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    for thread in threads:
        thread.join(timeout=10)
    for chan in channels:
        chan.close()
    for sock in (left, right):
        try:
            sock.close()
        except OSError:
            pass


class ServePair:
    """A `Channel` pair over a socketpair with a server thread running HANDLER."""

    def __init__(self, handler):
        self.left, self.right = socket.socketpair()
        self.server = wire.Channel(self.right.makefile("rb"), self.right.makefile("wb"), name="srv")
        self.client = wire.Channel(self.left.makefile("rb"), self.left.makefile("wb"), name="cli")
        self.thread = threading.Thread(target=self.server.serve, args=(handler,), daemon=True)
        self.thread.start()

    def close(self):
        shutdown_pair(self.left, self.right, [self.thread], [self.client, self.server])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Rig:
    """A TabletAgent served over a real socketpair wire, plus a HostSession client."""

    def __init__(self, disk_path, boot_a=None, boot_b=None, *, workdir=None, chunk=wire.CHUNK,
                 resized=None, product="TB378FC"):
        self.disk = open_disk(disk_path, writable=True)
        self.boot_a = boot_a
        self.boot_b = boot_b

        def resizer(new_bytes, fs_type):
            if resized is not None:
                resized.append((new_bytes, fs_type))

        self.agent = TabletAgent(self.disk, BOARD, boot_a=boot_a, boot_b=boot_b, fs_resizer=resizer,
                                 device={"product": product, "serial": "TEST0001"})
        self.sock_l, self.sock_r = socket.socketpair()
        self.server = wire.Channel(self.sock_r.makefile("rb"), self.sock_r.makefile("wb"), name="agent")
        self.client = wire.Channel(self.sock_l.makefile("rb"), self.sock_l.makefile("wb"), name="host")
        self.thread = threading.Thread(target=self.server.serve, args=(self.agent.handle,), daemon=True)
        self.thread.start()
        self.session = HostSession(self.client, workdir=workdir, chunk=chunk)

    def call(self, op, params=None, blob=b""):
        return self.client.call(op, params, blob=blob)

    def close(self):
        try:
            shutdown_pair(self.sock_l, self.sock_r, [self.thread], [self.client, self.server])
        finally:
            for obj in (self.disk, self.boot_a, self.boot_b):
                if obj is not None:
                    obj.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def make_dual_disk(path: Path) -> "plan":
    """Stock disk fixture whose GPT already carries userdata(shrunk) + macos(APFS)."""
    disk_fixture.make_disk(path, BOARD)
    with FileDisk(path, writable=True) as disk:
        table = read_table(disk, sector=SECTOR)
        plan = plan_install(table, BOARD, userdata_used_bytes=USED_20G)
        write_table(disk, plan.table_new)
    return plan


def small_chunk() -> int:
    return 1024 * 1024


class E2EBase(unittest.TestCase):
    boot_image = None
    parts = None

    @classmethod
    def setUpClass(cls):
        cls.parts = synth_parts()
        cls.boot_image = boot_parts.assemble_boot_a(cls.parts, tbp.synth_stock_boot(), system_uuid=UUID_A)
        cls.boot_image_b = boot_parts.assemble_boot_a(cls.parts, tbp.synth_stock_boot(), system_uuid=UUID_B)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="foxshuo_tx_")
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def store_payload(self, geometry: dict, base_pages=(0, 5, 17)):
        """A tiny valid store: every base page starts a run of two pages with a fixed filler byte."""
        bitmap = bytearray(int(geometry["bitmap_blocks"]) * PAGE)
        chunks = []
        for index, page in enumerate(base_pages):
            for p in (page, page + 1):
                bitmap[p >> 3] |= 1 << (p & 7)
            chunks.append((page, bytes([0x41 + index]) * (2 * PAGE)))
        return bytes(bitmap), chunks


# ---------------------------------------------------------------------------------------------
# wire framing
# ---------------------------------------------------------------------------------------------

class WireTests(unittest.TestCase):
    def test_frame_roundtrip_and_validation(self):
        frame = wire.encode_frame(wire.RESP, 7, b"hello")
        kind, rpc_id, payload = wire.decode_frame(frame)
        self.assertEqual((kind, rpc_id, payload), (wire.RESP, 7, b"hello"))
        bad_crc = bytearray(frame)
        bad_crc[-1] ^= 0xFF
        with self.assertRaises(wire.WireError):
            wire.decode_frame(bytes(bad_crc))
        bad_magic = b"XXXX" + frame[4:]
        with self.assertRaises(wire.WireError):
            wire.decode_frame(bad_magic)
        with self.assertRaises(wire.WireError):
            wire.decode_frame(frame[:-3])
        with self.assertRaises(wire.WireError):
            wire.decode_frame(wire.encode_frame(wire.RESP, 1, b"toolong"), max_payload=4)
        with self.assertRaises(wire.WireError):
            wire.encode_frame(wire.RESP, 1, b"12345", max_payload=4)
        with self.assertRaises(ValueError):
            wire.encode_frame(99, 1, b"")

    def test_request_body_roundtrip(self):
        body = wire.encode_request_body("store_pages", {"start_page": 3}, b"\x00\x01\x02")
        op, params, blob = wire.decode_request_body(body)
        self.assertEqual((op, params, blob), ("store_pages", {"start_page": 3}, b"\x00\x01\x02"))
        with self.assertRaises(wire.WireError):
            wire.decode_request_body(b"\x00\x00")
        with self.assertRaises(wire.WireError):
            wire.decode_request_body(b"\x00\x00\x00\x09{}")
        with self.assertRaises(wire.WireError):
            wire.decode_request_body(b"\x00\x00\x00\x02{}")

    def test_reader_handles_fragmented_stream(self):
        data = wire.encode_frame(wire.RESP, 1, b"abc") + wire.encode_frame(wire.BLOB, 2, b"\x00" * 500)

        class Frag(io.RawIOBase):
            def __init__(self, buf):
                self.buf = buf
                self.pos = 0

            def readable(self):
                return True

            def read(self, n=-1):
                if self.pos >= len(self.buf):
                    return b""
                take = min(3 if n is None or n < 0 else min(n, 3), len(self.buf) - self.pos)
                out = self.buf[self.pos:self.pos + take]
                self.pos += take
                return out

        reader = wire.FrameReader(Frag(data))
        self.assertEqual(reader.read_frame(), (wire.RESP, 1, b"abc"))
        self.assertEqual(reader.read_frame(), (wire.BLOB, 2, b"\x00" * 500))
        with self.assertRaises(wire.ConnectionClosed):
            reader.read_frame()

    def test_truncated_and_empty_streams(self):
        partial = wire.encode_frame(wire.RESP, 1, b"abcdef")[:9]
        with self.assertRaises(wire.WireError):
            wire.FrameReader(io.BytesIO(partial)).read_frame()
        with self.assertRaises(wire.ConnectionClosed):
            wire.FrameReader(io.BytesIO(b"")).read_frame()

    def test_channel_json_blob_and_error_paths(self):
        def handler(op, params, blob):
            if op == "echo":
                return {"op": op, "params": params, "blob_len": len(blob), "blob_sha": hashlib.sha256(blob).hexdigest()}
            if op == "blob":
                return bytes(range(256)) * 4096
            if op == "boom":
                raise AgentError("nope", "self destruct")
            if op == "plain_boom":
                raise KeyError("missing")
            raise AssertionError(op)

        with ServePair(handler) as pair:
            payload = os.urandom(70000)
            res = pair.client.call("echo", {"x": 1}, blob=payload)
            self.assertEqual(res["params"], {"x": 1})
            self.assertEqual(res["blob_len"], len(payload))
            self.assertEqual(res["blob_sha"], hashlib.sha256(payload).hexdigest())
            big = pair.client.call("blob")
            self.assertEqual(len(big), 256 * 4096)
            with self.assertRaises(wire.RemoteError) as ctx:
                pair.client.call("boom")
            self.assertEqual(ctx.exception.code, "nope")
            self.assertIn("self destruct", ctx.exception.message)
            with self.assertRaises(wire.RemoteError) as ctx:
                pair.client.call("plain_boom")
            self.assertEqual(ctx.exception.code, "KeyError")

    def test_server_reports_bad_request_for_garbage(self):
        with ServePair(lambda op, p, b: {"ok": True}) as pair:
            pair.client.send_frame(wire.REQ, 1, b"\x00\x00\x00\x50{}")  # JSON length far past the frame
            with self.assertRaises(wire.RemoteError) as ctx:
                pair.client._await(1)
            self.assertEqual(ctx.exception.code, "bad_request")
            self.assertEqual(pair.client.call("ping"), {"ok": True})

    def test_server_survives_peer_disconnect_mid_reply(self):
        with ServePair(lambda op, p, b: {"x": "y" * 100000}) as pair:
            self.assertEqual(pair.client.call("a")["x"][:2], "y" * 2)
            pair.left.shutdown(socket.SHUT_RDWR)
            pair.thread.join(timeout=5)
            self.assertFalse(pair.thread.is_alive())


# ---------------------------------------------------------------------------------------------
# boot_a assembly from prebuilt parts
# ---------------------------------------------------------------------------------------------

class BootPartsTests(unittest.TestCase):
    def test_shipping_image_from_parts(self):
        image = boot_parts.assemble_boot_a(synth_parts(), tbp.synth_stock_boot(), system_uuid=UUID_A)
        self.assertEqual(len(image), bp.PARTITION_BYTES)
        check = boot_parts.verify_boot_a(image, system_uuid=UUID_A)
        self.assertTrue(check["ok"], check["problems"])
        z = check["zhyb"]
        self.assertEqual(z["system_uuid"], UUID_A)
        self.assertEqual(z["cmdline_len"], 984)
        self.assertNotIn("sm8750-usb-shell", z["cmdline"])
        self.assertTrue(check["parsed"]["stage0"])

    def test_debug_image_and_policy(self):
        image = boot_parts.assemble_boot_a(synth_parts(), tbp.synth_stock_boot(), debug=True, system_uuid=UUID_A)
        self.assertTrue(boot_parts.verify_boot_a(image, debug=True, system_uuid=UUID_A)["ok"])
        shipping_view = boot_parts.verify_boot_a(image, debug=False, system_uuid=UUID_A)
        self.assertFalse(shipping_view["ok"])
        self.assertTrue(any("usb-shell" in p for p in shipping_view["problems"]))
        wrong_uuid = boot_parts.verify_boot_a(image, debug=True, system_uuid=UUID_B)
        self.assertFalse(wrong_uuid["ok"])
        self.assertTrue(any("System UUID" in p for p in wrong_uuid["problems"]))

    def test_parts_validation_messages(self):
        parts = synth_parts()
        del parts[boot_parts.STAGE0]
        self.assertIn(f"missing part: {boot_parts.STAGE0}", boot_parts.check_parts(parts))
        parts = synth_parts()
        parts[boot_parts.FRAME_MACOS] = parts[boot_parts.FRAME_MACOS][:-4]
        self.assertTrue(any("menu_macos" in p for p in boot_parts.check_parts(parts)))
        parts = synth_parts()
        del parts[boot_parts.KC_RAW]
        self.assertTrue(any("kernelcollection" in p for p in boot_parts.check_parts(parts)))
        with self.assertRaises(boot_parts.PartsError):
            boot_parts.build_payload(parts)

    def test_precompressed_kc_needs_no_lz4_cli(self):
        if not lz4_path():
            self.skipTest("lz4 CLI not installed (needed only to build the fixture)")
        raw = b"\x5a\xc3" * 3000
        proc = subprocess.run([lz4_path(), "-9", "-BI", "--no-frame-crc", "--content-size", "-c"],
                              input=raw, capture_output=True)
        if proc.returncode != 0 or not proc.stdout:
            # stdin mode may omit content size; use a file
            with tempfile.TemporaryDirectory() as td:
                src = Path(td) / "kc.bin"
                src.write_bytes(raw)
                proc = subprocess.run([lz4_path(), "-9", "-BI", "--no-frame-crc", "--content-size", "-c", str(src)],
                                      capture_output=True, check=True)
        parts = synth_parts(compress=True)
        parts[boot_parts.KC_LZ4] = proc.stdout
        parts[boot_parts.KC_RAW_SIZE] = str(len(raw)).encode()
        original = bp.shutil.which
        bp.shutil.which = lambda name: None  # prove the .lz4 path never shells out
        try:
            image = boot_parts.assemble_boot_a(parts, tbp.synth_stock_boot(), system_uuid=UUID_A)
        finally:
            bp.shutil.which = original
        self.assertTrue(boot_parts.verify_boot_a(image, system_uuid=UUID_A)["ok"])
        # without raw_size it must be rejected, not guessed
        bad = dict(parts)
        del bad[boot_parts.KC_RAW_SIZE]
        self.assertTrue(any("raw_size" in p for p in boot_parts.check_parts(bad)))


# ---------------------------------------------------------------------------------------------
# agent + session end to end
# ---------------------------------------------------------------------------------------------

class ModeATests(E2EBase):
    def test_mode_a_end_to_end(self):
        disk_path = self.tmp / "stock.img"
        disk_fixture.make_disk(disk_path, BOARD)
        boot_a = MemDisk(BOOT_BYTES, b"\x11\x22\x33\x44")
        boot_b = MemDisk(BOOT_BYTES, b"\x55\x66\x77\x88")
        original_boot_a = bytes(boot_a.buf)
        original_boot_b = bytes(boot_b.buf)
        with FileDisk(disk_path) as ro:
            protected_before = [ro.read(p.first * SECTOR, min(4096, (p.last - p.first + 1) * SECTOR))
                                for p in BOARD.protected]
            original_gpt_primary = ro.read(SECTOR, 5 * SECTOR)
        resized = []
        work = self.tmp / "work"
        with Rig(disk_path, boot_a, boot_b, workdir=work, chunk=small_chunk(), resized=resized) as rig:
            store = rig.session.run("A", store=lambda plan: self.store_payload(plan["geometry"]),
                                    boot_image=self.boot_image, system_uuid=UUID_A,
                                    userdata_used_bytes=USED_20G, userdata_fs="ext4")
            self.assertEqual(store["mode"], "A")
            self.assertTrue(store["final"]["done"])
            self.assertEqual(resized, [(store["plan"]["userdata"]["new_bytes"], "ext4")])
            final = store["final"]
            self.assertTrue(final["store"]["valid"])
            self.assertEqual(final["boot_a_sha256"], hashlib.sha256(self.boot_image).hexdigest())
            self.assertEqual(store["boot"]["system_uuid"], UUID_A)
            # agent state is terminal
            self.assertEqual(rig.call("status")["state"], "done")
            # backup files persisted and intact
            bdir = work / "backup"
            manifest = json.loads((bdir / "backup.json").read_text())
            self.assertEqual(set(manifest["items"]), {"mbr", "gpt_primary", "gpt_backup", "boot_a", "boot_b"})
            for name, item in manifest["items"].items():
                data = (bdir / item["file"]).read_bytes()
                self.assertEqual(len(data), item["size"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["sha256"])
            self.assertEqual((bdir / "boot_a.bin").read_bytes(), original_boot_a)
            self.assertEqual((bdir / "boot_b.bin").read_bytes(), original_boot_b)
            # the GPT backup is the pre-install table (the live GPT has since changed)
            self.assertEqual((bdir / "gpt_primary.bin").read_bytes(), original_gpt_primary)
            with FileDisk(disk_path) as after:
                self.assertNotEqual(after.read(SECTOR, 5 * SECTOR), original_gpt_primary)
        # disk post-conditions
        with FileDisk(disk_path) as disk:
            table = read_table(disk, sector=SECTOR)
            info = disk_fixture_info(disk)
            self.assertTrue(info["ok"], info["problems"])
            self.assertEqual(info["layout"], "dual")
            plan_macos = store["plan"]["macos"]
            self.assertEqual((info["macos"]["first"], info["macos"]["last"]), (plan_macos["first"], plan_macos["last"]))
            self.assertEqual(info["macos"]["size_bytes"], plan_macos["size_bytes"])
            verify = verify_store(disk, info["macos"]["first"], info["macos"]["size_bytes"], sector=SECTOR)
            self.assertTrue(verify["valid"], verify)
            self.assertEqual(table.source, "primary")
            protected_after = [disk.read(p.first * SECTOR, min(4096, (p.last - p.first + 1) * SECTOR))
                               for p in BOARD.protected]
            self.assertEqual(protected_before, protected_after)
        self.assertEqual(bytes(boot_a.buf), self.boot_image)
        self.assertEqual(bytes(boot_b.buf), original_boot_b)

    def test_mode_a_deferred_flash_waits_for_confirmation(self):
        disk_path = self.tmp / "stock_defer.img"
        disk_fixture.make_disk(disk_path, BOARD)
        boot_a = MemDisk(BOOT_BYTES, b"\x21\x22\x23\x24")
        original_boot_a = bytes(boot_a.buf)
        boot_b = MemDisk(BOOT_BYTES)
        resized = []
        work = self.tmp / "work_defer"
        with Rig(disk_path, boot_a, boot_b, workdir=work, chunk=small_chunk(), resized=resized) as rig:
            first = rig.session.run("A", store=lambda plan: self.store_payload(plan["geometry"]),
                                    boot_image=self.boot_image, system_uuid=UUID_A,
                                    userdata_used_bytes=USED_20G, userdata_fs="ext4", flash_boot=False)
            self.assertTrue(first["pending_boot"])
            self.assertIsNone(first["boot"])
            self.assertIsNone(first["final"])
            self.assertEqual(first["state"], "sealed")
            # GPT is written and the store sealed, but boot_a is untouched
            self.assertTrue(first["gpt"]["applied"])
            self.assertTrue(first["store"]["seal"]["sealed"])
            self.assertEqual(bytes(boot_a.buf), original_boot_a)
            with FileDisk(disk_path) as probe:
                self.assertEqual(disk_fixture_info(probe)["layout"], "dual")
            # user confirms after the zero-flash test boot -> second phase commits boot_a
            second = rig.session.flash_boot(self.boot_image)
            self.assertTrue(second["final"]["done"])
            self.assertEqual(second["boot"]["sha256"], hashlib.sha256(self.boot_image).hexdigest())
            self.assertEqual(rig.call("status")["state"], "done")
        with FileDisk(disk_path) as disk:
            info = disk_fixture_info(disk)
            self.assertTrue(verify_store(disk, info["macos"]["first"], info["macos"]["size_bytes"],
                                         sector=SECTOR)["valid"])
        self.assertEqual(bytes(boot_a.buf), self.boot_image)

    def test_mode_a_refuses_non_stock_and_unknown_usage(self):
        disk_path = self.tmp / "stock.img"
        disk_fixture.make_disk(disk_path, BOARD)
        boot_a = MemDisk(BOOT_BYTES)
        boot_b = MemDisk(BOOT_BYTES)
        with Rig(disk_path, boot_a, boot_b, workdir=self.tmp / "w", chunk=small_chunk()) as rig:
            # no ext4 superblock in the fixture and no explicit usage -> agent must refuse
            with self.assertRaises(wire.RemoteError) as ctx:
                rig.session.plan("A")
            self.assertEqual(ctx.exception.code, "userdata_unknown")
            # mode B on a stock tablet must be refused with a plan error
            with self.assertRaises(wire.RemoteError) as ctx:
                rig.session.plan("B")
            self.assertEqual(ctx.exception.code, "plan_failed")
            # wrong product on hello
        with Rig(disk_path, boot_a, boot_b, workdir=self.tmp / "w2", chunk=small_chunk(),
                 product="TB999ZZ") as rig:
            with self.assertRaises(wire.RemoteError) as ctx:
                rig.session.hello()
            self.assertEqual(ctx.exception.code, "wrong_device")


def disk_fixture_info(disk) -> dict:
    """Inspection fields as a plain dict (ok/layout/problems/userdata/macos/...)."""
    from foxshuo.device_check import inspect_table
    return dict(inspect_table(read_table(disk, sector=SECTOR), BOARD).__dict__)


class ModeBAndCTests(E2EBase):
    def test_mode_b_keeps_gpt_and_rewrites_store_boot(self):
        disk_path = self.tmp / "dual.img"
        make_dual_disk(disk_path)
        boot_a = MemDisk(BOOT_BYTES, b"\x01\x02\x03\x04")
        boot_b = MemDisk(BOOT_BYTES, b"\x09\x08\x07\x06")
        original_boot_b = bytes(boot_b.buf)
        with FileDisk(disk_path) as original_disk:
            head_before = original_disk.read(0, 8 * SECTOR)
            tail_before = original_disk.read(disk_path.stat().st_size - 8 * SECTOR, 8 * SECTOR)
        work = self.tmp / "workB"
        with Rig(disk_path, boot_a, boot_b, workdir=work, chunk=small_chunk()) as rig:
            # mode B never writes the GPT even if asked to apply_gpt
            result = rig.session.run("B", store=lambda plan: self.store_payload(plan["geometry"], (0, 9)),
                                     boot_image=self.boot_image, system_uuid=UUID_A)
            self.assertIsNone(result["gpt"])
            self.assertEqual(result["plan"]["partition_table"], "unchanged")
            self.assertTrue(result["final"]["done"])
            with self.assertRaises(wire.RemoteError) as ctx:
                rig.call("apply_gpt")
            self.assertEqual(ctx.exception.code, "state_error")
        with FileDisk(disk_path) as anchor:
            self.assertEqual(anchor.read(0, 8 * SECTOR), head_before)
            self.assertEqual(anchor.read(disk_path.stat().st_size - 8 * SECTOR, 8 * SECTOR), tail_before)
            info = disk_fixture_info(anchor)
            self.assertEqual(info["layout"], "dual")
            verify = verify_store(anchor, info["macos"]["first"], info["macos"]["size_bytes"], sector=SECTOR)
            self.assertTrue(verify["valid"], verify)
            self.assertEqual(verify["present"], 4)  # two runs of two pages
        self.assertEqual(bytes(boot_b.buf), original_boot_b)
        self.assertEqual(bytes(boot_a.buf), self.boot_image)

    def test_mode_c_touches_only_boot_a(self):
        disk_path = self.tmp / "dual_c.img"
        make_dual_disk(disk_path)
        with FileDisk(disk_path) as probe:
            info = disk_fixture_info(probe)
        macos_off = info["macos"]["first"] * SECTOR
        with FileDisk(disk_path, writable=True) as disk:
            disk.write(macos_off, b"\xde\xad\xbe\xef" * 1024)
            disk.flush()
            region_before = disk.read(macos_off, 65536)
        with FileDisk(disk_path) as probe:
            gpt_before_head = probe.read(0, 8 * SECTOR)
        boot_a = MemDisk(BOOT_BYTES, b"\xaa\xbb\xcc\xdd")
        boot_b = MemDisk(BOOT_BYTES, b"\xee\xff\x00\x11")
        with Rig(disk_path, boot_a, boot_b, workdir=self.tmp / "workC", chunk=small_chunk()) as rig:
            result = rig.session.run("C", boot_image=self.boot_image_b, system_uuid=UUID_B)
            self.assertIsNone(result["gpt"])
            self.assertIsNone(result["store"])
            self.assertEqual(result["boot"]["system_uuid"], UUID_B)
            self.assertNotEqual(result["boot"]["sha256"], hashlib.sha256(self.boot_image).hexdigest())
            # mode C must never open the store
            with self.assertRaises(wire.RemoteError) as ctx:
                rig.call("store_begin", {})
            self.assertEqual(ctx.exception.code, "state_error")
        with FileDisk(disk_path) as disk:
            self.assertEqual(disk.read(macos_off, 65536), region_before)
            self.assertEqual(disk.read(0, 8 * SECTOR), gpt_before_head)
        self.assertEqual(bytes(boot_a.buf), self.boot_image_b)


class GateTests(E2EBase):
    def setUp(self):
        super().setUp()
        self.disk_path = self.tmp / "dual.img"
        make_dual_disk(self.disk_path)
        self.boot_a = MemDisk(BOOT_BYTES, b"\x31\x32\x33\x34")
        self.boot_b = MemDisk(BOOT_BYTES, b"\x41\x42\x43\x44")
        self.rig = Rig(self.disk_path, self.boot_a, self.boot_b, workdir=self.tmp / "work", chunk=small_chunk())
        self.addCleanup(self.rig.close)

    def remote_code(self, op, params=None, blob=b""):
        with self.assertRaises(wire.RemoteError) as ctx:
            self.rig.call(op, params, blob)
        return ctx.exception.code

    def test_backup_gates_every_write(self):
        self.rig.session.plan("C", debug=False, system_uuid=UUID_A)
        self.assertEqual(self.remote_code("store_begin", {}, b"\x00" * PAGE), "not_allowed")
        self.rig.call("boot_begin", {"size": BOOT_BYTES})
        self.rig.call("boot_chunk", {"offset": 0}, self.boot_image[:1024])
        self.assertEqual(self.remote_code("boot_chunk", {"offset": 0}, b"x"), "bad_request")
        self.assertEqual(self.remote_code("boot_finish"), "bad_image")  # incomplete upload
        self.assertEqual(self.remote_code("finalize"), "state_error")

    def test_backup_digest_and_range_errors(self):
        info = self.rig.call("backup_info")
        self.assertFalse(info["complete"])
        self.assertEqual([i["name"] for i in info["items"]], ["mbr", "gpt_primary", "gpt_backup", "boot_a", "boot_b"])
        self.assertEqual(self.remote_code("backup_read", {"name": "nope", "offset": 0, "length": 1}),
                         "unknown_backup_item")
        self.assertEqual(self.remote_code("backup_read", {"name": "boot_a", "offset": BOOT_BYTES - 4, "length": 8}),
                         "bad_request")
        self.assertEqual(self.remote_code("backup_read", {"name": "boot_a", "offset": 0, "length": 2 * 1024 * 1024 + 1}),
                         "bad_request")
        sha_boot_a = [i["sha256"] for i in info["items"] if i["name"] == "boot_a"][0]
        self.assertEqual(self.remote_code("backup_ack", {"entries": {"boot_a": "0" * 64}}), "backup_digest_mismatch")
        self.assertEqual(self.remote_code("backup_ack", {"entries": {"nope": "0" * 64}}), "unknown_backup_item")
        ack = self.rig.call("backup_ack", {"entries": {"boot_a": sha_boot_a}})
        self.assertFalse(ack["complete"])
        self.assertIn("gpt_primary", ack["missing"])

    def test_full_backup_then_tampered_boot_images_rejected(self):
        self.rig.session.plan("C", debug=False, system_uuid=UUID_A)
        manifest = self.rig.session.backup()
        self.assertIn("gpt_primary", manifest["items"])
        before = bytes(self.boot_a.buf)
        # 1) tampered image breaks the AVB digest
        tampered = bytearray(self.boot_image)
        tampered[0x100] ^= 0xFF
        self.upload(tampered)
        self.assertEqual(self.remote_code("boot_finish"), "avb_invalid")
        # 2) debug cmdline (sm8750-usb-shell) rejected when the plan is not debug
        debug_image = boot_parts.assemble_boot_a(synth_parts(), tbp.synth_stock_boot(), debug=True,
                                                 system_uuid=UUID_A)
        self.upload(debug_image)
        self.assertEqual(self.remote_code("boot_finish"), "cmdline_invalid")
        # 3) wrong System UUID rejected
        self.upload(self.boot_image_b)
        self.assertEqual(self.remote_code("boot_finish"), "system_uuid_mismatch")
        # nothing was written by any of the rejected uploads
        self.assertEqual(bytes(self.boot_a.buf), before)
        # 4) the right image is accepted; afterwards every further write is refused
        self.upload(self.boot_image)
        res = self.rig.call("boot_finish")
        self.assertTrue(res["verified"])
        self.assertEqual(self.remote_code("boot_begin", {"size": BOOT_BYTES}), "state_error")
        self.assertEqual(self.remote_code("plan", {"mode": "C"}), "state_error")
        final = self.rig.call("finalize")
        self.assertTrue(final["done"])
        self.assertEqual(self.remote_code("finalize"), "state_error")

    def test_replan_after_gpt_is_refused(self):
        stock = self.tmp / "stock_a.img"
        disk_fixture.make_disk(stock, BOARD)
        with Rig(stock, MemDisk(BOOT_BYTES), MemDisk(BOOT_BYTES), workdir=self.tmp / "wa", chunk=small_chunk()) as rig:
            rig.session.plan("A", userdata_used_bytes=USED_20G)
            rig.session.backup()
            res = rig.call("apply_gpt")
            self.assertTrue(res["applied"])
            for op, params in (("plan", {"mode": "A", "userdata_used_bytes": USED_20G}), ("apply_gpt", {})):
                with self.assertRaises(wire.RemoteError) as ctx:
                    rig.call(op, params)
                self.assertEqual(ctx.exception.code, "state_error", op)

    def upload(self, image, chunk=4 * 1024 * 1024):
        self.rig.call("boot_begin", {"size": len(image)})
        off = 0
        while off < len(image):
            self.rig.call("boot_chunk", {"offset": off}, image[off:off + chunk])
            off += chunk

    def test_session_detects_corrupted_backup_transfer(self):
        self.rig.session.plan("C")
        original = self.rig.session.call
        state = {"flipped": False}

        def flaky(op, params=None, *, blob=b""):
            res = original(op, params, blob=blob)
            if op == "backup_read" and not state["flipped"]:
                state["flipped"] = True
                res = bytes([res[0] ^ 0xFF]) + res[1:]
            return res

        self.rig.session.call = flaky
        with self.assertRaises(SessionError) as ctx:
            self.rig.session.backup()
        self.assertIn("digest mismatch", str(ctx.exception))
        # the agent was never told the backup is complete
        self.rig.session.call = original
        self.assertFalse(self.rig.call("backup_info")["complete"])
        with self.assertRaises(SessionError):
            self.rig.session.backup()  # existing non-empty backup dir is not overwritten silently

    def test_deferred_flash_two_phase_mode_c(self):
        before = bytes(self.boot_a.buf)
        first = self.rig.session.run("C", boot_image=self.boot_image, system_uuid=UUID_A, flash_boot=False)
        self.assertTrue(first["pending_boot"])
        self.assertIsNone(first["boot"])
        self.assertEqual(first["state"], "backed_up")
        self.assertEqual(bytes(self.boot_a.buf), before)  # boot_a NOT written in phase 1
        self.assertTrue((self.tmp / "work" / "backup" / "backup.json").is_file())
        second = self.rig.session.flash_boot(self.boot_image)
        self.assertTrue(second["final"]["done"])
        self.assertEqual(bytes(self.boot_a.buf), self.boot_image)
        self.assertEqual(self.rig.call("status")["state"], "done")

    def test_session_fails_before_any_write_when_boot_image_invalid(self):
        good = bytearray(self.boot_image)
        good[PAGE + 100] ^= 0x01  # inside the kernel region covered by the AVB hash descriptor
        with self.assertRaises(SessionError) as ctx:
            self.rig.session.run("C", boot_image=bytes(good), system_uuid=UUID_A)
        self.assertIn("boot_a image rejected", str(ctx.exception))
        self.assertEqual(self.rig.call("backup_info")["acked"], [])
        self.assertFalse(self.rig.call("status")["sealed"])


# ---------------------------------------------------------------------------------------------
# CLI smoke tests
# ---------------------------------------------------------------------------------------------

class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="foxshuo_cli_")
        self.tmp = Path(self._tmp.name)
        self.env = dict(os.environ, PYTHONPATH=str(V2 / "src" / "installer"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_agent_serve_over_stdio(self):
        disk_path = self.tmp / "dual.img"
        make_dual_disk(disk_path)
        boot_a = self.tmp / "boot_a.bin"
        boot_a.write_bytes(b"\xaa" * BOOT_BYTES)
        proc = subprocess.Popen(
            [sys.executable, "-m", "foxshuo", "agent-serve", "--disk", str(disk_path),
             "--boot-a", str(boot_a), "--product", "TB378FC", "--serial", "SIM0001"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, cwd=str(V2))
        try:
            channel = wire.Channel(proc.stdout, proc.stdin, name="stdio")
            hello = channel.call("hello")
            self.assertEqual(hello["model"], "Lenovo TB378FC")
            self.assertEqual(hello["serial"], "SIM0001")
            info = channel.call("inspect")
            self.assertTrue(info["ok"])
            self.assertEqual(info["layout"], "dual")
            with self.assertRaises(wire.RemoteError) as ctx:
                channel.call("store_begin", {})
            self.assertEqual(ctx.exception.code, "state_error")
        finally:
            proc.stdin.close()
            proc.wait(timeout=15)
            stderr = proc.stderr.read().decode("utf-8", "replace")
            proc.stdout.close()
            proc.stderr.close()
        self.assertEqual(proc.returncode, 0, stderr)

    def test_sim_cli_mode_c_from_parts(self):
        disk_path = self.tmp / "dual.img"
        make_dual_disk(disk_path)
        parts_dir = self.tmp / "parts"
        for name, data in synth_parts(compress=True).items():
            path = parts_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if lz4_path():
            raw = b"\x5a" * 4096
            src = self.tmp / "kc.bin"
            src.write_bytes(raw)
            proc = subprocess.run([lz4_path(), "-9", "-BI", "--no-frame-crc", "--content-size", "-c", str(src)],
                                  capture_output=True, check=True)
            (parts_dir / boot_parts.KC_LZ4).write_bytes(proc.stdout)
            (parts_dir / boot_parts.KC_RAW_SIZE).write_text(str(len(raw)))
        else:
            (parts_dir / boot_parts.KC_RAW).write_bytes(b"\x5a" * 4096)
        boot_a = self.tmp / "boot_a.bin"
        stock = tbp.synth_stock_boot()
        boot_a.write_bytes(stock + bytes(BOOT_BYTES - len(stock)))
        boot_b = self.tmp / "boot_b.bin"
        boot_b.write_bytes(b"\x00" * BOOT_BYTES)
        work = self.tmp / "work"
        res = subprocess.run(
            [sys.executable, "-m", "foxshuo", "sim", "--disk", str(disk_path), "--boot-a", str(boot_a),
             "--boot-b", str(boot_b), "--mode", "c", "--parts", str(parts_dir), "--work", str(work),
             "--system-uuid", UUID_A, "--json"],
            capture_output=True, text=True, env=self.env, cwd=str(V2))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        summary = json.loads(res.stdout)
        self.assertEqual(summary["mode"], "C")
        self.assertTrue(summary["final"]["done"])
        self.assertTrue(summary["final"]["store"] is None)
        self.assertTrue((work / "backup" / "backup.json").is_file())
        self.assertEqual(boot_a.stat().st_size, BOOT_BYTES)
        self.assertEqual(boot_a.read_bytes()[:8], bp.BOOT_MAGIC)
        self.assertEqual(boot_b.read_bytes(), b"\x00" * BOOT_BYTES)

    def test_boot_b_is_opened_read_only(self):
        source = (V2 / "src" / "installer" / "foxshuo" / "cli.py").read_text(encoding="utf-8")
        self.assertNotIn("open_disk(args.boot_b, writable=True)", source)
        self.assertEqual(source.count("open_disk(args.boot_b, writable=False)"), 2)

    def test_sim_cli_two_phase_no_flash_then_confirm(self):
        disk_path = self.tmp / "dual.img"
        make_dual_disk(disk_path)
        parts_dir = self.tmp / "parts2"
        for name, data in synth_parts(compress=True).items():
            path = parts_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if lz4_path():
            raw = b"\x5b" * 2048
            src = self.tmp / "kc2.bin"
            src.write_bytes(raw)
            proc = subprocess.run([lz4_path(), "-9", "-BI", "--no-frame-crc", "--content-size", "-c", str(src)],
                                  capture_output=True, check=True)
            (parts_dir / boot_parts.KC_LZ4).write_bytes(proc.stdout)
            (parts_dir / boot_parts.KC_RAW_SIZE).write_text(str(len(raw)))
        else:
            (parts_dir / boot_parts.KC_RAW).write_bytes(b"\x5b" * 2048)
        stock = tbp.synth_stock_boot()
        boot_a = self.tmp / "boot_a2.bin"
        boot_a.write_bytes(stock + bytes(BOOT_BYTES - len(stock)))
        work = self.tmp / "work2"
        base = [sys.executable, "-m", "foxshuo", "sim", "--disk", str(disk_path), "--boot-a", str(boot_a),
                "--mode", "c", "--parts", str(parts_dir), "--work", str(work), "--system-uuid", UUID_A]
        # phase 1 only: boot_a file must stay the stock image
        res = subprocess.run(base + ["--no-flash-boot", "--json"], capture_output=True, text=True,
                             env=self.env, cwd=str(V2))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        summary = json.loads(res.stdout)
        self.assertTrue(summary["pending_boot"])
        self.assertEqual(summary["final"], None)
        self.assertEqual(boot_a.read_bytes(), stock + bytes(BOOT_BYTES - len(stock)))
        # both phases in one process (simulates: stop -> fastboot boot verified -> user confirms)
        shutil.rmtree(work, ignore_errors=True)
        res = subprocess.run(base + ["--no-flash-boot", "--confirm-flash", "--json"], capture_output=True,
                             text=True, env=self.env, cwd=str(V2))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        summary = json.loads(res.stdout)
        self.assertFalse(summary["pending_boot"])
        self.assertTrue(summary["final"]["done"])
        self.assertEqual(boot_a.read_bytes()[:8], bp.BOOT_MAGIC)
        self.assertIn("免刷验证", res.stderr)

    def test_sim_cli_dry_run_mode_a(self):
        disk_path = self.tmp / "stock.img"
        disk_fixture.make_disk(disk_path, BOARD)
        boot_a = self.tmp / "boot_a.bin"
        boot_a.write_bytes(b"\x00" * 4096)
        res = subprocess.run(
            [sys.executable, "-m", "foxshuo", "sim", "--disk", str(disk_path), "--boot-a", str(boot_a),
             "--mode", "A", "--dry-run", "--userdata-used-bytes", str(USED_20G)],
            capture_output=True, text=True, env=self.env, cwd=str(V2))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("SIMULATION OK: mode A dry_run=True", res.stdout)
        self.assertIn("macos", res.stdout)


class ScratchAndFirmwareRpcTests(unittest.TestCase):
    def test_scratch_stream_resume_and_security_guards(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_scratch_") as td:
            tmp = Path(td)
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            scratch_dir = tmp / "scratch_mount"
            boot_a_img = tbp.synth_stock_boot()
            boot_a_disk = MemDisk(bp.PARTITION_BYTES)
            boot_a_disk.write(0, boot_a_img)
            rig = Rig(disk_path, boot_a=boot_a_disk, workdir=tmp / "work")
            rig.agent.scratch_dir_override = scratch_dir
            try:
                # Must backup + plan first
                rig.session.hello()
                rig.session.inspect()
                rig.session.plan("B")
                rig.session.backup()

                # Seed a fake header at macos partition block 0 so we verify op_scratch_prepare clears it
                part_base = rig.agent.macos_first * BOARD.sector_bytes
                rig.disk.write(part_base, b"SHNGDATA" + b"\x11" * 64)
                prep = rig.call("scratch_prepare", {"build": "26C91"})
                self.assertEqual(prep["state"], "override")
                self.assertGreaterEqual(prep["scratch_bytes"], 20 * (1 << 30))
                self.assertEqual(rig.disk.read(part_base, 8), b"\x00" * 8)

                # Path traversal rejected
                with self.assertRaises(wire.RemoteError):
                    rig.call("scratch_open", {"name": "../escape", "size": 4, "sha256": "0" * 64})

                # Stream two files via HostSession.upload_scratch_files
                src_dir = tmp / "host_src"
                src_dir.mkdir()
                f1 = src_dir / "a.bin"
                f1.write_bytes(b"hello-scratch-" * 50)
                f2 = src_dir / "sub.bin"
                f2.write_bytes(b"second-file-" * 30)
                res = rig.session.upload_scratch_files({"apple/a.bin": f1, "prebuilt/sub.bin": f2})
                self.assertEqual(res["count"], 2)
                self.assertEqual((scratch_dir / "apple/a.bin").read_bytes(), f1.read_bytes())
                self.assertEqual((scratch_dir / "prebuilt/sub.bin").read_bytes(), f2.read_bytes())

                # Simulate partial upload resume for a new file
                f3 = src_dir / "resume.bin"
                data3 = b"ABCDEFGH" * 256
                f3.write_bytes(data3)
                import hashlib
                sha3 = hashlib.sha256(data3).hexdigest()
                (scratch_dir / "apple/resume.bin.part").write_bytes(data3[:512])
                opened = rig.call("scratch_open", {"name": "apple/resume.bin", "size": len(data3), "sha256": sha3})
                self.assertFalse(opened["already_present"])
                self.assertEqual(opened["received"], 512)
                rig.call("scratch_chunk", {"name": "apple/resume.bin", "offset": 512}, blob=data3[512:])
                fin = rig.call("scratch_finish", {"name": "apple/resume.bin"})
                self.assertTrue(fin["ok"])
                self.assertEqual((scratch_dir / "apple/resume.bin").read_bytes(), data3)

                # Already-present short circuit
                opened2 = rig.call("scratch_open", {"name": "apple/resume.bin", "size": len(data3), "sha256": sha3})
                self.assertTrue(opened2["already_present"])
            finally:
                rig.close()

    def test_extract_firmware_rpc_reports_missing_and_extracts(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_fw_rpc_") as td:
            tmp = Path(td)
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            boot_a_img = tbp.synth_stock_boot()
            boot_a_disk = MemDisk(bp.PARTITION_BYTES)
            boot_a_disk.write(0, boot_a_img)
            rig = Rig(disk_path, boot_a=boot_a_disk, workdir=tmp / "work")
            try:
                with self.assertRaises(wire.RemoteError) as ctx:
                    rig.call("extract_firmware", {})
                self.assertEqual(ctx.exception.code, "firmware_source_missing")

                # Verify op_extract_firmware delegates cleanly to firmware_extract
                fake_summary = {"ok": True, "files": [{"name": "a.mbn"}]}
                with mock.patch("foxshuo.firmware_extract.extract_firmware", return_value=fake_summary) as m:
                    out = rig.call("extract_firmware", {"modem_image": "/dev/loop0", "vendor_image": "/dev/loop1"})
                self.assertEqual(out, fake_summary)
                m.assert_called_once()
                ins = rig.call("inspect")
                self.assertIn("diagnostics", ins)
                self.assertIn("tools", ins["diagnostics"])
            finally:
                rig.close()

    def test_encrypted_stock_userdata_requires_erase_userdata_flag(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_enc_stock_") as td:
            tmp = Path(td)
            disk_path = tmp / "stock.img"
            disk_fixture.make_disk(disk_path, BOARD)
            # Fill userdata header with high-entropy bytes (encrypted Android metadata_encryption simulation)
            with FileDisk(disk_path, writable=True) as d:
                off = BOARD.userdata_first * BOARD.sector_bytes
                d.write(off, b"\x9e\x31\xfa\x44" * 2048)
                d.flush()
            boot_a_img = tbp.synth_stock_boot()
            boot_a_disk = MemDisk(bp.PARTITION_BYTES)
            boot_a_disk.write(0, boot_a_img)
            rig = Rig(disk_path, boot_a=boot_a_disk, workdir=tmp / "work")
            try:
                ins = rig.call("inspect")
                self.assertTrue(ins["diagnostics"]["userdata_probe"]["encrypted_candidate"])
                with self.assertRaises(wire.RemoteError) as ctx:
                    rig.call("plan", {"mode": "A", "macos_gib": 96})
                self.assertEqual(ctx.exception.code, "userdata_unknown")
                planned = rig.call("plan", {"mode": "A", "macos_gib": 96, "erase_userdata": True})
                self.assertEqual(planned["mode"], "A")
                self.assertTrue(any("userdata + metadata" in s or "wipe" in s for s in planned["shrink"]))
                # dry_run session should succeed with estimate_only so user can inspect capacity before checking erase
                dry = rig.session.run("A", dry_run=True, macos_gib=96)
                self.assertTrue(dry["dry_run"])
                self.assertTrue(dry["plan"]["requires_erase_userdata"])
                # allow_existing_backup=True (used by --flash-only across tablet reboots) reuses backup safely
                b1 = rig.session.backup()
                self.assertEqual(b1["schema"], 1)
                self.assertIn("boot_a", b1["items"])
                b2 = rig.session.backup(allow_existing=True)
                self.assertEqual(b2["items"]["boot_a"]["sha256"], b1["items"]["boot_a"]["sha256"])
            finally:
                rig.close()

    def test_64gib_scratch_layout_fits_peak_aea_decrypt(self):
        from foxshuo.agent import TabletAgent
        from foxshuo.disk import FileDisk
        from foxshuo.store import StoreGeometry
        with tempfile.TemporaryDirectory(prefix="foxshuo_64g_layout_") as td:
            tmp = Path(td)
            disk_path = tmp / "dual.img"
            make_dual_disk(disk_path)
            disk = FileDisk(disk_path, writable=True)
            try:
                agent = TabletAgent(disk, BOARD, boot_a=MemDisk(BOOT_BYTES))
                agent.geometry = StoreGeometry(64 * (1 << 30))
                first_byte, workspace, scratch = agent._scratch_layout()
                self.assertGreaterEqual(scratch, 28 * (1 << 30))
                self.assertGreaterEqual(workspace, 30 * (1 << 30))
                self.assertLessEqual(first_byte + workspace + scratch, 64 * (1 << 30))
            finally:
                disk.close()

    def test_collect_prebuilt_strips_installer_img_and_resolves_cwd(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_prebuilt_collect_") as td:
            root = Path(td)
            arc = root / "zhiyu-prebuilt-kernel.tar.zst"
            arc.write_bytes(b"zstd-payload")
            man = root / "prebuilt-manifest.json"
            man.write_text("{}\n", encoding="utf-8")
            inst = root / "installer.img"
            inst.write_bytes(b"big-image")
            sha_arc = hashlib.sha256(arc.read_bytes()).hexdigest()
            sha_man = hashlib.sha256(man.read_bytes()).hexdigest()
            sha_inst = hashlib.sha256(inst.read_bytes()).hexdigest()
            sums = root / "PREBUILT-SHA256SUMS"
            sums.write_text(
                f"{sha_arc}  zhiyu-prebuilt-kernel.tar.zst\n"
                f"{sha_man}  prebuilt-manifest.json\n"
                f"{sha_inst}  installer.img\n",
                encoding="utf-8",
            )
            disk_path = root / "stock.img"
            disk_fixture.make_disk(disk_path, BOARD)
            rig = Rig(disk_path, boot_a=MemDisk(BOOT_BYTES), workdir=root / "work")
            try:
                old_cwd = Path.cwd()
                os.chdir(root)
                try:
                    resolved = rig.session._resolve_prebuilt_dir(None)
                finally:
                    os.chdir(old_cwd)
                self.assertEqual(resolved.resolve(), root.resolve())
                collected = rig.session._collect_prebuilt_files(root)
                self.assertNotIn("prebuilt/installer.img", collected)
                self.assertIn("prebuilt/zhiyu-prebuilt-kernel.tar.zst", collected)
                staged_sums = collected["prebuilt/PREBUILT-SHA256SUMS"].read_text(encoding="utf-8")
                self.assertNotIn("installer.img", staged_sums)
                self.assertIn("zhiyu-prebuilt-kernel.tar.zst", staged_sums)
            finally:
                rig.close()

    def test_agent_op_reboot_and_misc_vab_guard(self):
        import struct
        from foxshuo import device_check
        from foxshuo.agent import TabletAgent
        from foxshuo.disk import FileDisk

        buf = bytearray(4096)
        struct.pack_into("<III", buf, device_check.MISC_VAB_OFFSET, device_check.MISC_VAB_MAGIC, 1, 3)
        msg = device_check.check_misc_snapshot(bytes(buf))
        self.assertIsNotNone(msg)
        self.assertIn("Virtual A/B", msg)
        struct.pack_into("<III", buf, device_check.MISC_VAB_OFFSET, device_check.MISC_VAB_MAGIC, 1, 0)
        self.assertIsNone(device_check.check_misc_snapshot(bytes(buf)))

        called = []
        done = threading.Event()
        with tempfile.TemporaryDirectory(prefix="foxshuo_reboot_") as td:
            root = Path(td)
            disk_path = root / "stock.img"
            disk_fixture.make_disk(disk_path, BOARD)
            disk = FileDisk(disk_path, writable=True)
            try:
                agent = TabletAgent(disk, BOARD, boot_a=MemDisk(BOOT_BYTES),
                                    rebooter=lambda tgt: (called.append(tgt), done.set()))
                res = agent.op_reboot({"target": "bootloader"}, b"")
                self.assertTrue(res["rebooting"])
                self.assertEqual(res["target"], "bootloader")
                self.assertTrue(done.wait(timeout=3.0))
                self.assertEqual(called, ["bootloader"])
            finally:
                disk.close()

    def test_backup_retries_once_on_serial_timeout(self):
        with tempfile.TemporaryDirectory(prefix="foxshuo_bk_retry_") as td:
            root = Path(td)
            disk_path = root / "stock.img"
            disk_fixture.make_disk(disk_path, BOARD)
            rig = Rig(disk_path, boot_a=MemDisk(BOOT_BYTES), workdir=root / "work")
            try:
                orig_call = rig.session.call
                tripped = [False]

                def flaky_call(op, params=None, *, blob=b"", on_progress=None):
                    if op == "backup_read" and not tripped[0]:
                        tripped[0] = True
                        raise wire.WireError("simulated transient read timeout")
                    return orig_call(op, params, blob=blob, on_progress=on_progress)

                rig.session.call = flaky_call
                manifest = rig.session.backup()
                self.assertTrue(tripped[0])
                self.assertIn("boot_a", manifest["items"])
            finally:
                rig.close()


if __name__ == "__main__":
    unittest.main()
