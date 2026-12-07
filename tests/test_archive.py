"""Verify the install layout and reject incompatible package metadata."""

import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts.build_archive import COMPONENT, DOMAIN, build


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / COMPONENT
        (self.directory / "translations").mkdir(parents=True)
        for name in (
            "__init__.py", "config_flow.py", "sensor.py", "binary_sensor.py",
            "switch.py", "gs108tv3.py", "gs_snmp.py",
        ):
            (self.directory / name).write_bytes(b"# component\n")
        self.write_json("manifest.json", {"domain": DOMAIN, "version": "0.1.0"})
        self.write_json("strings.json", {"name": "Port {port}"})
        self.write_json("translations/en.json", {"name": "Port {port}"})

    def write_json(self, filename, data):
        (self.directory / filename).write_text(json.dumps(data), encoding="utf-8")

    def test_reproducible_install_layout(self):
        (self.directory / "__pycache__").mkdir()
        (self.directory / "__pycache__" / "sensor.pyc").write_bytes(b"cache")
        archive = build(self.root, tag="v0.1.0")
        original = archive.read_bytes()
        os.utime(self.directory / "sensor.py", (1000000000, 1000000000))
        self.assertEqual(original, build(self.root).read_bytes())
        with zipfile.ZipFile(archive) as package:
            names = package.namelist()
            self.assertTrue(all(name.startswith(COMPONENT.as_posix() + "/") for name in names))
            self.assertFalse(any("__pycache__" in name for name in names))
            self.assertEqual(package.read(f"{COMPONENT.as_posix()}/sensor.py"), b"# component\n")
            self.assertEqual(package.read(f"{COMPONENT.as_posix()}/switch.py"), b"# component\n")

    def test_version_must_match_release(self):
        with self.assertRaisesRegex(ValueError, "Release tag"):
            build(self.root, tag="v2.0.0")

    def test_translations_preserve_placeholders(self):
        self.write_json("translations/ru.json", {"name": "Порт {number}"})
        with self.assertRaisesRegex(ValueError, "ru.json"):
            build(self.root)


if __name__ == "__main__":
    unittest.main()
