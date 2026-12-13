import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from memweave.diagnostics import Diagnostics
from memweave.services import Service


class SearchIndexTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "project"
        self.root.mkdir()
        self.home = Path(self.temporary.name) / "home"
        Diagnostics(self.home).initialize()
        self.service = Service(self.home)
        self.service.start()
        self.addCleanup(self.service.close)
        self.project = self.service.project_register(
            str(self.root), "search index test", "project"
        )

    def write_memory(self, title, body, operation_id):
        return self.service.memory_write(
            title,
            body,
            [{"type": "host", "reference": "test"}],
            operation_id,
            project_id=self.project["id"],
            status="active",
        )

    def markdown_path(self, memory):
        return self.home / self.service.memory_read(memory["id"])["path"]

    def test_text_search_cjk_and_context_share_one_sqlite_index(self):
        memory = self.write_memory(
            "任务接续边界",
            "切换工具前保存检查点，恢复时读取当前任务和下一步。",
            "cjk-boundary",
        )
        self.assertTrue((self.home / "index" / "search" / "search.db").is_file())

        hits = self.service.memory_search(self.project["id"], "任务接续")["items"]
        self.assertEqual([item["id"] for item in hits], [memory["id"]])
        self.assertTrue(hits[0]["retrieval"]["permalink"])

        context = self.service.memory_context(hits[0]["retrieval"]["permalink"])
        self.assertEqual(context["metadata"]["primary_count"], 1)
        self.assertEqual(context["metadata"]["uri"].split("://", 1)[1], hits[0]["retrieval"]["permalink"])

    def test_incremental_index_skips_unchanged_files_and_retries_changed_ones(self):
        first = self.write_memory(
            "Stable rule", "This note should be skipped on the next scan.", "stable"
        )
        second = self.write_memory(
            "Other rule", "A second note makes the skip count observable.", "other"
        )

        initial = self.service.index.sync_all()
        self.assertEqual(initial["total"], 3)
        self.assertEqual(initial["skipped"], 3)
        self.assertEqual(initial["failed"], [])

        repeated = self.service.index.sync_all()
        self.assertEqual(repeated["skipped"], 3)

        changed_path = self.markdown_path(first)
        changed_path.write_bytes(
            changed_path.read_bytes() + "\nChanged body mentions zinc.\n".encode("utf-8")
        )
        changed = self.service.index.sync_all()
        self.assertEqual(changed["total"], 3)
        self.assertEqual(changed["skipped"], 2)
        self.assertEqual(changed["indexed"], 1)
        self.assertEqual(changed["failed"], [])

        hits = self.service.memory_search(self.project["id"], "zinc")["items"]
        self.assertEqual([item["id"] for item in hits], [first["id"]])
        self.assertTrue(self.markdown_path(second).is_file())

    def test_search_index_rebuilds_from_unchanged_markdown(self):
        memory = self.write_memory(
            "Continuity boundary",
            "The SQLite index is derived from inspectable Markdown.",
            "rebuild",
        )
        markdown = self.markdown_path(memory)
        original = markdown.read_bytes()

        self.service.close()
        shutil.rmtree(self.home / "index" / "search")
        self.assertFalse((self.home / "index" / "search").exists())

        with Service(self.home) as restarted:
            hits = restarted.memory_search(self.project["id"], "SQLite index")
            self.assertEqual([item["id"] for item in hits["items"]], [memory["id"]])
            self.assertEqual(hits["coverage"]["strategy"], "sqlite_fts5")
        self.assertEqual(markdown.read_bytes(), original)

    def test_rebuild_keeps_index_available_while_another_connection_is_open(self):
        memory = self.write_memory(
            "Live rebuild boundary",
            "A rebuild must not unlink a SQLite file that another runtime holds open.",
            "live-rebuild",
        )
        database = self.home / "index" / "search" / "search.db"
        other_connection = sqlite3.connect(database)
        self.addCleanup(other_connection.close)
        self.assertEqual(
            other_connection.execute(
                "SELECT COUNT(*) FROM documents WHERE note_type = 'memory'"
            ).fetchone()[0],
            1,
        )

        rebuilt = self.service.rebuild()

        self.assertEqual(rebuilt["search_index"]["failed"], [])
        self.assertTrue(self.service.index.active)
        self.assertTrue(database.is_file())
        hits = self.service.memory_search(
            self.project["id"], "SQLite file another runtime"
        )["items"]
        self.assertEqual([item["id"] for item in hits], [memory["id"]])

    def test_restart_reuses_manifest_and_skips_unchanged_markdown(self):
        memory = self.write_memory(
            "Manifest restart boundary",
            "A restarted process should not re-read unchanged Markdown bodies.",
            "manifest-restart",
        )
        self.service.close()
        with Service(self.home) as restarted:
            result = restarted.index.last_result
            self.assertEqual(result["total"], result["skipped"])
            self.assertEqual(result["failed"], [])
            hits = restarted.memory_search(self.project["id"], "unchanged Markdown")
            self.assertEqual([item["id"] for item in hits["items"]], [memory["id"]])

    def test_runtime_has_no_basic_memory_dependency(self):
        self.write_memory(
            "No vendored engine",
            "Search runs on the standard library sqlite3 module.",
            "no-vendored-engine",
        )
        self.assertNotIn("basic_memory", sys.modules)
        self.assertTrue((self.home / "index" / "search" / "search.db").is_file())


if __name__ == "__main__":
    unittest.main()
