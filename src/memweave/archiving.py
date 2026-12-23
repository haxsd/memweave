"""Preview-first archival of old closed tasks and their task-scoped history.

Canonical Markdown stays authoritative: archival always previews by default and,
when applied, writes and verifies a complete ZIP backup before deleting only
archived tasks and their checkpoints, phases and work units under the vault
write lock.  Active tasks, pending reviews, projects, knowledge and
architecture records are never selected.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from memweave import __version__
from memweave.diagnostics import DiagnosticError, Diagnostics
from memweave.search_index import SearchIndex
from memweave.service_helpers import task_lifecycle_status
from memweave.storage import Vault


def _parse_timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def archive_history(
    home: Path,
    *,
    older_than_days: int,
    output: Path | None = None,
    apply: bool = False,
    force: bool = False,
) -> dict:
    if type(older_than_days) is not int or older_than_days < 0:
        raise DiagnosticError("RECORD_INVALID", "older_than_days must be a non-negative integer.")
    home = Path(home).expanduser().resolve()
    if not Diagnostics(home).status()["data"]["initialized"]:
        raise DiagnosticError("NOT_INITIALIZED", "Initialize the memory home before archiving.")
    output_path = None
    if output is not None:
        output_path = Path(output).expanduser().resolve()
        if output_path == home or output_path.is_relative_to(home):
            raise DiagnosticError("RECORD_INVALID", "Archive output must be outside the memory home.")
    if apply:
        if output_path is None:
            raise DiagnosticError(
                "RECORD_INVALID",
                "archive --apply requires --output <zip> so a backup is written before deleting records.",
            )
        if output_path.exists() and not force:
            raise DiagnosticError("RECORD_INVALID", "Archive target exists; pass --force to replace it.")

    vault = Vault(home)
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    candidates = []
    for task in vault.list_record_metadata("task"):
        if task_lifecycle_status(task) != "archived":
            continue
        timestamp = _parse_timestamp(task.get("archived_at") or task.get("updated_at"))
        if timestamp is not None and timestamp <= cutoff:
            candidates.append(task)
    task_ids = {task["id"] for task in candidates}

    def scoped(record_type):
        if not task_ids:
            return []
        return [
            item for item in vault.list_record_metadata(record_type)
            if item.get("task_id") in task_ids
        ]

    checkpoints = scoped("checkpoint")
    phases = scoped("phase")
    work_units = scoped("work_unit")
    selected = [*candidates, *checkpoints, *phases, *work_units]

    items = []
    payloads = []
    for meta in selected:
        relative = meta["path"]
        target = home / relative
        if not target.is_file() or target.is_symlink() or target.is_junction():
            continue
        content = target.read_bytes()
        record = vault.read_path(relative)
        payloads.append((relative, content))
        items.append({
            "path": relative,
            "id": record["id"],
            "type": record["type"],
            "sha256": hashlib.sha256(content).hexdigest(),
        })

    total_bytes = sum(len(content) for _, content in payloads)
    sample_ids = [task["id"] for task in candidates[:50]]
    result = {
        "dry_run": not apply,
        "applied": False,
        "home": str(home),
        "older_than_days": older_than_days,
        "cutoff": cutoff.isoformat(),
        "tasks": len(candidates),
        "checkpoints": len(checkpoints),
        "phases": len(phases),
        "work_units": len(work_units),
        "total_records": len(items),
        "total_bytes": total_bytes,
        "task_ids": sample_ids,
        "tasks_truncated": len(candidates) > len(sample_ids),
        "output": str(output_path) if output_path is not None else None,
    }
    if not apply or not items:
        return result

    manifest = {
        "format": 1,
        "product": "memweave",
        "version": __version__,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "archive_kind": "history",
        "older_than_days": older_than_days,
        "cutoff": cutoff.isoformat(),
        "counts": vault.counts(),
        "records": items,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".memweave-archive-", suffix=".zip", dir=output_path.parent,
    )
    os.close(descriptor)
    temporary_path = Path(temporary)
    try:
        with zipfile.ZipFile(temporary_path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
            for relative, content in payloads:
                archive.writestr(relative, content)
        with zipfile.ZipFile(temporary_path, "r") as check_archive:
            bad = check_archive.testzip()
            if bad is not None:
                raise DiagnosticError("STORAGE_ERROR", f"Archive verification failed for {bad}.")
        temporary_path.replace(output_path)
    finally:
        temporary_path.unlink(missing_ok=True)

    operation_id = f"archive-{uuid4().hex[:12]}"
    request = {
        "action": "archive_history",
        "older_than_days": older_than_days,
        "records": [item["id"] for item in items],
    }

    def build():
        entries = [
            {
                "path": item["path"],
                "id": item["id"],
                "record": None,
                "expected": item["sha256"],
            }
            for item in items
        ]
        return entries, {"deleted": len(entries)}

    committed = vault.commit(operation_id, request, build)
    search_index = SearchIndex(home)
    if search_index.db_path.is_file():
        try:
            search_index.start()
        finally:
            search_index.close()
    result.update({
        "applied": True,
        "deleted_records": committed["deleted"],
        "output_bytes": output_path.stat().st_size,
        "remaining_counts": vault.counts(),
    })
    return result
