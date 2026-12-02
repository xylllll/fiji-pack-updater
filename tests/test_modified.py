from __future__ import annotations

import email.utils
import gzip
import hashlib
import io
import json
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

from fijipackupdater import config, partialzip  # noqa: E402
from fijipackupdater.config import Settings  # noqa: E402
from fijipackupdater.service import UpdaterService  # noqa: E402
from fijipackupdater.updater_checksum import updater_digest  # noqa: E402

ZIP_NAME = config.zip_filename()


def make_jar(entries: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED,
             level: int | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression,
                         compresslevel=level) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def crc32(data: bytes) -> int:
    import zlib
    return zlib.crc32(data) & 0xFFFFFFFF


class Handler(BaseHTTPRequestHandler):
    package = b""
    sha = ""
    site_db = b""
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
        self._headers(len(self.package))

    def do_GET(self):  # noqa: N802
        if self.path.endswith("/site/db.xml.gz"):
            self.send_response(200)
            self.send_header("Content-Type", "application/x-gzip")
            self.send_header("Content-Length", str(len(self.site_db)))
            self.end_headers()
            self.wfile.write(self.site_db)
            return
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
        if not range_header:
            self.send_response(200)
            self._headers(len(self.package))
            self.wfile.write(self.package)
            return
        match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if not match:
            self.send_error(416)
            return
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else len(self.package) - 1
        if start >= len(self.package):
            self.send_error(416)
            return
        end = min(end, len(self.package) - 1)
        body = self.package[start:end + 1]
        with self.lock:
            self.ranges.append((start, end))
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.package)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ModificationAwareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fiji-modified-test-"))
        self.install = self.tmp / "Fiji"
        (self.install / "jars").mkdir(parents=True)
        (self.install / "plugins").mkdir()
        (self.install / "config").mkdir()

        # 本地文件
        self.tracked_old = make_jar({"a.txt": b"tracked-old"})
        self.tracked_new = make_jar({"a.txt": b"tracked-new"})
        self.tracked_mod_local = make_jar({"a.txt": b"local-modified"})
        self.tracked_mod_official = make_jar({"a.txt": b"official-mod"})
        # 内容相同、压缩级别不同 → updater digest 相同，CRC 不同（模拟完整包重打包）
        self.repacked_local = make_jar({"a.txt": b"same-content"}, level=1)
        self.repacked_package = make_jar({"a.txt": b"same-content"}, level=9)
        self.oldlib_old = make_jar({"lib.txt": b"oldlib-one-official"})
        self.oldlib_new = make_jar({"lib.txt": b"oldlib-two-official"})
        self.pinned_old = b"pinned-user-modified"
        self.pinned_new = b"pinned-two-official"
        self.obsolete_old = make_jar({"lib.txt": b"obsolete-official"})

        files = {
            "jars/tracked-old.jar": self.tracked_old,
            "jars/tracked-mod.jar": self.tracked_mod_local,
            "jars/repacked.jar": self.repacked_local,
            "jars/oldlib-1.0.jar": self.oldlib_old,
            "jars/pinned-1.0.jar": self.pinned_old,
            "jars/obsolete-old.jar": self.obsolete_old,
            "config/untracked-official.txt": b"old-config",
            "config/untracked-modified.txt": b"my-config",
            ".checksums": b"local-checksums",
            "fiji-windows-x64.exe": b"launcher",
            "plugins/mine.jar": b"user-plugin",
        }
        for rel, data in files.items():
            path = self.install.joinpath(*rel.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        # 包内文件
        self.package_files = {
            "Fiji/fiji-windows-x64.exe": b"launcher",
            "Fiji/jars/tracked-old.jar": self.tracked_new,
            "Fiji/jars/tracked-mod.jar": self.tracked_mod_official,
            "Fiji/jars/repacked.jar": self.repacked_package,
            "Fiji/jars/missing-new.jar": b"missing-new",
            "Fiji/jars/oldlib-2.0.jar": self.oldlib_new,
            "Fiji/jars/pinned-2.0.jar": self.pinned_new,
            "Fiji/config/untracked-official.txt": b"new-config",
            "Fiji/config/untracked-modified.txt": b"official-old-config",
            "Fiji/db.xml.gz": b"package-db",
            "Fiji/.checksums": b"package-checksums",
        }
        zip_path = self.tmp / "pkg.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in self.package_files.items():
                archive.writestr(name, data)
        package = zip_path.read_bytes()
        Handler.package = package
        Handler.sha = hashlib.sha512(package).hexdigest()
        Handler.last_modified = email.utils.formatdate(time.time() - 7200, usegmt=True)
        Handler.ranges = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

        # 计算 jar 的 updater 校验和
        def jar_digest_name(data: bytes) -> str:
            path = self.tmp / ("digest-" + hashlib.sha1(data).hexdigest() + ".jar")
            path.write_bytes(data)
            return updater_digest("jars/x.jar", path)

        d_tracked_old = jar_digest_name(self.tracked_old)
        d_tracked_new = jar_digest_name(self.tracked_new)
        d_tracked_mod_official = jar_digest_name(self.tracked_mod_official)
        d_repacked_local = jar_digest_name(self.repacked_local)
        d_repacked_package = jar_digest_name(self.repacked_package)
        self.assertEqual(d_repacked_local, d_repacked_package)
        d_oldlib_old = jar_digest_name(self.oldlib_old)
        d_oldlib_new = jar_digest_name(self.oldlib_new)
        d_obsolete = jar_digest_name(self.obsolete_old)

        db_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<pluginRecords>
  <update-site name="Fiji-Latest" url="http://127.0.0.1:{self.port}/site/" timestamp="20260101000000"/>
  <plugin filename="jars/tracked-old.jar">
    <version checksum="{d_tracked_new}" timestamp="20260101000000" filesize="1"/>
    <previous-version filename="jars/tracked-old.jar" checksum="{d_tracked_old}" timestamp="20250101000000" timestamp-obsolete="0"/>
  </plugin>
  <plugin filename="jars/tracked-mod.jar">
    <version checksum="{d_tracked_mod_official}" timestamp="20260101000000" filesize="1"/>
  </plugin>
  <plugin filename="jars/repacked.jar">
    <version checksum="{d_repacked_package}" timestamp="20260101000000" filesize="1"/>
  </plugin>
  <plugin filename="jars/oldlib-2.0.jar">
    <version checksum="{d_oldlib_new}" timestamp="20260101000000" filesize="1"/>
    <previous-version filename="jars/oldlib-1.0.jar" checksum="{d_oldlib_old}" timestamp="20250101000000" timestamp-obsolete="1"/>
  </plugin>
  <plugin filename="jars/obsolete-old.jar">
    <previous-version filename="jars/obsolete-old.jar" checksum="{d_obsolete}" timestamp="20250101000000" timestamp-obsolete="1"/>
  </plugin>
</pluginRecords>
"""
        Handler.site_db = gzip.compress(db_xml.encode("utf-8"))

        # 本地 db：启用指向假更新站的 Fiji-Latest
        local_db_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<pluginRecords>
  <update-site name="Fiji-Latest" url="http://127.0.0.1:{self.port}/site/" timestamp="20250101000000"/>
</pluginRecords>
"""
        local_db = gzip.compress(local_db_xml.encode("utf-8"))
        (self.install / "db.xml.gz").write_bytes(local_db)
        self.local_db = local_db

        # schema 2 清单：已知的上一版目标 CRC
        manifest = {
            "schema": 2,
            "sha512": "1" * 128,
            "files": {
                "config/untracked-official.txt": {
                    "size": len(b"old-config"), "crc32": f"{crc32(b'old-config'):08x}"},
                "config/untracked-modified.txt": {
                    "size": len(b"official-old-config"),
                    "crc32": f"{crc32(b'official-old-config'):08x}"},
            },
        }
        (self.install / partialzip.MANIFEST_NAME).write_text(
            json.dumps(manifest), encoding="utf-8")
        (self.install / config.RECORD_NAME).write_text(json.dumps({
            "schema": 2,
            "installed_build": "2020-01-01T00:00:00+00:00",
            "installed_at": "2020-01-01T00:00:00+00:00",
            "sha512": "1" * 128,
            "size": 1,
        }), encoding="utf-8")

        self.settings = Settings(
            install_dir=str(self.install),
            update_mode="incremental",
            preserve_modified_files=True,
            mirror_mode="custom",
            custom_mirror=f"http://127.0.0.1:{self.port}/latest",
            connections=2,
            backup_before_update=True,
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

    def test_modification_aware_update(self):
        service = UpdaterService(self.settings)
        result = service.update(force=True)
        self.assertTrue(result.updated)
        self.assertIn("保留本地修改 3 个", result.message)

        # 官方旧版 → 更新
        self.assertEqual((self.install / "jars/tracked-old.jar").read_bytes(),
                         self.tracked_new)
        # 本地修改 → 保留
        self.assertEqual((self.install / "jars/tracked-mod.jar").read_bytes(),
                         self.tracked_mod_local)
        # 内容已等于更新站当前版本（重打包）→ 不下载
        self.assertEqual((self.install / "jars/repacked.jar").read_bytes(),
                         self.repacked_local)
        # 清单 CRC 匹配 → 更新；清单 CRC 不匹配 → 保留
        self.assertEqual((self.install / "config/untracked-official.txt").read_bytes(),
                         b"new-config")
        self.assertEqual((self.install / "config/untracked-modified.txt").read_bytes(),
                         b"my-config")
        # 官方旧族 → 移除并安装新族
        self.assertFalse((self.install / "jars/oldlib-1.0.jar").exists())
        self.assertEqual((self.install / "jars/oldlib-2.0.jar").read_bytes(),
                         self.oldlib_new)
        # 更新站已移除（db 无当前版本）→ 清理
        self.assertFalse((self.install / "jars/obsolete-old.jar").exists())
        # 无法确认的旧族 → 保留并跳过新族
        self.assertEqual((self.install / "jars/pinned-1.0.jar").read_bytes(),
                         self.pinned_old)
        self.assertFalse((self.install / "jars/pinned-2.0.jar").exists())
        # 缺失文件 → 安装
        self.assertEqual((self.install / "jars/missing-new.jar").read_bytes(),
                         b"missing-new")
        # 元数据：db 保留、.checksums 忽略
        self.assertEqual((self.install / "db.xml.gz").read_bytes(), self.local_db)
        self.assertEqual((self.install / ".checksums").read_bytes(), b"local-checksums")
        # 用户文件不动
        self.assertEqual((self.install / "plugins/mine.jar").read_bytes(), b"user-plugin")

        backup = result.backup
        self.assertTrue(backup and backup.is_dir())
        self.assertEqual((backup / "jars/tracked-old.jar").read_bytes(), self.tracked_old)
        self.assertEqual((backup / "jars/tracked-mod.jar").read_bytes(), self.tracked_mod_local)
        self.assertEqual((backup / "jars/pinned-1.0.jar").read_bytes(), self.pinned_old)
        self.assertEqual((backup / "config/untracked-modified.txt").read_bytes(), b"my-config")
        self.assertEqual((backup / "db.xml.gz").read_bytes(), self.local_db)
        self.assertEqual((backup / "jars/oldlib-1.0.jar").read_bytes(), self.oldlib_old)
        self.assertEqual((backup / "jars/obsolete-old.jar").read_bytes(), self.obsolete_old)

        manifest = json.loads((self.install / partialzip.MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], 2)
        self.assertNotIn("db.xml.gz", manifest["files"])
        self.assertNotIn(".checksums", manifest["files"])
        self.assertNotIn("jars/pinned-2.0.jar", manifest["files"])
        self.assertEqual(len(manifest["files"]), 8)

        record = json.loads((self.install / config.RECORD_NAME).read_text(encoding="utf-8"))
        self.assertEqual(record["files_updated"], 2)
        self.assertEqual(record["files_added"], 2)
        self.assertEqual(record["files_removed"], 2)
        self.assertEqual(record["preserved_modified"], 3)
        self.assertEqual(record["preserved_metadata"], 1)
        self.assertEqual(record["skipped_conflicts"], 1)

    def test_overwrite_modified_setting(self):
        self.settings.preserve_modified_files = False
        service = UpdaterService(self.settings)
        result = service.update(force=True)
        self.assertTrue(result.updated)
        self.assertEqual((self.install / "jars/tracked-mod.jar").read_bytes(),
                         self.tracked_mod_official)
        # 关闭保留后，无法确认的旧族也按官方旧版处理：移除旧 jar，安装新 jar
        self.assertFalse((self.install / "jars/pinned-1.0.jar").exists())
        self.assertEqual((self.install / "jars/pinned-2.0.jar").read_bytes(),
                         self.pinned_new)
        self.assertEqual((self.install / "config/untracked-modified.txt").read_bytes(),
                         b"official-old-config")

    def test_only_site_files_skips_untracked(self):
        self.settings.only_update_site_files = True
        service = UpdaterService(self.settings)
        result = service.update(force=True)
        self.assertTrue(result.updated)
        # 更新站跟踪的文件仍然更新/保留/清理
        self.assertEqual((self.install / "jars/tracked-old.jar").read_bytes(),
                         self.tracked_new)
        self.assertEqual((self.install / "jars/tracked-mod.jar").read_bytes(),
                         self.tracked_mod_local)
        self.assertEqual((self.install / "jars/oldlib-2.0.jar").read_bytes(),
                         self.oldlib_new)
        self.assertFalse((self.install / "jars/oldlib-1.0.jar").exists())
        self.assertFalse((self.install / "jars/obsolete-old.jar").exists())
        # 未跟踪文件跳过：清单 CRC 匹配的 config、缺失的新文件、同族新文件
        self.assertEqual((self.install / "config/untracked-official.txt").read_bytes(),
                         b"old-config")
        self.assertFalse((self.install / "jars/missing-new.jar").exists())
        self.assertEqual((self.install / "jars/pinned-1.0.jar").read_bytes(),
                         self.pinned_old)
        self.assertFalse((self.install / "jars/pinned-2.0.jar").exists())
        self.assertGreater(result.skipped_runtime, 0)
        record = json.loads((self.install / config.RECORD_NAME).read_text(encoding="utf-8"))
        self.assertTrue(record["only_update_site_files"])
        self.assertEqual(record["skipped_runtime"], result.skipped_runtime)

    def test_remote_db_failure_uses_manifest(self):
        Handler.site_db = b"not a valid db"
        service = UpdaterService(self.settings)
        result = service.update(force=True)
        self.assertTrue(result.updated)
        # 清单 CRC 仍然有效
        self.assertEqual((self.install / "config/untracked-modified.txt").read_bytes(),
                         b"my-config")
        # 没有 db 时，tracked-mod 没有清单记录 → 首次运行回退，更新
        self.assertEqual((self.install / "jars/tracked-mod.jar").read_bytes(),
                         self.tracked_mod_official)


if __name__ == "__main__":
    unittest.main(verbosity=2)
