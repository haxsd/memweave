import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from memweave.diagnostics import DiagnosticError
from memweave.export import export_home
from memweave.services import Service


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "memory home"
        self.project_root = Path(self.temporary.name) / "project"
        self.project_root.mkdir()
        self.service = Service(self.home)
        self.service.start()
        self.addCleanup(self.service.close)
        self.project = self.service.project_register(
            str(self.project_root), "导出项目", "export-project",
        )["id"]
        self.service.memory_write(
            "可导出知识", "这条记录必须出现在归档里。",
            [{"type": "host", "reference": "export-test"}],
            "export-memory", project_id=self.project, status="active",
        )

    def test_export_contains_markdown_manifest_and_no_index(self):
        output = Path(self.temporary.name) / "archive.zip"
        result = export_home(self.home, output)
        self.assertEqual(result["records"], 2)
        with zipfile.ZipFile(output) as archive:
            names = set(archive.namelist())
            self.assertIn("manifest.json", names)
            self.assertTrue(any(name.startswith("knowledge/") for name in names))
            self.assertTrue(any(name.startswith("projects/") for name in names))
            self.assertFalse(any("index/" in name for name in names))
            manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual(manifest["product"], "memweave")
        self.assertEqual(manifest["counts"]["memory"], 1)
        self.assertEqual(len(manifest["records"]), 2)
        self.assertNotIn("index/memory.sqlite3", names)

    def test_export_refuses_to_overwrite_without_force(self):
        output = Path(self.temporary.name) / "archive.zip"
        export_home(self.home, output)
        with self.assertRaises(DiagnosticError) as caught:
            export_home(self.home, output)
        self.assertEqual(caught.exception.code, "RECORD_INVALID")
        replaced = export_home(self.home, output, force=True)
        self.assertEqual(replaced["records"], 2)

    def test_export_requires_initialized_home(self):
        with self.assertRaises(DiagnosticError) as caught:
            export_home(
                Path(self.temporary.name) / "uninitialized",
                Path(self.temporary.name) / "empty.zip",
            )
        self.assertEqual(caught.exception.code, "NOT_INITIALIZED")


if __name__ == "__main__":
    unittest.main()
