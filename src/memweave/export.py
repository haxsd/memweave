"""Portable, read-only export of MemWeave canonical Markdown records."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from memweave import __version__
from memweave.diagnostics import DiagnosticError, Diagnostics
from memweave.storage import RECORD_DIRECTORIES, Vault


def _record_files(home: Path) -> list[Path]:
    """Return regular Markdown files in the known canonical record directories."""
    files = []
    for directory in RECORD_DIRECTORIES:
        root = home / directory
        if not root.is_dir():
            continue
        for target in sorted(root.glob("*.md")):
            # Symlinked records are not valid canonical writes; export must not
            # follow them outside the memory home.
            if target.is_file() and not target.is_symlink() and not target.is_junction():
                files.append(target)
    return files


def export_home(home: Path, output: Path, *, force: bool = False) -> dict:
    """Write canonical Markdown plus a checksum manifest to one ZIP file.

    The export deliberately excludes the derived SQLite index, runtime locks,
    backup directories and logs.  Those are rebuildable or operational data;
    the Markdown records and a small manifest are enough to restore the
    user-visible state or move it to another machine.
    """
    home = Path(home).expanduser().resolve()
    output = Path(output).expanduser().resolve()
    if output.exists() and not force:
        raise DiagnosticError("RECORD_INVALID", "Export target exists; pass --force to replace it.")
    if output == home or output.is_relative_to(home / "index"):
        raise DiagnosticError("RECORD_INVALID", "Export target must be outside the derived index.")
    if not Diagnostics(home).status()["data"]["initialized"]:
        raise DiagnosticError("NOT_INITIALIZED", "Initialize the memory home before exporting.")

    vault = Vault(home)
    records = []
    payloads = []
    for target in _record_files(home):
        relative = target.relative_to(home).as_posix()
        record = vault.read_path(relative)
        content = target.read_bytes()
        payloads.append((relative, content))
        records.append({
            "path": relative,
            "id": record["id"],
            "type": record["type"],
            "sha256": hashlib.sha256(content).hexdigest(),
        })

    manifest = {
        "format": 1,
        "product": "memweave",
        "version": __version__,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "counts": vault.counts(),
        "records": records,
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".memweave-export-", suffix=".zip", dir=output.parent,
    )
    os.close(descriptor)
    temporary_path = Path(temporary)
    try:
        with zipfile.ZipFile(temporary_path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            )
            for relative, content in payloads:
                archive.writestr(relative, content)
        temporary_path.replace(output)
    finally:
        temporary_path.unlink(missing_ok=True)

    return {
        "output": str(output),
        "records": len(records),
        "bytes": output.stat().st_size,
    }
