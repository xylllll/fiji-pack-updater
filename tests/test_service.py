from __future__ import annotations

import email.utils
import hashlib
import os
import re
import shutil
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

from fijipackupdater import config  # noqa: E402
from fijipackupdater.config import Settings  # noqa: E402
from fijipackupdater.service import UpdaterService  # noqa: E402


ZIP_NAME = config.zip_filename()


def build_package(path: Path) -> bytes:
    big = os.urandom(8 * 1024 * 1024 + 123)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("Fiji/fiji-windows-x64.exe", b"MZ fake launcher")
        zf.writestr("Fiji/jars/imagej-2.19.0.jar", b"new imagej")
        zf.writestr("Fiji/jars/newlib-1.0.jar", b"new lib")
        zf.writestr("Fiji/plugins/README.txt", b"official readme")
        zf.writestr("Fiji/config/jaunch/fiji.toml", b"[launch]")
        zf.writestr("Fiji/java/release", b"JAVA_VERSION=21")
        zf.writestr("Fiji/db.xml.gz", b"fake db")
        zf.writestr("Fiji/bigfile.bin", big)
    return path.read_bytes()


class PackageHandler(BaseHTTPRequestHandler):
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
            self.send_header("Content-Type", "text/plain")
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
            match = re.match(r"bytes=(\d+)-(\d+)", range_header)
            if not match:
                self.send_error(416)
                return
            start, end = int(match.group(1)), int(match.group(2))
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


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fiji-service-test-"))
        self.install = self.tmp / "Fiji"
        (self.install / "jars").mkdir(parents=True)
        (self.install / "plugins").mkdir()
        (self.install / "macros").mkdir()
        (self.install / "java").mkdir()
        (self.install / "fiji-windows-x64.exe").write_bytes(b"MZ old")
        (self.install / "jars" / "imagej-2.18.0.jar").write_bytes(b"old imagej")
        (self.install / "jars" / "oldlib-1.0.jar").write_bytes(b"old lib")
        (self.install / "plugins" / "CopilotJBridge-1.1.0.jar").write_bytes(b"copilot")
        (self.install / "macros" / "mine.ijm").write_bytes(b"my macro")

        zip_path = self.tmp / "pkg.zip"
        data = build_package(zip_path)
        PackageHandler.data = data
        PackageHandler.sha = hashlib.sha512(data).hexdigest()
        PackageHandler.last_modified = email.utils.formatdate(time.time() - 3600, usegmt=True)
        PackageHandler.ranges = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), PackageHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

        self.settings = Settings(
            install_dir=str(self.install),
            update_mode="full",
            mirror_mode="custom",
            custom_mirror=f"http://127.0.0.1:{self.port}/latest",
            connections=3,
            chunk_mb=1,
            backup_before_update=True,
            preserve_user_files=True,
            keep_backups=2,
        )
        self.patches = [
            mock.patch.object(config, "download_dir", lambda: self.tmp / "downloads"),
            mock.patch.object(config, "cache_dir", lambda: self.tmp / "cache"),
            mock.patch("fijipackupdater.service.running_fiji_processes",
                       return_value=[]),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_update_flow(self):
        service = UpdaterService(self.settings)
        check = service.check()
        self.assertTrue(check.selected is not None)
        self.assertEqual(check.remote_sha512, PackageHandler.sha)
        self.assertTrue(check.remote_size > 8 * 1024 * 1024)

        result = service.update(force=True)
        self.assertTrue(result.updated)
        self.assertGreaterEqual(len(PackageHandler.ranges), 2)
        self.assertTrue((self.install / "jars" / "imagej-2.19.0.jar").is_file())
        self.assertTrue((self.install / "jars" / "newlib-1.0.jar").is_file())
        self.assertTrue((self.install / "bigfile.bin").is_file())
        self.assertTrue((self.install / "plugins" / "CopilotJBridge-1.1.0.jar").is_file())
        self.assertTrue((self.install / "macros" / "mine.ijm").is_file())
        self.assertTrue((self.install / "jars" / "oldlib-1.0.jar").is_file())
        self.assertFalse((self.install / "jars" / "imagej-2.18.0.jar").exists())
        self.assertTrue(result.backup and result.backup.is_dir())
        self.assertTrue((result.backup / "jars" / "imagej-2.18.0.jar").is_file())

        record = __import__("json").loads(
            (self.install / config.RECORD_NAME).read_text(encoding="utf-8"))
        self.assertEqual(record["sha512"], PackageHandler.sha)

        check2 = service.check()
        self.assertEqual(check2.status, "latest")
        self.assertFalse(check2.needs_update)

    def test_update_when_latest_without_force(self):
        service = UpdaterService(self.settings)
        service.update(force=True)
        result = service.update(force=False)
        self.assertFalse(result.updated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
