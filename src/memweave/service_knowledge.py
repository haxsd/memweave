"""知识域服务：长期记忆读写、检索、索引视图与合并审查。

本模块以 mixin 形式被 :class:`memweave.services.Service` 组合，依赖宿主门面
提供的 ``vault``、``execution``、``index`` 与只读辅助方法（``_record``、
``_project``、``_task_metadata``、``_checkpoint_metadata`` 等）。
"""

from __future__ import annotations

from uuid import uuid4

from memweave.diagnostics import DiagnosticError
from memweave.search_index import generate_permalink
from memweave.service_helpers import (
    BLOCKING_SOURCE_RISKS,
    CONSOLIDATION_LIMITS,
    KNOWLEDGE_INDEX_LIMITS,
    KNOWLEDGE_LOOP_LIMITS,
    KNOWLEDGE_PROMOTION_GATE,
    KNOWLEDGE_REVIEW_FLOW,
    _age_days,
    _bounded_json_entries,
    _bounded_text,
    _compact_evidence,
    _file_source_digest,
    _file_source_hash_changed,
    _knowledge_index_section,
    _knowledge_needs_rewrite,
    _knowledge_promotion_shape,
    _knowledge_source_risks,
    _normalized_title,
    _script_query_grams,
    _script_query_minimum,
    task_lifecycle_status,
    text,
)
from memweave.storage import (
    digest,
    encode_record,
    normalize_evidence,
    now,
    record_evidence,
)


class KnowledgeServiceMixin:
    """知识域方法集合；由服务门面组合，不单独实例化。"""

    @staticmethod
    def _knowledge_counts(memories):
        scopes = ("project", "user")
        by_scope = {scope: 0 for scope in scopes}
        by_status = {status: 0 for status in ("active", "candidate", "retired")}
        by_scope_status = {
            scope: {status: 0 for status in ("active", "candidate", "retired")}
            for scope in scopes
        }
        for memory in memories:
            scope, memory_status = memory.get("scope"), memory.get("status")
            if scope in by_scope:
                by_scope[scope] += 1
            if memory_status in by_status:
                by_status[memory_status] += 1
            if scope in by_scope_status and memory_status in by_scope_status[scope]:
                by_scope_status[scope][memory_status] += 1
        return {
            "total": len(memories),
            "by_scope": by_scope,
            "by_status": by_status,
            "by_scope_status": by_scope_status,
        }

    def _knowledge_observation(self, injected, *, tracking_state="active", injected_count=None):
        """Describe what was injected without claiming the model adopted it."""
        items = list(injected or [])
        count = len(items) if injected_count is None else injected_count
        if tracking_state == "not_started":
            label = "尚未开始注入追踪，采用未观察"
        elif count == 0:
            label = "未注入知识，采用未观察"
        else:
            label = f"已注入 {count} 条，采用未观察"
        return {
            "label": label,
            "adoption_state": "unobserved",
            "injected_count": count,
            "injected": items,
            "note": (
                "只能证明这些知识进入了上下文，不能证明模型采用了它们。"
                "确定性评测 behavioral_reuse 不是线上采用率。"
            ),
        }

    def knowledge_loop_health(
        self, project_id=None, *, memories=None, tasks=None, phases=None, projects=None,
    ):
        """Return bounded, read-only evidence about the long-term memory loop.

        The report separates canonical Markdown state from derived runtime
        telemetry. ``zero_recall`` only means no injection was recorded since
        tracking began; it is not proof that older knowledge was never useful.

        ``status`` already reads the same frontmatter for its aggregate counts.
        Callers may pass those unfiltered lists to avoid scanning the vault
        again; this method applies the project filter itself.
        """
        project = self._project(project_id) if project_id is not None else None
        memories = (
            self.vault.list_record_metadata("memory", project_id=project_id)
            if memories is None else memories
        )
        tasks = (
            self.vault.list_record_metadata("task", project_id=project_id)
            if tasks is None else tasks
        )
        phases = (
            self.vault.list_record_metadata("phase", project_id=project_id)
            if phases is None else phases
        )
        projects = (
            self.vault.list_record_metadata("project")
            if projects is None else projects
        )
        # Task-source validation must see task IDs from every project even when
        # the report itself is scoped to one project.
        task_ids = {item["id"] for item in tasks}
        if project_id is not None:
            memories = [item for item in memories if item.get("project_id") == project_id]
            tasks = [item for item in tasks if item.get("project_id") == project_id]
            phases = [item for item in phases if item.get("project_id") == project_id]
        projects = {item["id"]: item for item in projects}
        injections = self.vault.diagnostics.knowledge_injections(project_id)
        injection_map = {
            item["memory_id"]: item for item in injections.get("items", [])
        }
        memory_by_id = {item["id"]: item for item in memories}

        def detail(record, age_field="created_at"):
            return {
                "id": record["id"],
                "title": record.get("title", ""),
                "age_days": _age_days(record.get(age_field)),
            }

        reviewed_refs = set()
        pending_tasks = []
        for task in tasks:
            if task.get("consolidation_status") == "reviewed":
                reviewed_refs.update(task.get("consolidation_memory_ids") or [])
            if (
                task.get("status") == "completed"
                and task.get("consolidation_status", "pending") == "pending"
            ):
                pending_tasks.append(task)
        pending_phases = [
            phase for phase in phases
            if phase.get("consolidation_status", "pending") == "pending"
        ]
        candidates = [item for item in memories if item.get("status") == "candidate"]
        active = [item for item in memories if item.get("status") == "active"]
        orphan_candidates = [
            item for item in candidates if item["id"] not in reviewed_refs
        ]
        active_without_evidence = [
            item for item in active if not record_evidence(item)
        ]
        migration_activated = [
            item for item in active
            if item.get("activation_source") == "reviewed_migration"
        ]
        migration_unverified = [
            item for item in migration_activated if not record_evidence(item)
        ]
        active_scan_limit = KNOWLEDGE_LOOP_LIMITS["active_scan"]
        scanned_active = active[:active_scan_limit]
        source_risks = []
        for memory in scanned_active:
            root = (projects.get(memory.get("project_id")) or {}).get("root")
            risks = _knowledge_source_risks(memory, root, task_ids)
            if risks:
                item = detail(memory)
                item["risks"] = risks
                source_risks.append(item)
        blocking_source_risks = [
            item for item in source_risks
            if any(risk in BLOCKING_SOURCE_RISKS for risk in item["risks"])
        ]
        advisory_source_risks = [
            item for item in source_risks
            if not any(risk in BLOCKING_SOURCE_RISKS for risk in item["risks"])
        ]
        tracking_since = injections.get("tracking_since")
        tracking_active = bool(tracking_since)
        zero_recall = []
        if tracking_active:
            for memory in active:
                if memory["id"] in injection_map:
                    continue
                item = detail(memory)
                created = memory.get("created_at")
                item["created_before_tracking"] = bool(
                    created and created < tracking_since
                )
                zero_recall.append(item)
        recent_injections = []
        for entry in injections.get("items", [])[:KNOWLEDGE_LOOP_LIMITS["recent_injections"]]:
            memory = memory_by_id.get(entry["memory_id"])
            recent_injections.append({
                "memory_id": entry["memory_id"],
                "title": memory.get("title", "") if memory else "",
                "last_injected_at": entry.get("last_injected_at"),
                "injection_count": entry.get("injection_count"),
                "last_task_id": entry.get("last_task_id"),
                "last_reason": entry.get("last_reason"),
            })
        counts = {
            "knowledge_total": len(memories),
            "active": len(active),
            "candidate": len(candidates),
            "retired": sum(1 for item in memories if item.get("status") == "retired"),
            "pending_review_tasks": len(pending_tasks),
            "pending_review_phases": len(pending_phases),
            "orphan_candidates": len(orphan_candidates),
            "active_without_evidence": len(active_without_evidence),
            "active_migration_activated": len(migration_activated),
            "active_migration_unverified": len(migration_unverified),
            "active_zero_recall": len(zero_recall),
            "active_recall_unobserved": 0 if tracking_active else len(active),
            "active_source_risk": len(source_risks),
            "active_source_risk_blocking": len(blocking_source_risks),
            "active_source_risk_advisory": len(advisory_source_risks),
            "source_risk_scanned": len(scanned_active),
            "source_risk_total": len(active),
            "source_risk_truncated": len(active) > active_scan_limit,
        }
        issues = {}
        for key in (
            "pending_review_tasks", "pending_review_phases", "orphan_candidates",
            "active_migration_unverified", "active_source_risk_blocking",
        ):
            if counts[key]:
                issues[key] = counts[key]
        limit = KNOWLEDGE_LOOP_LIMITS["detail_items"]
        advisory = {
            "source_hash_changed": [
                item for item in advisory_source_risks
                if "source_hash_changed" in item["risks"]
            ][:limit],
            "single_source": [
                item for item in advisory_source_risks
                if "single_source" in item["risks"]
            ][:limit],
            "zero_recall": zero_recall[:limit],
        }
        return {
            "state": "healthy" if not issues else "debt",
            "project_id": project["id"] if project is not None else None,
            "issues": issues,
            "counts": counts,
            "debt": {
                "pending_review_tasks": [
                    detail(item, "updated_at") for item in pending_tasks[:limit]
                ],
                "pending_review_phases": [
                    detail(item, "updated_at") for item in pending_phases[:limit]
                ],
                "orphan_candidates": [
                    detail(item) for item in orphan_candidates[:limit]
                ],
                "migration_unverified": [
                    detail(item) for item in migration_unverified[:limit]
                ],
                "active_without_evidence": [
                    detail(item) for item in active_without_evidence[:limit]
                ],
                "zero_recall": zero_recall[:limit],
                "source_risk": source_risks[:limit],
            },
            "advisory": advisory,
            "injection_tracking": {
                "tracking_since": tracking_since,
                "last_injection_at": injections.get("last_injection_at"),
                "injection_count": injections.get("injection_count", 0),
                "memory_count": injections.get("memory_count", 0),
                "state": "active" if tracking_active else "not_started",
                "truncated": bool(injections.get("truncated")),
            },
            "recent_injections": recent_injections,
            "observation": (
                self._knowledge_observation([], tracking_state="not_started", injected_count=0)
                if not tracking_active else
                self._knowledge_observation(
                    recent_injections,
                    tracking_state="active",
                    injected_count=injections.get("memory_count", 0),
                )
            ),
            "reuse_evidence": {
                "runtime": "not_observed",
                "adoption_state": "unobserved",
                "deterministic_scenario": "behavioral_reuse",
                "boundary": (
                    "Injection and a deterministic policy replay are observed; "
                    "real model adoption is not."
                ),
            },
            "limits": dict(KNOWLEDGE_LOOP_LIMITS),
            "notes": [
                "zero_recall means no injection was recorded since tracking began; "
                "it is withheld as active_recall_unobserved until tracking starts.",
                "Injection proves the knowledge reached context, not that a model used it.",
                "Reuse behavior is covered by the deterministic behavioral_reuse evaluation; "
                "runtime does not yet observe model decisions.",
                "task/file sources are checked locally; URL and host references are not "
                "live-verified.",
            ],
        }

    def _scope(self, scope, project_id):
        if scope not in ("project", "user"):
            raise DiagnosticError(
                "SCOPE_DENIED",
                "Choose project or user scope explicitly; task scope is no longer supported.",
            )
        if scope != "user":
            self._project(project_id)

    def _validate_and_hash_sources(self, sources, scope, project_id):
        if not isinstance(sources, list) or not 1 <= len(sources) <= 20:
            raise DiagnosticError("RECORD_INVALID", "Memory requires 1–20 explicit sources.")
        for source in sources:
            if not isinstance(source, dict) or source.get("type") not in ("user", "file", "task", "host"):
                raise DiagnosticError("RECORD_INVALID", "Sources need type and reference.")
            text(source.get("reference"), "source.reference", 2000)
        if len(str(sources)) > 20000:
            raise DiagnosticError("RECORD_INVALID", "Sources exceed the limit.")
        if scope == "user":
            if not any(source["type"] == "user" for source in sources):
                raise DiagnosticError(
                    "SCOPE_DENIED",
                    "User-scope knowledge requires an explicit user source; use project scope for project facts.",
                )
            return sources
        project_root = self._project(project_id).get("root")
        hashed = []
        for source in sources:
            if source.get("type") == "file":
                value = _file_source_digest(project_root, source.get("reference"))
                if value is not None:
                    source = {**source, "hash": value}
            hashed.append(source)
        return hashed

    def memory_write(self, title, body, sources, operation_id, scope="project", project_id=None,
                     kind="fact", status="candidate", evidence=None,
                     trigger=None, invariant=None, counterexample=None):
        self._scope(scope, project_id)
        title, body = text(title, "title", 200), text(body, "body", 60000)
        if kind not in ("fact", "decision", "preference", "lesson", "constraint", "procedure"):
            raise DiagnosticError("RECORD_INVALID", "Unsupported knowledge kind.")
        if status not in ("active", "candidate"):
            raise DiagnosticError("RECORD_INVALID", "Knowledge status must be active or candidate.")
        normalized_evidence = normalize_evidence(evidence if evidence is not None else [])
        sources = self._validate_and_hash_sources(sources, scope, project_id)
        structured = {}
        for name, value, limit in (
            ("trigger", trigger, 500),
            ("invariant", invariant, 1000),
            ("counterexample", counterexample, 1000),
        ):
            if value is not None:
                structured[name] = text(value, name, limit)
        project_id = None if scope == "user" else project_id
        request = dict(action="memory_write", title=title, body=body, sources=sources, scope=scope,
                       project_id=project_id, kind=kind, status=status,
                       evidence=normalized_evidence)
        return self._create(operation_id, request, "memory", scope, project_id, title, body,
                            sources=sources, kind=kind, confidence="host_reported",
                            evidence=normalized_evidence, record_status=status,
                            **structured)

    def memory_read(self, memory_id):
        record = self._record(memory_id, "memory")
        record["evidence"] = record_evidence(record)
        return record

    def _memory_script_fallback(self, searches, query, status, limit):
        """Rank active memory by script-gram overlap when exact FTS misses.

        The script column stores portable unigrams and adjacent bigrams, but the
        strict query path currently requires a whole run to appear as one ordered
        phrase. Natural questions and long Chinese requests rarely reproduce a
        note's exact run, so the body is never injected even though the title is
        visible in the navigation index. This bounded fallback scans the local
        memory records and requires meaningful overlap rather than one shared
        character.
        """
        query_grams = _script_query_grams(query)
        if not query_grams:
            return []
        minimum = _script_query_minimum(query_grams)
        search_keys = set(searches)
        scored = []
        for record in self.vault.list_records("memory"):
            if record.get("status") != status:
                continue
            key = (record.get("scope"), record.get("project_id"))
            if key not in search_keys:
                continue
            title_grams = _script_query_grams(record.get("title", ""))
            body_grams = _script_query_grams(
                "\n".join(
                    value for value in (
                        record.get("title", ""),
                        record.get("body", ""),
                        record.get("retrieval", ""),
                    ) if value
                )
            )
            shared = query_grams & body_grams
            if len(shared) < minimum:
                continue
            coverage = len(shared) / len(query_grams)
            if len(query_grams) >= 8 and coverage < 0.08:
                continue
            title_shared = len(query_grams & title_grams)
            score = coverage + min(0.20, title_shared * 0.05)
            scored.append((score, record))
        scored.sort(
            key=lambda item: (
                item[0],
                str(item[1].get("updated_at") or ""),
                str(item[1].get("id") or ""),
            ),
            reverse=True,
        )
        items = []
        for score, record in scored[:limit]:
            record = dict(record)
            record["evidence"] = record_evidence(record)
            record["retrieval"] = {
                "permalink": generate_permalink(record["path"]),
                "score": -round(score, 6),
            }
            items.append(record)
        return items

    def memory_search(self, project_id=None, query="", scope="project", limit=20, status="active"):
        self._scope(scope, project_id)
        if status not in ("active", "candidate", "retired"):
            raise DiagnosticError("RECORD_INVALID", "Search status must be active, candidate or retired.")
        if not isinstance(query, str) or len(query) > 1000 or type(limit) is not int or not 1 <= limit <= 100:
            raise DiagnosticError("RECORD_INVALID", "Invalid query or limit (1–100).")
        self._repair_index_if_needed()
        index = self.index
        if index is None:
            raise DiagnosticError(
                "INDEX_UNAVAILABLE",
                "MemWeave search index is not running; start the service before searching.",
            )
        searches = [(scope, None if scope == "user" else project_id)]
        rows = []
        for search_scope, search_project in searches:
            rows.extend(index.search(
                query=query,
                note_type="memory",
                scope=search_scope,
                project_id=search_project,
                status=status,
                limit=limit,
            ))
        merged = []
        seen = set()
        for row in sorted(
            rows,
            key=lambda item: (-float(item.get("score") or 0), item.get("file_path") or ""),
        ):
            path = row.get("file_path")
            if not path or path in seen:
                continue
            seen.add(path)
            merged.append(row)
        items = []
        for row in merged:
            try:
                record = self.vault.read_path(row["file_path"])
            except DiagnosticError as error:
                self._index_error = str(error)
                continue
            if record.get("type") != "memory" or record.get("status") != status:
                continue
            record["evidence"] = record_evidence(record)
            record["retrieval"] = {
                "permalink": row.get("permalink"),
                "score": row.get("score"),
            }
            items.append(record)
            if len(items) >= limit:
                break
        script_fallback = False
        if not items and query.strip():
            items = self._memory_script_fallback(
                searches, query, status, limit,
            )
            script_fallback = bool(items)
        return {
            "items": items,
            "matched": len(items),
            "coverage": {
                "state": "partial",
                "strategy": (
                    "sqlite_fts5+script_gram_fallback"
                    if script_fallback else "sqlite_fts5"
                ),
                "query_limit": limit,
                "record_scope": "all_matching_records",
            },
        }

    def memory_context(self, permalink, depth=1):
        """Return the indexed relation and observation context."""
        permalink = text(permalink, "permalink", 500)
        if type(depth) is not int or not 1 <= depth <= 4:
            raise DiagnosticError("RECORD_INVALID", "depth must be between 1 and 4.")
        self._repair_index_if_needed()
        if self.index is None:
            raise DiagnosticError(
                "INDEX_UNAVAILABLE",
                "MemWeave search index is not running; start the service before reading context.",
            )
        result = self.index.context(permalink, depth=depth)
        related = []
        observations = []
        for item in result.results:
            for row in item.related_results:
                related.append({
                    "type": row.type,
                    "title": row.title,
                    "permalink": row.permalink,
                    "file_path": row.file_path,
                    "depth": row.depth,
                    "relation_type": row.relation_type,
                    "to_name": row.to_name,
                })
            for row in item.observations:
                observations.append({
                    "category": row.category,
                    "content": row.content,
                    "permalink": row.permalink,
                })
        metadata = result.metadata
        return {
            "metadata": {
                "uri": metadata.uri,
                "depth": metadata.depth,
                "primary_count": metadata.primary_count,
                "related_count": metadata.related_count,
                "total_observations": metadata.total_observations,
                "total_relations": metadata.total_relations,
                "has_more": metadata.has_more,
            },
            "related": related,
            "observations": observations,
        }

    def memory_update(self, memory_id, expected_revision, expected_etag, title, body, operation_id,
                      status=None, evidence=None, sources=None):
        changes = dict(title=text(title, "title", 200), body=text(body, "body", 60000),
                       correction_source="explicit_host_or_user_revision")
        if status is not None:
            if status not in ("candidate", "retired"):
                raise DiagnosticError(
                    "RECORD_INVALID",
                    "Use candidate or retired when changing status; activation requires memory_activate.",
                )
            changes["status"] = status
        if evidence is not None:
            changes["evidence"] = normalize_evidence(evidence)
        if sources is not None:
            existing = self._record(memory_id, "memory")
            changes["sources"] = self._validate_and_hash_sources(
                sources, existing.get("scope", "project"), existing.get("project_id"),
            )
        return self._update("memory_update", memory_id, "memory", expected_revision, expected_etag, operation_id, changes)

    def refresh_knowledge_sources(self, project_id=None, *, apply=False):
        """Re-hash file sources for active knowledge whose files changed."""
        if project_id is not None:
            self._project(project_id)
        memories = self.vault.list_record_metadata("memory", project_id=project_id)
        projects = {item["id"]: item for item in self.vault.list_record_metadata("project")}
        task_ids = {item["id"] for item in self.vault.list_record_metadata("task")}
        if project_id is not None:
            memories = [item for item in memories if item.get("project_id") == project_id]
        eligible = []
        for memory in memories:
            if memory.get("status") != "active":
                continue
            root = (projects.get(memory.get("project_id")) or {}).get("root")
            if not root:
                continue
            risks = _knowledge_source_risks(memory, root, task_ids)
            if "source_hash_changed" not in risks or "missing_file_source" in risks:
                continue
            changed_files = [
                source.get("reference")
                for source in (memory.get("sources") or [])
                if isinstance(source, dict)
                and source.get("type") == "file"
                and _file_source_hash_changed(root, source)
            ]
            eligible.append({
                "id": memory["id"],
                "title": memory.get("title", ""),
                "project_id": memory.get("project_id"),
                "changed_files": changed_files,
            })
        if not apply:
            return {
                "dry_run": True,
                "project_id": project_id,
                "eligible_count": len(eligible),
                "refreshed_count": 0,
                "skipped_count": 0,
                "items": eligible,
                "refreshed": [],
                "skipped": [],
            }
        refreshed = []
        skipped = []
        for item in eligible:
            memory_id = item["id"]
            try:
                full = self.vault.read(memory_id)
                sources = full.get("sources") or []
                updated = self.memory_update(
                    memory_id,
                    full["revision"],
                    full["etag"],
                    full["title"],
                    full["body"],
                    operation_id=f"refresh-sources-{memory_id}-{uuid4().hex[:8]}",
                    sources=sources,
                )
                refreshed.append({
                    **item,
                    "revision": updated["revision"],
                    "etag": updated["etag"],
                })
            except DiagnosticError as error:
                skipped.append({**item, "reason": str(error)})
        return {
            "dry_run": False,
            "project_id": project_id,
            "eligible_count": len(eligible),
            "refreshed_count": len(refreshed),
            "skipped_count": len(skipped),
            "items": eligible,
            "refreshed": refreshed,
            "skipped": skipped,
        }

    def pending_reviews(self, project_id=None):
        """List completed tasks and phases waiting for knowledge review."""
        loop = self.knowledge_loop_health(project_id)
        return {
            "project_id": loop["project_id"],
            "tasks": loop["debt"]["pending_review_tasks"],
            "phases": loop["debt"]["pending_review_phases"],
            "counts": {
                "pending_review_tasks": loop["counts"]["pending_review_tasks"],
                "pending_review_phases": loop["counts"]["pending_review_phases"],
            },
        }

    def memory_activate(self, memory_id, expected_revision, expected_etag, operation_id):
        return self._update("memory_activate", memory_id, "memory", expected_revision, expected_etag,
                            operation_id, {"status": "active", "activation_source": "explicit_review"})

    def knowledge_index(self, project_id):
        """Return a bounded one-line knowledge map derived from project Markdown records.

        Read-only and rebuildable: nothing is cached or written. workspace_prepare
        injects the active-only index by default; this method remains Service/CLI only
        and is never an MCP tool.
        """
        project = self._project(project_id)
        return self._knowledge_index_view(project["id"])

    def _knowledge_index_view(self, project_id):
        records = self.vault.list_records("memory", project_id=project_id)
        limits = KNOWLEDGE_INDEX_LIMITS
        active = _knowledge_index_section(
            [record for record in records if record.get("status") == "active"],
            limits["active_rows"], limits["active_chars"], limits,
            key=lambda record: (record.get("updated_at") or "", record["id"]), reverse=True,
        )
        candidate = _knowledge_index_section(
            [record for record in records if record.get("status") == "candidate"],
            limits["candidate_rows"], limits["candidate_chars"], limits,
            key=lambda record: (record.get("created_at") or "", record["id"]),
        )
        retired = sorted(
            (record for record in records if record.get("status") == "retired"),
            key=lambda record: (record.get("updated_at") or "", record["id"]), reverse=True,
        )
        retired_ids = [record["id"] for record in retired[:limits["retired_ids"]]]
        retired_section = {
            "total": len(retired),
            "ids": retired_ids,
            "returned": len(retired_ids),
            "limit": limits["retired_ids"],
            "truncated": len(retired) > len(retired_ids),
        }
        truncated_reasons = [
            f"active_{reason}" for reason in active["truncation_reasons"]
        ] + [
            f"candidate_{reason}" for reason in candidate["truncation_reasons"]
        ]
        if retired_section["truncated"]:
            truncated_reasons.append("retired_ids")
        return {
            "format": "one_line_per_record",
            "line_format": (
                "id | kind | status | scope | title | summary | "
                "evidence=<count> | updated=<iso8601>"
            ),
            "fields": [
                "id", "kind", "status", "scope", "title", "summary",
                "evidence_count", "updated_at",
            ],
            "reserved_fields": ["links"],
            "project_id": project_id,
            "active": active,
            "candidate": candidate,
            "retired": retired_section,
            "limits": dict(limits),
            "truncated": bool(truncated_reasons),
            "truncation_reasons": truncated_reasons,
        }

    def memory_review(self, task_id, phase_id=None):
        task = self.task_read(task_id)
        phase = None
        if phase_id is not None:
            phase = self._record(phase_id, "phase")
            if phase["task_id"] != task_id or phase["project_id"] != task["project_id"]:
                raise DiagnosticError("SCOPE_DENIED", "Phase belongs to a different task.")
            state = phase.get("consolidation_status", "pending")
            query = f"{task['title']} {phase['title']}"
            review = {"state": state, "task": task, "phase": phase}
        else:
            state = task.get("consolidation_status", "pending"
                             if task["status"] == "completed" else "not_due")
            query = task["title"]
            review = {"state": state, "task": task}
        review["existing_knowledge"] = self.memory_search(
            task["project_id"], query=query
        )["items"]
        review["instructions"] = (
            "Apply consolidation.review_flow and consolidation.promotion_gate before writing "
            "knowledge. Default to deleting: keep task progress, version snapshots and re-derivable "
            "implementation facts in task/checkpoint, and promote only durable cross-task invariants "
            "whose loss would make a future task materially more likely to fail, backed by evidence. "
            "Retention does not preserve the original wording: rewrite every retained record into one "
            "focused invariant with a rule-shaped title, one-sentence applicability and only boundary, "
            "exception or failure-mode bullets. Search user wording and bilingual aliases for duplicates. "
            "Default to 0 records and never write more than 3; an empty review is a complete outcome. "
            "Reusable knowledge should end with a concise Retrieval cues line. No model has run here."
        )
        review["consolidation"] = self._consolidation_package(task, phase)
        return review

    def _consolidation_package(self, task, phase=None):
        """Build one bounded, read-only consolidation package; never writes or calls a model."""
        project_id = task["project_id"]
        limits = CONSOLIDATION_LIMITS
        if phase is not None:
            state = phase.get("consolidation_status", "pending")
        else:
            state = task.get("consolidation_status", "pending"
                             if task["status"] == "completed" else "not_due")
        checkpoints = self._checkpoint_metadata(task["id"])
        recent_items = []
        for checkpoint in reversed(checkpoints):
            findings = checkpoint.get("findings") or ""
            evidence = record_evidence(checkpoint)
            compact = _compact_evidence(
                evidence, limits["checkpoint_evidence_items"],
                reference_limit=300, summary_limit=200,
            )
            recent_items.append({
                "id": checkpoint["id"],
                "sequence": checkpoint.get("sequence"),
                "created_at": checkpoint.get("created_at"),
                "findings": _bounded_text(findings, limits["checkpoint_findings_chars"]),
                "findings_length": len(findings),
                "findings_truncated": len(findings) > limits["checkpoint_findings_chars"],
                "evidence": compact,
                "evidence_count": len(evidence),
                "evidence_truncated": len(evidence) > len(compact),
            })
        recent_items = _bounded_json_entries(
            recent_items, limits["recent_checkpoints"], limits["recent_checkpoint_chars"]
        )

        knowledge = [
            record for record in self.vault.list_record_metadata("memory", project_id=project_id)
            if record.get("project_id") == project_id
        ]
        body_by_id = {
            record["id"]: record.get("body") or ""
            for record in self.vault.list_records("memory", project_id=project_id)
        }

        def summarize(record):
            evidence = record_evidence(record)
            compact = _compact_evidence(evidence, limits["knowledge_evidence_items"], 200, 120)
            sources = record.get("sources") if isinstance(record.get("sources"), list) else []
            compact_sources = [
                {"type": source.get("type"), "reference": _bounded_text(source.get("reference"), 200)}
                for source in sources[:limits["knowledge_sources"]]
                if isinstance(source, dict)
            ]
            return {
                "id": record["id"],
                "title": _bounded_text(record.get("title"), limits["knowledge_title_chars"]),
                "kind": record.get("kind"),
                "status": record.get("status"),
                "updated_at": record.get("updated_at"),
                "evidence": compact,
                "evidence_count": len(evidence),
                "evidence_truncated": len(evidence) > len(compact),
                "sources": compact_sources,
                "source_count": len(sources),
                "sources_truncated": len(sources) > len(compact_sources),
            }

        active_records = sorted(
            (record for record in knowledge if record.get("status") == "active"),
            key=lambda record: (record.get("updated_at", ""), record["id"]),
            reverse=True,
        )
        candidate_records = sorted(
            (record for record in knowledge if record.get("status") == "candidate"),
            key=lambda record: (record.get("created_at", ""), record["id"]),
        )
        active_summaries = _bounded_json_entries(
            [summarize(record) for record in active_records[:limits["knowledge_per_status"]]],
            limits["knowledge_per_status"], limits["active_knowledge_chars"],
        )
        candidate_summaries = _bounded_json_entries(
            [summarize(record) for record in candidate_records[:limits["knowledge_per_status"]]],
            limits["knowledge_per_status"], limits["candidate_knowledge_chars"],
        )

        phases = sorted(
            (
                item for item in self.vault.list_record_metadata("phase", project_id=project_id)
                if item.get("consolidation_status", "pending") == "pending"
            ),
            key=lambda item: (item.get("created_at", ""), item["id"]),
        )
        pending_phase_items = _bounded_json_entries([{
            "id": item["id"], "task_id": item["task_id"], "title": item["title"],
            "status": item.get("status"), "revision": item.get("revision"),
            "consolidation_status": item.get("consolidation_status", "pending"),
            "created_at": item.get("created_at"),
        } for item in phases[:limits["pending_items"]]], limits["pending_items"], limits["pending_chars"])

        tasks = [
            item for item in self._task_metadata(project_id)
            if task_lifecycle_status(item) == "pending_review"
        ]
        pending_task_items = _bounded_json_entries([{
            "id": item["id"], "title": item["title"], "status": item.get("status"),
            "lifecycle": task_lifecycle_status(item),
            "task_kind": item.get("task_kind", "main"),
            "updated_at": item.get("updated_at"),
        } for item in tasks[:limits["pending_items"]]], limits["pending_items"], limits["pending_chars"])

        grouped = {}
        for record in knowledge:
            normalized = _normalized_title(record.get("title"))
            if normalized:
                grouped.setdefault(normalized, []).append(record)
        duplicate_groups = []
        for normalized, records in sorted(
            ((title, items) for title, items in grouped.items() if len(items) > 1),
            key=lambda item: (-len(item[1]), item[0]),
        ):
            duplicate_groups.append({
                "normalized_title": _bounded_text(normalized, limits["knowledge_title_chars"]),
                "ids": [record["id"] for record in records[:limits["duplicate_title_ids"]]],
                "titles": [
                    _bounded_text(record.get("title"), limits["knowledge_title_chars"])
                    for record in records[:limits["duplicate_title_ids"]]
                ],
                "statuses": [
                    record.get("status") for record in records[:limits["duplicate_title_ids"]]
                ],
                "count": len(records),
            })
        duplicate_total = len(duplicate_groups)
        duplicate_groups = _bounded_json_entries(
            duplicate_groups, limits["duplicate_title_groups"], limits["lint_chars"]
        )
        without_evidence = sorted(
            record["id"] for record in (*active_records, *candidate_records)
            if not record_evidence(record)
        )
        without_evidence_ids = without_evidence[:limits["knowledge_ids_without_evidence"]]
        oversized_active = sorted(
            record["id"] for record in active_records
            if len(body_by_id.get(record["id"], "")) >= limits["oversized_body_chars"]
        )
        oversized_ids = oversized_active[:limits["promotion_risk_ids"]]
        single_source = sorted(
            record["id"] for record in (*active_records, *candidate_records)
            if len(record.get("sources") or []) == 1
        )
        single_source_ids = single_source[:limits["promotion_risk_ids"]]
        migration_activated = sorted(
            record["id"] for record in active_records
            if record.get("activation_source") == "reviewed_migration"
        )
        migration_activated_ids = migration_activated[:limits["promotion_risk_ids"]]
        task_log, version_snapshot = [], []
        for record in (*active_records, *candidate_records):
            is_task_log, is_version_snapshot = _knowledge_promotion_shape(
                record.get("title"), body_by_id.get(record["id"], "")
            )
            if is_task_log:
                task_log.append(record["id"])
            if is_version_snapshot:
                version_snapshot.append(record["id"])
        task_log_ids = sorted(task_log)[:limits["promotion_risk_ids"]]
        version_snapshot_ids = sorted(version_snapshot)[:limits["promotion_risk_ids"]]
        rewrite_candidate = sorted(
            record["id"] for record in (*active_records, *candidate_records)
            if _knowledge_needs_rewrite(
                record.get("title"), body_by_id.get(record["id"], ""),
                limits["rewrite_body_chars"],
            )
        )
        rewrite_candidate_ids = rewrite_candidate[:limits["promotion_risk_ids"]]
        oldest_candidate_at = (
            min((record.get("created_at", "") for record in candidate_records), default=None) or None
        )
        retired_count = sum(record.get("status") == "retired" for record in knowledge)

        duplicate_truncated = duplicate_total > len(duplicate_groups)
        without_evidence_truncated = len(without_evidence) > len(without_evidence_ids)
        oversized_truncated = len(oversized_active) > len(oversized_ids)
        single_source_truncated = len(single_source) > len(single_source_ids)
        migration_truncated = len(migration_activated) > len(migration_activated_ids)
        task_log_truncated = len(task_log) > len(task_log_ids)
        version_snapshot_truncated = len(version_snapshot) > len(version_snapshot_ids)
        rewrite_truncated = len(rewrite_candidate) > len(rewrite_candidate_ids)
        lint_notes = []
        if duplicate_total:
            lint_notes.append(f"{duplicate_total} normalized title group(s) repeat in this project.")
        if without_evidence:
            lint_notes.append(
                f"{len(without_evidence)} active/candidate knowledge record(s) have no evidence pointers."
            )
        if candidate_records:
            lint_notes.append(
                f"{len(candidate_records)} candidate(s) await explicit review; oldest {oldest_candidate_at}."
            )
        if retired_count:
            lint_notes.append(f"{retired_count} retired record(s) stay out of default recall.")
        if oversized_active:
            lint_notes.append(
                f"{len(oversized_active)} active record(s) are >= "
                f"{limits['oversized_body_chars']} characters; check whether they are broad "
                "task summaries that should be split or retired."
            )
        if single_source:
            lint_notes.append(
                f"{len(single_source)} active/candidate record(s) rely on a single source."
            )
        if migration_activated:
            lint_notes.append(
                f"{len(migration_activated)} active record(s) were activated by historical "
                "migration; audit their provenance."
            )
        if task_log:
            lint_notes.append(
                f"{len(task_log)} active/candidate record(s) read like task logs; default "
                "to deleting them unless a reusable invariant is isolated."
            )
        if version_snapshot:
            lint_notes.append(
                f"{len(version_snapshot)} active/candidate record(s) read like release or "
                "version snapshots; keep those facts in task/release notes."
            )
        if rewrite_candidate:
            lint_notes.append(
                f"{len(rewrite_candidate)} active/candidate record(s) are long or "
                "task-titled; rewrite them into one focused invariant or delete them."
            )
        if not lint_notes:
            lint_notes.append(
                "No duplicate titles, unsourced knowledge, candidate backlog, task-log "
                "shapes, version snapshots, rewrite candidates or retired records."
            )
        lint_truncation_notes = []
        if duplicate_truncated:
            lint_truncation_notes.append(
                f"Duplicate title groups truncated to {len(duplicate_groups)} of {duplicate_total}."
            )
        if without_evidence_truncated:
            lint_truncation_notes.append(
                f"Unsourced knowledge IDs truncated to {len(without_evidence_ids)} "
                f"of {len(without_evidence)}."
            )
        if oversized_truncated:
            lint_truncation_notes.append(
                f"Oversized active IDs truncated to {len(oversized_ids)} of {len(oversized_active)}."
            )
        if single_source_truncated:
            lint_truncation_notes.append(
                f"Single-source IDs truncated to {len(single_source_ids)} of {len(single_source)}."
            )
        if migration_truncated:
            lint_truncation_notes.append(
                f"Migration-activated IDs truncated to {len(migration_activated_ids)} "
                f"of {len(migration_activated)}."
            )
        if task_log_truncated:
            lint_truncation_notes.append(
                f"Task-log-shaped IDs truncated to {len(task_log_ids)} of {len(task_log)}."
            )
        if version_snapshot_truncated:
            lint_truncation_notes.append(
                f"Version-snapshot IDs truncated to {len(version_snapshot_ids)} of "
                f"{len(version_snapshot)}."
            )
        if rewrite_truncated:
            lint_truncation_notes.append(
                f"Rewrite-candidate IDs truncated to {len(rewrite_candidate_ids)} of "
                f"{len(rewrite_candidate)}."
            )
        lint = {
            "duplicate_titles": {
                "group_count": duplicate_total,
                "groups": duplicate_groups,
                "groups_returned": len(duplicate_groups),
                "truncated": duplicate_truncated,
            },
            "knowledge_without_evidence": {
                "scope": "active+candidate",
                "count": len(without_evidence),
                "ids": without_evidence_ids,
                "truncated": without_evidence_truncated,
            },
            "candidate_backlog": {
                "count": len(candidate_records),
                "oldest_created_at": oldest_candidate_at,
            },
            "retired": {"count": retired_count},
            "promotion_risks": {
                "oversized_body_chars": limits["oversized_body_chars"],
                "oversized_active": {
                    "count": len(oversized_active),
                    "ids": oversized_ids,
                    "truncated": oversized_truncated,
                },
                "single_source": {
                    "count": len(single_source),
                    "ids": single_source_ids,
                    "truncated": single_source_truncated,
                },
                "migration_activated": {
                    "count": len(migration_activated),
                    "ids": migration_activated_ids,
                    "truncated": migration_truncated,
                },
                "task_log": {
                    "count": len(task_log),
                    "ids": task_log_ids,
                    "truncated": task_log_truncated,
                },
                "version_snapshot": {
                    "count": len(version_snapshot),
                    "ids": version_snapshot_ids,
                    "truncated": version_snapshot_truncated,
                },
                "rewrite_candidate": {
                    "count": len(rewrite_candidate),
                    "ids": rewrite_candidate_ids,
                    "truncated": rewrite_truncated,
                    "body_chars": limits["rewrite_body_chars"],
                },
            },
            "notes": lint_notes,
            "truncation_notes": lint_truncation_notes,
            "truncated": (
                duplicate_truncated
                or without_evidence_truncated
                or oversized_truncated
                or single_source_truncated
                or migration_truncated
                or task_log_truncated
                or version_snapshot_truncated
                or rewrite_truncated
            ),
        }

        truncated_reasons = []
        if len(checkpoints) > len(recent_items):
            truncated_reasons.append("recent_checkpoints")
        if len(active_records) > len(active_summaries):
            truncated_reasons.append("active")
        if len(candidate_records) > len(candidate_summaries):
            truncated_reasons.append("candidate")
        if len(phases) > len(pending_phase_items):
            truncated_reasons.append("pending_phases")
        if len(tasks) > len(pending_task_items):
            truncated_reasons.append("pending_consolidation")
        if lint["truncated"]:
            truncated_reasons.append("lint")
        knowledge_index = self._knowledge_index_view(project_id)
        truncated_reasons.extend(knowledge_index["truncation_reasons"])

        return {
            "task_id": task["id"],
            "phase_id": phase["id"] if phase is not None else None,
            "state": state,
            "recent_checkpoints": {
                "items": recent_items,
                "total": len(checkpoints),
                "returned": len(recent_items),
                "limit": limits["recent_checkpoints"],
                "truncated": len(checkpoints) > len(recent_items),
            },
            "existing_knowledge": {
                "active": active_summaries,
                "candidate": candidate_summaries,
                "active_total": len(active_records),
                "candidate_total": len(candidate_records),
                "limit_per_status": limits["knowledge_per_status"],
                "active_truncated": len(active_records) > len(active_summaries),
                "candidate_truncated": len(candidate_records) > len(candidate_summaries),
            },
            "pending_phases": {
                "items": pending_phase_items,
                "total": len(phases),
                "returned": len(pending_phase_items),
                "limit": limits["pending_items"],
                "truncated": len(phases) > len(pending_phase_items),
            },
            "pending_consolidation": {
                "items": pending_task_items,
                "total": len(tasks),
                "returned": len(pending_task_items),
                "limit": limits["pending_items"],
                "truncated": len(tasks) > len(pending_task_items),
            },
            "promotion_gate": KNOWLEDGE_PROMOTION_GATE,
            "review_flow": KNOWLEDGE_REVIEW_FLOW,
            "lint": lint,
            "knowledge_index": knowledge_index,
            "limits": {
                "recent_checkpoints": limits["recent_checkpoints"],
                "checkpoint_findings_chars": limits["checkpoint_findings_chars"],
                "checkpoint_evidence_items": limits["checkpoint_evidence_items"],
                "knowledge_per_status": limits["knowledge_per_status"],
                "knowledge_title_chars": limits["knowledge_title_chars"],
                "knowledge_evidence_items": limits["knowledge_evidence_items"],
                "knowledge_sources": limits["knowledge_sources"],
                "pending_items": limits["pending_items"],
                "duplicate_title_groups": limits["duplicate_title_groups"],
                "duplicate_title_ids": limits["duplicate_title_ids"],
                "knowledge_ids_without_evidence": limits["knowledge_ids_without_evidence"],
                "serialized_char_budgets": {
                    "recent_checkpoints": limits["recent_checkpoint_chars"],
                    "active_knowledge": limits["active_knowledge_chars"],
                    "candidate_knowledge": limits["candidate_knowledge_chars"],
                    "pending": limits["pending_chars"],
                    "lint": limits["lint_chars"],
                },
                "knowledge_index": knowledge_index["limits"],
            },
            "truncated": bool(truncated_reasons),
            "truncated_reasons": truncated_reasons,
        }

    def memory_review_complete(
        self, task_id, expected_revision, expected_etag, memory_ids, summary,
        operation_id, phase_id=None,
    ):
        if not isinstance(memory_ids, list) or len(memory_ids) > 30:
            raise DiagnosticError("RECORD_INVALID", "memory_ids must contain at most 30 reviewed knowledge IDs.")
        for memory_id in memory_ids:
            text(memory_id, "memory_id", 100)
        memory_ids = list(dict.fromkeys(memory_ids))
        changes = dict(consolidation_status="reviewed", consolidation_memory_ids=memory_ids,
                       consolidation_summary=text(summary, "summary"))
        task = self._record(task_id, "task")
        if phase_id is None:
            if task["status"] != "completed":
                raise DiagnosticError(
                    "TASK_NOT_COMPLETED",
                    "Task knowledge review can only be recorded after the task is completed.",
                )
            if self.execution.current(task_id) is not None:
                self._require_execution_claim(task_id)
        else:
            self._require_execution_claim(task_id)
            phase = self._record(phase_id, "phase")
            if phase["task_id"] != task_id or phase["project_id"] != task["project_id"]:
                raise DiagnosticError("SCOPE_DENIED", "Phase belongs to a different task.")
        snapshots = []
        for memory_id in memory_ids:
            memory = self.memory_read(memory_id)
            if memory.get("project_id") != task["project_id"]:
                raise DiagnosticError("SCOPE_DENIED", "Reviewed knowledge must belong to this project.")
            snapshots.append(memory)
        target_type = "task" if phase_id is None else "phase"
        target_id = task_id if phase_id is None else phase_id
        request = {
            "action": "memory_review_complete",
            "target": {"type": target_type, "id": target_id},
            "expected_revision": expected_revision,
            "expected_etag": expected_etag,
            "changes": changes,
            "reviewed_memories": [
                {"id": memory["id"], "revision": memory["revision"], "etag": memory["etag"]}
                for memory in snapshots
            ],
        }
        updated_paths = []
        def build():
            old = self._record(target_id, target_type)
            if old["revision"] != expected_revision or old["etag"] != expected_etag:
                raise DiagnosticError(
                    "VERSION_CONFLICT", "Read the latest revision and etag before writing."
                )
            if target_type == "task":
                if old["status"] != "completed":
                    raise DiagnosticError(
                        "RECORD_INVALID", "Consolidation review requires a completed task."
                    )
                target_changes = {**changes, "archived_at": now()}
            else:
                if old["task_id"] != task_id:
                    raise DiagnosticError("SCOPE_DENIED", "Phase belongs to a different task.")
                target_changes = changes
            entries = []
            for snapshot in snapshots:
                current = self.memory_read(snapshot["id"])
                if current.get("project_id") != task["project_id"]:
                    raise DiagnosticError(
                        "SCOPE_DENIED", "Reviewed knowledge must belong to this project."
                    )
                if (
                    current["revision"] != snapshot["revision"]
                    or current["etag"] != snapshot["etag"]
                ):
                    raise DiagnosticError(
                        "VERSION_CONFLICT",
                        "Reviewed knowledge changed; read the latest revision and retry.",
                    )
                # Review completion is the point at which reviewed candidate
                # knowledge becomes usable. Retired knowledge is never revived.
                if current.get("status") != "candidate":
                    continue
                updated = {
                    **current,
                    "status": "active",
                    "activation_source": "reviewed_task" if phase_id is None else "reviewed_phase",
                    "revision": current["revision"] + 1,
                    "updated_at": now(),
                }
                updated_paths.append(current["path"])
                entries.append({
                    "record": updated,
                    "path": current["path"],
                    "expected": current["etag"],
                })
            updated_target = {
                **old,
                **target_changes,
                "revision": old["revision"] + 1,
                "updated_at": now(),
            }
            updated_paths.append(old["path"])
            entries.append({
                "record": updated_target,
                "path": old["path"],
                "expected": old["etag"],
            })
            return entries, {
                "id": target_id,
                "revision": updated_target["revision"],
                "etag": digest(encode_record(updated_target).encode("utf-8")),
                "activated_memory_ids": [
                    entry["record"]["id"] for entry in entries if entry["record"].get("type") == "memory"
                ],
            }
        response = self.vault.commit(operation_id, request, build)
        self._refresh_index(updated_paths)
        return response

    def memory_forget(self, memory_id, expected_revision, expected_etag, operation_id):
        if type(expected_revision) is not int or expected_revision < 1:
            raise DiagnosticError("RECORD_INVALID", "expected_revision must be a positive integer.")
        text(expected_etag, "expected_etag", 64)
        request = dict(action="memory_forget", id=memory_id, expected_revision=expected_revision, expected_etag=expected_etag)
        removed_paths = []
        def build():
            old = self.memory_read(memory_id)
            if old["revision"] != expected_revision or old["etag"] != expected_etag:
                raise DiagnosticError("VERSION_CONFLICT", "Read the latest revision and etag before forgetting.")
            removed_paths.append(old["path"])
            return [{"record": None, "id": memory_id, "path": old["path"], "expected": old["etag"]}], {
                "id": memory_id, "deleted": True
            }
        response = self.vault.commit(operation_id, request, build)
        self._refresh_index(removed=removed_paths)
        return response
