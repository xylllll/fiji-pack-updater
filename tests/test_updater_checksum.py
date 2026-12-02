from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fijipackupdater.updater_checksum import digest_variants  # noqa: E402


# 由 Fiji 自带的 Java UpdaterUtil.getJarDigest(file, p, m, k) 生成
JAVA_DIGESTS = [
    "7585ad8c693e03fe36a94f1932b89700f5d160d7",  # (true, true, true)
    "740b676a20540d3172e92205c71fe4cfe60dfe9d",  # (true, true, false)
    "3f5426a5daf0dd8d07aabad5c48b73fa17643589",  # (true, false, false)
    "5ba4881fcbe2871f20c4863778ac6510783da1ea",  # (false, false, false)
]


class UpdaterChecksumTests(unittest.TestCase):
    def test_jar_variants_match_java(self):
        tmp = Path(tempfile.mkdtemp(prefix="updater-checksum-"))
        jar = tmp / "edge.jar"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with zipfile.ZipFile(jar, "w") as archive:
                archive.writestr(
                    "META-INF/MANIFEST.MF",
                    b"Manifest-Version: 1.0\r\nCreated-By: test\r\n"
                    b"Main-Class: Foo\r\nBuilt-By: me\r\n\r\n")
                archive.writestr("z-normal.txt", b"hello\n")
                archive.writestr(
                    "a.properties",
                    b"# comment\n\n#\n###\nkey=value\r\n# another\nlast=1")
                archive.writestr("dup.txt", b"first")
                archive.writestr("dup.txt", b"second")
                archive.writestr("dir/", b"")
        values = list(digest_variants("edge.jar", jar))
        self.assertEqual(values, JAVA_DIGESTS)
        for value in values:
            self.assertRegex(value, r"^[0-9a-f]{40}$")

    def test_non_jar_digest_is_filename_plus_content(self):
        tmp = Path(tempfile.mkdtemp(prefix="updater-checksum-"))
        path = tmp / "foo.txt"
        path.write_bytes(b"abc")
        expected = hashlib.sha1(b"foo.txt" + b"abc").hexdigest()
        self.assertEqual(next(digest_variants("foo.txt", path)), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
