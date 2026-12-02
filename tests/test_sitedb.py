from __future__ import annotations

import gzip
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fijipackupdater import sitedb  # noqa: E402


DB_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<pluginRecords>
  <update-site name="Fiji-Latest" url="https://sites.imagej.net/Fiji/" timestamp="20260101000000"/>
  <plugin filename="jars/a.jar">
    <version checksum="{'a' * 40}" timestamp="20260101000000" filesize="10"/>
    <previous-version filename="jars/a-old.jar" checksum="{'b' * 40}" timestamp="20250101000000" timestamp-obsolete="1"/>
  </plugin>
  <plugin filename="jars/mac.jar">
    <platform>macosx</platform>
    <version checksum="{'c' * 40}" timestamp="20260101000000" filesize="10"/>
  </plugin>
  <plugin filename="jars/win.jar">
    <platform>winx</platform>
    <version checksum="{'d' * 40}" timestamp="20260101000000" filesize="10"/>
  </plugin>
  <plugin filename="jars/old.jar">
    <previous-version filename="jars/old.jar" checksum="{'e' * 40}" timestamp="20250101000000" timestamp-obsolete="1"/>
  </plugin>
</pluginRecords>
"""


class SiteDbTests(unittest.TestCase):
    def test_parse_history_platform_and_obsolete(self):
        db = sitedb.parse_db(gzip.compress(DB_XML.encode("utf-8")),
                             platform_name="win64")
        self.assertEqual(db.current_checksum["jars/a.jar"], "a" * 40)
        self.assertIn("a" * 40, db.known("jars/a.jar"))
        self.assertIn("b" * 40, db.known("jars/a.jar"))
        self.assertIn("b" * 40, db.known("jars/a-old.jar"))
        self.assertEqual(db.obsolete_files["jars/a-old.jar"], "b" * 40)
        self.assertNotIn("jars/mac.jar", db.current_checksum)
        self.assertIn("jars/win.jar", db.current_checksum)
        self.assertIn("jars/old.jar", db.obsolete_current)
        self.assertIn("e" * 40, db.known("jars/old.jar"))
        self.assertEqual(db.replaced_by["jars/a-old.jar"], "jars/a.jar")
        self.assertEqual(db.site_timestamp, "20260101000000")

    def test_merge_unions_checksums(self):
        one = sitedb.parse_db(gzip.compress(DB_XML.encode("utf-8")),
                              platform_name="win64")
        two = sitedb.SiteDb(current_checksum={"jars/x.jar": "e" * 40},
                            known_checksums={"jars/x.jar": {"e" * 40}},
                            files={"jars/x.jar"},
                            obsolete_current={"jars/y.jar"})
        one.merge(two)
        self.assertIn("jars/x.jar", one.current_checksum)
        self.assertIn("e" * 40, one.known("jars/x.jar"))
        self.assertIn("jars/y.jar", one.obsolete_current)

    def test_site_candidates_prefers_official(self):
        tmp = Path(tempfile.mkdtemp(prefix="sitedb-test-"))
        local_xml = """<?xml version="1.0" encoding="UTF-8"?>
<pluginRecords>
  <update-site name="Fiji-Latest" url="https://sites.imagej.net/Fiji/" timestamp="1"/>
  <update-site name="CopilotJ" url="https://sites.imagej.net/CopilotJ/" timestamp="1"/>
  <plugin filename="jars/base.jar" update-site="Fiji-Latest">
    <version checksum="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" timestamp="1" filesize="1"/>
  </plugin>
  <plugin filename="jars/thirdparty.jar" update-site="CopilotJ">
    <version checksum="ffffffffffffffffffffffffffffffffffffffff" timestamp="1" filesize="1"/>
  </plugin>
</pluginRecords>
"""
        (tmp / "db.xml.gz").write_bytes(gzip.compress(local_xml.encode("utf-8")))
        local = sitedb.read_local_db(tmp)
        self.assertIsNotNone(local)
        urls = sitedb.site_candidates(local)
        self.assertEqual(urls, ["https://sites.imagej.net/Fiji"])
        self.assertIn("a" * 40, local.db.known("jars/base.jar"))
        self.assertNotIn("jars/thirdparty.jar", local.db.known_checksums)

    def test_corrupt_local_db_does_not_raise(self):
        tmp = Path(tempfile.mkdtemp(prefix="sitedb-test-"))
        (tmp / "db.xml.gz").write_bytes(b"not gzip")
        self.assertIsNone(sitedb.read_local_db(tmp))
        self.assertEqual(sitedb.site_candidates(None),
                         ["https://sites.imagej.net/Fiji"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
