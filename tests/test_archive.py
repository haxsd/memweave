import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from memweave.archiving import archive_history
from memweave.diagnostics import DiagnosticError
from memweave.importing import import_home
from memweave.services import Service
from memweave.storage import Vault, encode_record


class ArchiveHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        self.home = self.base / "home"
        with Service(self.home) as service:
            service.initialize()
            self.project_id = service.project_register(
                str(self.root), "归档项目", "archive-register",
            )["id"]
        self.vault = Vault(self.home)

    def _create_archived_task(self, title, *, days_old=None):
        with Service(self.home) as service:
            task = service.task_open(
                project_id=self.project_id, title=title, goal="归档测试目标",
                acceptance=["完成"], operation_id=f"open-{title}",
            )
            task = service.task_checkpoint(
                task_id=task["id"], expected_revision=task["revision"],
                expected_etag=task["etag"], progress="进展", next_step="继续",
                operation_id=f"cp-{title}",
            )
            unit = service.work_unit_update(
                task_id=task["id"], title="子工作", owner="worker",
                status="running", progress="进行中", operation_id=f"unit-{title}",
            )
            service.work_unit_update(
                unit_id=unit["id"], expected_revision=unit["revision"],
                expected_etag=unit["etag"], status="completed", progress="完成",
                operation_id=f"unit-done-{title}",
            )
            service.task_phase_close(
                task_id=task["id"], expected_revision=task["revision"],
                expected_etag=task["etag"], title="阶段总结", summary="阶段完成",
                next_step="收尾", operation_id=f"phase-{title}",
            )
            latest = service.task_read(task["id"])
            closed = service.task_close(
                task_id=latest["id"], expected_revision=latest["revision"],
                expected_etag=latest["etag"], outcome="completed", summary="完成",
                acceptance_results={"完成": "已验证"}, operation_id=f"close-{title}",
            )
            service.memory_review_complete(
                task_id=closed["id"], expected_revision=closed["revision"],
                expected_etag=closed["etag"], memory_ids=[], summary="空复核",
                operation_id=f"review-{title}",
            )
            record = self.vault.read(closed["id"])
        if days_old is not None:
            old = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
            record["archived_at"] = old
            record["updated_at"] = old
            (self.home / record["path"]).write_text(encode_record(record), encoding="utf-8")
        return record

    def test_archive_preview_apply_protects_live_and_restores_by_import(self):
        old_task = self._create_archived_task("old-task", days_old=30)
        recent_task = self._create_archived_task("recent-task", days_old=0)
        with Service(self.home) as service:
            pending = service.task_open(
                project_id=self.project_id, title="pending-task", goal="待审",
                acceptance=["不归档"], operation_id="pending-open",
            )
            pending_closed = service.task_close(
                task_id=pending["id"], expected_revision=pending["revision"],
                expected_etag=pending["etag"], outcome="completed", summary="待审",
                acceptance_results={"不归档": "已确认"}, operation_id="pending-close",
            )
            current = service.task_open(
                project_id=self.project_id, title="current-task", goal="进行中",
                acceptance=["不归档"], operation_id="current-open",
            )
            memory = service.memory_write(
                project_id=self.project_id, title="长期知识保持不动",
                body="归档不应影响长期知识。",
                sources=[{"type": "user", "reference": "测试"}],
                status="active", operation_id="archive-memory",
            )
        before_counts = self.vault.counts()
        zip_path = self.base / "history-archive.zip"

        preview = archive_history(self.home, older_than_days=7, output=zip_path, apply=False)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["tasks"], 1)
        self.assertEqual(preview["checkpoints"], 1)
        self.assertEqual(preview["phases"], 1)
        self.assertEqual(preview["work_units"], 1)
        self.assertEqual(preview["task_ids"], [old_task["id"]])
        self.assertFalse(zip_path.exists())
        self.assertTrue((self.home / old_task["path"]).is_file())

        with self.assertRaises(DiagnosticError) as no_output:
            archive_history(self.home, older_than_days=7, apply=True)
        self.assertEqual(no_output.exception.code, "RECORD_INVALID")
        with self.assertRaises(DiagnosticError) as inside_home:
            archive_history(
                self.home, older_than_days=7, output=self.home / "bad.zip", apply=True,
            )
        self.assertEqual(inside_home.exception.code, "RECORD_INVALID")

        applied = archive_history(self.home, older_than_days=7, output=zip_path, apply=True)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["deleted_records"], 4)
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
        self.assertIn("manifest.json", names)
        self.assertIn(old_task["path"], names)
        self.assertFalse((self.home / old_task["path"]).exists())
        self.assertTrue((self.home / recent_task["path"]).is_file())
        current_record = self.vault.read(current["id"])
        pending_record = self.vault.read(pending_closed["id"])
        self.assertTrue((self.home / current_record["path"]).is_file())
        self.assertTrue((self.home / pending_record["path"]).is_file())
        self.assertEqual(self.vault.counts()["memory"], before_counts["memory"])
        self.assertEqual(self.vault.counts()["task"], before_counts["task"] - 1)
        self.assertEqual(self.vault.counts()["checkpoint"], before_counts["checkpoint"] - 1)

        restored = import_home(self.home, zip_path, strategy="fail", rebuild_index=True)
        self.assertEqual(restored["imported"], 4)
        self.assertEqual(self.vault.read(old_task["id"])["id"], old_task["id"])
        self.assertEqual(self.vault.counts()["task"], before_counts["task"])
        self.assertEqual(self.vault.counts()["checkpoint"], before_counts["checkpoint"])

        with Service(self.home) as service:
            hits = service.memory_search(project_id=self.project_id, query="长期知识保持不动")
        self.assertTrue(any(item["id"] == memory["id"] for item in hits["items"]))

    def test_archive_rejects_invalid_arguments(self):
        with self.assertRaises(DiagnosticError) as negative:
            archive_history(self.home, older_than_days=-1)
        self.assertEqual(negative.exception.code, "RECORD_INVALID")

    def test_archive_rejects_concurrent_edit_before_delete(self):
        old_task = self._create_archived_task("race-task", days_old=30)
        zip_path = self.base / "race-archive.zip"
        original_commit = Vault.commit

        def racing_commit(vault_self, operation_id, request, build):
            target = self.home / old_task["path"]
            record = vault_self.read(old_task["id"])
            record["body"] = record.get("body", "") + "\nconcurrent edit\n"
            target.write_text(encode_record(record), encoding="utf-8")
            return original_commit(vault_self, operation_id, request, build)

        with patch("memweave.archiving.Vault.commit", racing_commit):
            with self.assertRaises(DiagnosticError) as caught:
                archive_history(self.home, older_than_days=7, output=zip_path, apply=True)
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")
        self.assertTrue((self.home / old_task["path"]).is_file())
        self.assertEqual(Vault(self.home).read(old_task["id"])["id"], old_task["id"])


if __name__ == "__main__":
    unittest.main()
