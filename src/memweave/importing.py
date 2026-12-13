"""Validated import of a MemWeave export archive back into a memory home.

``export_home`` writes canonical Markdown plus a checksum manifest.  This module
is its counterpart: it verifies the manifest, every record's SHA256 and the
record's own frontmatter identity *before* touching the memory home, then writes
only the records that are missing or explicitly allowed to replace an existing
record.  Derived state (the SQLite search index) is rebuilt after the import so
a restored home is immediately searchable.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from memweave.diagnostics import DiagnosticError, Diagnostics
from memweave.storage import (
    MAX_RECORD_BYTES,
    RECORD_DIRECTORIES,
    Vault,
    decode_record,
)


MANIFEST_NAME = "manifest.json"
MANIFEST_MAX_BYTES = 4 * 1024 * 1024
STRATEGIES = ("fail", "skip", "overwrite")


def _invalid(message: str) -> DiagnosticError:
    return DiagnosticError("RECORD_INVALID", message)


def _read_manifest(archive: zipfile.ZipFile) -> dict:
    """Return the validated manifest; the archive is untrusted input."""
    try:
        info = archive.getinfo(MANIFEST_NAME)
    except KeyError as error:
        raise _invalid("Archive has no manifest.json.") from error
    if info.file_size > MANIFEST_MAX_BYTES:
        raise _invalid("Archive manifest exceeds the size limit.")
    try:
        manifest = json.loads(archive.read(info).decode("utf-8"))
    except (KeyError, UnicodeDecodeError, ValueError, RecursionError) as error:
        raise _invalid("Archive manifest is not valid UTF-8 JSON.") from error
    if not isinstance(manifest, dict):
        raise _invalid("Archive manifest must be a JSON object.")
    if manifest.get("format") != 1:
        raise _invalid("Archive manifest format is not supported.")
    if manifest.get("product") != "memweave":
        raise _invalid("Archive was not produced by MemWeave.")
    if not isinstance(manifest.get("records"), list):
        raise _invalid("Archive manifest has no record list.")
    return manifest


def _record_path(value) -> str:
    """Accept only a canonical ``<known directory>/<name>.md`` record path."""
    if not isinstance(value, str) or not value or len(value) > 300:
        raise _invalid("Archive record path must be a bounded string.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or len(path.parts) != 2:
        raise _invalid(f"Archive record path is not a canonical record path: {value!r}")
    directory, filename = path.parts
    if directory not in RECORD_DIRECTORIES:
        raise _invalid(f"Archive record path leaves the record directories: {value!r}")
    if not filename.endswith(".md") or filename.startswith("."):
        raise _invalid(f"Archive record path is not a Markdown record: {value!r}")
    return path.as_posix()


def _verified_records(archive: zipfile.ZipFile, manifest: dict) -> list[tuple[str, bytes, dict]]:
    """Verify every manifest entry and return ``(path, content, record)`` triples.

    Nothing is written before this function returns, so a single corrupted entry
    aborts the whole import instead of leaving a half-restored memory home.
    """
    entries = manifest["records"]
    if len(entries) > 200000:
        raise _invalid("Archive contains too many records.")
    verified = []
    seen_paths = set()
    seen_ids = set()
    available = set(archive.namelist())
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise _invalid(f"Archive record #{index} is not an object.")
        record_id = entry.get("id")
        record_type = entry.get("type")
        checksum = entry.get("sha256")
        if not isinstance(record_id, str) or not record_id:
            raise _invalid(f"Archive record #{index} has no id.")
        if not isinstance(record_type, str) or not record_type:
            raise _invalid(f"Archive record #{index} has no type.")
        if not isinstance(checksum, str) or len(checksum) != 64:
            raise _invalid(f"Archive record #{index} has no SHA256 checksum.")
        relative = _record_path(entry.get("path"))
        if relative in seen_paths:
            raise _invalid(f"Archive repeats the record path {relative!r}.")
        if record_id in seen_ids:
            raise _invalid(f"Archive repeats the record id {record_id!r}.")
        if relative not in available:
            raise _invalid(f"Archive manifest lists a missing member {relative!r}.")
        seen_paths.add(relative)
        seen_ids.add(record_id)
        if archive.getinfo(relative).file_size > MAX_RECORD_BYTES:
            raise _invalid(f"Archive record {relative!r} exceeds the record size limit.")
        content = archive.read(relative)
        if len(content) > MAX_RECORD_BYTES:
            raise _invalid(f"Archive record {relative!r} exceeds the record size limit.")
        if hashlib.sha256(content).hexdigest() != checksum.lower():
            raise _invalid(f"Archive record {relative!r} does not match its checksum.")
        record = decode_record(content)
        if record["id"] != record_id or record["type"] != record_type:
            raise _invalid(f"Archive record {relative!r} identity disagrees with the manifest.")
        verified.append((relative, content, record))
    return verified


def _write_atomic(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".memweave-import-", suffix=".tmp", dir=target.parent,
    )
    os.close(descriptor)
    temporary_path = Path(temporary)
    try:
        temporary_path.write_bytes(content)
        temporary_path.replace(target)
    finally:
        temporary_path.unlink(missing_ok=True)


def _existing_hash(target: Path) -> str | None:
    try:
        if not target.is_file():
            return None
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return None


def _plan_import(
    vault: Vault, verified: list[tuple[str, bytes, dict]], strategy: str,
) -> dict:
    """Classify every verified record against the current memory home.

    Planning is a separate step because the decision must be taken under the
    same write lock that performs it: comparing outside the lock and writing
    inside it would let another writer change a target in between.
    """
    plan = {
        "imported": 0, "overwritten": 0, "skipped": 0, "unchanged": 0,
        "conflicts": [], "pending": [],
    }
    for relative, content, record in verified:
        target = vault.target(relative)
        existing = _existing_hash(target)
        if existing is None:
            plan["imported"] += 1
            plan["pending"].append((relative, content, record["id"]))
        elif existing == hashlib.sha256(content).hexdigest():
            plan["unchanged"] += 1
        elif strategy == "overwrite":
            plan["overwritten"] += 1
            plan["pending"].append((relative, content, record["id"]))
        else:
            plan["conflicts"].append(relative)
            if strategy == "skip":
                plan["skipped"] += 1
    return plan


def _conflict_error(conflicts: list[str]) -> DiagnosticError:
    return DiagnosticError(
        "RECORD_CONFLICT",
        "Memory home already holds different records at: "
        + ", ".join(conflicts[:5])
        + (" (and more)." if len(conflicts) > 5 else ".")
        + " Nothing was imported; choose --strategy skip or overwrite.",
    )


def import_home(
    home: Path,
    archive_path: Path,
    *,
    strategy: str = "fail",
    dry_run: bool = False,
    rebuild_index: bool = True,
) -> dict:
    """Restore canonical Markdown records from an export archive.

    ``strategy`` decides what happens when the memory home already holds a
    different file at the same record path: ``fail`` writes nothing, ``skip``
    keeps the existing record and ``overwrite`` replaces it.  Identical content
    is always reported as ``unchanged``.  ``dry_run`` validates the archive and
    reports the plan without creating, locking or modifying the memory home.
    """
    if strategy not in STRATEGIES:
        raise _invalid("strategy must be fail, skip or overwrite.")
    home = Path(home).expanduser().resolve()
    archive_path = Path(archive_path).expanduser().resolve()
    if not archive_path.is_file():
        raise _invalid("Import archive does not exist or is not a regular file.")

    try:
        with zipfile.ZipFile(archive_path) as archive:
            manifest = _read_manifest(archive)
            verified = _verified_records(archive, manifest)
    except (zipfile.BadZipFile, OSError) as error:
        raise _invalid("Import archive could not be read as a ZIP file.") from error

    initialized = bool(Diagnostics(home).status()["data"]["initialized"])
    vault = Vault(home)
    if dry_run:
        # A preview must not create, lock or write the memory home.
        plan = _plan_import(vault, verified, strategy)
    else:
        if not initialized:
            vault.initialize()
        with vault.locked():
            vault._recover_locked()
            plan = _plan_import(vault, verified, strategy)
            if plan["conflicts"] and strategy == "fail":
                raise _conflict_error(plan["conflicts"])
            if plan["pending"]:
                tombstones = []
                for relative, content, record_id in plan["pending"]:
                    _write_atomic(vault.target(relative), content)
                    tombstones.append((record_id,))
                with vault.diagnostics._connect(writable=True) as connection:
                    connection.executemany("DELETE FROM tombstones WHERE id = ?", tombstones)
    conflicts = plan["conflicts"]
    would_fail = bool(conflicts) and strategy == "fail"

    rebuilt = False
    if not dry_run and rebuild_index and (plan["pending"] or not initialized):
        from memweave.services import Service

        with Service(home) as service:
            service.rebuild()
        rebuilt = True

    return {
        "home": str(home),
        "input": str(archive_path),
        "strategy": strategy,
        "dry_run": dry_run,
        "initialized": initialized,
        "total": len(verified),
        "imported": plan["imported"],
        "overwritten": plan["overwritten"],
        "skipped": plan["skipped"],
        "unchanged": plan["unchanged"],
        "conflicts": conflicts,
        "would_fail": would_fail,
        "rebuilt": rebuilt,
    }
