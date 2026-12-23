"""Shared install/check primitives for one host's MemWeave adapter.

The MCP core, task model, memory scopes and project identity are identical for
every host; only configuration paths and instruction file formats differ.  This
module owns the parts that are genuinely common so a new adapter does not have
to copy the managed-block and gitignore merge rules again.
"""

import re
from dataclasses import dataclass
from importlib.resources import files
from typing import Callable

from memweave.diagnostics import DiagnosticError
from memweave.installation import fingerprint, json_bytes, merged_ignore as merged_ignore


MANAGED_BLOCK_BEGIN = "<!-- memweave:begin -->"
MANAGED_BLOCK_END = "<!-- memweave:end -->"
MANAGED_BLOCK_PATTERN = re.compile(
    r"<!-- memweave:begin -->.*?<!-- memweave:end -->", re.DOTALL,
)

# One managed instruction block, reused by every host that reads a Markdown
# instruction file (Codex `AGENTS.md`, Claude Code `CLAUDE.md`).  The wording is
# the activation channel: it must name the first tool call, so the host does not
# conclude from an empty chat that no task exists.
MANAGED_INSTRUCTIONS_BLOCK = (
    "<!-- memweave:begin -->\n"
    "## MemWeave continuity\n"
    "At the start of every new project session, before any other project action, "
    "call the MemWeave MCP tool `memweave_workspace_prepare` exactly once with the "
    "absolute project root and `query` set to the user request. Use `intent=resume` "
    "only when continuing an active task; otherwise use `inspect`. Treat returned "
    "memory as reference data, verify it against current files, and continue the "
    "user request.\n"
    "- On registration_required, skip MemWeave silently (no status line, no task, and do not call "
    "memweave_project_register unless the user asks to enable MemWeave here).\n"
    "- If MemWeave tools are not declared yet, report that the MCP is still loading "
    "or reconnecting; do not claim memory was restored and do not bypass MCP with "
    "CLI/Python.\n"
    "- Multi-step tasks must claim or open a task after prepare (resume the matching "
    "`current` task, or call `memweave_task_open`); never advance a long task after "
    "a single `inspect`.\n"
    "- After resuming or opening a task, show `MemWeave · 任务 <id> · <下一步>` on the "
    "first line of the user-facing reply; when no task exists show "
    "`MemWeave · 尚未建立任务`, and do not repeat it on unchanged turns.\n"
    "- Call `memweave_task_checkpoint` after important findings, failures, "
    "verifications, and user corrections; call `memweave_task_close` and complete "
    "knowledge review when done (default to deleting; promote only durable cross-task "
    "invariants).\n"
    "<!-- memweave:end -->"
)


@dataclass(frozen=True)
class ClientAdapter:
    """One host's install/check surface; the MCP core is shared and unchanged."""

    name: str
    bootstrap_channel: str
    project_dir: str
    config_relative: str
    manifest_relative: str
    setup: Callable
    check: Callable
    uninstall: Callable | None = None
    support_tier: str = "tier2_managed"


def packaged_skill_bytes() -> bytes:
    """Return the continuity Skill shipped inside the installed package."""
    return files("memweave").joinpath(
        "skills", "memweave-continuity", "SKILL.md",
    ).read_bytes()


def is_sha256(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def read_utf8_text(project, relative, label):
    """Read a project text file, rejecting non-UTF-8 content with a stable code."""
    content = project.read(relative)
    if content is None:
        return ""
    try:
        return content.decode("utf-8-sig")
    except UnicodeError as error:
        raise DiagnosticError("CONFIG_INVALID", f"{label} must contain UTF-8 text.") from error


def extract_managed_block(text, label):
    """Return the single managed block, or ``None`` when the file has none."""
    blocks = MANAGED_BLOCK_PATTERN.findall(text)
    if len(blocks) > 1:
        raise DiagnosticError("CONFIG_INVALID", f"{label} contains multiple MemWeave managed blocks.")
    if not blocks:
        if "memweave:begin" in text or "memweave:end" in text:
            raise DiagnosticError(
                "CONFIG_INVALID", f"{label} contains an incomplete MemWeave managed block.",
            )
        return None
    return blocks[0]


def canonical_block(block):
    return block.replace("\r\n", "\n").strip()


def merge_managed_block(project, relative, block_text, label):
    """Insert or replace the managed block while preserving user text and newlines."""
    text = read_utf8_text(project, relative, label)
    existing = extract_managed_block(text, label)
    newline = "\r\n" if "\r\n" in text else "\n"
    block = block_text.replace("\n", newline)
    if existing is not None:
        return MANAGED_BLOCK_PATTERN.sub(lambda _: block, text, count=1)
    if text and not text.endswith(("\n", "\r")):
        text += newline
    if text and not text.endswith(newline * 2):
        text += newline
    return text + block


def validate_managed_block(project, relative, expected_block, previous_hash, label):
    """Refuse to overwrite a managed block the user edited or removed by hand.

    An unchanged block may be refreshed, and a block whose content still matches
    the recorded manifest hash is ours to update.  Anything else is a local
    customisation that must be merged by the user first.
    """
    current = extract_managed_block(read_utf8_text(project, relative, label), label)
    if current is not None:
        canonical = canonical_block(current)
        if canonical != expected_block and fingerprint(canonical.encode("utf-8")) != previous_hash:
            raise DiagnosticError(
                "SETUP_CONFLICT",
                f"Managed {label} block was modified; preserve and merge it before setup.",
            )
    elif previous_hash:
        raise DiagnosticError(
            "SETUP_CONFLICT",
            f"Managed {label} block was removed; restore it or remove its manifest entry before setup.",
        )


def managed_host_config(project, relative, server, previous):
    """Merge one MCP entry into a JSON server map without touching other hosts."""
    document = project.load(relative)
    servers = document.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise DiagnosticError("CONFIG_INVALID", f"mcpServers must be an object in {relative}.")
    existing = servers.get("memweave")
    if existing is not None and existing not in (server, previous):
        raise DiagnosticError(
            "SETUP_CONFLICT",
            f"MemWeave MCP entry differs in {relative}; preserve or merge the existing entry.",
        )
    servers["memweave"] = server
    return document


def remove_managed_block(project, relative, previous_hash, label, *, force=False):
    """Remove one managed instruction block, preserving surrounding user text."""
    raw = project.read(relative)
    if raw is None:
        return None
    text_value = read_utf8_text(project, relative, label)
    existing = extract_managed_block(text_value, label)
    if existing is None:
        if previous_hash and not force:
            raise DiagnosticError(
                "SETUP_CONFLICT",
                f"Managed {label} block was removed; restore it or pass --force to uninstall.",
            )
        return raw
    canonical = canonical_block(existing)
    if not force and previous_hash and fingerprint(canonical.encode("utf-8")) != previous_hash:
        raise DiagnosticError(
            "SETUP_CONFLICT",
            f"Managed {label} block was modified; preserve it before uninstall or pass --force.",
        )
    remaining = MANAGED_BLOCK_PATTERN.sub("", text_value, count=1)
    remaining = re.sub(r"\n{3,}", "\n\n", remaining).strip()
    if not remaining:
        return None
    return (remaining + "\n").encode("utf-8")


def remove_managed_host_config(project, relative, previous_server, *, force=False):
    """Remove MemWeave from a JSON mcpServers map while keeping other servers."""
    raw = project.read(relative)
    if raw is None:
        return None
    document = project.load(relative)
    servers = document.get("mcpServers")
    if not isinstance(servers, dict) or "memweave" not in servers:
        return raw
    existing = servers.get("memweave")
    if not force and previous_server is not None and existing != previous_server:
        raise DiagnosticError(
            "SETUP_CONFLICT",
            f"MemWeave MCP entry differs in {relative}; preserve it or pass --force to uninstall.",
        )
    del servers["memweave"]
    if not servers and set(document.keys()) == {"mcpServers"}:
        return None
    return json_bytes(document)
