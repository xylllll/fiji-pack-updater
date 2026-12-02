from __future__ import annotations

import gzip
import shutil
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fijipackupdater.partialzip import ZipMember, ZipPackage, build_plan  # noqa: E402
from fijipackupdater.sitedb import parse_db  # noqa: E402
from fijipackupdater.updater_checksum import updater_digest  # noqa: E402


def make_jar(tag: bytes) -> bytes:
    import io
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("x.txt", tag)
    return buffer.getvalue()


def member(rel: str, data: bytes) -> ZipMember:
    return ZipMember(
        name="Fiji/" + rel,
        rel_path=rel,
        crc32=zlib.crc32(data) & 0xFFFFFFFF,
        compressed_size=len(data),
        uncompressed_size=len(data),
        method=0,
        flags=0,
        local_header_offset=0,
        date_time=(2026, 1, 1, 0, 0, 0),
    )


class PreviousVersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fiji-prev-version-"))
        self.install = self.tmp / "Fiji"
        (self.install / "jars").mkdir(parents=True)
        self.old_bytes = make_jar(b"old-json")
        self.new_bytes = make_jar(b"new-json")
        (self.install / "fiji-windows-x64.exe").write_bytes(b"launcher")
        old_path = self.install / "jars" / "json-20240303.jar"
        old_path.write_bytes(self.old_bytes)
        self.old_digest = updater_digest("jars/json-20240303.jar", old_path)

        db_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<pluginRecords>
  <plugin filename="jars/json-20250517.jar">
    <version checksum="{updater_digest('jars/json-20250517.jar', self._write(self.new_bytes))}"
             timestamp="20260716221137" filesize="{len(self.new_bytes)}"/>
    <previous-version filename="jars/json-20240303.jar" checksum="{self.old_digest}"
                      timestamp="20250122172943" timestamp-obsolete="20260716221137"/>
  </plugin>
  <plugin filename="jars/old.jar">
    <version checksum="{'a' * 40}" timestamp="20260101000000" filesize="1"/>
    <previous-version filename="jars/a-old.jar" checksum="{'b' * 40}"
                      timestamp="20250101000000" timestamp-obsolete="1"/>
  </plugin>
</pluginRecords>
"""
        self.site_db = parse_db(gzip.compress(db_xml.encode("utf-8")))
        self.package = ZipPackage(
            url="", size=1,
            members=[
                member("fiji-windows-x64.exe", b"launcher"),
                member("jars/json-20250517.jar", self.new_bytes),
            ],
        )

    def _write(self, data: bytes) -> Path:
        path = self.tmp / "digest.jar"
        path.write_bytes(data)
        return path

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_replaced_by_parsed(self):
        self.assertEqual(self.site_db.replaced_by["jars/json-20240303.jar"],
                         "jars/json-20250517.jar")
        self.assertEqual(self.site_db.replaced_by["jars/a-old.jar"], "jars/old.jar")

    def test_old_version_removed_when_new_installed(self):
        plan = build_plan(self.install, self.package, None, self.site_db)
        changed = {m.rel_path for m in plan.changed}
        self.assertIn("jars/json-20250517.jar", changed)
        self.assertIn(self.install / "jars" / "json-20240303.jar", plan.removals)
        self.assertEqual(plan.forced_removals, [])

    def test_duplicate_repaired_when_both_already_installed(self):
        (self.install / "jars" / "json-20250517.jar").write_bytes(self.new_bytes)
        plan = build_plan(self.install, self.package, None, self.site_db)
        self.assertEqual(plan.changed, [])
        self.assertIn(self.install / "jars" / "json-20240303.jar", plan.removals)

    def test_modified_old_version_moved_to_backup_when_new_installed(self):
        (self.install / "jars" / "json-20250517.jar").write_bytes(self.new_bytes)
        (self.install / "jars" / "json-20240303.jar").write_bytes(
            make_jar(b"user-modified-old-json"))
        plan = build_plan(self.install, self.package, None, self.site_db)
        self.assertEqual(plan.changed, [])
        self.assertIn(self.install / "jars" / "json-20240303.jar", plan.removals)
        self.assertEqual([item.rel_path for item in plan.forced_removals],
                         ["jars/json-20240303.jar"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
