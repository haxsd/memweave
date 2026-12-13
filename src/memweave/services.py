"""服务门面：组合任务域、知识域与迁移域，承载索引、门禁与图编排。

三个 mixin 各自只依赖 :mod:`memweave.service_helpers` 的纯函数与宿主门面
暴露的 ``vault``/``execution``/``index``，因此本模块不再持有业务实现，
只保留跨域的生命周期、索引同步、工作区门禁与项目图编排。
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from memweave.diagnostics import DiagnosticError, result
from memweave.execution import ExecutionClaimStore
from memweave.search_index import SearchIndex
from memweave.service_helpers import (
    CONTEXT_BUDGET_DEFAULT as CONTEXT_BUDGET_DEFAULT,
    CONTEXT_BUDGET_MAX as CONTEXT_BUDGET_MAX,
    _readiness,
    _task_timestamp as _task_timestamp,
    task_lifecycle_status as task_lifecycle_status,
    task_order,
    text,
)
from memweave.service_knowledge import KnowledgeServiceMixin
from memweave.service_migrations import MigrationMixin
from memweave.service_tasks import TaskServiceMixin
from memweave.storage import Vault, digest, encode_record, now
from memweave.worktrees import primary_worktree_root, same_repository


class Service(MigrationMixin, TaskServiceMixin, KnowledgeServiceMixin):
    # Agent MCP turns on require_workspace_prepare so the first project-scoped
    # tool call must follow a successful workspace_prepare (process lifetime).
    PREPARE_EXEMPT_ACTIONS = frozenset({
        "workspace_prepare",
        "status",
        "project_list",
        "project_register",
        "recover",
        "rebuild",
        "recovery_status",
        "recovery_resolve",
    })
    PREPARE_RECORD_KEYS = {
        "task_read": ("task_id", "task"),
        "task_list": ("project_id", None),
        "task_checkpoint": ("task_id", "task"),
        "task_close": ("task_id", "task"),
        "task_phase_close": ("task_id", "task"),
        "work_unit_update": ("task_id", "task"),
        "memory_review": ("task_id", "task"),
        "memory_review_complete": ("task_id", "task"),
        "memory_read": ("memory_id", "memory"),
        "memory_update": ("memory_id", "memory"),
        "memory_forget": ("memory_id", "memory"),
        "memory_activate": ("memory_id", "memory"),
    }

    def __init__(self, home: Path):
        self.vault = Vault(home)
        self.index: SearchIndex | None = None
        self._index_error: str | None = None
        self.execution = ExecutionClaimStore(home)
        self.require_workspace_prepare = False
        self._prepared_projects: set[str] = set()
        self._project_map = None

    def initialize(self):
        self.vault.initialize()
        self._migrate_task_model()
        self._migrate_memory_scope()
        self._migrate_reviewed_candidates()
        return self.status()

    def start(self):
        """Initialize storage and the one SQLite FTS5 index for this process."""
        self.vault.initialize()
        self._migrate_task_model()
        self._migrate_memory_scope()
        self._migrate_reviewed_candidates()
        if self.index is None:
            index = SearchIndex.acquire(self.vault.home)
            try:
                index.start()
            except Exception:
                SearchIndex.release(index)
                raise
            self.index = index
        else:
            self.index.start()
        self._index_error = None
        return self.status()

    def close(self):
        self.execution.release_all()
        if self.index is not None:
            index = self.index
            self.index = None
            SearchIndex.release(index)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def _refresh_index(self, paths=(), removed=()):
        if self.index is None or not self.index.active:
            return
        try:
            if paths:
                self.index.sync(list(paths))
            if removed:
                self.index.remove(list(removed))
            self._index_error = None
        except Exception as error:  # Canonical Markdown has already been persisted.
            self._index_error = str(error)

    def _repair_index_if_needed(self):
        if self.index is None or not self.index.active:
            raise DiagnosticError(
                "INDEX_UNAVAILABLE",
                "MemWeave search index is not running; start the service before searching.",
            )
        if self._index_error is None:
            return
        try:
            self.index.sync_all()
        except Exception as error:
            raise DiagnosticError(
                "INDEX_UNAVAILABLE",
                "MemWeave search index could not be rebuilt; inspect its local database.",
            ) from error
        self._index_error = None

    def _refresh_all_index(self):
        if self.index is None or not self.index.active:
            return
        try:
            self.index.sync_all()
            self._index_error = None
        except Exception as error:
            self._index_error = str(error)

    def _mark_workspace_prepared(self, prepared: dict) -> None:
        prepared.setdefault("readiness", _readiness(prepared))
        project = prepared.get("project")
        if not isinstance(project, dict):
            return
        project_id = project.get("id")
        if (
            isinstance(project_id, str)
            and project_id
            and prepared.get("state") in ("ready", "no_active_task", "task_claimed")
        ):
            self._prepared_projects.add(project_id)

    def _require_execution_claim(self, task_id: str) -> None:
        if self.execution.is_authorized(task_id):
            return
        raise DiagnosticError(
            "EXECUTION_CLAIM_REQUIRED",
            "This task is owned by another live MCP service instance. Do not continue it from this "
            "driver; create or resume a side task, or obtain the parent's "
            "execution claim for a delegated subagent.",
        )

    def _prepare_project_id(self, action: str, parameters: dict) -> str | None:
        project_id = parameters.get("project_id")
        if isinstance(project_id, str) and project_id.strip():
            return project_id
        mapping = self.PREPARE_RECORD_KEYS.get(action)
        if mapping is None:
            return None
        key, record_type = mapping
        if record_type is None:
            return None
        record_id = parameters.get(key)
        if not isinstance(record_id, str) or not record_id.strip():
            return None
        try:
            record = self._record(record_id, record_type)
        except DiagnosticError:
            return None
        value = record.get("project_id")
        return value if isinstance(value, str) and value else None

    def _enforce_workspace_prepare(self, action: str, parameters: dict) -> None:
        if not self.require_workspace_prepare or action in self.PREPARE_EXEMPT_ACTIONS:
            return
        project_id = self._prepare_project_id(action, parameters)
        if project_id is not None:
            if project_id in self._prepared_projects:
                return
            raise DiagnosticError(
                "PREPARE_REQUIRED",
                "Call workspace_prepare for this project's absolute execution root "
                "before other MemWeave project tools.",
            )
        if self._prepared_projects:
            return
        raise DiagnosticError(
            "PREPARE_REQUIRED",
            "Call workspace_prepare for the absolute execution root before other MemWeave tools.",
        )

    def dispatch(self, action: str, parameters: dict | None = None) -> dict:
        parameters = {} if parameters is None else parameters
        allowed = {
            "project_register", "project_list", "task_open", "task_read", "task_list",
            "task_checkpoint", "task_close", "memory_write", "memory_read", "memory_search",
            "work_unit_update", "task_phase_close",
            "memory_update", "memory_forget", "context_get", "project_scan", "graph_query",
            "graph_write", "graph_update", "graph_forget", "evidence_read", "recover", "rebuild", "status",
            "recovery_status", "recovery_resolve",
            "memory_review", "memory_review_complete", "memory_activate",
            "workspace_prepare", "knowledge_index",
        }
        if action not in allowed or not isinstance(parameters, dict):
            raise DiagnosticError("RECORD_INVALID", "Unknown action or invalid parameter object.")
        self._enforce_workspace_prepare(action, parameters)
        try:
            output = getattr(self, action)(**parameters)
        except TypeError as error:
            raise DiagnosticError("RECORD_INVALID", "Missing or invalid action parameters.") from error
        return result(output)

    def status(self, project_id=None):
        project = self._project(project_id) if project_id is not None else None
        output = self.vault.diagnostics.status()["data"]
        output["counts"] = self.vault.counts()
        with self.vault.diagnostics._connect() as connection:
            output["pending_operations"] = connection.execute(
                "SELECT COUNT(*) FROM operations WHERE state != 'completed'"
            ).fetchone()[0]
        output.update(phase="local_mvp", task_memory="available", long_term_memory="available",
                      project_graph="available")
        tasks = self.vault.list_record_metadata("task")
        task_counts = {
            "total": len(tasks),
            "current": sum(item["status"] == "current" for item in tasks),
            "queued": sum(item["status"] == "queued" for item in tasks),
            "side": sum(item["status"] == "side" for item in tasks),
            "pending_review": sum(task_lifecycle_status(item) == "pending_review" for item in tasks),
            "completed": sum(item["status"] == "completed" for item in tasks),
            "cancelled": sum(item["status"] == "cancelled" for item in tasks),
            "archived": sum(task_lifecycle_status(item) == "archived" for item in tasks),
        }
        output["task_queue"] = {
            "current": task_counts["current"],
            "queued": task_counts["queued"],
            "side": task_counts["side"],
            "pending_review": task_counts["pending_review"],
            "archived": task_counts["archived"],
        }
        # Status only aggregates fields already present in frontmatter.  Reading
        # every Markdown body here made a read-only poll scale with the size of
        # the knowledge base without adding information.
        memories = self.vault.list_record_metadata("memory")
        output["knowledge"] = self._knowledge_counts(memories)
        phases = self.vault.list_record_metadata("phase")
        output["knowledge_loop"] = self.knowledge_loop_health(
            project_id, memories=memories, tasks=tasks, phases=phases,
        )
        architectures = self.vault.list_record_metadata("architecture")
        projects = self.vault.list_record_metadata("project")
        output["architecture"] = self._architecture_counts(architectures, projects)
        output["search_index"] = {
            "backend": "sqlite-fts5",
            "state": "active" if self.index is not None and self.index.active else "stopped",
            "last_sync": self.index.last_result if self.index is not None else {},
            "error": self._index_error,
        }
        if project is not None:
            project_id = project["id"]
            project_tasks = [task for task in tasks if task.get("project_id") == project_id]
            project_memories = [
                memory for memory in memories if memory.get("project_id") == project_id
            ]
            project_architectures = [
                record for record in architectures if record.get("project_id") == project_id
            ]
            output["project"] = {
                "id": project_id,
                "title": project.get("title", ""),
                "root": project.get("root", ""),
                "tasks": {
                    "total": len(project_tasks),
                    "current": sum(item["status"] == "current" for item in project_tasks),
                    "queued": sum(item["status"] == "queued" for item in project_tasks),
                    "side": sum(item["status"] == "side" for item in project_tasks),
                    "pending_review": sum(
                        task_lifecycle_status(item) == "pending_review" for item in project_tasks
                    ),
                    "completed": sum(item["status"] == "completed" for item in project_tasks),
                    "cancelled": sum(item["status"] == "cancelled" for item in project_tasks),
                    "archived": sum(
                        task_lifecycle_status(item) == "archived" for item in project_tasks
                    ),
                },
                "knowledge": self._knowledge_counts(project_memories),
                "architecture": self._architecture_counts(project_architectures, [project]),
            }
        return output

    def _architecture_counts(self, architectures, projects):
        stale_ids = set()
        unverified_ids = set()
        project_errors = []
        known_projects = set()
        mapper = self._map()
        for project in projects:
            known_projects.add(project["id"])
            try:
                summary = mapper.architecture_status(project["id"], records=architectures)
            except DiagnosticError as error:
                project_errors.append({"project_id": project["id"], "error": error.code})
                unverified_ids.update(
                    record["id"] for record in architectures
                    if record.get("project_id") == project["id"]
                )
                continue
            stale_ids.update(summary["stale_record_ids"])
        for record in architectures:
            if record.get("project_id") not in known_projects:
                unverified_ids.add(record["id"])
        return {
            "total": len(architectures),
            "active": sum(record.get("status") == "active" for record in architectures),
            "stale": len(stale_ids),
            "stale_record_ids": sorted(stale_ids),
            "unverified": len(unverified_ids),
            "unverified_record_ids": sorted(unverified_ids),
            "project_errors": project_errors,
        }

    def _record(self, record_id, record_type):
        text(record_id, "record_id", 100)
        record = self.vault.read(record_id)
        if record["type"] != record_type:
            raise DiagnosticError("SCOPE_DENIED", "Record has a different type.")
        return record

    def _project(self, project_id):
        return self._record(project_id, "project")

    def _project_for_root(self, root):
        path = Path(root).expanduser().resolve()
        projects = self.vault.list_records("project")
        for project in projects:
            if Path(project["root"]).expanduser().resolve() == path:
                return project
        ancestors = [
            project for project in projects
            if path.is_relative_to(Path(project["root"]).expanduser().resolve())
        ]
        if ancestors:
            return max(
                ancestors,
                key=lambda project: len(Path(project["root"]).resolve().parts),
            )
        primary = primary_worktree_root(path)
        for project in projects:
            if Path(project["root"]).expanduser().resolve() == primary:
                return project
        same_repository_projects = [
            project for project in projects
            if same_repository(Path(project["root"]).expanduser().resolve(), path)
        ]
        if len(same_repository_projects) == 1:
            return same_repository_projects[0]
        return None

    def _task_items(self, project_id):
        return sorted(
            self.vault.list_records("task", project_id=project_id),
            key=task_order,
        )

    def _task_metadata(self, project_id):
        return sorted(
            self.vault.list_record_metadata("task", project_id=project_id),
            key=task_order,
        )

    @staticmethod
    def _task_counts(tasks):
        return {
            "total": len(tasks),
            "current": sum(item["status"] == "current" for item in tasks),
            "queued": sum(item["status"] == "queued" for item in tasks),
            "side": sum(item["status"] == "side" for item in tasks),
            "pending_review": sum(
                task_lifecycle_status(item) == "pending_review" for item in tasks
            ),
            "completed": sum(item["status"] == "completed" for item in tasks),
            "cancelled": sum(item["status"] == "cancelled" for item in tasks),
            "archived": sum(task_lifecycle_status(item) == "archived" for item in tasks),
        }

    def _work_unit_items(self, task_id):
        task = self._record(task_id, "task")
        return sorted(
            (
                item for item in self.vault.list_records("work_unit", project_id=task["project_id"])
                if item["task_id"] == task_id
            ),
            key=lambda item: (item.get("created_at", ""), item["id"]),
        )

    def _phase_items(self, task_id):
        task = self._record(task_id, "task")
        return sorted(
            (
                item for item in self.vault.list_records("phase", project_id=task["project_id"])
                if item["task_id"] == task_id
            ),
            key=lambda item: (item.get("sequence", 0), item.get("created_at", ""), item["id"]),
        )

    def _checkpoint_metadata(self, task_id):
        task = self._record(task_id, "task")
        return sorted(
            (
                item for item in self.vault.list_record_metadata(
                    "checkpoint", project_id=task["project_id"]
                )
                if item["task_id"] == task_id
            ),
            key=lambda item: (item.get("sequence", 0), item.get("created_at", ""), item["id"]),
        )

    def _create(self, operation_id, request, record_type, scope, project_id, title, body,
                record_status="active", **metadata):
        def build():
            record_id = record_type + "_" + uuid4().hex
            record = dict(id=record_id, type=record_type, scope=scope, project_id=project_id,
                          title=title, body=body, revision=1, status=record_status,
                          created_at=now(), updated_at=now(), **metadata)
            directory = {
                "project": "projects", "task": "tasks", "work_unit": "work_units",
                "phase": "phases", "memory": "knowledge",
            }[record_type]
            response = {"id": record_id, "revision": 1, "status": record_status,
                        "etag": digest(encode_record(record).encode("utf-8"))}
            return [{"record": record, "path": f"{directory}/{record_id}.md", "expected": None}], response
        response = self.vault.commit(operation_id, request, build)
        directory = {
            "project": "projects", "task": "tasks", "work_unit": "work_units",
            "phase": "phases", "memory": "knowledge",
        }[record_type]
        self._refresh_index([f"{directory}/{response['id']}.md"])
        return response

    def _update(self, action, record_id, record_type, expected_revision, expected_etag, operation_id, changes):
        if type(expected_revision) is not int or expected_revision < 1:
            raise DiagnosticError("RECORD_INVALID", "expected_revision must be a positive integer.")
        text(expected_etag, "expected_etag", 64)
        request = dict(action=action, id=record_id, expected_revision=expected_revision,
                       expected_etag=expected_etag, changes=changes)
        def build():
            old = self._record(record_id, record_type)
            if old["revision"] != expected_revision or old["etag"] != expected_etag:
                raise DiagnosticError("VERSION_CONFLICT", "Read the latest revision and etag before writing.")
            if record_type == "task" and action == "task_checkpoint":
                if old["status"] != "current":
                    raise DiagnosticError("TASK_NOT_CURRENT", "Only the current task can receive checkpoints.")
            if action == "memory_activate" and old.get("status") != "candidate":
                raise DiagnosticError("VERSION_CONFLICT", "Only candidate knowledge can be activated.")
            if action == "memory_review_complete":
                if old["status"] != "completed":
                    raise DiagnosticError("RECORD_INVALID", "Consolidation review requires a completed task.")
                for memory_id in changes["consolidation_memory_ids"]:
                    memory = self.memory_read(memory_id)
                    if memory.get("project_id") != old["project_id"]:
                        raise DiagnosticError("SCOPE_DENIED", "Reviewed knowledge must belong to this project.")
            updated = {**old, **changes, "revision": old["revision"] + 1, "updated_at": now()}
            if action == "task_checkpoint":
                updated["body"] = old["body"] + (
                    f"\n\n## Checkpoint {updated['revision']} · {updated['updated_at']}\n"
                    f"\n### Findings\n{changes['findings']}\n\n### Progress\n{changes['progress']}"
                    f"\n\n### Failures\n{changes['failures']}"
                    f"\n\n### Verification\n{changes['verification']}"
                    f"\n\n### Next step\n{changes['next_step']}\n"
                )
            response = dict(id=record_id, revision=updated["revision"],
                            etag=digest(encode_record(updated).encode("utf-8")))
            return [{"record": updated, "path": old["path"], "expected": old["etag"]}], response
        response = self.vault.commit(operation_id, request, build)
        self._refresh_index([self._record(record_id, record_type)["path"]])
        return response

    def project_register(self, root, name, operation_id):
        root_path = Path(text(root, "root", 4096)).expanduser().resolve()
        name = text(name, "name", 200)
        if not root_path.is_dir():
            raise DiagnosticError("RECORD_INVALID", "Project root must be an existing directory.")
        registered_root = primary_worktree_root(root_path)
        request = dict(action="project_register", root=str(root_path), name=name)

        def build():
            projects = self.vault.list_records("project")
            for project in projects:
                if Path(project["root"]).expanduser().resolve() in (root_path, registered_root):
                    return [], {"id": project["id"], "revision": project["revision"], "etag": project["etag"]}
            record_id = "project_" + uuid4().hex
            record = dict(id=record_id, type="project", scope="project", project_id=record_id,
                          root=str(registered_root), title=registered_root.name if root_path != registered_root else name,
                          name=registered_root.name if root_path != registered_root else name,
                          body=f"# {registered_root.name}\n\n{registered_root}\n",
                          status="active", revision=1, created_at=now(), updated_at=now())
            return [{"record": record, "path": f"projects/{record_id}.md", "expected": None}], {
                "id": record_id, "revision": 1, "etag": digest(encode_record(record).encode("utf-8"))
            }
        response = self.vault.commit(operation_id, request, build)
        self._refresh_index([f"projects/{response['id']}.md"])
        return response

    def project_list(self):
        return {"items": self.vault.list_records("project")}

    def _next_task_id(self):
        base = "task_" + _task_timestamp()
        existing = {item["id"] for item in self.vault.list_record_metadata("task")}
        if base not in existing:
            return base
        for index in range(2, 1000):
            candidate = f"{base}-{index:02d}"
            if candidate not in existing:
                return candidate
        raise DiagnosticError("TASK_STATE_INVALID", "Too many tasks created in the same minute.")

    def context_get(
        self, project_id, task_id=None, query="", include_user=True,
        budget=CONTEXT_BUDGET_DEFAULT,
        execution_root=None, include_knowledge_index=True,
    ):
        from memweave.context import build_context
        return build_context(
            self, project_id, task_id, query, include_user, budget,
            execution_root=execution_root,
            include_knowledge_index=include_knowledge_index,
        )

    def _map(self):
        from memweave.project_map import ProjectMap
        if self._project_map is None:
            self._project_map = ProjectMap(self.vault)
        return self._project_map

    def project_scan(self, project_id, operation_id):
        self._project(project_id)
        return self._map().scan(project_id, operation_id)

    def graph_query(self, project_id, query="", limit=100, include_stale=False):
        self._project(project_id)
        return self._map().query(project_id, query, limit, include_stale=include_stale)

    def graph_write(self, project_id, operation_id, title, body, sources, relations):
        self._project(project_id)
        response = self._map().write(project_id, operation_id, title, body, sources, relations)
        self._refresh_all_index()
        return response

    def graph_update(self, project_id, operation_id, architecture_id, expected_revision,
                     expected_etag, title, body, sources, relations):
        self._project(project_id)
        response = self._map().update(
            project_id, operation_id, architecture_id, expected_revision,
            expected_etag, title, body, sources, relations,
        )
        self._refresh_index([response["path"]])
        return response

    def graph_forget(self, project_id, operation_id, architecture_id,
                     expected_revision, expected_etag):
        self._project(project_id)
        response = self._map().forget(
            project_id, operation_id, architecture_id, expected_revision, expected_etag,
        )
        self._refresh_index(removed=[response["path"]])
        return response

    def evidence_read(self, project_id, path, max_chars=12000):
        self._project(project_id)
        return self._map().evidence(project_id, path, max_chars)

    def recover(self):
        output = self.vault.recover()
        if output.get("recovered"):
            self._refresh_all_index()
        return output

    def recovery_status(self):
        return self.vault.recovery_status()

    def recovery_resolve(self, operation_id, expected_files):
        output = self.vault.resolve(operation_id, expected_files)
        self._refresh_all_index()
        return output

    def rebuild(self):
        output = self.vault.rebuild()
        if self.index is not None and self.index.active:
            try:
                output["search_index"] = self.index.rebuild()
                self._index_error = None
            except Exception as error:
                self._index_error = str(error)
                raise DiagnosticError(
                    "INDEX_UNAVAILABLE",
                    "Basic Memory index rebuild failed; the Markdown records were not changed.",
                ) from error
        return output
