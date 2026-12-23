"""任务域服务：工作区准备、任务生命周期与 WorkUnit/阶段编排。

本模块以 mixin 形式被 :class:`memweave.services.Service` 组合，依赖宿主门面
提供的 ``vault``、``execution`` 与若干只读辅助方法（``_record``、
``_task_metadata``、``_project_for_root`` 等）。
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from memweave.diagnostics import DiagnosticError
from memweave.service_helpers import (
    CONTEXT_BUDGET_DEFAULT,
    CONTEXT_BUDGET_MAX,
    TASK_HISTORY_STATUSES,
    TASK_OPEN_STATUSES,
    TASK_STATUS_ALIASES,
    WORK_UNIT_OPEN_STATUSES,
    WORK_UNIT_TRANSITIONS,
    _evidence_markdown,
    optional_text,
    task_lifecycle_status,
    task_matches_status,
    task_order,
    task_summary,
    text,
)
from memweave.storage import (
    contract_digest,
    digest,
    encode_record,
    normalize_evidence,
    now,
    record_evidence,
)


class TaskServiceMixin:
    """任务域方法集合；由服务门面组合，不单独实例化。"""

    def workspace_prepare(
        self, root, intent="inspect", task_id=None, query="", include_user=True,
        include_knowledge_index=True,
        budget=CONTEXT_BUDGET_DEFAULT,
        execution_claim=None,
    ):
        path = Path(text(root, "root", 4096)).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise DiagnosticError("RECORD_INVALID", "root must be an existing absolute project directory.")
        if intent not in ("inspect", "new", "resume") or (task_id is not None and intent != "resume"):
            raise DiagnosticError("RECORD_INVALID", "Use inspect/new/resume; task_id requires resume intent.")
        if task_id is not None:
            text(task_id, "task_id", 100)
        if execution_claim is not None:
            text(execution_claim, "execution_claim", 128)
            if intent != "resume":
                raise DiagnosticError("RECORD_INVALID", "execution_claim requires resume intent.")
        if not isinstance(query, str) or len(query) > 1000 or type(include_user) is not bool or (
            type(include_knowledge_index) is not bool
        ) or (
            type(budget) is not int or not 500 <= budget <= CONTEXT_BUDGET_MAX
        ):
            raise DiagnosticError(
                "RECORD_INVALID",
                "Invalid query, include_user, include_knowledge_index or context budget.",
            )
        path = path.resolve()
        project = self._project_for_root(path)
        prepared = dict(
            state="registration_required", project=None, tasks=[], pending_consolidation=[],
            pending_phases=[], work_units=[], context=None, task_id=None, tasks_truncated=False,
            pending_truncated=False, phases_truncated=False, work_units_truncated=False,
            attention=[], completion=None, execution_root=str(path), registered_root=None,
            is_worktree=False, is_subfolder=False, background_task=None, execution=None,
        )
        if project is None:
            prepared["guidance"] = (
                "This folder is not enrolled in MemWeave. Skip MemWeave silently for this session: "
                "do not show a MemWeave status line, do not open tasks, and do not call "
                "project_register unless the user explicitly asks to enable MemWeave here."
            )
            self._mark_workspace_prepared(prepared)
            return prepared
        registered_root = Path(project["root"]).expanduser().resolve()
        prepared["registered_root"] = str(registered_root)
        is_subfolder = path != registered_root and path.is_relative_to(registered_root)
        prepared["is_subfolder"] = is_subfolder
        prepared["is_worktree"] = registered_root != path and not is_subfolder
        prepared["project"] = {
            "id": project["id"], "title": project["title"], "root": project["root"],
            "execution_root": str(path), "is_worktree": prepared["is_worktree"],
            "is_subfolder": is_subfolder,
        }
        tasks = self._task_metadata(project["id"])
        opened = [item for item in tasks if item["status"] in TASK_OPEN_STATUSES]
        current = [item for item in opened if item["status"] == "current"]
        pending = [
            item for item in tasks if task_lifecycle_status(item) == "pending_review"
        ]
        archived = [
            item for item in tasks if task_lifecycle_status(item) == "archived"
        ]
        recent_history = sorted(
            archived,
            key=lambda item: (item.get("updated_at", ""), item.get("created_at", ""), item["id"]),
            reverse=True,
        )[:5]
        phases = sorted(
            (
                item for item in self.vault.list_record_metadata("phase", project_id=project["id"])
                if item.get("consolidation_status", "pending") == "pending"
            ),
            key=lambda item: (item.get("created_at", ""), item["id"]),
        )
        opened_ids = {item["id"] for item in opened}
        work_units = sorted(
            (
                item for item in self.vault.list_record_metadata("work_unit", project_id=project["id"])
                if item["task_id"] in opened_ids and item["status"] in WORK_UNIT_OPEN_STATUSES
            ),
            key=lambda item: (item.get("created_at", ""), item["id"]),
        )
        fields = ("id", "title", "status", "revision", "etag", "queue_position")
        task_items = [
            {
                **{key: item.get(key) for key in fields if key != "etag"},
                "etag": self.vault.file_etag(item["path"]),
                "lifecycle": task_lifecycle_status(item),
                "task_kind": item.get("task_kind", "main"),
                "parent_task_id": item.get("parent_task_id"),
                "next_step": item.get("next_step", ""),
            }
            for item in opened[:20]
        ]
        pending_items = [
            {
                **{key: item.get(key) for key in fields if key != "etag"},
                "etag": self.vault.file_etag(item["path"]),
                "lifecycle": task_lifecycle_status(item),
            }
            for item in pending[:20]
        ]
        prepared.update(
            state="ready",
            tasks=task_items,
            pending_consolidation=pending_items,
            pending_phases=[
                {
                    "id": item["id"], "task_id": item["task_id"], "title": item["title"],
                    "status": item["status"], "revision": item["revision"],
                    "etag": self.vault.file_etag(item["path"]),
                    "consolidation_status": item.get("consolidation_status", "pending"),
                }
                for item in phases[:20]
            ],
            work_units=[
                {
                    "id": item["id"], "task_id": item["task_id"], "title": item["title"],
                    "owner": item["owner"], "status": item["status"],
                    "revision": item["revision"],
                    "etag": self.vault.file_etag(item["path"]),
                    "blocker": item.get("blocker", ""), "next_step": item.get("next_step", ""),
                }
                for item in work_units[:20]
            ],
            tasks_truncated=len(opened) > 20, pending_truncated=len(pending) > 20,
            phases_truncated=len(phases) > 20, work_units_truncated=len(work_units) > 20,
            history=[
                {
                    **{key: item.get(key) for key in (
                        "id", "title", "status", "revision", "archived_at",
                    )},
                    "lifecycle": task_lifecycle_status(item),
                }
                for item in recent_history
            ],
            history_truncated=len(archived) > 5,
            task_counts=self._task_counts(tasks),
        )
        background = None
        if len(current) == 1:
            item = current[0]
            background = {
                "id": item["id"], "title": item["title"], "status": item["status"],
                "revision": item["revision"], "queue_position": item.get("queue_position"),
                "task_kind": item.get("task_kind", "main"),
                "execution": self.execution.public_status(item["id"]),
            }
        prepared["background_task"] = background
        prepared_attention = []
        if pending or phases:
            prepared_attention.append({
                "code": "pending_consolidation",
                "severity": "info",
                "message": (
                    f"{len(pending)} completed task(s) and {len(phases)} "
                    "phase(s) await knowledge review."
                ),
                "task_count": len(pending),
                "phase_count": len(phases),
            })
        blocked_units = [item for item in work_units if item["status"] == "blocked"]
        if blocked_units:
            prepared_attention.append({
                "code": "blocked_work_units",
                "severity": "warning",
                "message": f"{len(blocked_units)} WorkUnit(s) are blocked and need an explicit decision.",
                "unit_ids": [item["id"] for item in blocked_units],
            })
        prepared["attention"] = prepared_attention
        selected = None
        if intent == "resume":
            if task_id is not None:
                selected = self.task_read(task_id)
                if selected["project_id"] != project["id"]:
                    raise DiagnosticError("SCOPE_DENIED", "Task belongs to a different project.")
                if selected["status"] not in ("current", "side"):
                    raise DiagnosticError("TASK_NOT_CURRENT", "Only an active task can be resumed.")
            elif len(current) == 1:
                selected = current[0]
            elif len(current) > 1:
                raise DiagnosticError("TASK_STATE_INVALID", "More than one current task needs migration.")
            else:
                prepared["state"] = "no_active_task"
            if selected is not None:
                claim, claim_state = self.execution.claim(
                    selected["id"], project["id"], execution_claim
                )
                if claim_state == "invalid":
                    raise DiagnosticError(
                        "EXECUTION_CLAIM_INVALID",
                        "The execution claim is stale or does not belong to this task.",
                    )
                if claim_state == "claimed":
                    prepared["state"] = "task_claimed"
                    prepared["tasks"] = []
                    prepared["task_id"] = None
                    prepared["execution"] = {
                        "state": "claimed_elsewhere",
                        "task_id": selected["id"],
                    }
                    prepared["attention"].append({
                        "code": "task_claimed_elsewhere",
                        "severity": "warning",
                        "message": (
                            "Another live MCP service instance owns this task. Do not continue it; "
                            "work on an explicit side task, or wait for the owner to close/release it."
                        ),
                    })
                    self._mark_workspace_prepared(prepared)
                    return prepared
                prepared["execution"] = {
                    "state": claim_state,
                    "claim_id": claim["claim_id"],
                    "task_id": selected["id"],
                    "claimed_at": claim["claimed_at"],
                }
        if intent == "new":
            prepared["tasks"] = []
        # Even read-only inspect and no-active-task responses carry a bounded
        # knowledge digest; otherwise a project with accumulated active knowledge
        # looks empty on every fresh session.
        context_task_id = selected["id"] if selected else (
            current[0]["id"] if intent == "inspect" and len(current) == 1 else None
        )
        prepared["task_id"] = context_task_id
        prepared["context"] = context = self.context_get(
            project["id"], context_task_id, query, include_user, budget,
            execution_root=str(path),
            include_knowledge_index=include_knowledge_index,
        )
        prepared["attention"] = context.get("attention", prepared_attention)
        prepared["completion"] = context.get("completion")
        try:
            self.vault.diagnostics.record_knowledge_injections(
                project["id"], context_task_id,
                context.get("included_sources") or [], query=query,
            )
        except DiagnosticError:
            # Runtime telemetry must never block recovery.
            pass
        injected = []
        for source in context.get("included_sources") or []:
            if source.get("type") != "memory":
                continue
            title = ""
            try:
                title = self._record(source["id"], "memory").get("title", "")
            except DiagnosticError:
                pass
            injected.append({
                "memory_id": source["id"],
                "title": title,
                "reason": source.get("reason"),
            })
        prepared["knowledge_observation"] = self._knowledge_observation(
            injected, tracking_state="active",
        )
        self._mark_workspace_prepared(prepared)
        return prepared

    def task_open(
        self, project_id, title, goal, acceptance, operation_id, parent_task_id=None,
    ):
        self._project(project_id)
        title, goal = text(title, "title", 200), text(goal, "goal")
        if parent_task_id is not None:
            text(parent_task_id, "parent_task_id", 100)
        if not isinstance(acceptance, list) or not 1 <= len(acceptance) <= 30:
            raise DiagnosticError("RECORD_INVALID", "acceptance needs 1–30 distinct criteria.")
        acceptance = [text(item, "criterion", 1000) for item in acceptance]
        if len(set(acceptance)) != len(acceptance):
            raise DiagnosticError("RECORD_INVALID", "Acceptance criteria must be distinct.")
        request = dict(
            action="task_open", project_id=project_id, title=title, goal=goal,
            acceptance=acceptance, parent_task_id=parent_task_id,
        )
        body = (
            f"# {title}\n\n## Goal\n{goal}\n\n## Acceptance\n"
            + "\n".join(f"- {item}" for item in acceptance)
            + "\n\n## Planning discipline\n"
            "- WorkUnits are the durable, parallel execution plan for this task.\n"
            "- Keep findings, failures, verification and the single next step current.\n"
            "- Never repeat an unchanged failing action; after three failures, escalate.\n"
            "- Close a phase when its evidence is complete without closing the whole task.\n"
        )

        def build():
            parent = None
            if parent_task_id is not None:
                parent = self._record(parent_task_id, "task")
                if parent["project_id"] != project_id:
                    raise DiagnosticError("SCOPE_DENIED", "Parent task belongs to a different project.")
                if parent["status"] != "current" or parent.get("task_kind") == "side":
                    raise DiagnosticError(
                        "TASK_NOT_CURRENT",
                        "A side task must be attached to the current main task.",
                    )
            tasks = self._task_metadata(project_id)
            opened = [
                task for task in tasks
                if task["status"] in TASK_OPEN_STATUSES
            ]
            current = sorted(
                [task for task in opened if task["status"] in ("active", "current")],
                key=task_order,
            )
            if len(current) > 1:
                raise DiagnosticError("TASK_STATE_INVALID", "More than one current task needs migration.")
            queued = [task for task in opened if task["status"] == "queued"]
            positions = [
                task["queue_position"] for task in queued
                if type(task.get("queue_position")) is int and task["queue_position"] >= 0
            ]
            task_id = self._next_task_id()
            timestamp = now()
            new_status = (
                "side" if parent is not None
                else ("queued" if current or queued else "current")
            )
            position = None if parent is not None else max(positions, default=-1) + 1
            record = {
                "id": task_id, "type": "task", "scope": "project", "project_id": project_id,
                "title": title, "body": body, "revision": 1, "status": new_status,
                "created_at": timestamp, "updated_at": timestamp, "goal": goal,
                "acceptance": acceptance, "findings": "", "progress": "", "failures": "",
                "verification": "", "next_step": "", "queue_position": position,
                "task_kind": "side" if parent is not None else "main",
                "parent_task_id": parent_task_id,
                "contract_hash": contract_digest(goal, acceptance),
                "contract_attested_at": timestamp,
                "task_model_version": 2,
            }
            entries = [{
                "record": record, "path": f"tasks/{task_id}.md", "expected": None,
            }]
            promoted_task_id = None
            if parent is None and not current and queued:
                promoted_meta = sorted(queued, key=task_order)[0]
                promoted = self._record(promoted_meta["id"], "task")
                promoted_record = {
                    **promoted, "status": "current", "revision": promoted["revision"] + 1,
                    "updated_at": timestamp,
                }
                entries.append({
                    "record": promoted_record, "path": promoted["path"], "expected": promoted["etag"],
                })
                promoted_task_id = promoted["id"]
            response = {
                "id": task_id, "revision": 1,
                "etag": digest(encode_record(record).encode("utf-8")),
                "status": new_status, "queue_position": position,
                "task_kind": record["task_kind"], "parent_task_id": parent_task_id,
                "promoted_task_id": promoted_task_id,
            }
            return entries, response

        response = self.vault.commit(operation_id, request, build)
        self._refresh_all_index()
        return response

    def task_read(
        self, task_id, checkpoint_offset=0, checkpoint_limit=10,
        phase_offset=0, phase_limit=20, work_unit_limit=30,
    ):
        for value, field, maximum in (
            (checkpoint_offset, "checkpoint_offset", 100000),
            (phase_offset, "phase_offset", 100000),
            (work_unit_limit, "work_unit_limit", 100),
        ):
            if type(value) is not int or not 0 <= value <= maximum:
                raise DiagnosticError("RECORD_INVALID", f"{field} must be an integer in range.")
        if type(checkpoint_limit) is not int or not 1 <= checkpoint_limit <= 100:
            raise DiagnosticError("RECORD_INVALID", "checkpoint_limit must be between 1 and 100.")
        if type(phase_limit) is not int or not 1 <= phase_limit <= 100:
            raise DiagnosticError("RECORD_INVALID", "phase_limit must be between 1 and 100.")
        task = self._record(task_id, "task")
        units = self._work_unit_items(task_id)
        open_units = [
            unit for unit in units if unit["status"] in WORK_UNIT_OPEN_STATUSES
        ]
        recent_units = sorted(
            (unit for unit in units if unit not in open_units),
            key=lambda unit: (unit.get("updated_at", ""), unit["id"]),
            reverse=True,
        )
        selected_units = open_units[:work_unit_limit]
        selected_units.extend(recent_units[:max(0, work_unit_limit - len(selected_units))])
        selected_units.sort(key=lambda unit: (unit.get("created_at", ""), unit["id"]))
        task["work_units"] = [
            {
                key: unit.get(key)
                for key in (
                    "id", "title", "owner", "status", "revision", "etag", "findings",
                    "progress", "failures", "blocker", "verification", "next_step",
                    "created_at", "updated_at",
                )
            }
            for unit in selected_units
        ]
        task["work_unit_total"] = len(units)
        task["work_units_truncated"] = len(units) > len(selected_units)
        phases = self._phase_items(task_id)
        phase_end = max(0, len(phases) - phase_offset)
        phase_start = max(0, phase_end - phase_limit)
        task["phases"] = [
            {
                key: phase.get(key)
                for key in (
                    "id", "title", "status", "sequence", "revision", "etag",
                    "consolidation_status", "summary", "findings", "verification",
                    "next_step", "created_at", "updated_at",
                )
            }
            for phase in phases[phase_start:phase_end]
        ]
        task["phase_total"] = len(phases)
        task["phases_truncated"] = len(task["phases"]) < len(phases)
        task["next_phase_offset"] = (
            phase_offset + len(task["phases"]) if phase_start > 0 else None
        )
        checkpoints = self._checkpoint_metadata(task_id)
        checkpoint_end = max(0, len(checkpoints) - checkpoint_offset)
        checkpoint_start = max(0, checkpoint_end - checkpoint_limit)
        selected_checkpoints = checkpoints[checkpoint_start:checkpoint_end]
        task["checkpoints"] = [
            {
                key: checkpoint.get(key)
                for key in (
                    "id", "title", "sequence", "revision", "status", "findings",
                    "progress", "failures", "verification", "next_step",
                    "created_at", "updated_at",
                )
                if key in checkpoint
            }
            for checkpoint in selected_checkpoints
        ]
        for checkpoint, metadata in zip(task["checkpoints"], selected_checkpoints):
            checkpoint["etag"] = self.vault.file_etag(metadata["path"])
        task["checkpoint_total"] = len(checkpoints)
        task["checkpoints_truncated"] = len(task["checkpoints"]) < len(checkpoints)
        task["next_checkpoint_offset"] = (
            checkpoint_offset + len(task["checkpoints"]) if checkpoint_start > 0 else None
        )
        for checkpoint, metadata in zip(task["checkpoints"], selected_checkpoints):
            checkpoint["evidence"] = record_evidence(metadata)
        task["evidence"] = record_evidence(task)
        return task

    def task_list(self, project_id, status=None, query="", limit=20, offset=0):
        self._project(project_id)
        status = TASK_STATUS_ALIASES.get(status, status)
        if status not in (None, *TASK_HISTORY_STATUSES):
            raise DiagnosticError("RECORD_INVALID", "Invalid task status.")
        if not isinstance(query, str) or len(query) > 500:
            raise DiagnosticError("RECORD_INVALID", "query must contain at most 500 characters.")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise DiagnosticError("RECORD_INVALID", "limit must be between 1 and 100.")
        if type(offset) is not int or not 0 <= offset <= 1000000:
            raise DiagnosticError("RECORD_INVALID", "offset must be a non-negative integer.")
        effective_status = "open" if status is None else status
        tasks = self._task_metadata(project_id)
        needle = query.strip().casefold()
        matched = []
        for task in tasks:
            if not task_matches_status(task, status):
                continue
            searchable = " ".join(
                str(task.get(key, ""))
                for key in (
                    "title", "goal", "next_step", "findings", "progress",
                    "failures", "verification", "consolidation_summary",
                )
            ).casefold()
            if needle and needle not in searchable:
                continue
            matched.append(task)
        if status in ("archived", "history"):
            matched.sort(
                key=lambda item: (
                    item.get("updated_at", ""), item.get("created_at", ""), item["id"]
                ),
                reverse=True,
            )
        else:
            matched.sort(key=task_order)
        page = matched[offset:offset + limit]
        items = []
        for task in page:
            item = task_summary(task)
            item["path"] = task["path"]
            item["etag"] = self.vault.file_etag(task["path"])
            items.append(item)
        next_offset = offset + len(items)
        return {
            "items": items,
            "total": len(matched),
            "all_total": len(tasks),
            "offset": offset,
            "limit": limit,
            "has_more": next_offset < len(matched),
            "next_offset": next_offset if next_offset < len(matched) else None,
            "counts": self._task_counts(tasks),
            "status": effective_status,
            "query": query,
        }

    def task_checkpoint(
        self, task_id, expected_revision, expected_etag, progress, next_step,
        operation_id, findings=None, failures=None, verification=None, evidence=None,
        attest_contract=False,
    ):
        return self._task_checkpoint(
            task_id, expected_revision, expected_etag, progress, next_step, operation_id,
            findings=findings, failures=failures, verification=verification,
            evidence=evidence, attest_contract=attest_contract,
            require_execution_claim=True, origin="task_driver",
        )

    def task_compaction_snapshot(
        self, task_id, expected_revision, expected_etag, findings, progress, next_step,
        operation_id,
    ):
        """Record a bounded pre-compaction snapshot without taking execution ownership.

        Codex ``PreCompact`` runs in a short-lived Hook process while the resident
        MCP service may own the task's execution claim.  The snapshot is recovery
        evidence, not a hand-over of task ownership: it keeps the same
        revision/etag CAS and operation_id idempotency, but deliberately skips the
        execution-claim check so context compaction cannot silently lose the task
        record.  It never acquires, releases or steals a claim, and it is not
        exposed as an MCP or CLI action.
        """
        return self._task_checkpoint(
            task_id, expected_revision, expected_etag, progress, next_step, operation_id,
            findings=findings, failures=None, verification=None, attest_contract=False,
            require_execution_claim=False, origin="precompact_hook",
        )

    def _task_checkpoint(
        self, task_id, expected_revision, expected_etag, progress, next_step,
        operation_id, findings=None, failures=None, verification=None, evidence=None,
        attest_contract=False, require_execution_claim=True, origin="task_driver",
    ):
        if type(attest_contract) is not bool:
            raise DiagnosticError("RECORD_INVALID", "attest_contract must be boolean.")
        changes = dict(
            progress=text(progress, "progress"),
            next_step=text(next_step, "next_step"),
        )
        for field, value in (("findings", findings), ("failures", failures), ("verification", verification)):
            if value is not None:
                changes[field] = optional_text(value, field)
        if evidence is not None:
            changes["evidence"] = normalize_evidence(evidence)
        if type(expected_revision) is not int or expected_revision < 1:
            raise DiagnosticError("RECORD_INVALID", "expected_revision must be a positive integer.")
        text(expected_etag, "expected_etag", 64)
        request = dict(
            action="task_checkpoint", id=task_id, expected_revision=expected_revision,
            expected_etag=expected_etag, changes=changes, attest_contract=attest_contract,
            origin=origin,
        )

        def build():
            old = self._record(task_id, "task")
            if old["revision"] != expected_revision or old["etag"] != expected_etag:
                raise DiagnosticError("VERSION_CONFLICT", "Read the latest revision and etag before writing.")
            if old["status"] not in ("current", "side"):
                raise DiagnosticError("TASK_NOT_CURRENT", "Only an active task can receive checkpoints.")
            if require_execution_claim:
                self._require_execution_claim(task_id)
            resolved = {
                **{field: old.get(field, "") for field in ("findings", "failures", "verification")},
                "evidence": record_evidence(old),
                **changes,
            }
            timestamp = now()
            sequence = old.get("checkpoint_count", 0) + 1
            checkpoint_id = "checkpoint_" + uuid4().hex
            checkpoint_title = f"Checkpoint {sequence}: {old['title']}"[:200]
            checkpoint_body = (
                f"# {checkpoint_title}\n\n## Findings\n{resolved['findings']}"
                f"\n\n## Progress\n{resolved['progress']}"
                f"\n\n## Failures\n{resolved['failures']}"
                f"\n\n## Verification\n{resolved['verification']}"
                f"\n\n## Evidence\n{_evidence_markdown(resolved['evidence'])}"
                f"\n\n## Next step\n{resolved['next_step']}\n"
            )
            checkpoint = {
                "id": checkpoint_id, "type": "checkpoint", "scope": "task",
                "project_id": old["project_id"], "task_id": task_id,
                "title": checkpoint_title, "sequence": sequence, "status": "recorded",
                "body": checkpoint_body, "revision": 1, "created_at": timestamp,
                "updated_at": timestamp, "origin": origin, **resolved,
            }
            applied = dict(resolved)
            if attest_contract:
                applied["contract_hash"] = contract_digest(
                    old.get("goal", ""), old.get("acceptance", [])
                )
                applied["contract_attested_at"] = timestamp
            updated = {
                **old, **applied, "checkpoint_count": sequence,
                "latest_checkpoint_id": checkpoint_id,
                "latest_checkpoint_at": timestamp,
                "revision": old["revision"] + 1, "updated_at": timestamp,
            }
            entries = [
                {
                    "record": checkpoint, "path": f"checkpoints/{checkpoint_id}.md",
                    "expected": None,
                },
                {"record": updated, "path": old["path"], "expected": old["etag"]},
            ]
            return entries, {
                "id": task_id, "revision": updated["revision"],
                "etag": digest(encode_record(updated).encode("utf-8")),
                "checkpoint_id": checkpoint_id, "checkpoint_revision": 1,
                "checkpoint_etag": digest(encode_record(checkpoint).encode("utf-8")),
                "checkpoint_sequence": sequence,
                "origin": origin,
            }

        response = self.vault.commit(operation_id, request, build)
        self._refresh_index([
            f"tasks/{task_id}.md", f"checkpoints/{response['checkpoint_id']}.md"
        ])
        return response

    def task_close(
        self, task_id, expected_revision, expected_etag, outcome, summary,
        acceptance_results, operation_id, abandon_work_units=False,
    ):
        if outcome not in ("completed", "cancelled") or not isinstance(acceptance_results, dict):
            raise DiagnosticError("RECORD_INVALID", "Use completed/cancelled and an acceptance result object.")
        if len(str(acceptance_results)) > 30000:
            raise DiagnosticError("RECORD_INVALID", "Acceptance results exceed the limit.")
        if type(abandon_work_units) is not bool:
            raise DiagnosticError("RECORD_INVALID", "abandon_work_units must be boolean.")
        summary = text(summary, "summary")
        if type(expected_revision) is not int or expected_revision < 1:
            raise DiagnosticError("RECORD_INVALID", "expected_revision must be a positive integer.")
        text(expected_etag, "expected_etag", 64)
        request = dict(
            action="task_close", id=task_id, expected_revision=expected_revision,
            expected_etag=expected_etag, outcome=outcome, summary=summary,
            acceptance_results=acceptance_results, abandon_work_units=abandon_work_units,
        )
        abandoned = []

        def build():
            old = self._record(task_id, "task")
            if old["revision"] != expected_revision or old["etag"] != expected_etag:
                raise DiagnosticError("VERSION_CONFLICT", "Read the latest revision and etag before writing.")
            old_status = "current" if old["status"] == "active" else old["status"]
            if old_status in ("completed", "cancelled"):
                raise DiagnosticError("TASK_CLOSED", "A closed task cannot be closed again.")
            if old_status == "queued" and outcome == "completed":
                raise DiagnosticError("TASK_NOT_CURRENT", "Only the current task can complete.")
            self._require_execution_claim(task_id)
            if outcome == "completed" and (
                set(acceptance_results) != set(old["acceptance"])
                or any(not isinstance(value, str) or not value.strip()
                       for value in acceptance_results.values())
            ):
                raise DiagnosticError("ACCEPTANCE_REQUIRED", "Explain the outcome of every acceptance criterion.")
            units = self._work_unit_items(task_id)
            open_units = [unit for unit in units if unit["status"] in WORK_UNIT_OPEN_STATUSES]
            if open_units and not abandon_work_units:
                raise DiagnosticError(
                    "WORK_UNITS_ACTIVE",
                    "Resolve pending/running/blocked WorkUnits or pass abandon_work_units=true.",
                )
            timestamp = now()
            updated = {
                **old, "status": outcome, "summary": summary,
                "acceptance_results": acceptance_results, "verification": "host_reported",
                "consolidation_status": "pending" if outcome == "completed" else "not_required",
                "revision": old["revision"] + 1, "updated_at": timestamp,
            }
            if outcome == "cancelled":
                updated["archived_at"] = timestamp
            updated["body"] = old["body"] + f"\n\n## {outcome}\n{summary}\n"
            entries = [{
                "record": updated, "path": old["path"], "expected": old["etag"],
            }]
            abandoned.clear()
            if open_units:
                for unit in open_units:
                    cancelled = {
                        **unit, "status": "cancelled", "blocker": "",
                        "revision": unit["revision"] + 1, "updated_at": timestamp,
                    }
                    cancelled["body"] = unit["body"] + (
                        f"\n\n## Cancelled with parent task\n{summary}\n"
                    )
                    entries.append({
                        "record": cancelled, "path": unit["path"], "expected": unit["etag"],
                    })
                    abandoned.append(unit["id"])
            promoted_task_id = None
            if old_status == "current":
                queued = [
                    task for task in self._task_metadata(old["project_id"])
                    if task["status"] == "queued"
                ]
                if queued:
                    promoted_meta = sorted(queued, key=task_order)[0]
                    promoted = self._record(promoted_meta["id"], "task")
                    promoted_record = {
                        **promoted, "status": "current",
                        "revision": promoted["revision"] + 1, "updated_at": timestamp,
                    }
                    entries.append({
                        "record": promoted_record, "path": promoted["path"],
                        "expected": promoted["etag"],
                    })
                    promoted_task_id = promoted["id"]
            response = {
                "id": task_id, "revision": updated["revision"],
                "etag": digest(encode_record(updated).encode("utf-8")),
                "status": outcome, "promoted_task_id": promoted_task_id,
                "abandoned_work_units": list(abandoned),
            }
            return entries, response

        response = self.vault.commit(operation_id, request, build)
        self.execution.release(task_id)
        self._refresh_all_index()
        return response

    def work_unit_update(
        self, status, operation_id, task_id=None, title=None, owner=None, unit_id=None,
        findings="", progress="", failures="", blocker="", verification="", next_step="",
        expected_revision=None, expected_etag=None,
    ):
        if status not in ("pending", "running", "blocked", "completed", "cancelled"):
            raise DiagnosticError("RECORD_INVALID", "Invalid WorkUnit status.")
        fields = {
            "findings": optional_text(findings, "findings"),
            "progress": optional_text(progress, "progress"),
            "failures": optional_text(failures, "failures"),
            "blocker": optional_text(blocker, "blocker"),
            "verification": optional_text(verification, "verification"),
            "next_step": optional_text(next_step, "next_step"),
        }
        if unit_id is None:
            if task_id is None:
                raise DiagnosticError("RECORD_INVALID", "task_id is required when creating a WorkUnit.")
            task_id = text(task_id, "task_id", 100)
            title = text(title, "title", 200)
            owner = text(owner, "owner", 200)
            if status not in ("pending", "running"):
                raise DiagnosticError("RECORD_INVALID", "A new WorkUnit must be pending or running.")
            if not (status == "pending" or fields["next_step"] or fields["progress"]):
                raise DiagnosticError("RECORD_INVALID", "A running WorkUnit needs progress or a next step.")
            if fields["blocker"]:
                raise DiagnosticError("RECORD_INVALID", "A new WorkUnit cannot start blocked.")
            if expected_revision is not None or expected_etag is not None:
                raise DiagnosticError("RECORD_INVALID", "New WorkUnits cannot carry an expected revision.")
            request = dict(
                action="work_unit_create", task_id=task_id, title=title, owner=owner,
                status=status, **fields,
            )

            def build():
                task = self._record(task_id, "task")
                if task["status"] not in ("current", "side"):
                    raise DiagnosticError("TASK_NOT_CURRENT", "WorkUnits require an active task.")
                self._require_execution_claim(task_id)
                unit_id_generated = "work_unit_" + uuid4().hex
                timestamp = now()
                body = (
                    f"# {title}\n\n## Owner\n{owner}\n\n## Parent task\n{task_id}\n"
                    f"\n## Updates\n### {timestamp} · {status}\n"
                    f"{fields['findings']}\n\n{fields['progress']}\n\n"
                    f"{fields['failures']}\n\n{fields['blocker']}\n\n"
                    f"{fields['verification']}\n\n{fields['next_step']}\n"
                )
                record = {
                    "id": unit_id_generated, "type": "work_unit", "scope": "task",
                    "project_id": task["project_id"], "task_id": task_id, "title": title,
                    "owner": owner, "status": status, "body": body, "revision": 1,
                    "created_at": timestamp, "updated_at": timestamp, **fields,
                }
                return [{
                    "record": record, "path": f"work_units/{unit_id_generated}.md", "expected": None,
                }], {
                    "id": unit_id_generated, "task_id": task_id, "title": title, "owner": owner,
                    "status": status, "revision": 1,
                    "etag": digest(encode_record(record).encode("utf-8")),
                }

            result = self.vault.commit(operation_id, request, build)
            self._refresh_index([f"work_units/{result['id']}.md"])
            return result

        text(unit_id, "unit_id", 100)
        if type(expected_revision) is not int or expected_revision < 1:
            raise DiagnosticError("RECORD_INVALID", "expected_revision must be a positive integer.")
        text(expected_etag, "expected_etag", 64)
        if title is not None:
            title = text(title, "title", 200)
        if owner is not None:
            owner = text(owner, "owner", 200)
        if status == "blocked" and not fields["blocker"]:
            raise DiagnosticError("RECORD_INVALID", "A blocked WorkUnit needs a blocker.")
        request = dict(
            action="work_unit_update", unit_id=unit_id, expected_revision=expected_revision,
            expected_etag=expected_etag, status=status, **fields,
        )

        def build():
            unit = self._record(unit_id, "work_unit")
            if task_id is not None and task_id != unit["task_id"]:
                raise DiagnosticError("SCOPE_DENIED", "WorkUnit belongs to a different task.")
            if title is not None and title != unit["title"]:
                raise DiagnosticError(
                    "RECORD_INVALID", "WorkUnit title and owner are immutable after creation."
                )
            if owner is not None and owner != unit["owner"]:
                raise DiagnosticError(
                    "RECORD_INVALID", "WorkUnit title and owner are immutable after creation."
                )
            task = self._record(unit["task_id"], "task")
            if task["status"] not in ("current", "side"):
                raise DiagnosticError("TASK_NOT_CURRENT", "Only WorkUnits of an active task can change.")
            if unit["revision"] != expected_revision or unit["etag"] != expected_etag:
                raise DiagnosticError("VERSION_CONFLICT", "Read the latest WorkUnit revision and etag first.")
            if status not in WORK_UNIT_TRANSITIONS[unit["status"]]:
                raise DiagnosticError(
                    "WORK_UNIT_STATE_INVALID",
                    f"Cannot move a WorkUnit from {unit['status']} to {status}.",
                )
            timestamp = now()
            updated = {
                **unit, **fields, "status": status, "revision": unit["revision"] + 1,
                "updated_at": timestamp,
            }
            updated["body"] = unit["body"] + (
                f"\n\n### {timestamp} · {status}\n{fields['findings']}\n\n{fields['progress']}"
                f"\n\n{fields['failures']}\n\n{fields['blocker']}\n\n"
                f"{fields['verification']}\n\n{fields['next_step']}\n"
            )
            return [{
                "record": updated, "path": unit["path"], "expected": unit["etag"],
            }], {
                "id": unit_id, "task_id": unit["task_id"], "title": unit["title"],
                "owner": unit["owner"], "status": status, "revision": updated["revision"],
                "etag": digest(encode_record(updated).encode("utf-8")),
            }

        result = self.vault.commit(operation_id, request, build)
        self._refresh_index([f"work_units/{result['id']}.md"])
        return result

    def task_phase_close(
        self, task_id, expected_revision, expected_etag, title, summary, next_step,
        operation_id, findings="", verification="", abandon_work_units=False,
    ):
        if type(expected_revision) is not int or expected_revision < 1:
            raise DiagnosticError("RECORD_INVALID", "expected_revision must be a positive integer.")
        text(expected_etag, "expected_etag", 64)
        title = text(title, "title", 200)
        summary = text(summary, "summary")
        next_step = text(next_step, "next_step")
        findings = optional_text(findings, "findings")
        verification = optional_text(verification, "verification")
        if type(abandon_work_units) is not bool:
            raise DiagnosticError("RECORD_INVALID", "abandon_work_units must be boolean.")
        request = dict(
            action="task_phase_close", task_id=task_id, expected_revision=expected_revision,
            expected_etag=expected_etag, title=title, summary=summary, next_step=next_step,
            findings=findings, verification=verification, abandon_work_units=abandon_work_units,
        )
        abandoned = []

        def build():
            task = self._record(task_id, "task")
            if task["status"] not in ("current", "side"):
                raise DiagnosticError("TASK_NOT_CURRENT", "Only an active task can close a phase.")
            self._require_execution_claim(task_id)
            if task["revision"] != expected_revision or task["etag"] != expected_etag:
                raise DiagnosticError("VERSION_CONFLICT", "Read the latest task revision and etag first.")
            units = self._work_unit_items(task_id)
            open_units = [unit for unit in units if unit["status"] in WORK_UNIT_OPEN_STATUSES]
            if open_units and not abandon_work_units:
                raise DiagnosticError(
                    "WORK_UNITS_ACTIVE",
                    "Resolve WorkUnits or pass abandon_work_units=true before closing the phase.",
                )
            timestamp = now()
            phase_id = "phase_" + uuid4().hex
            stored_count = task.get("phase_count")
            sequence = (
                stored_count + 1
                if type(stored_count) is int and stored_count >= 0
                else max(
                    (phase.get("sequence", 0) for phase in self._phase_items(task_id)),
                    default=0,
                ) + 1
            )
            body = (
                f"# {title}\n\n## Summary\n{summary}\n\n## Findings\n{findings}"
                f"\n\n## Verification\n{verification}\n\n## Next step\n{next_step}\n"
            )
            phase = {
                "id": phase_id, "type": "phase", "scope": "task",
                "project_id": task["project_id"], "task_id": task_id, "title": title,
                "summary": summary, "findings": findings, "verification": verification,
                "next_step": next_step, "sequence": sequence, "status": "completed",
                "consolidation_status": "pending", "body": body, "revision": 1,
                "created_at": timestamp, "updated_at": timestamp,
            }
            updated_task = {
                **task, "phase_count": sequence, "current_phase": title,
                "findings": findings, "verification": verification, "next_step": next_step,
                "revision": task["revision"] + 1, "updated_at": timestamp,
            }
            entries = [
                {"record": phase, "path": f"phases/{phase_id}.md", "expected": None},
                {"record": updated_task, "path": task["path"], "expected": task["etag"]},
            ]
            abandoned.clear()
            for unit in open_units:
                cancelled = {
                    **unit, "status": "cancelled", "blocker": "",
                    "revision": unit["revision"] + 1, "updated_at": timestamp,
                }
                cancelled["body"] = unit["body"] + (
                    f"\n\n## Cancelled at phase boundary\n{summary}\n"
                )
                entries.append({"record": cancelled, "path": unit["path"], "expected": unit["etag"]})
                abandoned.append(unit["id"])
            response = {
                "phase_id": phase_id, "task_id": task_id, "phase_revision": 1,
                "phase_etag": digest(encode_record(phase).encode("utf-8")),
                "task_revision": updated_task["revision"],
                "task_etag": digest(encode_record(updated_task).encode("utf-8")),
                "abandoned_work_units": list(abandoned),
            }
            return entries, response

        result = self.vault.commit(operation_id, request, build)
        self._refresh_all_index()
        return result
