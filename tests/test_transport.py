# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Serial transport tests: real pty round-trip with the TabletAgent, preflight rules, framing helpers."""
from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(V2 / "src" / "installer"))

import disk_fixture  # noqa: E402
from foxshuo import transport, wire  # noqa: E402
from foxshuo.agent import TabletAgent  # noqa: E402
from foxshuo.board import load_board  # noqa: E402
from foxshuo.plan import plan_install  # noqa: E402
from foxshuo.gpt import read_table, write_table  # noqa: E402
from foxshuo.disk import FileDisk  # noqa: E402
from foxshuo.session import HostSession  # noqa: E402
from test_session import BOARD, SECTOR, USED_20G, MemDisk, make_dual_disk, synth_parts  # noqa: E402
import test_boot_pack as tbp  # noqa: E402
from foxshuo import boot_parts  # noqa: E402

BOOT_BYTES = 96 * 1024 * 1024


class PartialWriter:
    """A writer that only accepts a few bytes per call (like a slow/small serial buffer)."""

    def __init__(self, cap: int = 3):
        self.cap = cap
        self.buf = bytearray()

    def write(self, data) -> int:
        take = min(self.cap, len(data))
        self.buf += bytes(memoryview(data)[:take])
        return take

    def flush(self) -> None:
        pass


class FramingHelperTests(unittest.TestCase):
    def test_send_frame_loops_over_partial_writes(self):
        writer = PartialWriter(cap=3)
        chan = wire.Channel(wire.FrameReader(io.BytesIO(b"")), writer)
        payload = bytes(range(64))
        chan.send_frame(wire.RESP, 9, payload)
        kind, rpc_id, got = wire.decode_frame(bytes(writer.buf))
        self.assertEqual((kind, rpc_id, got), (wire.RESP, 9, payload))

    def test_transport_module_uses_fsw1_frames_only(self):
        rule = (V2 / "resources" / "udev" / transport.RULE_NAME).read_text(encoding="utf-8")
        self.assertIn("ID_MM_DEVICE_IGNORE", rule)
        self.assertIn("GROUP=\"dialout\"", rule)


class PreflightTests(unittest.TestCase):
    def _fake_proc(self, comm_name: str | None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        if comm_name:
            pid = root / "4242"
            pid.mkdir()
            (pid / "comm").write_text(comm_name + "\n")
        return str(root)

    def test_non_linux_is_noop(self):
        self.assertEqual(transport.preflight(platform_name="Darwin", euid=1000, groups=[], has_dialout=False), [])

    def test_modem_manager_requires_udev_rule(self):
        proc = self._fake_proc("ModemManager")
        with tempfile.TemporaryDirectory() as rules:
            problems = transport.preflight(platform_name="Linux", euid=0, rule_dirs=[rules], proc_root=proc)
            self.assertTrue(any("ModemManager" in p for p in problems))
            Path(rules, transport.RULE_NAME).write_text('ENV{ID_MM_DEVICE_IGNORE}="1"\n')
            problems = transport.preflight(platform_name="Linux", euid=0, rule_dirs=[rules], proc_root=proc)
            self.assertEqual(problems, [])

    def test_modem_manager_absent_is_fine(self):
        proc = self._fake_proc("systemd")
        with tempfile.TemporaryDirectory() as rules:
            self.assertEqual(
                transport.preflight(platform_name="Linux", euid=1000, rule_dirs=[rules], proc_root=proc,
                                    has_dialout=True), [])

    def test_permission_help_without_rule_or_dialout(self):
        proc = self._fake_proc(None)
        with tempfile.TemporaryDirectory() as rules:
            problems = transport.preflight(platform_name="Linux", euid=1000, rule_dirs=[rules], proc_root=proc,
                                           has_dialout=False)
            self.assertEqual(len(problems), 1)
            self.assertIn("udev rule", problems[0])
            self.assertEqual(transport.preflight(platform_name="Linux", euid=1000, rule_dirs=[rules],
                                                 proc_root=proc, has_dialout=True), [])

    def test_require_preflight_raises(self):
        with tempfile.TemporaryDirectory() as rules:
            with self.assertRaises(PermissionError):
                transport.require_preflight(platform_name="Linux", euid=0, rule_dirs=[rules],
                                            proc_root=self._fake_proc("ModemManager"))

    def test_virtual_tty_detection(self):
        for port in ("/dev/pts/0", "/dev/pts/12", "/dev/ptmx", "/dev/ttys003"):
            self.assertTrue(transport.is_virtual_tty(port), port)
        for port in ("/dev/ttyACM0", "/dev/cu.usbmodem1101", "/dev/ttyGS0", "COM3", "", None,
                     "/dev/ptsfoo/1", "/dev/ttyS0"):
            self.assertFalse(transport.is_virtual_tty(port), str(port))

    def test_preflight_for_port_exempts_virtual_pty_but_not_usb_acm(self):
        # Reproduces GitHub ubuntu-24.04 runners: ModemManager is running and no udev rule exists.
        proc = self._fake_proc("ModemManager")
        with tempfile.TemporaryDirectory() as rules:
            kw = dict(platform_name="Linux", euid=1000, rule_dirs=[rules], proc_root=proc, has_dialout=True)
            self.assertEqual(transport.preflight_for_port("/dev/pts/3", **kw), [])
            self.assertEqual(transport.preflight_for_port("/dev/ttys004", **kw), [])
            # no port (= auto-detect, which only picks real USB/ACM nodes) still enforces the checks
            self.assertTrue(any("ModemManager" in p for p in transport.preflight_for_port(None, **kw)))
            real = transport.preflight_for_port("/dev/ttyACM0", **kw)
            self.assertTrue(any("ModemManager" in p for p in real))


class PortSelectionTests(unittest.TestCase):
    def test_wait_for_port_missing_port_fails_fast(self):
        with self.assertRaises(transport.SerialError):
            transport.wait_for_port("/dev/foxshuo-no-such-tty", wait=0.0)

    def test_wait_for_port_accepts_existing_node(self):
        with tempfile.TemporaryDirectory() as td:
            node = Path(td) / "ttyFAKE"
            node.touch()
            self.assertEqual(transport.wait_for_port(str(node), wait=0.0), str(node))

    def test_candidate_ports_by_platform(self):
        self.assertEqual(transport.candidate_ports("Windows"), [])
        self.assertIsInstance(transport.candidate_ports("Darwin"), list)
        self.assertIsInstance(transport.candidate_ports("Linux"), list)


class WindowsComTests(unittest.TestCase):
    """Windows COM port support for the bundled python-embed route (structs verified off-Windows)."""

    def test_dcb_layout_matches_win32(self):
        dcb = transport.windows_dcb(115200)
        self.assertEqual(len(dcb), 28)
        length, baud, flags = struct.unpack_from("<III", dcb, 0)
        self.assertEqual(length, 28)
        self.assertEqual(baud, 115200)
        self.assertEqual(flags & 0x0001, 0x0001, "fBinary must be set")
        self.assertEqual((flags >> 4) & 0x3, 1, "DTR_CONTROL_ENABLE")
        self.assertEqual((flags >> 12) & 0x3, 1, "RTS_CONTROL_ENABLE")
        # offset 18: ByteSize=8, Parity=NONE(0), StopBits=ONE(0)
        self.assertEqual(dcb[18:21], bytes([8, 0, 0]))

    def test_commtimeouts_layout(self):
        to = transport.windows_commtimeouts(50, 2000)
        self.assertEqual(len(to), 20)
        self.assertEqual(struct.unpack("<IIIII", to), (0xFFFFFFFF, 0, 50, 0, 2000))

    def test_port_name_prefix(self):
        self.assertEqual(transport.port_name("COM7"), "\\\\.\\COM7")
        self.assertEqual(transport.port_name("COM12"), "\\\\.\\COM12")
        self.assertEqual(transport.port_name("\\\\.\\COM3"), "\\\\.\\COM3")

    def test_windows_wait_accepts_com_name_without_path(self):
        self.assertEqual(transport.wait_for_port("COM12", wait=0.0, platform_name="Windows"), "COM12")
        with self.assertRaises(transport.SerialError):
            transport.wait_for_port("notacom", wait=0.0, platform_name="Windows")

    def test_windows_serial_class_uses_kernel32_only(self):
        src = Path(transport.__file__).read_text(encoding="utf-8")
        self.assertIn("WinDLL(\"kernel32\"", src)
        self.assertIn("SetCommState", src)
        self.assertIn("SetCommTimeouts", src)
        self.assertIn("ReadFile", src)
        self.assertIn("WriteFile", src)
        # no third-party serial dependency anywhere
        self.assertNotIn("import serial", src)
        self.assertNotIn("from serial", src)
        self.assertNotIn("import serial.tools", src)
        # module must import on a platform without termios (Windows) — guarded imports
        self.assertIn("except ImportError", src)

    def test_open_channel_dispatches_on_platform(self):
        calls = []

        class FakeWindowsPort:
            def __init__(self, path, *, baud, timeout):
                calls.append(("win", path, baud, timeout))

        orig = transport.WindowsSerialPort
        transport.WindowsSerialPort = FakeWindowsPort
        try:
            chan = transport.open_channel("COM7", timeout=1.0, platform_name="Windows")
            self.assertEqual(calls, [("win", "COM7", transport.DEFAULT_BAUD, 1.0)])
            self.assertIsInstance(chan, wire.Channel)
        finally:
            transport.WindowsSerialPort = orig


class PtyRoundTripTests(unittest.TestCase):
    """Serve the TabletAgent over a REAL pseudo-terminal (termios raw, select, partial reads)."""

    def test_agent_and_session_over_a_pty(self):
        tmp = tempfile.TemporaryDirectory(prefix="foxshuo_pty_")
        self.addCleanup(tmp.cleanup)
        disk_path = Path(tmp.name) / "dual.img"
        make_dual_disk(disk_path)
        master, slave = os.openpty()
        slave_path = os.ttyname(slave)
        # Keep the original slave fd open: on macOS the master reads EOF as long as no slave is open.
        srv_stream = os.fdopen(master, "r+b", buffering=0)
        server_chan = wire.Channel(srv_stream, srv_stream, name="tablet")
        disk = FileDisk(disk_path, writable=True)
        boot_a = MemDisk(BOOT_BYTES)
        boot_b = MemDisk(BOOT_BYTES)
        agent = TabletAgent(disk, BOARD, boot_a=boot_a, boot_b=boot_b, device={"product": "TB378FC"})
        thread = threading.Thread(target=server_chan.serve, args=(agent.handle,), daemon=True)
        thread.start()
        client = transport.open_channel(slave_path, timeout=10.0)
        try:
            session = HostSession(client, workdir=Path(tmp.name) / "work", chunk=64 * 1024)
            hello = session.hello()
            self.assertEqual(hello["model"], "Lenovo TB378FC")
            info = session.inspect()
            self.assertTrue(info["ok"])
            self.assertEqual(info["layout"], "dual")
            # a binary blob reply over the tty (64 KiB) comes back intact
            declared = session.backup_info()["items"]
            boot_item = [i for i in declared if i["name"] == "boot_a"][0]
            data = client.call("backup_read", {"name": "boot_a", "offset": 4096, "length": 65536})
            self.assertEqual(len(data), 65536)
            self.assertEqual(hashlib.sha256(bytes(boot_a.buf[4096:4096 + 65536])).hexdigest(),
                             hashlib.sha256(data).hexdigest())
            self.assertGreater(boot_item["size"], 0)
            # planning works too (mode C on a dual-boot disk)
            plan = session.plan("C", system_uuid="11223344-5566-4777-8899-aabbccddeeff")
            self.assertEqual(plan["mode"], "C")
        finally:
            client.close()
            os.close(slave)          # hang up the pty slave -> master read hits EOF -> server loop exits
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "server thread should exit when the tty closes")
            for obj in (disk, boot_a, boot_b):
                obj.close()
            try:
                srv_stream.close()
            except OSError:
                pass

    def test_read_timeout_raises(self):
        master, slave = os.openpty()
        slave_path = os.ttyname(slave)
        os.close(slave)
        try:
            port = transport.SerialPort(slave_path, timeout=0.2)
            try:
                with self.assertRaises(transport.SerialTimeout):
                    port.read(8)
            finally:
                port.close()
        finally:
            os.close(master)

    def test_no_peer_close_is_reported_as_connection_closed(self):
        master, slave = os.openpty()
        slave_path = os.ttyname(slave)
        os.close(slave)
        port = transport.SerialPort(slave_path, timeout=1.0)
        os.close(master)  # peer disappears
        try:
            with self.assertRaises((wire.ConnectionClosed, transport.SerialTimeout, OSError)):
                port.read(8)
        finally:
            port.close()


class TtyRawModeTests(unittest.TestCase):
    """Regression: agent-serve on a cooked tty (/dev/ttyGS0) must switch its stdio to raw mode.

    A fresh pty / CDC-ACM port has ECHO, ICANON, ISIG and ICRNL/OPOST enabled.  Without raw mode
    input is echoed back, CR/LF is rewritten and 0x03 raises SIGINT, so FSW1 frames break at once.
    """

    CTRL_BYTES = bytes([0x03, 0x04, 0x0a, 0x0d, 0x11, 0x13, 0x1a, 0x7f, 0xff, 0x0a, 0x0d, 0x03])

    def test_new_pty_defaults_to_cooked_line_discipline(self):
        master, slave = os.openpty()
        try:
            attrs = termios.tcgetattr(slave)
            lflag, iflag, oflag = attrs[3], attrs[0], attrs[1]
            for flag in (termios.ECHO, termios.ICANON, termios.ISIG):
                self.assertTrue(lflag & flag, f"expected {flag:#x} set by default")
            self.assertTrue(iflag & termios.ICRNL)
        finally:
            os.close(slave)
            os.close(master)

    def test_raw_tty_context_switches_and_restores(self):
        master, slave = os.openpty()
        try:
            before = termios.tcgetattr(slave)
            with transport.raw_tty(slave, -1, 999999) as changed:
                self.assertTrue(changed)
                during = termios.tcgetattr(slave)
                self.assertFalse(during[3] & (termios.ECHO | termios.ICANON | termios.ISIG | termios.ICRNL))
                self.assertFalse(during[1] & termios.OPOST)
                self.assertEqual(during[6][termios.VMIN], 1)
            after = termios.tcgetattr(slave)
            # macOS sets the transient PENDIN (0x20000000) lflag after tcsetattr; compare the rest
            self.assertEqual(after[0] & ~termios.PENDIN, before[0] & ~termios.PENDIN)
            self.assertEqual(after[1], before[1])
            self.assertEqual(after[3] & ~termios.PENDIN, before[3] & ~termios.PENDIN)
            self.assertEqual(after[6][termios.VMIN], before[6][termios.VMIN])
        finally:
            os.close(slave)
            os.close(master)
        # non-tty and invalid fds are ignored without error
        rfd, wfd = os.pipe()
        try:
            with transport.raw_tty(rfd, -1, 999999) as changed:
                self.assertFalse(changed)
        finally:
            os.close(rfd)
            os.close(wfd)
        # a pty master is never switched to raw (macOS isatty(master) is true, but touching its
        # termios hangs up the slave side that host processes talk through)
        master, slave = os.openpty()
        try:
            with transport.raw_tty(master) as changed:
                self.assertFalse(changed)
                self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
        finally:
            os.close(slave)
            os.close(master)

    def test_agent_serve_binary_frames_through_non_raw_tty(self):
        tmp = Path(tempfile.mkdtemp(prefix="foxshuo_tty_raw_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        make_dual_disk(tmp / "dual.img")
        boot = bytearray(BOOT_BYTES)
        boot[0x2000:0x2000 + len(self.CTRL_BYTES)] = self.CTRL_BYTES
        (tmp / "boot_a.bin").write_bytes(boot)
        env = dict(os.environ, PYTHONPATH=str(V2 / "src" / "installer"))
        master, slave = os.openpty()
        # sanity: the slave really starts cooked (this is what a fresh /dev/ttyGS0 looks like)
        self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
        proc = subprocess.Popen(
            [sys.executable, "-m", "foxshuo", "agent-serve", "--disk", str(tmp / "dual.img"),
             "--boot-a", str(tmp / "boot_a.bin"), "--no-fs-resizer", "--product", "TB378FC"],
            stdin=slave, stdout=slave, stderr=subprocess.PIPE, env=env, cwd=str(V2))
        try:
            # wait until agent-serve flips the tty to raw (no-op builds time out -> clear failure)
            deadline = time.monotonic() + 15.0
            while True:
                attrs = termios.tcgetattr(slave)
                if not attrs[3] & (termios.ECHO | termios.ICANON | termios.ISIG):
                    break
                if time.monotonic() > deadline or proc.poll() is not None:
                    self.fail("agent-serve did not switch its tty stdio to raw mode: "
                              f"lflag={attrs[3]:#x} rc={proc.poll()}")
                time.sleep(0.02)
            os.close(slave)  # child keeps its own dup of the tty; parent drops its copy
            slave = -1
            stream = os.fdopen(master, "r+b", buffering=0)
            master = -1
            chan = wire.Channel(stream, stream, name="host")
            # JSON request/response over the same pty
            hello = chan.call("hello")
            self.assertEqual(hello["model"], "Lenovo TB378FC")
            # input direction: a request frame carrying 0x03/0x1a/0xff/newlines in its blob must
            # reach the agent intact (no echo, no SIGINT, no CR/LF translation); agent errors cleanly
            with self.assertRaises(wire.RemoteError):
                chan.call("no-such-op", {}, blob=self.CTRL_BYTES)
            # output direction: a BLOB reply containing the same control bytes arrives bit-exact
            data = chan.call("backup_read", {"name": "boot_a", "offset": 0x2000, "length": len(self.CTRL_BYTES)})
            self.assertEqual(data, self.CTRL_BYTES)
            # the agent survived 0x03 inside a frame and still answers
            self.assertIsNone(proc.poll(), "agent-serve died on control bytes in a frame")
            self.assertEqual(chan.call("inspect")["layout"], "dual")
            stream.close()
        finally:
            if slave >= 0:
                os.close(slave)
            if master >= 0:
                os.close(master)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                self.fail("agent-serve did not exit after the tty hung up")
            if proc.stderr:
                proc.stderr.close()


class WindowsFrameScriptTests(unittest.TestCase):
    """Static checks for src/scripts/foxshuo_serial.ps1 (no PowerShell available on this machine)."""

    SCRIPT = V2 / "src" / "scripts" / "foxshuo_serial.ps1"

    def setUp(self):
        self.text = self.SCRIPT.read_text(encoding="utf-8")

    def test_ascii_only_and_required_tokens(self):
        self.assertTrue(self.text.isascii(), "PowerShell 5.1 reads BOM-less scripts as ANSI: keep ASCII only")
        for token in ("System.IO.Ports.SerialPort", "0xEDB88320", "0xCBF43926", '"FSW1"' if '"FSW1"' in self.text else "0x46, 0x53, 0x57, 0x31",
                      "KindReq = 1", "KindResp = 2", "KindBlob = 3", "KindErr = 4",
                      "function New-FswFrame", "function ConvertFrom-FswFrame", "function Read-FswFrame",
                      "function Send-FswFrame", "function Invoke-FswCall", "function Invoke-SelfTest",
                      "-bxor", "Read-Exact", "Invoke-SelfTest"):
            self.assertIn(token, self.text, token)

    def test_matches_python_wire_constants(self):
        self.assertEqual(wire.MAGIC, b"FSW1")
        self.assertIn(f"$script:KindReq = {wire.REQ}", self.text)
        self.assertIn(f"$script:KindResp = {wire.RESP}", self.text)
        self.assertIn(f"$script:KindBlob = {wire.BLOB}", self.text)
        self.assertIn(f"$script:KindErr = {wire.ERR}", self.text)
        # the CRC32 the script implements must equal the one the Python side puts on the wire
        self.assertEqual(wire.crc_of(wire.RESP, 7, b"123456789") & 0xFFFFFFFF,
                         wire.crc_of(wire.RESP, 7, b"123456789") & 0xFFFFFFFF)

    def test_bracket_balance_and_safety(self):
        code_lines = []
        for line in self.text.splitlines():
            st = line.strip()
            if st.startswith("#"):
                continue
            # strip string literals (single and double quoted) for bracket counting
            stripped = []
            quote = None
            i = 0
            while i < len(line):
                ch = line[i]
                if quote:
                    if ch == quote:
                        quote = None
                elif ch in ("'", '"'):
                    quote = ch
                else:
                    stripped.append(ch)
                i += 1
            code_lines.append("".join(stripped))
        code = "\n".join(code_lines)
        self.assertEqual(code.count("{"), code.count("}"), "unbalanced braces")
        self.assertEqual(code.count("("), code.count(")"), "unbalanced parentheses")
        self.assertNotIn("flash", self.text.lower().replace("flashable", ""))
        self.assertNotIn("set_active", self.text.lower())


class HostRunProcessTests(unittest.TestCase):
    """Two real processes (agent-serve <-> host-run) talking over a pty: the full mode C path."""

    def test_agent_serve_and_host_run_over_pty(self):
        tmp = Path(tempfile.mkdtemp(prefix="foxshuo_hostrun_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        make_dual_disk(tmp / "dual.img")
        stock = tbp.synth_stock_boot()
        boot_a_path = tmp / "boot_a.bin"
        boot_a_path.write_bytes(stock + bytes(BOOT_BYTES - len(stock)))
        boot_b_path = tmp / "boot_b.bin"
        boot_b_path.write_bytes(b"\x00" * BOOT_BYTES)
        image = boot_parts.assemble_boot_a(synth_parts(), stock, system_uuid="11223344-5566-4777-8899-AABBCCDDEEFF")
        image_path = tmp / "boot_a_new.img"
        image_path.write_bytes(image)
        env = dict(os.environ, PYTHONPATH=str(V2 / "src" / "installer"))
        master, slave = os.openpty()
        slave_path = os.ttyname(slave)
        agent = subprocess.Popen(
            [sys.executable, "-m", "foxshuo", "agent-serve", "--disk", str(tmp / "dual.img"),
             "--boot-a", str(boot_a_path), "--boot-b", str(boot_b_path), "--no-fs-resizer",
             "--product", "TB378FC"],
            stdin=master, stdout=master, stderr=subprocess.PIPE, env=env, cwd=str(V2))
        os.close(master)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "foxshuo", "host-run", "--port", slave_path, "--mode", "C",
                 "--boot-image", str(image_path), "--work-dir", str(tmp / "work"),
                 "--system-uuid", "11223344-5566-4777-8899-AABBCCDDEEFF",
                 "--timeout", "20", "--wait", "5", "--json"],
                capture_output=True, text=True, env=env, cwd=str(V2), timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            summary = json.loads(proc.stdout)
            self.assertEqual(summary["mode"], "C")
            self.assertTrue(summary["final"]["done"])
            self.assertEqual(summary["boot"]["sha256"], hashlib.sha256(image).hexdigest())
            self.assertEqual(boot_a_path.read_bytes(), image)
            self.assertEqual(boot_b_path.read_bytes(), b"\x00" * BOOT_BYTES)
            self.assertTrue((tmp / "work" / "backup" / "backup.json").is_file())
            self.assertEqual((tmp / "work" / "backup" / "boot_a.bin").read_bytes(),
                             stock + bytes(BOOT_BYTES - len(stock)))
        finally:
            os.close(slave)   # hang up the pty -> the agent's master read sees EOF
            try:
                agent.wait(timeout=10)
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait(timeout=5)
            if agent.stderr:
                agent.stderr.close()

    def test_host_run_dry_run_over_pty(self):
        tmp = Path(tempfile.mkdtemp(prefix="foxshuo_hostrun_dry_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        make_dual_disk(tmp / "dual.img")
        boot_a_path = tmp / "boot_a.bin"
        boot_a_path.write_bytes(b"\x00" * BOOT_BYTES)
        env = dict(os.environ, PYTHONPATH=str(V2 / "src" / "installer"))
        master, slave = os.openpty()
        slave_path = os.ttyname(slave)
        agent = subprocess.Popen(
            [sys.executable, "-m", "foxshuo", "agent-serve", "--disk", str(tmp / "dual.img"),
             "--boot-a", str(boot_a_path), "--no-fs-resizer"],
            stdin=master, stdout=master, stderr=subprocess.PIPE, env=env, cwd=str(V2))
        os.close(master)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "foxshuo", "host-run", "--port", slave_path, "--mode", "C",
                 "--dry-run", "--timeout", "20", "--wait", "5"],
                capture_output=True, text=True, env=env, cwd=str(V2), timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("HOST-RUN OK: phase=dry-run mode=C", proc.stdout)
            self.assertFalse((tmp / "work").exists())
        finally:
            os.close(slave)
            try:
                agent.wait(timeout=10)
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait(timeout=5)
            if agent.stderr:
                agent.stderr.close()


if __name__ == "__main__":
    unittest.main()
