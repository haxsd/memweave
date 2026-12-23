"""服务层共用的常量与纯函数。

本模块只包含无状态的常量、校验工具与展示辅助函数，不依赖
:mod:`memweave.services` 或任何具体服务类，因此可以被服务门面、
任务域、知识域与迁移域同时安全导入而不产生循环依赖。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from memweave.diagnostics import (
    CONTEXT_BUDGET_DEFAULT as CONTEXT_BUDGET_DEFAULT,
    CONTEXT_BUDGET_MAX as CONTEXT_BUDGET_MAX,
    DiagnosticError,
    validate_text,
)
from memweave.search_index import script_run_grams, script_runs
from memweave.storage import record_evidence


TASK_OPEN_STATUSES = ("current", "queued", "side")
TASK_STATUS_ALIASES = {"active": "current"}
TASK_HISTORY_STATUSES = (
    "current", "queued", "side", "completed", "cancelled", "pending_review",
    "archived", "open", "history", "all",
)
WORK_UNIT_OPEN_STATUSES = ("pending", "running", "blocked")
WORK_UNIT_TRANSITIONS = {
    "pending": {"running", "cancelled"},
    "running": {"running", "blocked", "completed", "cancelled"},
    "blocked": {"blocked", "running", "completed", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}

# Bounded consolidation package returned by memory_review (read-only, no model call).
CONSOLIDATION_LIMITS = {
    "recent_checkpoints": 10,
    "checkpoint_findings_chars": 500,
    "checkpoint_evidence_items": 5,
    "knowledge_per_status": 50,
    "knowledge_title_chars": 160,
    "knowledge_evidence_items": 3,
    "knowledge_sources": 3,
    "pending_items": 20,
    "duplicate_title_groups": 20,
    "duplicate_title_ids": 10,
    "knowledge_ids_without_evidence": 20,
    "promotion_risk_ids": 20,
    "rewrite_body_chars": 1200,
    "oversized_body_chars": 4000,
    "recent_checkpoint_chars": 16000,
    "active_knowledge_chars": 20000,
    "candidate_knowledge_chars": 20000,
    "pending_chars": 8000,
    "lint_chars": 12000,
}

# Delete-first promotion gate returned with every task/phase review. This is
# guidance for the host model, not an automatic classifier: the model must decide
# whether a candidate is durable project knowledge or just task/version history.
KNOWLEDGE_PROMOTION_GATE = {
    "rule": (
        "Default to deleting. Promote only a durable, cross-task invariant whose loss "
        "would make a future unrelated task materially more likely to fail. Task "
        "history, version snapshots and re-derivable implementation facts never become "
        "long-term knowledge."
    ),
    "default_decision": "delete",
    "burden_of_proof": (
        "The record must earn retention. Rewriting a low-value record is not a reason "
        "to keep it."
    ),
    "write_shape": {
        "rule": (
            "Retention does not preserve the original wording. Rewrite before writing."
        ),
        "template": (
            "One-sentence invariant, then 2-4 bullets for boundary, exception or "
            "failure mode; keep evidence in pointers, not prose."
        ),
        "checks": [
            "Title states the rule, not the task, phase, version or ticket.",
            "First sentence states when the rule applies and what to do.",
            "One topic per record; split or delete multi-topic bundles.",
            "Remove chronology, file/function/test names, command logs, version numbers and hashes.",
            "Keep only boundaries, exceptions and failure modes that change future decisions.",
            "If it defines product behavior, put it in code, tests or product docs, not long-term knowledge.",
            "Attach replayable evidence pointers; prose alone is not evidence.",
            "If it cannot be stated in one sentence plus a few bullets, split or delete it.",
        ],
        "target": (
            "Prefer 600 characters or fewer. Active bodies of 1200 characters or more "
            "are rewrite candidates, not automatically valid knowledge."
        ),
    },
    "layers": {
        "task_history": (
            "What changed in this task, touched files/functions, schema versions, "
            "test names and one-off debugging steps; keep in task/checkpoint."
        ),
        "project_invariant": (
            "A stable rule, constraint, decision or procedure that a future "
            "unrelated task must follow; candidate for project knowledge."
        ),
        "implementation_detail": (
            "Transient names, line numbers, configuration and migration steps; "
            "keep in code/docs, not long-term knowledge."
        ),
        "version_snapshot": (
            "Release tags, package names, hashes, dates, batch parameters and database "
            "schema versions; keep in release notes or task records."
        ),
    },
    "questions": [
        "Would a future, unrelated task change a decision because of this, rather than merely find it interesting?",
        "If deleted, would that task be materially more likely to repeat a bug, data loss, security mistake or wrong architecture choice?",
        "Can it be re-derived in a few minutes from code, tests, git history or docs? If yes, delete it.",
        "Is it a stable invariant rather than this task's progress, implementation locations or a version snapshot?",
    ],
    "do_not_promote": [
        "task closeout summary",
        "task/phase progress or what-changed narrative",
        "multi-topic bundle",
        "one-off fix narrative",
        "function/schema/test names without a durable rule",
        "touched files, line numbers, config values or test counts",
        "release tags, package names, hashes, dates or batch parameters",
        "one-off smoke/debug steps, temporary ports or local paths",
        "restating current code or docs behavior that can be read directly",
        "product behavior or spec that belongs in code, tests or product docs",
        "generic best practice that any competent developer already applies",
        "unverified inference",
    ],
    "keep_only_if": [
        "non-obvious invariant that prevents data loss, security/privacy harm or repeated debugging",
        "current architecture decision with rationale and rejected alternatives",
        "external platform or API constraint that is expensive to rediscover",
        "project-specific trap with a symptom and a rule",
        "explicit enduring user preference in user scope",
    ],
    "zero_knowledge_ok": True,
    "target": (
        "0 records is the default; at most 3 small, focused records only when every "
        "question passes and the result has been rewritten into the required shape."
    ),
}

KNOWLEDGE_REVIEW_FLOW = {
    "owner": (
        "Host Agent reviews; MemWeave prepares evidence and lint only; the user is "
        "the final auditor."
    ),
    "triggers": [
        "task_close",
        "task_phase_close",
        "workspace_prepare reports pending consolidation",
        "candidate backlog",
        "next session start",
        "explicit user request",
    ],
    "criteria": (
        "Delete-first. Apply promotion_gate; if retention is uncertain or the record "
        "can be re-derived, delete it. If retained, rewrite it into one focused "
        "invariant before writing. 0 records is the default successful outcome."
    ),
    "rewrite": (
        "Retention does not preserve the original wording. Rewrite valuable but poorly "
        "written records into one-sentence invariants with boundaries and evidence; "
        "never copy task chronology into knowledge."
    ),
    "retention_bias": (
        "Do not improve or compress a low-value record to keep it. Wording changes do "
        "not create durable value."
    ),
    "outcome": (
        "memory_review_complete records the review; reviewed candidates activate "
        "atomically and enter default recall. An explicit empty review is a complete "
        "outcome, not a failure."
    ),
    "debt": (
        "pending_consolidation is review debt: resolve it or explicitly defer it "
        "before opening a new main task."
    ),
    "user_scope": (
        "User-scope knowledge requires an explicit user source and should be "
        "confirmed by the user; never infer it from project facts."
    ),
    "existing_audit": (
        "Re-audit active knowledge with the same gate. Migration-activated records are "
        "untrusted until their evidence and current applicability are verified. Rewrite "
        "valuable but poorly shaped records; do not keep them verbatim."
    ),
}

KNOWLEDGE_LOOP_LIMITS = {
    "detail_items": 20,
    "active_scan": 120,
    "recent_injections": 10,
}

BLOCKING_SOURCE_RISKS = frozenset({
    "invalid_source",
    "missing_task_source",
    "missing_file_source",
    "no_evidence",
    "migration_unverified",
})
ADVISORY_SOURCE_RISKS = frozenset({
    "source_hash_changed",
    "single_source",
})

# One-line knowledge navigation map derived on demand from Markdown; never authoritative.
KNOWLEDGE_INDEX_LIMITS = {
    "active_rows": 120,
    "candidate_rows": 60,
    "retired_ids": 20,
    "line_chars": 240,
    "active_chars": 25000,
    "candidate_chars": 12000,
    "title_chars": 60,
    "summary_chars": 50,
}

MAX_KNOWLEDGE_SOURCE_BYTES = 1024 * 1024


def text(value, field, limit=12000):
    validate_text(value, field, limit)
    return value.strip()


def optional_text(value, field, limit=12000):
    if not isinstance(value, str) or len(value) > limit:
        raise DiagnosticError("RECORD_INVALID", f"{field} must be text of at most {limit} characters.")
    return value.strip()


def _task_timestamp():
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M")


def task_order(task):
    rank = {"current": 0, "queued": 1, "side": 2, "completed": 3, "cancelled": 4}
    position = task.get("queue_position")
    if type(position) is not int or position < 0:
        position = 1_000_000
    return rank.get(task["status"], 9), position, task.get("created_at", ""), task["id"]


def task_lifecycle_status(task):
    status = TASK_STATUS_ALIASES.get(task.get("status"), task.get("status"))
    if task.get("archived_at") or status == "cancelled":
        return "archived"
    if status == "completed" and task.get("consolidation_status", "pending") == "reviewed":
        return "archived"
    if status == "completed":
        return "pending_review"
    return status


def task_matches_status(task, status):
    lifecycle = task_lifecycle_status(task)
    if status in (None, "open"):
        return lifecycle in ("current", "queued", "side", "pending_review")
    if status == "history":
        return lifecycle == "archived"
    if status == "all":
        return True
    if status == "archived":
        return lifecycle == "archived"
    if status == "pending_review":
        return lifecycle == "pending_review"
    return task.get("status") == status


def task_summary(task):
    keys = (
        "id", "title", "status", "revision", "queue_position", "goal", "next_step",
        "findings", "progress", "failures", "verification", "consolidation_status",
        "consolidation_summary", "archived_at", "created_at", "updated_at",
        "task_kind", "parent_task_id",
    )
    summary = {key: task.get(key) for key in keys if key in task}
    summary["lifecycle"] = task_lifecycle_status(task)
    return summary


def _bounded_text(value, limit):
    text_value = "" if value is None else str(value)
    return text_value if len(text_value) <= limit else text_value[:limit]


def _bounded_json_entries(entries, limit, budget):
    """Keep at most ``limit`` entries while staying within an approximate JSON budget."""
    selected = []
    used = 0
    for entry in entries[:limit]:
        cost = len(json.dumps(entry, ensure_ascii=False))
        if selected and used + cost > budget:
            break
        selected.append(entry)
        used += cost
    return selected


def _compact_evidence(evidence, item_limit, reference_limit, summary_limit):
    items = []
    for item in list(evidence)[:item_limit]:
        if not isinstance(item, dict):
            continue
        entry = {
            "kind": item.get("kind"),
            "reference": _bounded_text(item.get("reference"), reference_limit),
        }
        for field, limit in (("hash", 128), ("observed_at", 64), ("summary", summary_limit)):
            value = item.get(field)
            if isinstance(value, str) and value:
                entry[field] = _bounded_text(value, limit)
        items.append(entry)
    return items


def _normalized_title(title):
    return " ".join(str(title or "").casefold().split())


def _evidence_markdown(evidence):
    if not evidence:
        return "(none recorded)"
    lines = []
    for item in evidence:
        parts = [str(item.get("kind", "host")), str(item.get("reference", ""))]
        for field in ("hash", "observed_at", "summary"):
            value = item.get(field)
            if value:
                parts.append(f"{field}={value}")
        lines.append("- " + " | ".join(part.replace("\n", " ") for part in parts))
    return "\n".join(lines)


def _single_line(value, limit):
    """Collapse whitespace and bound one index column to ``limit`` characters."""
    compact = " ".join(("" if value is None else str(value)).split())
    return compact if len(compact) <= limit else compact[:limit]


def _retrieval_cue_value(line):
    stripped = line.strip()
    prefix = "retrieval cues"
    if not stripped.casefold().startswith(prefix):
        return None
    remainder = stripped[len(prefix):].lstrip(" *")
    if remainder[:1] in (":", "："):
        remainder = remainder[1:]
    return remainder.strip()


def _script_query_grams(text):
    """Return the same unigram/bigram units used by the script search column."""
    grams = set()
    for run in script_runs(text):
        grams.update(script_run_grams(run))
    return grams


def _script_query_minimum(query_grams):
    """Require more overlap as a query gets longer, without exact-phrase coupling."""
    if len(query_grams) <= 3:
        return 1
    if len(query_grams) <= 7:
        return 2
    return 3


def _knowledge_summary(body):
    """Pick one bounded applicability sentence from a knowledge body.

    Prefer the first non-heading Markdown line (the applicability statement) and fall
    back to an explicit ``Retrieval cues:`` line when the body has no content line.
    """
    cues = ""
    for line in str(body or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cue = _retrieval_cue_value(stripped)
        if cue is not None:
            if cue and not cues:
                cues = cue
            continue
        return stripped
    return cues


def _age_days(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return round(
        max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds() / 86400), 1
    )


def _file_source_exists(root, reference):
    if not isinstance(root, str) or not root or not isinstance(reference, str):
        return None
    try:
        cleaned = re.sub(r":\d+(?:-\d+)?$", "", reference.strip())
        path = Path(cleaned)
        if not path.is_absolute():
            path = Path(root) / path
        return path.resolve().is_file()
    except (OSError, ValueError):
        return False


def _file_source_digest(root, reference):
    """Return the SHA-256 of a project file source, or None when it is not readable safely."""
    if not isinstance(root, str) or not root or not isinstance(reference, str):
        return None
    try:
        cleaned = re.sub(r":\d+(?:-\d+)?$", "", reference.strip())
        base = Path(root).expanduser().resolve()
        path = Path(cleaned)
        resolved = path.resolve() if path.is_absolute() else (base / path).resolve()
        if not resolved.is_relative_to(base) or not resolved.is_file():
            return None
        if resolved.stat().st_size > MAX_KNOWLEDGE_SOURCE_BYTES:
            return None
        return hashlib.sha256(resolved.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def _file_source_hash_changed(root, source):
    """True only when the record carries a baseline hash and the source content differs."""
    expected = source.get("hash")
    if not isinstance(expected, str) or not expected:
        return False
    actual = _file_source_digest(root, source.get("reference"))
    if actual is None:
        return False
    return actual != expected


def _knowledge_source_risks(memory, project_root, task_ids):
    risks = set()
    sources = memory.get("sources") or []
    for source in sources:
        if not isinstance(source, dict):
            risks.add("invalid_source")
            continue
        source_type = source.get("type")
        reference = source.get("reference")
        if source_type == "task" and reference not in task_ids:
            risks.add("missing_task_source")
        elif source_type == "file":
            exists = _file_source_exists(project_root, reference)
            if exists is False:
                risks.add("missing_file_source")
            elif _file_source_hash_changed(project_root, source):
                risks.add("source_hash_changed")
    evidence = record_evidence(memory)
    if not evidence:
        risks.add("no_evidence")
    if len(sources) == 1:
        risks.add("single_source")
    if memory.get("activation_source") == "reviewed_migration" and not evidence:
        risks.add("migration_unverified")
    return sorted(risks)


def _readiness(prepared):
    """Summarize whether the prepared workspace can be resumed without open gaps."""
    if prepared.get("project") is None or prepared.get("state") == "registration_required":
        return {"state": "unregistered", "reasons": ["project_not_registered"]}
    if prepared.get("state") == "task_claimed":
        return {"state": "needs_attention", "reasons": ["task_claimed_elsewhere"]}
    tasks = prepared.get("tasks") or []
    current = next((item for item in tasks if item.get("status") == "current"), None)
    if current is None:
        reasons = ["no_active_task"] if not tasks else ["no_current_task"]
        if prepared.get("pending_consolidation"):
            reasons.append("pending_consolidation")
        return {"state": "no_task", "reasons": reasons}
    reasons = []
    if not str(current.get("next_step") or "").strip():
        reasons.append("next_step_missing")
    if prepared.get("work_units"):
        reasons.append("open_work_units")
    if prepared.get("pending_consolidation"):
        reasons.append("pending_consolidation")
    return {"state": "needs_attention" if reasons else "ready", "reasons": reasons}


_TASK_LOG_MARKERS = (
    "已实现",
    "已新增",
    "已完成",
    "已修复",
    "已发布",
    "已提交",
    "测试通过",
    "unittest",
    "compileall",
    "node --check",
    "ruff",
    "本机生产库",
    "临时目录",
    "冒烟",
    "版本为",
    "阶段 ",
    "schema v",
    "迁移到",
    "发布资产",
    "安装包",
    "哈希",
    "重试次数",
    "批次",
    "当日",
)
_VERSION_RE = re.compile(r"\bv\d+\.\d+(?:\.\d+)?\b", re.IGNORECASE)
_REWRITE_TITLE_MARKERS = (
    "phase ",
    "阶段 ",
    "实现规则",
    "验证要点",
    "实施记录",
    "收尾",
    "v0.",
    "v1.",
    "v2.",
)


def _knowledge_promotion_shape(title, body):
    """Return cheap advisory signals for task-log and release-snapshot shapes."""
    text_value = f"{title or ''}\n{body or ''}"
    folded = text_value.casefold()
    task_signals = {
        marker for marker in _TASK_LOG_MARKERS if marker.casefold() in folded
    }
    version_snapshot = bool(
        "发布资产" in text_value
        or ("安装包" in text_value and ("发布" in text_value or "release" in folded))
        or (
            "sha256" in folded
            and ("发布资产" in text_value or "release" in folded or "安装包" in text_value)
        )
        or (
            _VERSION_RE.search(text_value)
            and ("发布" in text_value or "release" in folded)
        )
    )
    return len(task_signals) >= 3, version_snapshot


def _knowledge_needs_rewrite(title, body, threshold):
    """Flag valuable-looking records whose shape is too long or task-centric."""
    if len(body or "") >= threshold:
        return True
    folded = (title or "").casefold()
    return any(marker.casefold() in folded for marker in _REWRITE_TITLE_MARKERS)


def _relative_age(value):
    """Render an ISO timestamp as a compact age such as ``4d``, ``3h`` or ``12m``."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        delta = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
    except ValueError:
        return ""
    if delta < 3600:
        return f"{delta // 60}m"
    if delta < 86400:
        return f"{delta // 3600}h"
    return f"{delta // 86400}d"


def _knowledge_index_line(record, limits):
    """Render one knowledge record as a compact navigation line.

    Default ``active``/``project`` values are omitted, evidence uses ``ev=`` and
    the update time becomes a relative age, so the same character budget carries
    more semantic text. The full id stays readable for ``memory_read``.
    """
    identifier = _single_line(record.get("id"), 100)
    kind = _single_line(record.get("kind") or "unknown", 24)
    status = _single_line(record.get("status") or "unknown", 16)
    scope = _single_line(record.get("scope") or "unknown", 16)
    evidence_count = len(record_evidence(record))
    age = _relative_age(record.get("updated_at"))

    label = kind
    tags = [value for value in (status, scope) if value not in ("active", "project")]
    if tags:
        label = "/".join(tags) + " " + kind

    def render(name, title, summary):
        return f"{name} | {label} | {title} | {summary} | ev={evidence_count} | {age or '-'}"

    fixed = len(render("", "", ""))
    middle_budget = max(0, limits["line_chars"] - fixed - len(identifier))
    title = _single_line(record.get("title"), min(limits["title_chars"], middle_budget))
    title = title.replace(" | ", " / ")
    summary_budget = min(limits["summary_chars"], max(0, middle_budget - len(title)))
    summary = _single_line(_knowledge_summary(record.get("body")), summary_budget)
    summary = summary.replace(" | ", " / ")
    line = render(identifier, title, summary)
    if len(line) > limits["line_chars"]:
        name_budget = max(1, limits["line_chars"] - fixed)
        line = render(identifier[:name_budget], "", "")
    return line[: limits["line_chars"]]


def _knowledge_index_section(records, row_limit, char_limit, limits, key, reverse=False):
    """Select ordered index lines within row and total-character budgets."""
    ordered = sorted(records, key=key, reverse=reverse)
    lines = []
    chars = 0
    reasons = []
    for record in ordered:
        if len(lines) >= row_limit:
            reasons.append("rows")
            break
        line = _knowledge_index_line(record, limits)
        if lines and chars + len(line) > char_limit:
            reasons.append("chars")
            break
        lines.append(line)
        chars += len(line)
    return {
        "items": lines,
        "total": len(ordered),
        "returned": len(lines),
        "limit": row_limit,
        "chars": chars,
        "char_limit": char_limit,
        "truncated": len(ordered) > len(lines),
        "truncation_reasons": reasons,
    }
