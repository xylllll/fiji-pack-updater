from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fijipackupdater.downloader import (ChecksumMismatch, RangeDownloader,  # noqa: E402
                                    RangeUnsupported)


class RangeHandler(BaseHTTPRequestHandler):
    data = b""
    ranges: list[tuple[int, int]] = []
    fail_first = 0
    ignore_range = False
    lock = threading.Lock()

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def do_GET(self):  # noqa: N802
        if self.path != "/file.bin":
            self.send_error(404)
            return
        with self.lock:
            if type(self).fail_first > 0:
                type(self).fail_first -= 1
                self.close_connection = True
                return
        range_header = self.headers.get("Range", "")
        if range_header and not self.ignore_range:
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
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.data)}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            with self.lock:
                self.ranges.append((0, len(self.data) - 1))
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(self.data)))
            self.end_headers()
            self.wfile.write(self.data)


class DownloaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fiji-dl-test-"))
        self.data = os.urandom(5 * 1024 * 1024 + 12345)
        RangeHandler.data = self.data
        RangeHandler.ranges = []
        RangeHandler.fail_first = 0
        RangeHandler.ignore_range = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.port}/file.bin"
        self.sha = hashlib.sha512(self.data).hexdigest()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parallel_download_and_resume(self):
        work = self.tmp / "work"
        downloader = RangeDownloader(self.url, len(self.data), work, "file.bin",
                                     self.sha, connections=3, chunk_size=1024 * 1024)
        result = downloader.download()
        self.assertEqual(result.read_bytes(), self.data)
        self.assertGreater(len(RangeHandler.ranges), 3)

        # 断点续传：预先放好第 1 块和半个第 2 块
        work2 = self.tmp / "work-resume"
        work2.mkdir()
        chunk = 1024 * 1024
        (work2 / "chunk-00000.part").write_bytes(self.data[:chunk])
        (work2 / "chunk-00001.part").write_bytes(self.data[chunk:chunk + chunk // 2])
        RangeHandler.ranges = []
        downloader2 = RangeDownloader(self.url, len(self.data), work2, "file.bin",
                                      self.sha, connections=2, chunk_size=chunk)
        result2 = downloader2.download()
        self.assertEqual(result2.read_bytes(), self.data)
        starts = [start for start, _ in RangeHandler.ranges]
        self.assertNotIn(0, starts)
        self.assertIn(chunk + chunk // 2, starts)

    def test_retry_after_disconnects(self):
        RangeHandler.fail_first = 3
        work = self.tmp / "work-retry"
        downloader = RangeDownloader(self.url, len(self.data), work, "file.bin",
                                     self.sha, connections=4, chunk_size=1024 * 1024)
        t0 = time.time()
        result = downloader.download()
        self.assertEqual(result.read_bytes(), self.data)
        self.assertLess(time.time() - t0, 30)

    def test_checksum_mismatch_cleans_up(self):
        work = self.tmp / "work-bad"
        downloader = RangeDownloader(self.url, len(self.data), work, "file.bin",
                                     "0" * 128, connections=2, chunk_size=1024 * 1024)
        with self.assertRaises(ChecksumMismatch):
            downloader.download()
        self.assertFalse((work / "file.bin").exists())
        self.assertEqual(list(work.glob("chunk-*.part")), [])

    def test_range_unsupported_falls_back(self):
        RangeHandler.ignore_range = True
        work = self.tmp / "work-norange"
        downloader = RangeDownloader(self.url, len(self.data), work, "file.bin",
                                     self.sha, connections=2, chunk_size=1024 * 1024)
        with self.assertRaises(RangeUnsupported):
            downloader.download()
        result = downloader.download_sequential()
        self.assertEqual(result.read_bytes(), self.data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
