# SPDX-License-Identifier: BSD-2-Clause-Patent
"""USB ACM serial transport for the FSW1 frame channel (POSIX) + Linux preflight checks.

Design follows `stage4/voiddel_26c91/tools/installer/transport.py` (BSD-2-Clause-Patent):
non-blocking fd + `select`, raw 8N1 @ B115200, and a Linux preflight that refuses to run when
ModemManager would type AT commands into the installer shell or the user cannot open the port.

Roles:
  * host   (macOS / Linux): `open_channel(port, timeout=30)` -> `wire.Channel`  (client side)
  * tablet (Linux, inside installer.img): `SerialPort("/dev/ttyGS0", timeout=None)` -> `wire.Channel` server

Windows is served by the bundled `python-embed` runtime (zero-install): `WindowsSerialPort` below
talks to the COM port through kernel32 with ctypes only (no pyserial, no third-party modules), so the
same Python core drives all three platforms.  `src/scripts/foxshuo_serial.ps1` stays as a light
diagnostic client for PowerShell-only environments (docs/PHASE6.md, docs/PHASE7.md).
"""
from __future__ import annotations

import glob
import os
import platform
import re
import select
import struct
import time
from contextlib import contextmanager
from pathlib import Path

try:  # POSIX only; Windows uses WindowsSerialPort (ctypes + kernel32)
    import termios
    import tty
except ImportError:  # pragma: no cover - exercised on Windows
    termios = None
    tty = None
try:
    import grp
except ImportError:  # pragma: no cover - exercised on Windows
    grp = None

from . import wire

RULE_NAME = "70-foxshuo-tb378fc.rules"
RULE_DIRS = ("/etc/udev/rules.d", "/usr/lib/udev/rules.d", "/lib/udev/rules.d")
RULE_HELP = (f"  sudo install -m 644 udev/{RULE_NAME} /etc/udev/rules.d/  # or resources/udev/{RULE_NAME} in source tree\n"
             "  sudo udevadm control --reload && sudo udevadm trigger")
ACCESS_HELP = "This user cannot open the installer USB serial port. Install the udev rule once, then retry:\n" + RULE_HELP
MODEM_HELP = ("ModemManager is running and would type AT commands into the installer shell. Install the udev\n"
              "rule (it sets ID_MM_DEVICE_IGNORE), then retry:\n" + RULE_HELP)
DEFAULT_BAUD = 115200  # B115200 on POSIX, also the CDC-ACM line rate of the installer gadget
HOST_GLOBS = ("/dev/cu.usbmodem*", "/dev/ttyACM*")
TABLET_PORT = "/dev/ttyGS0"
_WINDOWS_PORT_RE = re.compile(r"(?:\\\\.\\)?COM\d+", re.IGNORECASE)


class SerialError(OSError):
    """No usable serial port / port could not be opened."""


class SerialTimeout(TimeoutError):
    """The peer did not send a complete frame within the deadline."""


def modem_manager_running(proc_root="/proc") -> bool:
    """True when a ModemManager process exists (it probes every new ACM port)."""
    for status in Path(proc_root).glob("[0-9]*/comm"):
        try:
            if status.read_text(errors="replace").strip() == "ModemManager":
                return True
        except OSError:
            continue
    return False


def _rule_paths(rule_dirs=RULE_DIRS) -> list[Path]:
    return [Path(d) / RULE_NAME for d in rule_dirs if (Path(d) / RULE_NAME).exists()]


def preflight(*, platform_name: str | None = None, euid: int | None = None, groups=None,
              rule_dirs=RULE_DIRS, proc_root="/proc", has_dialout: bool | None = None) -> list[str]:
    """Return human-readable problems that would make the serial link fail (empty list = OK).

    Only enforced on Linux; every input is injectable so the rules can be unit tested anywhere.
    """
    name = platform_name if platform_name is not None else platform.system()
    if name != "Linux":
        return []
    problems: list[str] = []
    rules = _rule_paths(rule_dirs)
    if modem_manager_running(proc_root):
        protected = False
        for rule in rules:
            try:
                if "ID_MM_DEVICE_IGNORE" in rule.read_text(errors="replace"):
                    protected = True
                    break
            except OSError:
                continue
        if not protected:
            problems.append(MODEM_HELP)
    if (os.geteuid() if euid is None else euid) == 0 or rules:
        return problems
    if has_dialout is None:
        try:
            if grp is None:
                raise KeyError("dialout")
            dialout = grp.getgrnam("dialout").gr_gid
            has_dialout = dialout in (os.getgroups() if groups is None else groups)
        except KeyError:
            has_dialout = True  # no dialout group on this distribution: nothing to check
    if not has_dialout:
        problems.append(ACCESS_HELP)
    return problems


def require_preflight(**kwargs) -> None:
    problems = preflight(**kwargs)
    if problems:
        raise PermissionError("\n".join(problems))


def is_virtual_tty(port: str | None) -> bool:
    """True for kernel/emulator pseudo-terminals (Linux /dev/pts/N, macOS /dev/ttysN, /dev/ptmx).

    Virtual ptys are owned by the invoking user and never probed by ModemManager / udev, so the
    Linux USB-serial preflight (udev rule, dialout group, ModemManager AT-probe guard) does not
    apply to them (e.g. CI tests driving agent-serve over a pty).
    """
    if not port:
        return False
    p = str(port)
    return p == "/dev/ptmx" or p.startswith("/dev/pts/") or bool(re.match(r"^/dev/ttys\d+$", p))


def preflight_for_port(port: str | None = None, **kwargs) -> list[str]:
    """preflight() for a concrete port: virtual ptys are exempt, real USB/ACM devices are not."""
    if is_virtual_tty(port):
        return []
    return preflight(**kwargs)


def windows_ports() -> list[str]:
    """COM ports Windows knows about (HKLM\\HARDWARE\\DEVICEMAP\\SERIALCOMM); empty off Windows."""
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    ports: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            index = 0
            while True:
                try:
                    _device, value, _kind = winreg.EnumValue(key, index)
                except OSError:
                    break
                if isinstance(value, str) and value:
                    ports.append(value)
                index += 1
    except OSError:
        return []
    return sorted(set(ports))


def candidate_ports(platform_name: str | None = None) -> list[str]:
    """Serial device nodes the installer gadget may appear on for this OS."""
    name = platform_name if platform_name is not None else platform.system()
    if name == "Linux":
        return sorted(glob.glob("/dev/ttyACM*"))
    if name == "Darwin":
        return sorted(glob.glob("/dev/cu.usbmodem*"))
    if name == "Windows":
        return windows_ports()
    return []


def port_name(port: str) -> str:
    """The Win32 device path for a COM port: COM7 -> \\\\.\\COM7 (COM10+ requires the prefix)."""
    port = str(port).strip()
    if port.startswith("\\\\.\\"):
        return port
    return "\\\\.\\" + port


def windows_dcb(baud: int = DEFAULT_BAUD) -> bytes:
    """28-byte Win32 DCB for raw 8N1, DTR+RTS enabled, no flow control (what pyserial would set)."""
    flags = 0x0001 | (1 << 4) | (1 << 12)   # fBinary | DTR_CONTROL_ENABLE | RTS_CONTROL_ENABLE
    data = struct.pack("<IIIHHHBBBBBBBBH", 28, int(baud), flags, 0, 0, 0,
                       8, 0, 0, 0, 0, 0, 0, 0, 0)   # ByteSize=8, Parity=NONE, StopBits=1
    assert len(data) == 28
    return data


def windows_commtimeouts(poll_ms: int = 50, write_ms: int = 2000) -> bytes:
    """20-byte Win32 COMMTIMEOUTS: reads return as soon as bytes are here (or after poll_ms); writes wait."""
    data = struct.pack("<IIIII", 0xFFFFFFFF, 0, int(poll_ms), 0, int(write_ms))
    assert len(data) == 20
    return data


class SerialPort:
    """Raw 8N1 serial port exposed as a byte stream for `wire.Channel` (read/write/flush/close).

    timeout=None blocks forever (tablet agent); a positive timeout makes `read` raise TimeoutError
    when the peer is silent (host side).
    """

    def __init__(self, path, *, baud: int = DEFAULT_BAUD, timeout: float | None = 30.0):
        self.path = str(path)
        self.timeout = timeout
        self.baud = baud
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except PermissionError as exc:
            raise PermissionError(f"{exc}\n{ACCESS_HELP}") from None
        except OSError as exc:
            raise SerialError(f"cannot open serial port {self.path}: {exc}") from None
        if termios is None or tty is None:  # pragma: no cover - POSIX only class
            os.close(self.fd)
            self.fd = -1
            raise SerialError("POSIX serial port used on Windows; use WindowsSerialPort")
        try:
            tty.setraw(self.fd)
            try:
                attrs = termios.tcgetattr(self.fd)
                attrs[4] = attrs[5] = baud  # ispeed, ospeed
                termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            except termios.error:
                pass  # virtual ports (pty) ignore baud; framing is already raw
        except Exception:
            os.close(self.fd)
            self.fd = -1
            raise
        self._rx = bytearray()

    # -- wire.Channel stream protocol ---------------------------------------------------------
    def write(self, data) -> None:
        """Write everything or raise TimeoutError / wire.ConnectionClosed (partial writes handled)."""
        view = memoryview(data)
        deadline = None if self.timeout is None else time.monotonic() + max(self.timeout, 5.0)
        while view:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not select.select([], [self.fd], [], wait)[1]:
                raise SerialTimeout(f"serial write timed out on {self.path}")
            try:
                written = os.write(self.fd, view)
            except BlockingIOError:
                continue
            except OSError as exc:
                raise wire.ConnectionClosed(f"serial write failed on {self.path}: {exc}") from exc
            if written <= 0:
                raise wire.ConnectionClosed(f"serial port {self.path} accepted no data")
            view = view[written:]

    def flush(self) -> None:
        pass  # unbuffered fd: every write() already reached the kernel

    def read(self, n: int = 4096) -> bytes:
        """Return exactly N bytes (accumulating short reads), or raise TimeoutError / ConnectionClosed."""
        if n is None or n < 0:
            n = 4096
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        while len(self._rx) < n:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not select.select([self.fd], [], [], wait)[0]:
                raise SerialTimeout(f"serial read timed out after {self.timeout}s on {self.path}")
            try:
                chunk = os.read(self.fd, max(4096, n - len(self._rx)))
            except BlockingIOError:
                continue
            except OSError as exc:
                raise wire.ConnectionClosed(f"serial port error on {self.path}: {exc}") from exc
            if not chunk:
                if not self._rx:
                    raise wire.ConnectionClosed(f"serial port closed: {self.path}")
                raise wire.ConnectionClosed(f"serial port closed mid-frame ({len(self._rx)} buffered bytes)")
            self._rx += chunk
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def close(self) -> None:
        if getattr(self, "fd", -1) >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class WindowsSerialPort:
    """COM port exposed as a byte stream for `wire.Channel`, via kernel32 + ctypes (stdlib only).

    Mirrors `SerialPort`: write() loops until every byte is out, read(n) returns exactly n bytes or
    raises `SerialTimeout` / `wire.ConnectionClosed`.  Only constructed on Windows (WinDLL is absent
    elsewhere); the pure helpers `windows_dcb` / `windows_commtimeouts` / `port_name` are unit-tested
    on any platform.
    """

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    PURGE_ALL = 0x0001 | 0x0002 | 0x0004 | 0x0008

    def __init__(self, path, *, baud: int = DEFAULT_BAUD, timeout: float | None = 30.0):
        import ctypes
        from ctypes import wintypes

        self.path = port_name(path)
        self.timeout = timeout
        self.baud = baud
        self._ctypes = ctypes
        self._wintypes = wintypes
        self._rx = bytearray()
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32.CreateFileW.restype = wintypes.HANDLE
        self._k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        handle = self._k32.CreateFileW(self.path, self.GENERIC_READ | self.GENERIC_WRITE, 0, None,
                                       self.OPEN_EXISTING, 0, None)
        invalid = wintypes.HANDLE(-1).value
        if handle in (None, invalid, 0):
            err = ctypes.get_last_error()
            if err == 5:  # ERROR_ACCESS_DENIED
                raise PermissionError(f"cannot open serial port {self.path}: access denied (close any program using it)")
            raise SerialError(f"cannot open serial port {self.path}: win32 error {err}")
        self._handle = handle
        try:
            self._k32.SetupComm(handle, 4096, 4096)
            dcb = ctypes.create_string_buffer(windows_dcb(baud), 28)
            if not self._k32.SetCommState(handle, ctypes.cast(dcb, wintypes.LPVOID)):
                raise SerialError(f"SetCommState failed on {self.path}: win32 error {ctypes.get_last_error()}")
            timeouts = ctypes.create_string_buffer(windows_commtimeouts(), 20)
            if not self._k32.SetCommTimeouts(handle, ctypes.cast(timeouts, wintypes.LPVOID)):
                raise SerialError(f"SetCommTimeouts failed on {self.path}: win32 error {ctypes.get_last_error()}")
            self._k32.PurgeComm(handle, self.PURGE_ALL)
        except Exception:
            self._k32.CloseHandle(handle)
            self._handle = None
            raise

    def write(self, data) -> None:
        ctypes, wintypes = self._ctypes, self._wintypes
        view = memoryview(data)
        deadline = None if self.timeout is None else time.monotonic() + max(self.timeout, 5.0)
        while view:
            buf = ctypes.create_string_buffer(bytes(view), len(view))
            written = wintypes.DWORD(0)
            ok = self._k32.WriteFile(self._handle, buf, len(view), ctypes.byref(written), None)
            if not ok:
                raise wire.ConnectionClosed(f"serial write failed on {self.path}: win32 error {ctypes.get_last_error()}")
            if written.value <= 0:
                if deadline is not None and time.monotonic() >= deadline:
                    raise SerialTimeout(f"serial write timed out on {self.path}")
                continue
            view = view[written.value:]

    def flush(self) -> None:
        pass  # WriteFile already handed the bytes to the driver

    def read(self, n: int = 4096) -> bytes:
        ctypes, wintypes = self._ctypes, self._wintypes
        if n is None or n < 0:
            n = 4096
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        while len(self._rx) < n:
            buf = ctypes.create_string_buffer(max(4096, n - len(self._rx)))
            got = wintypes.DWORD(0)
            ok = self._k32.ReadFile(self._handle, buf, len(buf), ctypes.byref(got), None)
            if not ok:
                err = ctypes.get_last_error()
                if err not in (121, 997):  # ERROR_SEM_TIMEOUT, ERROR_IO_PENDING -> poll again
                    raise wire.ConnectionClosed(f"serial port error on {self.path}: win32 error {err}")
            elif got.value:
                self._rx += buf.raw[:got.value]
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise SerialTimeout(f"serial read timed out after {self.timeout}s on {self.path}")
            if self.timeout is None:
                time.sleep(0.01)
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def close(self) -> None:
        handle = getattr(self, "_handle", None)
        if handle:
            try:
                self._k32.CloseHandle(handle)
            except Exception:
                pass
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _open_serial(path: str, *, baud: int = DEFAULT_BAUD, timeout: float | None,
                 platform_name: str | None = None):
    name = platform_name if platform_name is not None else platform.system()
    if name == "Windows":
        return WindowsSerialPort(path, baud=baud, timeout=timeout)
    return SerialPort(path, baud=baud, timeout=timeout)


def wait_for_port(port: str | None = None, *, wait: float = 0.0, platform_name: str | None = None,
                  poll: float = 0.5) -> str:
    """Resolve the installer serial port: explicit PORT, or the single auto-detected node."""
    name = platform_name if platform_name is not None else platform.system()
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        if port:
            if name == "Windows" and _WINDOWS_PORT_RE.fullmatch(str(port)):
                paths = [port]   # COM names are not filesystem paths; trust the caller
            else:
                paths = [port] if Path(port).exists() else []
        else:
            paths = candidate_ports(platform_name)
        if len(paths) > 1:
            raise SerialError("multiple serial devices found: " + ", ".join(paths)
                              + " — choose one with --port")
        if paths:
            return paths[0]
        if time.monotonic() >= deadline:
            hint = f" (waited {wait:.0f}s for {port or 'a USB modem port'})" if wait else ""
            raise SerialError("installer USB serial port not found" + hint
                              + "; pass --port, or check the USB cable / udev rule")
        time.sleep(poll)


def open_channel(port: str | None = None, *, timeout: float = 30.0, baud: int = DEFAULT_BAUD,
                 wait: float = 0.0, platform_name: str | None = None) -> wire.Channel:
    """Open the host side of the serial link as a `wire.Channel` (POSIX or Windows COM port)."""
    path = wait_for_port(port, wait=wait, platform_name=platform_name)
    serial = _open_serial(path, baud=baud, timeout=timeout, platform_name=platform_name)
    return wire.Channel(serial, serial, name="serial")


@contextmanager
def raw_tty(*fds):
    """Put POSIX terminal fds into raw mode for binary framing and restore them on exit.

    The default line discipline on a tty (the CDC-ACM gadget `/dev/ttyGS0` on the tablet, or any
    pty) echoes every input byte back, maps CR/LF (`ICRNL`/`OPOST`), buffers input until a newline
    (`ICANON`) and turns `0x03`/`0x1a` into SIGINT/SIGTSTP (`ISIG`).  Each of those corrupts or
    kills an FSW1 binary frame stream.  Non-tty fds (pipes, pty masters, Windows handles) and
    invalid fds are ignored, so callers can pass `0, 1` unconditionally.  Yields True when at
    least one fd was switched to raw.
    """
    saved: list[tuple[int, list]] = []
    if termios is not None and tty is not None:
        for fd in fds:
            try:
                if not os.isatty(fd):
                    continue
                # Never touch a pty MASTER (isatty() is true for it on both Linux and macOS, but
                # changing its termios corrupts/hangs up the slave side): Linux names it
                # /dev/pts/ptmx, macOS raises errno 34 from ttyname().
                name = os.ttyname(fd)
            except (OSError, ValueError, termios.error):
                continue
            if name.endswith("/ptmx"):
                continue
            try:
                before = termios.tcgetattr(fd)
            except (OSError, ValueError, termios.error):
                continue
            try:
                # TCSANOW: never flush pending input — the host may already have sent its first
                # FSW1 request while the agent was starting.
                tty.setraw(fd, termios.TCSANOW)
            except (OSError, termios.error):
                continue
            saved.append((fd, before))
    try:
        yield bool(saved)
    finally:
        for fd, before in saved:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, before)
            except (OSError, termios.error):
                pass


def serve_channel(port: str = TABLET_PORT, *, baud: int = DEFAULT_BAUD, timeout: float | None = None,
                  wait: float = 0.0) -> wire.Channel:
    """Open the tablet side (blocking reads) as a `wire.Channel` ready for `.serve(handler)`."""
    path = wait_for_port(port, wait=wait)
    serial = SerialPort(path, baud=baud, timeout=timeout)
    return wire.Channel(serial, serial, name="tablet-serial")
