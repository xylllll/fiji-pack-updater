from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fijipackupdater.installer import (ExtractionError, backup_and_swap,  # noqa: E402
                                   cleanup_old_backups, detect_app_root,
                                   extract_archive, is_app_root, restore_extras,
                                   _jar_family, _extract_python)


def make_package_zip(path: Path, extra: dict[str, bytes] | None = None) -> None:
    files = {
        "Fiji/jars/imagej-2.19.0.jar": b"new imagej",
        "Fiji/jars/newlib-1.0.jar": b"new lib",
        "Fiji/fiji-windows-x64.exe": b"MZ fake",
        "Fiji/plugins/README.txt": b"plugins",
        "Fiji/macros/hello.ijm": b"print('hi');",
    }
    if extra:
        files.update(extra)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fiji-inst-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_extract_7z_and_detect_root(self):
        zip_path = self.tmp / "pkg.zip"
        make_package_zip(zip_path)
        dest = self.tmp / "extract7z"
        extract_archive(zip_path, dest, prefer_7z=True)
        root = detect_app_root(dest)
        self.assertEqual(root.name, "Fiji")
        self.assertTrue(is_app_root(root))
        self.assertTrue((root / "jars" / "imagej-2.19.0.jar").is_file())

    def test_extract_python_and_detect_root(self):
        zip_path = self.tmp / "pkg2.zip"
        make_package_zip(zip_path)
        dest = self.tmp / "extractpy"
        extract_archive(zip_path, dest, prefer_7z=False)
        root = detect_app_root(dest)
        self.assertTrue(is_app_root(root))
        self.assertEqual((root / "macros" / "hello.ijm").read_bytes(), b"print('hi');")

    def test_zip_slip_rejected(self):
        zip_path = self.tmp / "evil.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("../evil.txt", b"bad")
        dest = self.tmp / "evil-out"
        dest.mkdir()
        with self.assertRaises(ExtractionError):
            _extract_python(zip_path, dest, None, None)
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_restore_extras(self):
        backup = self.tmp / "old"
        target = self.tmp / "new"
        (backup / "plugins").mkdir(parents=True)
        (backup / "jars").mkdir()
        (target / "jars").mkdir(parents=True)
        (backup / "plugins" / "CopilotJBridge-1.1.0.jar").write_bytes(b"copilot")
        (backup / "plugins" / "custom_plugin.class").write_bytes(b"class")
        (backup / "jars" / "appose-0.11.0.jar").write_bytes(b"appose")
        (backup / "jars" / "imagej-2.18.0.jar").write_bytes(b"old imagej")
        (backup / "jars" / "oldlib-1.0.jar").write_bytes(b"oldlib")
        (target / "jars" / "imagej-2.19.0.jar").write_bytes(b"new imagej")
        result = restore_extras(backup, target, cancel=None)
        self.assertTrue((target / "plugins" / "CopilotJBridge-1.1.0.jar").is_file())
        self.assertTrue((target / "plugins" / "custom_plugin.class").is_file())
        self.assertTrue((target / "jars" / "appose-0.11.0.jar").is_file())
        self.assertTrue((target / "jars" / "oldlib-1.0.jar").is_file())
        self.assertFalse((target / "jars" / "imagej-2.18.0.jar").exists())
        self.assertEqual(len(result["copied"]), 4)
        self.assertEqual(len(result["skipped"]), 1)

    def test_backup_and_swap(self):
        target = self.tmp / "Fiji"
        new_root = self.tmp / "newroot" / "Fiji"
        target.mkdir()
        (target / "old.txt").write_text("old", encoding="utf-8")
        new_root.mkdir(parents=True)
        (new_root / "new.txt").write_text("new", encoding="utf-8")
        backup = backup_and_swap(target, new_root, keep_backup=True)
        self.assertTrue((target / "new.txt").is_file())
        self.assertFalse((target / "old.txt").exists())
        self.assertTrue((backup / "old.txt").is_file())
        cleanup_old_backups(target, keep=1)
        self.assertTrue(backup.is_dir())

    def test_jar_family(self):
        self.assertEqual(_jar_family("imagej-2.19.0.jar"), "imagej")
        self.assertEqual(_jar_family("BigStitcher-3.0.8.jar"), "bigstitcher")
        self.assertEqual(_jar_family("appose-0.11.0.jar"), "appose")
        self.assertEqual(_jar_family("CopilotJBridge-1.1.0.jar"), "copilotjbridge")
        self.assertIsNone(_jar_family("readme.txt"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
