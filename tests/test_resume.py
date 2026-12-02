from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fijipackupdater.net import HttpClient  # noqa: E402
from fijipackupdater.partialzip import (UpdatePlan, download_changed,  # noqa: E402
                                        fetch_package)

ZIP_NAME = "pkg.zip"


class RangeHandler(BaseHTTPRequestHandler):
    data = b""
    abort_next_large = False
    lock = threading.Lock()

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def do_GET(self):  # noqa: N802
        if not self.path.endswith(ZIP_NAME):
            self.send_error(404)
            return
        range_header = self.headers.get("Range")
        if not range_header:
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.data)))
            self.end_headers()
            self.wfile.write(self.data)
            return
        match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if not match:
            self.send_error(416)
            return
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else len(self.data) - 1
        end = min(end, len(self.data) - 1)
        if start >= len(self.data):
            self.send_error(416)
            return
        body = self.data[start:end + 1]
        with self.lock:
            abort = self.abort_next_large and len(body) > 200 * 1024
            if abort:
                self.abort_next_large = False
        if abort:
            # 只返回 100KB，模拟服务器/网络提前断开；客户端应续传剩余部分
            body = body[:100 * 1024]
        self.send_response(206)
        self.send_header("Content-Range",
                         f"bytes {start}-{start + len(body) - 1}/{len(self.data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fiji-resume-test-"))
        self.big_stored = os.urandom(300 * 1024)
        self.big_deflated = os.urandom(300 * 1024)
        zip_path = self.tmp / ZIP_NAME
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr("Fiji/jars/big-stored.bin", self.big_stored,
                             compress_type=zipfile.ZIP_STORED)
            archive.writestr("Fiji/jars/big-deflated.bin", self.big_deflated,
                             compress_type=zipfile.ZIP_DEFLATED)
        RangeHandler.data = zip_path.read_bytes()
        RangeHandler.abort_next_large = True
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/{ZIP_NAME}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_large_members_resume_after_partial_response(self):
        package = fetch_package(self.url, len(RangeHandler.data),
                                HttpClient(timeout=20), timeout=20)
        self.assertEqual(len(package.files), 2)
        stage = self.tmp / "stage"
        plan = UpdatePlan(
            package=package,
            changed=list(package.files),
            missing=[],
            total_compressed=sum(m.compressed_size for m in package.files),
            total_uncompressed=sum(m.uncompressed_size for m in package.files),
        )
        download_changed(plan, [self.url], stage, 2, None,
                         threading.Event(), timeout=20)
        stored = stage / "jars" / "big-stored.bin"
        deflated = stage / "jars" / "big-deflated.bin"
        self.assertEqual(stored.read_bytes(), self.big_stored)
        self.assertEqual(deflated.read_bytes(), self.big_deflated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
