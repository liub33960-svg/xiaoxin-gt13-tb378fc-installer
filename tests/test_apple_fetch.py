# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Tests for pins/apple.lock.toml loading, Apple URL allowlist, mirror reuse and resumable ZIP Range fetch."""
from __future__ import annotations

import hashlib
import io
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(V2 / "src" / "installer"))

from foxshuo import apple_aea, apple_fetch  # noqa: E402


def _make_fake_zip(entries: list[tuple[str, bytes, int]]) -> tuple[bytes, list[dict]]:
    """Build an in-memory ZIP with local headers so apple_fetch._data_start + Range works verbatim."""
    buf = bytearray()
    members = []
    for comp, plain, method in entries:
        crc = zlib.crc32(plain) & 0xFFFFFFFF
        sha = hashlib.sha256(plain).hexdigest()
        if method == 8:
            comp_obj = zlib.compressobj(6, zlib.DEFLATED, -15)
            payload = comp_obj.compress(plain) + comp_obj.flush()
        elif method == 0:
            payload = plain
        else:
            raise ValueError(method)
        header_off = len(buf)
        fname = f"pkg/{comp}".encode("utf-8")
        local_hdr = struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50, 20, 0, method, 0, 0, crc, len(payload), len(plain), len(fname), 0,
        )
        buf.extend(local_hdr)
        buf.extend(fname)
        buf.extend(payload)
        members.append(dict(
            component=comp,
            path=f"pkg/{comp}",
            file=f"{comp.replace(',', '_')}.bin",
            method=method,
            header=header_off,
            compressed=len(payload),
            bytes=len(plain),
            crc32=f"{crc:08x}",
            sha256=sha,
        ))
    return bytes(buf), members


def _write_lock(path: Path, zip_bytes: bytes, members: list[dict], url: str) -> None:
    lines = [
        "[source.26C91]",
        f'url = "{url}"',
        f"bytes = {len(zip_bytes)}",
        "",
    ]
    for m in members:
        lines.extend([
            "[[member]]",
            'source = "26C91"',
            f'component = "{m["component"]}"',
            f'path = "{m["path"]}"',
            f'file = "{m["file"]}"',
            f'method = {m["method"]}',
            f'header = {m["header"]}',
            f'compressed = {m["compressed"]}',
            f'bytes = {m["bytes"]}',
            f'crc32 = "{m["crc32"]}"',
            f'sha256 = "{m["sha256"]}"',
            "",
        ])
    path.write_text("\n".join(lines), encoding="utf-8")


class _FakeRangeResponse(io.BytesIO):
    def __init__(self, data: bytes, url: str, content_range: str):
        super().__init__(data)
        self._url = url
        self.status = 206
        self.headers = {"Content-Range": content_range}

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class AppleFetchTests(unittest.TestCase):
    def test_official_url_allowlist(self):
        for good in (
            "https://updates.cdn-apple.com/2026/macos/test.bin",
            "https://apple.com/a",
            "https://fcs-keys-cdn.apple.com/k",
        ):
            self.assertEqual(apple_aea.official(good), good)
        for bad in (
            "http://updates.cdn-apple.com/test.bin",
            "https://user:pass@updates.cdn-apple.com/test.bin",
            "https://updates.cdn-apple.com:8443/test.bin",
            "https://apple.com.evil.com/test.bin",
            "https://example.com/test.bin",
        ):
            with self.assertRaises(apple_aea.Invalid):
                apple_aea.official(bad)

    def test_pinned_apple_lock_loads_all_7_components(self):
        source, members = apple_fetch.load_apple_members("26C91")
        apple_aea.official(source["url"])
        self.assertEqual([m["component"] for m in members], list(apple_fetch.COMPONENTS))
        for m in members:
            self.assertEqual(len(m["sha256"]), 64)
            self.assertGreater(m["bytes"], 0)

    def test_fetch_apple_inputs_from_range_http_and_cache_resume(self):
        entries = [(comp, f"payload-for-{comp}-" .encode() * (64 if idx else 128), 8 if idx % 2 else 0)
                   for idx, comp in enumerate(apple_fetch.COMPONENTS)]
        blob, members = _make_fake_zip(entries)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / "apple.lock.toml"
            _write_lock(lock_path, blob, members, "https://updates.cdn-apple.com/test/package.bin")
            cache = root / "cache"
            ranges_seen = []

            def fake_opener(req, timeout=None):
                apple_aea.official(req.full_url)
                rng = req.headers.get("Range") or req.get_header("Range")
                assert rng and rng.startswith("bytes="), rng
                start, end = [int(x) for x in rng[6:].split("-")]
                ranges_seen.append((start, end))
                return _FakeRangeResponse(blob[start:end + 1], req.full_url, f"bytes {start}-{end}/{len(blob)}")

            events = []
            staged = apple_fetch.fetch_apple_inputs(
                cache,
                lock_path=lock_path,
                progress=lambda phase, pct, msg: events.append((phase, pct, msg)),
                opener=fake_opener,
            )
            self.assertEqual(len(staged), 7)
            for m, (_, plain, _) in zip(members, entries):
                p = staged[f"apple/{m['file']}"]
                self.assertEqual(p.read_bytes(), plain)
                self.assertTrue(p.with_name(p.name + ".sha256").is_file())
            self.assertGreater(len(ranges_seen), 0)

            # Second call hits sidecar cache with zero network requests
            ranges_seen.clear()
            staged2 = apple_fetch.fetch_apple_inputs(cache, lock_path=lock_path, opener=fake_opener)
            self.assertEqual(ranges_seen, [])
            self.assertEqual(staged2, staged)

    def test_fetch_apple_inputs_from_mirror_and_rejects_corrupt_mirror(self):
        entries = [(comp, f"mirror-{comp}".encode() * 16, 0) for comp in apple_fetch.COMPONENTS]
        blob, members = _make_fake_zip(entries)
        # Attach a pinned FCS key expectation to member 0
        fake_pem = b"-----BEGIN PUBLIC KEY-----\nTESTKEY\n-----END PUBLIC KEY-----\n"
        members[0]["fcs_key_sha256"] = hashlib.sha256(fake_pem).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / "apple.lock.toml"
            _write_lock(lock_path, blob, members, "https://updates.cdn-apple.com/test/package.bin")
            # Re-append fcs_key_sha256 to first [[member]]
            text = lock_path.read_text(encoding="utf-8")
            lock_path.write_text(
                text.replace(f'sha256 = "{members[0]["sha256"]}"',
                             f'sha256 = "{members[0]["sha256"]}"\nfcs_key_sha256 = "{members[0]["fcs_key_sha256"]}"', 1),
                encoding="utf-8",
            )
            mirror = root / "mirror"
            (mirror / "keys").mkdir(parents=True)
            for m, (_, plain, _) in zip(members, entries):
                (mirror / m["file"]).write_bytes(plain)
            (mirror / "keys" / f"{members[0]['file']}.fcs.pem").write_bytes(fake_pem)

            staged = apple_fetch.fetch_apple_inputs(root / "cache", mirror=mirror, lock_path=lock_path)
            self.assertEqual(len(staged), 8)
            self.assertEqual(staged[f"apple/keys/{members[0]['file']}.fcs.pem"].read_bytes(), fake_pem)

            # Corrupt one file in mirror -> clean failure before staging
            (mirror / members[1]["file"]).write_bytes(b"corrupted")
            with self.assertRaises(apple_fetch.FetchError):
                apple_fetch.fetch_apple_inputs(root / "cache2", mirror=mirror, lock_path=lock_path)

    def test_finish_zip_cleans_part_on_checksum_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            part = root / "os.bin.part"
            part.write_bytes(b"wrong-content")
            state = root / "os.bin.part.json"
            state.write_text(json.dumps({"done": [0]}), encoding="utf-8")
            final = root / "os.bin"
            member = dict(
                file="os.bin", method=0, bytes=13, crc32="00000000", sha256="0" * 64,
            )
            with self.assertRaises(apple_fetch.FetchError):
                apple_fetch._finish_zip(member, part, final)
            self.assertFalse(part.exists())
            self.assertFalse(state.exists())
            self.assertFalse(final.exists())

    def test_inspect_apple_dir_and_decrypt_file_wrapper(self):
        entries = [(comp, f"check-{comp}".encode() * 8, 0) for comp in apple_fetch.COMPONENTS]
        blob, members = _make_fake_zip(entries)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / "apple.lock.toml"
            _write_lock(lock_path, blob, members, "https://updates.cdn-apple.com/test/package.bin")
            empty_info = apple_fetch.inspect_apple_dir(root / "cache", lock_path=lock_path)
            self.assertFalse(empty_info["ready"])
            self.assertEqual(empty_info["present_count"], 0)
            target = root / "cache" / "26C91"
            target.mkdir(parents=True)
            for m, (_, plain, _) in zip(members, entries):
                (target / m["file"]).write_bytes(plain)
            ready_info = apple_fetch.inspect_apple_dir(root / "cache", lock_path=lock_path)
            self.assertTrue(ready_info["ready"])
            self.assertEqual(ready_info["present_count"], len(members))

            pem_path = root / "test.fcs.pem"
            pem_path.write_bytes(b"-----BEGIN EC PRIVATE KEY-----\nDUMMY\n-----END EC PRIVATE KEY-----\n")
            with mock.patch.object(apple_aea, "metadata", return_value=(1, b"", {})), \
                 mock.patch.object(apple_aea, "archive_key", return_value=b"K" * 32) as unwrap_mock, \
                 mock.patch.object(apple_aea, "decrypt", return_value=(123, "abc")) as dec_mock:
                res = apple_aea.decrypt_file(root / "src.aea", root / "out.dmg", key=pem_path)
            self.assertEqual(res, (123, "abc"))
            unwrap_mock.assert_called_once()
            dec_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
