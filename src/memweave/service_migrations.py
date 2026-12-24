"""服务层的一次性数据迁移逻辑。

迁移在 :meth:`Service.initialize` 阶段执行，把旧版本遗留的任务队列、
任务域知识与已审查候选知识规整为当前模型。每次迁移都通过
:meth:`Vault.commit` 落盘，因此重复执行是幂等的。
"""

from __future__ import annotations

import hashlib
import json

from memweave.service_helpers import task_order
from memweave.storage import now


class MigrationMixin:
    """承载启动时的存量数据迁移；由服务门面组合，不单独实例化。"""

    def _migrate_task_model(self):
        """Convert legacy active tasks to one current task and an ordered queue per project."""
        tasks_by_project: dict[str, list[dict]] = {}
        for task in self.vault.list_record_metadata("task"):
            tasks_by_project.setdefault(task["project_id"], []).append(task)
        for project_id in sorted(tasks_by_project):
            opened_meta = [
                task for task in tasks_by_project[project_id]
                if task["status"] in ("active", "current", "queued")
            ]
            if not opened_meta:
                continue
            current_meta = [task for task in opened_meta if task["status"] == "current"]
            needs_migration = (
                len(current_meta) != 1
                or any(task["status"] == "active" for task in opened_meta)
                or any(
                    type(task.get("queue_position")) is not int
                    or task["queue_position"] < 0
                    for task in opened_meta
                )
            )
            if not needs_migration:
                continue
            initial = self.vault.list_records("task", project_id=project_id)

            def plan(current_tasks=None):
                tasks = self.vault.list_records("task", project_id=project_id)
                opened = [task for task in tasks if task["status"] in ("active", "current", "queued")]
                if not opened:
                    return [], {"migrated": 0, "current_task_id": None}
                current_candidates = sorted(
                    [task for task in opened if task["status"] == "current"], key=task_order
                )
                legacy_candidates = sorted(
                    [task for task in opened if task["status"] == "active"], key=task_order
                )
                fallback = current_candidates or legacy_candidates or sorted(opened, key=task_order)
                current = fallback[0]
                used = {
                    task["queue_position"] for task in opened
                    if type(task.get("queue_position")) is int and task["queue_position"] >= 0
                }
                next_position = max(used, default=-1) + 1
                positions = {}
                ordered = [current, *sorted(
                    (task for task in opened if task["id"] != current["id"]),
                    key=lambda item: (item.get("created_at", ""), item["id"]),
                )]
                for task in ordered:
                    position = task.get("queue_position")
                    if type(position) is not int or position < 0:
                        position = next_position
                        next_position += 1
                    positions[task["id"]] = position
                entries = []
                for task in opened:
                    desired_status = "current" if task["id"] == current["id"] else "queued"
                    desired_position = positions[task["id"]]
                    if task["status"] == desired_status and task.get("queue_position") == desired_position:
                        continue
                    updated = {
                        **task,
                        "status": desired_status,
                        "queue_position": desired_position,
                        "task_model_version": 2,
                        "revision": task["revision"] + 1,
                        "updated_at": now(),
                    }
                    entries.append({
                        "record": updated,
                        "path": task["path"],
                        "expected": task["etag"],
                    })
                return entries, {
                    "migrated": len(entries),
                    "current_task_id": current["id"],
                }

            entries, response = plan()
            if not entries:
                continue
            snapshot = [
                {
                    "id": task["id"], "revision": task["revision"], "status": task["status"],
                    "queue_position": task.get("queue_position"),
                }
                for task in sorted(initial, key=task_order)
            ]
            request = {
                "action": "migrate-task-model-v2", "project_id": project_id,
                "snapshot": snapshot,
            }
            operation_id = "task-model-v2-" + hashlib.sha256(
                json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()[:24]
            self.vault.commit(operation_id, request, plan)

    def _migrate_memory_scope(self):
        """Delete legacy task-scope knowledge; task scope is no longer a product surface."""
        records = [
            memory for memory in self.vault.list_records("memory")
            if memory.get("scope") == "task"
        ]
        if not records:
            return
        request = {
            "action": "remove-task-memory-scope",
            "records": [
                {"id": memory["id"], "etag": memory["etag"]}
                for memory in sorted(records, key=lambda item: item["id"])
            ],
        }
        operation_id = "memory-scope-task-removal-" + hashlib.sha256(
            json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:24]
        removed = []

        def build():
            entries = []
            for memory in records:
                current = self.vault.read(memory["id"])
                if current.get("scope") != "task":
                    continue
                removed.append(current["path"])
                entries.append({
                    "record": None,
                    "id": current["id"],
                    "path": current["path"],
                    "expected": current["etag"],
                })
            return entries, {"deleted": len(entries)}

        self.vault.commit(operation_id, request, build)
        self._refresh_index(removed=removed)

    def _migrate_reviewed_candidates(self):
        """Activate candidates already referenced by a reviewed task or phase.

        Older releases marked consolidation as reviewed without activating the
        referenced knowledge. Those lessons then stayed invisible to default recall
        forever. Candidates never referenced by a completed review stay candidates.
        """
        candidates = [
            memory for memory in self.vault.list_records("memory")
            if memory.get("status") == "candidate"
        ]
        if not candidates:
            return
        reviewed_ids = set()
        reviewed_projects = {}
        review_sources = []
        for record_type in ("task", "phase"):
            for record in self.vault.list_records(record_type):
                if record.get("consolidation_status") != "reviewed":
                    continue
                referenced = set(record.get("consolidation_memory_ids") or [])
                reviewed_ids.update(referenced)
                for memory_id in referenced:
                    reviewed_projects.setdefault(memory_id, set()).add(record["project_id"])
                if referenced:
                    review_sources.append(f"{record_type}:{record['id']}")
        eligible = sorted(
            (
                memory for memory in candidates
                if memory["id"] in reviewed_ids
                and memory.get("project_id") in reviewed_projects.get(memory["id"], set())
            ),
            key=lambda item: item["id"],
        )
        if not eligible:
            return
        request = {
            "action": "activate-reviewed-candidates-v1",
            "memories": [
                {"id": memory["id"], "etag": memory["etag"], "project_id": memory["project_id"]}
                for memory in eligible
            ],
            "review_sources": sorted(review_sources),
        }
        operation_id = "reviewed-candidate-activation-" + hashlib.sha256(
            json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:24]
        changed = []

        def build():
            entries = []
            for memory in eligible:
                current = self.vault.read(memory["id"])
                if current.get("status") != "candidate":
                    continue
                updated = {
                    **current,
                    "status": "active",
                    "activation_source": "reviewed_migration",
                    "revision": current["revision"] + 1,
                    "updated_at": now(),
                }
                changed.append(current["path"])
                entries.append({
                    "record": updated,
                    "path": current["path"],
                    "expected": current["etag"],
                })
            return entries, {"activated": [entry["record"]["id"] for entry in entries]}

        self.vault.commit(operation_id, request, build)
        self._refresh_index(changed)
