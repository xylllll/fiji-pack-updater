from __future__ import annotations

import email.utils
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fijipackupdater import config, partialzip  # noqa: E402
from fijipackupdater.config import Settings  # noqa: E402
from fijipackupdater.downloader import DownloadError  # noqa: E402
from fijipackupdater.service import UpdaterService  # noqa: E402

ZIP_NAME = config.zip_filename()


class ZipHandler(BaseHTTPRequestHandler):
    data = b""
    sha = ""
    last_modified = ""
    ranges: list[tuple[int, int]] = []
    lock = threading.Lock()

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _headers(self, length: int) -> None:
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", self.last_modified)
        self.end_headers()

    def do_HEAD(self):  # noqa: N802
        if self.path.endswith(".sha512"):
            body = f"{self.sha}  {ZIP_NAME}\n".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return
        if not self.path.endswith(ZIP_NAME):
            self.send_error(404)
            return
        self.send_response(200)
        self._headers(len(self.data))

    def do_GET(self):  # noqa: N802
        if self.path.endswith(".sha512"):
            body = f"{self.sha}  {ZIP_NAME}\n".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self.path.endswith(ZIP_NAME):
            self.send_error(404)
            return
        range_header = self.headers.get("Range")
        if range_header:
            match = re.match(r"bytes=(\d+)-(\d*)", range_header)
            if not match:
                self.send_error(416)
                return
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else len(self.data) - 1
            if start >= len(self.data):
                self.send_error(416)
                return
            end = min(end, len(self.data) - 1)
            body = self.data[start:end + 1]
            with self.lock:
                self.ranges.append((start, end))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.data)}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Last-Modified", self.last_modified)
            self.end_headers()
            self.wfile.write(body)
        else:
            with self.lock:
                self.ranges.append((0, len(self.data) - 1))
            self.send_response(200)
            self._headers(len(self.data))
            self.wfile.write(self.data)


def build_zip(path: Path, files: dict[str, bytes], stored: tuple[str, ...] = ()) -> bytes:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            method = zipfile.ZIP_STORED if name in stored else zipfile.ZIP_DEFLATED
            zf.writestr(name, data, compress_type=method)
    return path.read_bytes()


def find_local_header(data: bytes, name: str) -> tuple[int, int]:
    target = name.encode("utf-8")
    pos = 0
    while True:
        pos = data.find(b"PK\x03\x04", pos)
        if pos < 0:
            raise AssertionError(f"找不到 ZIP 成员：{name}")
        name_len, extra_len = struct.unpack_from("<HH", data, pos + 26)
        if data[pos + 30:pos + 30 + name_len] == target:
            return pos, pos + 30 + name_len + extra_len
        pos += 4


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fiji-inc-test-"))
        self.install = self.tmp / "Fiji"
        (self.install / "jars").mkdir(parents=True)
        (self.install / "plugins").mkdir()

        self.package_files = {
            "Fiji/fiji-windows-x64.exe": b"launcher-v1",
            "Fiji/jars/same.jar": b"same-jar-content" * 50,
            "Fiji/jars/stale.jar": b"new-stale-content" * 20,
            "Fiji/jars/fresh-1.0.jar": b"fresh-content",
            "Fiji/jars/oldlib-2.0.jar": b"oldlib-two",
            "Fiji/db.xml.gz": b"db-version-2",
        }
        zip_path = self.tmp / "pkg.zip"
        data = build_zip(zip_path, self.package_files,
                         stored=("Fiji/db.xml.gz", "Fiji/jars/fresh-1.0.jar"))
        ZipHandler.data = data
        ZipHandler.sha = hashlib.sha512(data).hexdigest()
        ZipHandler.last_modified = email.utils.formatdate(time.time() - 7200, usegmt=True)
        ZipHandler.ranges = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), ZipHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

        (self.install / "fiji-windows-x64.exe").write_bytes(b"launcher-v1")
        (self.install / "jars" / "same.jar").write_bytes(b"same-jar-content" * 50)
        (self.install / "jars" / "stale.jar").write_bytes(b"old-stale-content")
        (self.install / "jars" / "oldlib-1.0.jar").write_bytes(b"oldlib-one")
        (self.install / "db.xml.gz").write_bytes(b"db-version-1")
        (self.install / "plugins" / "mine.jar").write_bytes(b"user-plugin")
        (self.install / "plugins" / "CopilotJBridge-1.1.0.jar").write_bytes(b"copilot")
        old_time = 1_600_000_000
        for rel in ("jars/same.jar", "plugins/mine.jar", "fiji-windows-x64.exe"):
            os.utime(self.install / rel, (old_time, old_time))
        self.same_mtime = (self.install / "jars" / "same.jar").stat().st_mtime_ns
        self.user_mtime = (self.install / "plugins" / "mine.jar").stat().st_mtime_ns

        (self.install / config.RECORD_NAME).write_text(json.dumps({
            "schema": 1,
            "installed_build": "2020-01-01T00:00:00+00:00",
            "installed_at": "2020-01-01T00:00:00+00:00",
            "sha512": "0" * 128,
            "size": 123,
        }), encoding="utf-8")

        self.settings = Settings(
            install_dir=str(self.install),
            update_mode="incremental",
            mirror_mode="custom",
            custom_mirror=f"http://127.0.0.1:{self.port}/latest",
            connections=2,
            backup_before_update=True,
            preserve_user_files=True,
            keep_backups=2,
        )
        self.patches = [
            mock.patch.object(config, "download_dir", lambda: self.tmp / "downloads"),
            mock.patch.object(config, "cache_dir", lambda: self.tmp / "cache"),
            mock.patch("fijipackupdater.service.running_fiji_processes",
                       return_value=[]),
            mock.patch("fijipackupdater.service.site_db_for_install",
                       return_value=None),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_only_changed_members_are_downloaded(self):
        same_offset, same_data_offset = find_local_header(ZipHandler.data, "Fiji/jars/same.jar")
        service = UpdaterService(self.settings)
        check = service.check()
        self.assertEqual(check.remote_sha512, ZipHandler.sha)
        ZipHandler.ranges = []

        result = service.update(force=True)
        self.assertTrue(result.updated)
        self.assertIn("增量更新完成", result.message)

        self.assertEqual((self.install / "jars" / "stale.jar").read_bytes(),
                         b"new-stale-content" * 20)
        self.assertEqual((self.install / "jars" / "fresh-1.0.jar").read_bytes(),
                         b"fresh-content")
        # 没有元数据证明旧 jar 是官方版本：保留本地旧 jar，跳过同族新 jar
        self.assertFalse((self.install / "jars" / "oldlib-2.0.jar").exists())
        self.assertEqual((self.install / "jars" / "oldlib-1.0.jar").read_bytes(),
                         b"oldlib-one")
        # db.xml.gz 是本地更新站数据库：有差异时保留
        self.assertEqual((self.install / "db.xml.gz").read_bytes(), b"db-version-1")
        self.assertEqual(result.preserved, 1)
        self.assertEqual(result.preserved_metadata, 1)
        self.assertIn("保留本地修改", result.message)

        # 用户文件原样保留
        self.assertEqual((self.install / "plugins" / "mine.jar").read_bytes(), b"user-plugin")
        self.assertTrue((self.install / "plugins" / "CopilotJBridge-1.1.0.jar").is_file())
        self.assertEqual((self.install / "jars" / "same.jar").stat().st_mtime_ns,
                         self.same_mtime)
        self.assertEqual((self.install / "plugins" / "mine.jar").stat().st_mtime_ns,
                         self.user_mtime)

        # 未变化的成员不应被请求数据
        offsets = {start for start, _end in ZipHandler.ranges}
        self.assertNotIn(same_offset, offsets)
        self.assertNotIn(same_data_offset, offsets)

        backup = result.backup
        self.assertIsNotNone(backup)
        self.assertTrue(backup and backup.is_dir())
        self.assertEqual((backup / "jars" / "stale.jar").read_bytes(), b"old-stale-content")
        self.assertEqual((backup / "jars" / "oldlib-1.0.jar").read_bytes(), b"oldlib-one")
        self.assertEqual((backup / "db.xml.gz").read_bytes(), b"db-version-1")

        manifest = json.loads((self.install / partialzip.MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], 2)
        self.assertEqual(manifest["sha512"], ZipHandler.sha)
        self.assertIn("jars/fresh-1.0.jar", manifest["files"])
        # 排除 .checksums / db.xml.gz / 被同族冲突跳过的 oldlib-2.0
        self.assertEqual(len(manifest["files"]), 4)
        self.assertNotIn("db.xml.gz", manifest["files"])
        self.assertNotIn("jars/oldlib-2.0.jar", manifest["files"])

        record = json.loads((self.install / config.RECORD_NAME).read_text(encoding="utf-8"))
        self.assertEqual(record["sha512"], ZipHandler.sha)
        self.assertEqual(record["update_mode"], "incremental")
        self.assertEqual(record["files_updated"], 1)
        self.assertEqual(record["files_added"], 1)
        self.assertEqual(record["files_removed"], 0)
        self.assertEqual(record["preserved_modified"], 1)
        self.assertEqual(record["preserved_metadata"], 1)
        self.assertEqual(record["skipped_conflicts"], 1)

    def test_no_changes_reports_up_to_date(self):
        for name, data in self.package_files.items():
            rel = name.split("/", 1)[1]
            path = self.install.joinpath(*rel.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.install / "db.xml.gz").write_bytes(b"db-version-2")
        (self.install / "jars" / "oldlib-1.0.jar").unlink()

        service = UpdaterService(self.settings)
        result = service.update(force=True)
        self.assertFalse(result.updated)
        self.assertIn("一致", result.message)
        self.assertEqual(list(self.tmp.glob("Fiji.backup-*")), [])
        self.assertTrue((self.install / partialzip.MANIFEST_NAME).is_file())
        record = json.loads((self.install / config.RECORD_NAME).read_text(encoding="utf-8"))
        self.assertEqual(record["sha512"], ZipHandler.sha)
        self.assertEqual(record["update_mode"], "incremental")

    def test_crc_mismatch_does_not_touch_install(self):
        zip_path = self.tmp / "bad.zip"
        files = {"Fiji/jars/stale.jar": b"THIS-CONTENT-WILL-BE-CORRUPTED"}
        data = bytearray(build_zip(zip_path, files, stored=("Fiji/jars/stale.jar",)))
        marker = files["Fiji/jars/stale.jar"]
        index = data.find(marker)
        self.assertGreaterEqual(index, 0)
        data[index] ^= 0xFF
        ZipHandler.data = bytes(data)
        ZipHandler.sha = hashlib.sha512(data).hexdigest()
        ZipHandler.ranges = []

        with mock.patch.object(partialzip, "MEMBER_ATTEMPTS", 1), \
                mock.patch.object(partialzip, "MEMBER_RETRY_DELAYS", (0.0,)):
            service = UpdaterService(self.settings)
            with self.assertRaises(DownloadError):
                service.update(force=True)

        self.assertEqual((self.install / "jars" / "stale.jar").read_bytes(),
                         b"old-stale-content")
        self.assertFalse((self.install / "jars" / "fresh-1.0.jar").exists())
        self.assertEqual(list(self.tmp.glob("Fiji.backup-*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
