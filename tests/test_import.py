import json
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from memweave.diagnostics import DiagnosticError
from memweave.export import export_home
from memweave.importing import import_home
from memweave.services import Service


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.source_home = self.base / "source home"
        self.project_root = self.base / "project"
        self.project_root.mkdir()
        self.source = Service(self.source_home)
        self.source.start()
        self.addCleanup(self.source.close)
        self.project = self.source.project_register(
            str(self.project_root), "导入项目", "import-project",
        )["id"]
        self.memory = self.source.memory_write(
            "可导入知识", "这条知识必须能被搜索结果召回。",
            [{"type": "host", "reference": "import-test"}],
            "import-memory", project_id=self.project, status="active",
        )["id"]
        self.archive = self.base / "backup.zip"
        export_home(self.source_home, self.archive)

    def target_home(self, name="target home"):
        return self.base / name

    def rewrite_record(self, archive, selector, mutate):
        """Rebuild an archive, replacing one member's bytes via ``mutate``."""
        rewritten = archive.with_name(archive.stem + "-rewritten.zip")
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(rewritten, "w") as target:
            manifest = json.loads(source.read("manifest.json"))
            for entry in manifest["records"]:
                content = source.read(entry["path"])
                if selector(entry):
                    content = mutate(content)
                target.writestr(entry["path"], content)
            target.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        return rewritten

    def test_round_trip_restores_searchable_records(self):
        home = self.target_home()
        output = import_home(home, self.archive)
        self.assertEqual(output["total"], 2)
        self.assertEqual(output["imported"], 2)
        self.assertTrue(output["rebuilt"])
        with Service(home) as restored:
            projects = restored.project_list()["items"]
            self.assertIn("导入项目", [item["title"] for item in projects])
            found = restored.memory_search(
                project_id=self.project, query="可导入知识",
            )
        self.assertIn(self.memory, [item["id"] for item in found["items"]])

    def test_repeated_import_is_idempotent(self):
        home = self.target_home()
        import_home(home, self.archive)
        output = import_home(home, self.archive)
        self.assertEqual(output["unchanged"], 2)
        self.assertEqual(output["imported"], 0)
        self.assertFalse(output["rebuilt"])

    def test_conflict_strategies(self):
        home = self.target_home()
        import_home(home, self.archive)
        knowledge = next((home / "knowledge").glob("*.md"))
        knowledge.write_text(
            knowledge.read_text(encoding="utf-8").replace("必须能被搜索", "本地改写"),
            encoding="utf-8",
        )
        original = knowledge.read_bytes()
        with self.assertRaises(DiagnosticError) as caught:
            import_home(home, self.archive)
        self.assertEqual(caught.exception.code, "RECORD_CONFLICT")
        self.assertEqual(knowledge.read_bytes(), original)
        self.assertEqual(import_home(home, self.archive, strategy="skip")["skipped"], 1)
        self.assertEqual(knowledge.read_bytes(), original)
        overwritten = import_home(home, self.archive, strategy="overwrite")
        self.assertEqual(overwritten["overwritten"], 1)
        self.assertIn("必须能被搜索", knowledge.read_text(encoding="utf-8"))

    def test_dry_run_writes_nothing(self):
        home = self.target_home("missing home")
        output = import_home(home, self.archive, dry_run=True)
        self.assertEqual(output["imported"], 2)
        self.assertFalse(output["rebuilt"])
        self.assertFalse(home.exists())

    def test_dry_run_reports_conflicts_without_writing(self):
        home = self.target_home()
        import_home(home, self.archive)
        knowledge = next((home / "knowledge").glob("*.md"))
        knowledge.write_text(knowledge.read_text(encoding="utf-8") + "\n\n本地补充。\n", encoding="utf-8")
        before = knowledge.read_bytes()
        output = import_home(home, self.archive, dry_run=True)
        self.assertEqual(len(output["conflicts"]), 1)
        self.assertTrue(output["would_fail"])
        self.assertEqual(knowledge.read_bytes(), before)

    def test_checksum_mismatch_is_rejected_before_writing(self):
        tampered = self.rewrite_record(
            self.archive,
            lambda entry: entry["type"] == "memory",
            lambda content: content + b"\n\ninjected\n",
        )
        home = self.target_home()
        with self.assertRaises(DiagnosticError) as caught:
            import_home(home, tampered)
        self.assertEqual(caught.exception.code, "RECORD_INVALID")
        self.assertFalse(any((home / directory).exists() for directory in ("knowledge", "projects")))

    def test_unsafe_manifest_paths_are_rejected(self):
        for unsafe in ("../escape.md", "index/evil.md", "/absolute/evil.md", "knowledge/../../x.md"):
            with self.subTest(path=unsafe):
                with zipfile.ZipFile(self.base / "evil.zip", "w") as archive:
                    archive.writestr("manifest.json", json.dumps({
                        "format": 1, "product": "memweave",
                        "records": [{
                            "path": unsafe, "id": "memory_evil", "type": "memory",
                            "sha256": "0" * 64,
                        }],
                    }))
                with self.assertRaises(DiagnosticError) as caught:
                    import_home(self.target_home(), self.base / "evil.zip", dry_run=True)
                self.assertEqual(caught.exception.code, "RECORD_INVALID")

    def test_invalid_archives_are_rejected(self):
        broken = self.base / "broken.zip"
        broken.write_bytes(b"not a zip")
        with self.assertRaises(DiagnosticError):
            import_home(self.target_home(), broken)
        missing = self.base / "missing.zip"
        with zipfile.ZipFile(missing, "w") as archive:
            archive.writestr("knowledge/other.md", "x")
        with self.assertRaises(DiagnosticError):
            import_home(self.target_home(), missing)
        wrong_format = self.base / "wrong.zip"
        with zipfile.ZipFile(wrong_format, "w") as archive:
            archive.writestr("manifest.json", json.dumps({"format": 2, "product": "memweave", "records": []}))
        with self.assertRaises(DiagnosticError):
            import_home(self.target_home(), wrong_format)
        with self.assertRaises(DiagnosticError):
            import_home(self.target_home(), self.archive, strategy="merge")

    def test_forgotten_record_can_be_restored(self):
        home = self.target_home()
        import_home(home, self.archive)
        with Service(home) as restored:
            record = restored.memory_read(self.memory)
            restored.memory_forget(
                self.memory, record["revision"], record["etag"], "forget-memory",
            )
            with self.assertRaises(DiagnosticError):
                restored.memory_read(self.memory)
        output = import_home(home, self.archive)
        self.assertEqual(output["imported"], 1)
        with Service(home) as restored:
            self.assertEqual(restored.memory_read(self.memory)["title"], "可导入知识")
            projects = restored.project_list()["items"]
            project_id = next(item["id"] for item in projects if item["title"] == "导入项目")
            found = restored.memory_search(project_id=project_id, query="可导入知识")
        self.assertIn(self.memory, [item["id"] for item in found["items"]])

    def test_import_leaves_no_temporary_files(self):
        home = self.target_home()
        import_home(home, self.archive)
        leftovers = [
            path.name for path in home.rglob("*")
            if path.is_file() and path.name.startswith(".memweave-import-")
        ]
        self.assertEqual(leftovers, [])


class ImportConcurrencyTests(unittest.TestCase):
    def test_parallel_imports_of_the_same_archive_are_safe(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source_home = base / "source"
            project_root = base / "project"
            project_root.mkdir()
            with Service(source_home) as source:
                project = source.project_register(str(project_root), "并发项目", "concurrent")["id"]
                source.memory_write(
                    "并发知识", "并发导入不应互相破坏。",
                    [{"type": "host", "reference": "concurrent"}],
                    "concurrent-memory", project_id=project, status="active",
                )
            archive = base / "backup.zip"
            export_home(source_home, archive)
            home = base / "target"
            errors = []

            def worker():
                try:
                    import_home(home, archive, strategy="skip")
                except DiagnosticError as error:  # LOCK_BUSY is acceptable; corruption is not.
                    errors.append(error.code)

            threads = [threading.Thread(target=worker) for _ in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120)
            self.assertLessEqual(set(errors), {"LOCK_BUSY"})
            with Service(home) as restored:
                projects = restored.project_list()["items"]
                project_id = next(item["id"] for item in projects if item["title"] == "并发项目")
                self.assertEqual(
                    len(restored.memory_search(project_id=project_id, query="并发知识")["items"]), 1,
                )


if __name__ == "__main__":
    unittest.main()
