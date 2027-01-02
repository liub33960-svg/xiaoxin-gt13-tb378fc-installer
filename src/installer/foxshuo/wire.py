# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Framed request/response protocol between the host launcher and the on-tablet installer agent.

Pure stdlib, works over any pair of binary streams (USB ACM serial on the tablet, a socketpair in
tests, stdin/stdout for `foxshuo agent-serve`).  Every frame is

    +--------+------+--------+--------+------------------+-------+
    | "FSW1" | kind | rpc_id | length | payload          | crc32 |
    |  4 B   | 1 B  |  4 B   |  4 B   | length bytes     |  4 B  |
    +--------+------+--------+--------+------------------+-------+

(all integers big-endian; crc32 covers kind..payload).  A request payload is
`<u32 json_len><json>{"op":..,"params":{..}}</json><optional binary blob>` so large payloads
(bitmap, page runs, boot images) travel as raw bytes instead of base64.  Replies are JSON
(RESP), raw bytes (BLOB) or an error (ERR).  The link is strictly request/response: one
outstanding call at a time.
"""
from __future__ import annotations

import json
import struct
import zlib

MAGIC = b"FSW1"
HEADER = struct.Struct(">4sBII")
HEADER_BYTES = HEADER.size  # 13
CRC = struct.Struct(">I")

REQ, RESP, BLOB, ERR, PROG = 1, 2, 3, 4, 5
KIND_NAMES = {REQ: "REQ", RESP: "RESP", BLOB: "BLOB", ERR: "ERR", PROG: "PROG"}

MAX_PAYLOAD = 20 * 1024 * 1024  # hard ceiling on one frame payload
CHUNK = 1 * 1024 * 1024         # default binary chunk size for transfers


class WireError(Exception):
    """Malformed, truncated, oversized or corrupted frame on the link."""


class ConnectionClosed(Exception):
    """Clean end of stream at a frame boundary."""


class RemoteError(Exception):
    """The peer answered with an ERR frame (`code` is a stable machine-readable token)."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


class ProtocolError(WireError):
    """A frame arrived that is well-formed but unexpected (e.g. a mismatched rpc_id)."""


def crc_of(kind: int, rpc_id: int, payload: bytes) -> int:
    return zlib.crc32(struct.pack(">BII", kind, rpc_id, len(payload)) + payload) & 0xFFFFFFFF


def encode_frame(kind: int, rpc_id: int, payload: bytes = b"", *, max_payload: int = MAX_PAYLOAD) -> bytes:
    if kind not in KIND_NAMES:
        raise ValueError(f"unknown frame kind {kind}")
    if not 0 <= rpc_id <= 0xFFFFFFFF:
        raise ValueError("rpc_id out of range")
    if len(payload) > max_payload:
        raise WireError(f"frame payload {len(payload)} B exceeds the {max_payload} B limit")
    return HEADER.pack(MAGIC, kind, rpc_id, len(payload)) + payload + CRC.pack(crc_of(kind, rpc_id, payload))


def decode_frame(frame: bytes, *, max_payload: int = MAX_PAYLOAD) -> tuple[int, int, bytes]:
    if len(frame) < HEADER_BYTES + CRC.size:
        raise WireError("short frame")
    magic, kind, rpc_id, length = HEADER.unpack_from(frame, 0)
    if magic != MAGIC:
        raise WireError(f"bad frame magic {magic!r}")
    if kind not in KIND_NAMES:
        raise WireError(f"unknown frame kind {kind}")
    if length > max_payload:
        raise WireError(f"frame length {length} exceeds the {max_payload} B limit")
    if len(frame) != HEADER_BYTES + length + CRC.size:
        raise WireError("frame length field disagrees with its size")
    payload = frame[HEADER_BYTES:HEADER_BYTES + length]
    got = CRC.unpack_from(frame, HEADER_BYTES + length)[0]
    want = crc_of(kind, rpc_id, payload)
    if got != want:
        raise WireError(f"CRC mismatch (got {got:08x}, want {want:08x})")
    return kind, rpc_id, payload


def encode_request_body(op: str, params: dict | None = None, blob: bytes = b"") -> bytes:
    body = json.dumps({"op": op, "params": params or {}}, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(body)) + body + bytes(blob or b"")


def decode_request_body(payload: bytes) -> tuple[str, dict, bytes]:
    if len(payload) < 4:
        raise WireError("request shorter than its JSON envelope")
    json_len = struct.unpack_from(">I", payload, 0)[0]
    if 4 + json_len > len(payload):
        raise WireError("request JSON length exceeds the frame payload")
    try:
        request = json.loads(payload[4:4 + json_len].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WireError(f"request JSON invalid: {exc}") from exc
    if not isinstance(request, dict) or not isinstance(request.get("op"), str):
        raise WireError("request JSON must be an object with an 'op'")
    params = request.get("params") or {}
    if not isinstance(params, dict):
        raise WireError("request params must be an object")
    return request["op"], params, bytes(payload[4 + json_len:])


class FrameReader:
    """Reads validated frames from a binary stream (handles short reads)."""

    def __init__(self, stream, *, max_payload: int = MAX_PAYLOAD):
        self.stream = stream
        self.max_payload = max_payload
        self.frames = 0
        self.bytes = 0

    def _read_exact(self, n: int, *, allow_eof: bool = False) -> bytes:
        chunks = []
        got = 0
        while got < n:
            try:
                piece = self.stream.read(n - got)
            except TimeoutError:
                raise
            except OSError as exc:  # Python 3.10+: TimeoutError inherits from OSError; re-raise above
                raise ConnectionClosed(f"transport read error: {exc}")
            if not piece:
                if allow_eof and got == 0:
                    raise ConnectionClosed()
                raise WireError(f"stream ended after {got} of {n} bytes")
            chunks.append(piece)
            got += len(piece)
        return b"".join(chunks)

    def read_frame(self) -> tuple[int, int, bytes]:
        header = self._read_exact(HEADER_BYTES, allow_eof=True)
        magic, kind, rpc_id, length = HEADER.unpack(header)
        if magic != MAGIC:
            raise WireError(f"bad frame magic {magic!r}")
        if kind not in KIND_NAMES:
            raise WireError(f"unknown frame kind {kind}")
        if length > self.max_payload:
            raise WireError(f"frame length {length} exceeds the {self.max_payload} B limit")
        rest = self._read_exact(length + CRC.size)
        payload = rest[:length]
        got = CRC.unpack_from(rest, length)[0]
        want = crc_of(kind, rpc_id, payload)
        if got != want:
            raise WireError(f"CRC mismatch (got {got:08x}, want {want:08x})")
        self.frames += 1
        self.bytes += HEADER_BYTES + length + CRC.size
        return kind, rpc_id, payload


class Channel:
    """Synchronous request/response channel over a pair of binary streams."""

    def __init__(self, reader, writer, *, max_payload: int = MAX_PAYLOAD, name: str = "channel"):
        self.reader = reader if isinstance(reader, FrameReader) else FrameReader(reader, max_payload=max_payload)
        self.writer = writer
        self.max_payload = max_payload
        self.name = name
        self._next_id = 0
        self._active_rpc_id: int | None = None

    def send_frame(self, kind: int, rpc_id: int, payload: bytes = b"") -> None:
        frame = encode_frame(kind, rpc_id, payload, max_payload=self.max_payload)
        view = memoryview(frame)
        try:
            while view:
                written = self.writer.write(view)
                if written is None:      # a buffered stream accepted everything
                    break
                if written <= 0:
                    raise ConnectionClosed(f"{self.name}: peer stopped accepting data")
                view = view[written:]
            flush = getattr(self.writer, "flush", None)
            if flush is not None:
                flush()
        except OSError as exc:
            raise ConnectionClosed(f"{self.name}: write failed: {exc}")

    def send_progress(self, phase: str, fraction: float = 0.0, detail: str = "") -> None:
        """Emit an asynchronous PROG notification for the currently executing RPC."""
        rpc_id = self._active_rpc_id
        if rpc_id is None:
            return
        payload = json.dumps(
            {"phase": str(phase), "fraction": float(fraction), "detail": str(detail or "")},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        try:
            self.send_frame(PROG, rpc_id, payload)
        except Exception:
            pass

    def recv_frame(self) -> tuple[int, int, bytes]:
        return self.reader.read_frame()

    # -- client side -----------------------------------------------------------------------
    def call(self, op: str, params: dict | None = None, *, blob: bytes = b"", on_progress=None):
        """Send one request and return the reply: a dict for RESP, bytes for BLOB. Raises RemoteError."""
        self._next_id = (self._next_id % 0xFFFFFFFF) + 1
        rpc_id = self._next_id
        self.send_frame(REQ, rpc_id, encode_request_body(op, params, blob))
        return self._await(rpc_id, on_progress=on_progress)

    def _await(self, rpc_id: int, *, on_progress=None):
        while True:
            try:
                kind, rid, payload = self.recv_frame()
            except ConnectionClosed:
                raise ConnectionClosed(f"{self.name}: peer closed before replying to rpc {rpc_id}")
            if rid != rpc_id:
                raise ProtocolError(f"reply rpc_id {rid} does not match request {rpc_id}")
            if kind == PROG:
                if on_progress is not None:
                    try:
                        info = json.loads(payload.decode("utf-8"))
                        on_progress(str(info.get("phase") or ""),
                                    float(info.get("fraction") or 0.0),
                                    str(info.get("detail") or ""))
                    except Exception:
                        pass
                continue
            if kind == RESP:
                try:
                    return json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise WireError(f"reply JSON invalid: {exc}") from exc
            if kind == BLOB:
                return payload
            if kind == ERR:
                try:
                    error = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise RemoteError("remote_error", payload.decode("utf-8", "replace"))
                raise RemoteError(str(error.get("code", "remote_error")), str(error.get("message", "")))
            raise ProtocolError(f"unexpected reply frame {KIND_NAMES.get(kind, kind)}")

    # -- server side -----------------------------------------------------------------------
    def handle_one(self, handler) -> bool:
        """Serve one request. Returns False when the peer closed the link cleanly."""
        try:
            kind, rpc_id, payload = self.recv_frame()
        except ConnectionClosed:
            return False
        if kind != REQ:
            raise ProtocolError(f"expected REQ frame from peer, got {KIND_NAMES.get(kind, kind)}")
        try:
            op, params, blob = decode_request_body(payload)
        except WireError as exc:
            self.send_error(rpc_id, "bad_request", str(exc))
            return True
        self._active_rpc_id = rpc_id
        try:
            result = handler(op, params, blob)
        except Exception as exc:  # noqa: BLE001 — every handler failure must reach the host as an ERR frame
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            message = str(getattr(exc, "message", "") or exc)
            self.send_error(rpc_id, code, message)
            return True
        finally:
            self._active_rpc_id = None
        try:
            if isinstance(result, (bytes, bytearray, memoryview)):
                self.send_frame(BLOB, rpc_id, bytes(result))
            else:
                self.send_frame(RESP, rpc_id, json.dumps(result if result is not None else {},
                                                         ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        except OSError as exc:
            raise ConnectionClosed(f"peer went away while replying: {exc}")
        return True

    def send_error(self, rpc_id: int, code: str, message: str) -> None:
        payload = json.dumps({"code": code, "message": message}, ensure_ascii=False).encode("utf-8")
        try:
            self.send_frame(ERR, rpc_id, payload)
        except OSError as exc:
            raise ConnectionClosed(f"peer went away while reporting an error: {exc}")

    def serve(self, handler, *, max_requests: int | None = None) -> int:
        served = 0
        while max_requests is None or served < max_requests:
            try:
                if not self.handle_one(handler):
                    break
            except ConnectionClosed:
                break
            served += 1
        return served

    def close(self) -> None:
        """Close the streams.  Note: closing a buffered reader another thread is blocked in would
        deadlock — shut the underlying transport down first (see tests' ServePair)."""
        for stream in (self.writer, getattr(self.reader, "stream", None)):
            close = getattr(stream, "close", None)
            if close is not None:
                try:
                    close()
                except (OSError, ValueError):
                    pass
