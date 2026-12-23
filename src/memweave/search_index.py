"""MemWeave 自有的派生检索索引：标准库 ``sqlite3`` + WAL + FTS5。

索引只保存可重建的派生状态，权威数据始终是 memory home 下的 Markdown 文件。
这里不引入后台线程、事件循环或第三方数据库依赖：所有调用都是同步的，
由 :class:`Service` 在单一进程内串行复用。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


INDEXABLE_SUFFIXES = {".md", ".markdown"}
EXCLUDED_TOP_LEVEL = {"index", "runtime"}
SCRIPT_BOUNDARY = "mw_sb"
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_CONTEXT_RELATED = 10

SCRIPT_RANGES = (
    (0x0E00, 0x109F),  # 泰文、老挝文、藏文、缅甸文
    (0x1100, 0x11FF),  # 谚文字母
    (0x1780, 0x17FF),  # 高棉文
    (0x3040, 0x30FF),  # 平假名、片假名
    (0x3100, 0x31BF),  # 注音字母、谚文兼容字母
    (0x31F0, 0x31FF),  # 片假名语音扩展
    (0x3400, 0x4DBF),  # CJK 扩展 A
    (0x4E00, 0x9FFF),  # CJK 基本区
    (0xAC00, 0xD7AF),  # 谚文音节
    (0xF900, 0xFAFF),  # CJK 兼容汉字
    (0x20000, 0x2FFFF),  # CJK 扩展 B-F
    (0x30000, 0x323AF),  # CJK 扩展 G-H
)

WORD_PATTERN = re.compile(r"[A-Za-z0-9_]+")
OBSERVATION_PATTERN = re.compile(r"^\s*-\s*\[([^\]\n]{1,64})\]\s*(\S.*)$")
WIKILINK_PATTERN = re.compile(r"\[\[([^\[\]\n]{1,200})\]\]")
HEADING_PATTERN = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")

# 只过滤高频虚词；全部被过滤时保留原词，避免短查询被清空。
STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is",
    "it", "of", "on", "or", "that", "the", "to", "was", "with",
})

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS documents (
        file_path TEXT PRIMARY KEY,
        id TEXT,
        permalink TEXT NOT NULL,
        title TEXT NOT NULL,
        note_type TEXT NOT NULL,
        scope TEXT,
        project_id TEXT,
        task_id TEXT,
        status TEXT,
        body TEXT NOT NULL,
        checksum TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        updated_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_documents_permalink ON documents(permalink)",
    (
        "CREATE INDEX IF NOT EXISTS idx_documents_filter "
        "ON documents(note_type, scope, project_id, status)"
    ),
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
        file_path UNINDEXED,
        title,
        body,
        script_grams,
        tokenize='unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        file_path TEXT NOT NULL,
        category TEXT NOT NULL,
        content TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_observations_file ON observations(file_path)",
    """
    CREATE TABLE IF NOT EXISTS relations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        from_path TEXT NOT NULL,
        to_name TEXT NOT NULL,
        relation_type TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_relations_from ON relations(from_path)",
)


# ---------------------------------------------------------------------------
# 无词边界文字的检索单元
# ---------------------------------------------------------------------------


def is_script_char(character: str) -> bool:
    """判断一个字符是否属于需要 n-gram 兜底的文字体系。"""
    codepoint = ord(character)
    return any(lower <= codepoint <= upper for lower, upper in SCRIPT_RANGES)


def script_runs(text: str) -> tuple[tuple[str, ...], ...]:
    """把文本切成连续的文字片段；组合记号附着到前一个字符。"""
    runs: list[tuple[str, ...]] = []
    current: list[str] = []
    for character in unicodedata.normalize("NFKC", str(text or "")):
        # 零宽连接符不产生检索单元，也不切断当前片段。
        if character in ("\u200c", "\u200d"):
            continue
        if current and unicodedata.category(character) in ("Mn", "Mc", "Me"):
            current[-1] += character
            continue
        if is_script_char(character):
            current.append(character)
            continue
        if current:
            runs.append(tuple(current))
            current = []
    if current:
        runs.append(tuple(current))
    return tuple(runs)


def script_run_grams(run: tuple[str, ...]) -> tuple[str, ...]:
    """单字符保留自身，多字符返回相邻 bigram。"""
    if len(run) == 1:
        return run
    return tuple(run[index] + run[index + 1] for index in range(len(run) - 1))


def build_script_grams(*texts: str | None) -> str:
    """构造可移植的检索列：单字在前、bigram 在后，片段之间显式分隔。"""
    groups: list[str] = []
    for text in texts:
        if not text:
            continue
        for run in script_runs(text):
            terms = list(run) if len(run) == 1 else [*run, *script_run_grams(run)]
            groups.append(" ".join(terms))
    return f" {SCRIPT_BOUNDARY} ".join(groups)


def generate_permalink(file_path: str | Path) -> str:
    """由 vault 相对路径生成稳定、可读的 permalink。"""
    path = unicodedata.normalize("NFC", Path(str(file_path)).as_posix())
    for suffix in (".markdown", ".md"):
        if path.casefold().endswith(suffix):
            path = path[: -len(suffix)]
            break
    segments = []
    for segment in path.split("/"):
        if not segment:
            continue
        folded = unicodedata.normalize("NFKD", segment.casefold())
        unaccented = "".join(
            character for character in folded if not unicodedata.combining(character)
        )
        cleaned = re.sub(r"[^\w\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", "-", unaccented)
        segments.append(cleaned.strip("-_").replace("_", "-") or "note")
    return "/".join(segments)


# ---------------------------------------------------------------------------
# 上下文结果（与 Service.memory_context 的消费字段保持一致）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContextEntity:
    type: str
    title: str
    permalink: str
    file_path: str


@dataclass(frozen=True, slots=True)
class ContextObservation:
    category: str
    content: str
    permalink: str


@dataclass(frozen=True, slots=True)
class ContextRelation:
    type: str
    title: str
    permalink: str
    file_path: str
    depth: int
    relation_type: str
    to_name: str


@dataclass(frozen=True, slots=True)
class ContextItem:
    primary_result: ContextEntity
    related_results: tuple[ContextRelation, ...]
    observations: tuple[ContextObservation, ...]


@dataclass(frozen=True, slots=True)
class ContextMetadata:
    uri: str
    depth: int
    primary_count: int
    related_count: int
    total_observations: int
    total_relations: int
    has_more: bool


@dataclass(frozen=True, slots=True)
class ContextResult:
    results: tuple[ContextItem, ...]
    metadata: ContextMetadata


# ---------------------------------------------------------------------------
# Markdown 解析
# ---------------------------------------------------------------------------


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def _load_header(header: str) -> dict[str, Any]:
    """优先解析 MemWeave 的 JSON frontmatter，失败时回退到简单 YAML。"""
    try:
        parsed = json.loads(header)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, TypeError, RecursionError):
        pass
    metadata: dict[str, Any] = {}
    for line in header.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = key.strip().strip("'\"")
        if not key:
            continue
        metadata[key] = value.strip().strip("'\"")
    return metadata


def _split_frontmatter(raw: bytes) -> tuple[dict[str, Any], str]:
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\x00", "")
    if text.startswith("---\n"):
        parts = text[4:].split("\n---\n", 1)
        if len(parts) == 2:
            return _load_header(parts[0]), parts[1]
    return {}, text


def _first_heading(body: str) -> str:
    for line in body.splitlines():
        match = HEADING_PATTERN.match(line)
        if match:
            return match.group(1).strip()
    return ""


def _parse_markdown(relative: str, raw: bytes) -> dict[str, Any]:
    """把一个 Markdown 文件投影为 documents/observations/relations 行。"""
    metadata, body = _split_frontmatter(raw)
    note_type = _stringify(metadata.get("note_type") or metadata.get("type")) or "note"
    title = _stringify(metadata.get("title")).strip() or _first_heading(body)
    title = title or Path(relative).stem
    permalink = _stringify(metadata.get("permalink")).strip() or generate_permalink(relative)
    search_body = "\n".join(
        value
        for value in (
            body,
            _stringify(metadata.get("trigger")),
            _stringify(metadata.get("invariant")),
            _stringify(metadata.get("counterexample")),
            _stringify(metadata.get("retrieval")),
        )
        if value
    )
    observations = []
    relations = []
    for line in body.splitlines():
        observed = OBSERVATION_PATTERN.match(line)
        if observed:
            observations.append((observed.group(1).strip(), observed.group(2).strip()))
    for match in WIKILINK_PATTERN.finditer(body):
        target = re.split(r"[|#]", match.group(1), maxsplit=1)[0].strip()
        if target:
            relations.append((target, "references"))
    return {
        "file_path": relative,
        "id": _stringify(metadata.get("id")) or None,
        "permalink": permalink,
        "title": title,
        "note_type": note_type,
        "scope": _stringify(metadata.get("scope")) or None,
        "project_id": _stringify(metadata.get("project_id")) or None,
        "task_id": _stringify(metadata.get("task_id")) or None,
        "status": _stringify(metadata.get("status")) or None,
        "body": body,
        "search_body": search_body,
        "script_grams": build_script_grams(title, search_body),
        "updated_at": _stringify(metadata.get("updated_at")) or None,
        "observations": observations,
        "relations": relations,
    }


# ---------------------------------------------------------------------------
# 索引生命周期
# ---------------------------------------------------------------------------


class SearchIndex:
    """单进程内按 memory home 复用的 SQLite FTS5 索引。"""

    _instances: dict[tuple[Path, Path], "SearchIndex"] = {}
    _instance_users: dict[tuple[Path, Path], int] = {}
    _instances_lock = threading.RLock()

    def __init__(self, home: Path, data_dir: Path | None = None):
        self.home = Path(home).expanduser().resolve()
        self.data_dir = (
            Path(data_dir).expanduser().resolve()
            if data_dir is not None
            else self.home / "index" / "search"
        )
        self.key = (self.home, self.data_dir)
        self.db_path = self.data_dir / "search.db"
        self._connection: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self.last_result: dict[str, Any] = {}

    @classmethod
    def acquire(cls, home: Path, data_dir: Path | None = None) -> "SearchIndex":
        """返回进程内共享索引，并为其增加一个使用者。"""
        resolved_home = Path(home).expanduser().resolve()
        resolved_data = (
            Path(data_dir).expanduser().resolve()
            if data_dir is not None
            else resolved_home / "index" / "search"
        )
        key = (resolved_home, resolved_data)
        with cls._instances_lock:
            index = cls._instances.get(key)
            if index is None:
                index = cls(resolved_home, resolved_data)
                cls._instances[key] = index
            cls._instance_users[key] = cls._instance_users.get(key, 0) + 1
            return index

    @classmethod
    def release(cls, index: "SearchIndex") -> None:
        """释放一个使用者；最后一个使用者离开时关闭连接。"""
        with cls._instances_lock:
            users = cls._instance_users.get(index.key, 0)
            if users <= 1:
                cls._instance_users.pop(index.key, None)
                cls._instances.pop(index.key, None)
                index.close()
            else:
                cls._instance_users[index.key] = users - 1

    @property
    def active(self) -> bool:
        return self._connection is not None

    def start(self) -> dict[str, Any]:
        """打开索引并完成一次增量同步；重复调用是幂等的。"""
        with self._lock:
            if self.active:
                return self.last_result
            self.data_dir.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                self.db_path, timeout=5.0, check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA busy_timeout=5000")
            for statement in SCHEMA_STATEMENTS:
                connection.execute(statement)
            connection.commit()
            self._connection = connection
            try:
                self.last_result = self.sync_all()
            except Exception:
                self.close()
                raise
            return self.last_result

    def close(self) -> None:
        with self._lock:
            connection = self._connection
            self._connection = None
            if connection is not None:
                connection.close()

    # -- 路径与扫描 ---------------------------------------------------------

    def _relative_path(self, relative: str | Path) -> tuple[str, Path]:
        path = Path(str(relative))
        if path.is_absolute() or not path.parts:
            raise ValueError("Indexed paths must stay inside the memory home.")
        if any(part in ("", ".", "..") for part in path.parts):
            raise ValueError("Indexed paths cannot leave the memory home.")
        absolute = self.home / path
        if not absolute.is_relative_to(self.home) or absolute == self.home:
            raise ValueError("Indexed paths cannot leave the memory home.")
        current = self.home
        for part in path.parts:
            current = current / part
            if current.is_symlink() or current.is_junction():
                raise ValueError("Indexed paths cannot follow links.")
        return path.as_posix(), absolute

    def _markdown_paths(self) -> list[str]:
        paths = []
        for candidate in self.home.rglob("*"):
            try:
                if not candidate.is_file() or candidate.is_symlink():
                    continue
                if candidate.is_junction():
                    continue
                relative = candidate.relative_to(self.home)
            except (OSError, ValueError):
                continue
            if candidate.suffix.lower() not in INDEXABLE_SUFFIXES:
                continue
            if any(part.startswith(".") for part in relative.parts):
                continue
            if len(relative.parts) > 1 and relative.parts[0] in EXCLUDED_TOP_LEVEL:
                continue
            paths.append(relative.as_posix())
        return sorted(paths)

    @staticmethod
    def _signature(absolute: Path) -> tuple[int, int]:
        stat = absolute.stat()
        return stat.st_mtime_ns, stat.st_size

    # -- 单文件写入 ---------------------------------------------------------

    def index_markdown_file(self, relative_path: str | Path, *, commit: bool = True) -> dict[str, Any]:
        """索引一个已存在的 Markdown 文件；内容未变时只刷新清单签名。"""
        if not self.active:
            raise RuntimeError("MemWeave search index is not running.")
        relative, absolute = self._relative_path(relative_path)
        if not absolute.is_file() or absolute.is_symlink():
            raise ValueError("Indexed path must be a regular file.")
        signature = self._signature(absolute)
        if signature[1] > MAX_INDEX_BYTES:
            raise ValueError("Indexed record exceeds the size limit.")
        raw = absolute.read_bytes()
        checksum = hashlib.sha256(raw).hexdigest()
        with self._lock:
            connection = self._connection
            assert connection is not None
            existing = connection.execute(
                "SELECT checksum, title, permalink FROM documents WHERE file_path = ?",
                (relative,),
            ).fetchone()
            if existing is not None and existing["checksum"] == checksum:
                update_sql = "UPDATE documents SET mtime_ns = ?, size = ? WHERE file_path = ?"
                params = (signature[0], signature[1], relative)
                if commit:
                    with connection:
                        connection.execute(update_sql, params)
                else:
                    connection.execute(update_sql, params)
                return {
                    "path": relative,
                    "title": existing["title"],
                    "permalink": existing["permalink"],
                    "checksum": checksum,
                    "unchanged": True,
                }
            parsed = _parse_markdown(relative, raw)
            self._write_document(connection, parsed, checksum, signature, commit=commit)
            return {
                "path": relative,
                "title": parsed["title"],
                "permalink": parsed["permalink"],
                "checksum": checksum,
                "unchanged": False,
            }

    def _write_document(
        self,
        connection: sqlite3.Connection,
        parsed: dict[str, Any],
        checksum: str,
        signature: tuple[int, int],
        *,
        commit: bool = True,
    ) -> None:
        relative = parsed["file_path"]
        updated_at = parsed["updated_at"] or datetime.fromtimestamp(
            signature[0] / 1_000_000_000, tz=timezone.utc
        ).isoformat()

        def apply() -> None:
            connection.execute(
                """
                INSERT INTO documents (
                    file_path, id, permalink, title, note_type, scope, project_id,
                    task_id, status, body, checksum, mtime_ns, size, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    id = excluded.id,
                    permalink = excluded.permalink,
                    title = excluded.title,
                    note_type = excluded.note_type,
                    scope = excluded.scope,
                    project_id = excluded.project_id,
                    task_id = excluded.task_id,
                    status = excluded.status,
                    body = excluded.body,
                    checksum = excluded.checksum,
                    mtime_ns = excluded.mtime_ns,
                    size = excluded.size,
                    updated_at = excluded.updated_at
                """,
                (
                    relative, parsed["id"], parsed["permalink"], parsed["title"],
                    parsed["note_type"], parsed["scope"], parsed["project_id"],
                    parsed["task_id"], parsed["status"], parsed["body"], checksum,
                    signature[0], signature[1], updated_at,
                ),
            )
            connection.execute("DELETE FROM documents_fts WHERE file_path = ?", (relative,))
            connection.execute(
                "INSERT INTO documents_fts(file_path, title, body, script_grams) "
                "VALUES (?, ?, ?, ?)",
                (relative, parsed["title"], parsed["search_body"], parsed["script_grams"]),
            )
            connection.execute("DELETE FROM observations WHERE file_path = ?", (relative,))
            connection.executemany(
                "INSERT INTO observations(file_path, category, content) VALUES (?, ?, ?)",
                [(relative, category, content) for category, content in parsed["observations"]],
            )
            connection.execute("DELETE FROM relations WHERE from_path = ?", (relative,))
            connection.executemany(
                "INSERT INTO relations(from_path, to_name, relation_type) VALUES (?, ?, ?)",
                [(relative, name, kind) for name, kind in parsed["relations"]],
            )

        if commit:
            with connection:
                apply()
        else:
            apply()

    def remove_markdown_file(self, relative_path: str | Path, *, commit: bool = True) -> bool:
        """删除一个派生索引行，不触碰 Markdown 源文件。"""
        if not self.active:
            raise RuntimeError("MemWeave search index is not running.")
        relative, _ = self._relative_path(relative_path)
        with self._lock:
            connection = self._connection
            assert connection is not None

            def apply() -> bool:
                cursor = connection.execute(
                    "DELETE FROM documents WHERE file_path = ?", (relative,),
                )
                connection.execute("DELETE FROM documents_fts WHERE file_path = ?", (relative,))
                connection.execute("DELETE FROM observations WHERE file_path = ?", (relative,))
                connection.execute("DELETE FROM relations WHERE from_path = ?", (relative,))
                return cursor.rowcount > 0

            if commit:
                with connection:
                    return apply()
            return apply()

    # -- 批量同步 -----------------------------------------------------------

    def sync(self, paths: list[str]) -> list[dict[str, Any]]:
        if not self.active:
            return []
        results = []
        for path in paths:
            try:
                _, absolute = self._relative_path(path)
            except ValueError:
                continue
            if absolute.is_file() and not absolute.is_symlink():
                results.append(self.index_markdown_file(path))
        return results

    def remove(self, paths: list[str]) -> int:
        if not self.active:
            return 0
        return sum(1 for path in paths if self.remove_markdown_file(path))

    def sync_all(self) -> dict[str, Any]:
        """增量扫描整个 memory home，并清理已删除的 Markdown 路径。"""
        if not self.active:
            return {}
        with self._lock:
            connection = self._connection
            assert connection is not None
            current = self._markdown_paths()
            manifest = {
                row["file_path"]: (int(row["mtime_ns"]), int(row["size"]))
                for row in connection.execute(
                    "SELECT file_path, mtime_ns, size FROM documents"
                )
            }
            indexed = skipped = 0
            failed: list[dict[str, str]] = []
            if not connection.in_transaction:
                connection.execute("BEGIN")
            for relative in current:
                try:
                    signature = self._signature(self.home / relative)
                    if manifest.get(relative) == signature:
                        skipped += 1
                        continue
                    connection.execute("SAVEPOINT mw_sync_item")
                    try:
                        result = self.index_markdown_file(relative, commit=False)
                    except Exception:
                        connection.execute("ROLLBACK TO SAVEPOINT mw_sync_item")
                        connection.execute("RELEASE SAVEPOINT mw_sync_item")
                        raise
                    connection.execute("RELEASE SAVEPOINT mw_sync_item")
                    if result["unchanged"]:
                        skipped += 1
                    else:
                        indexed += 1
                except Exception as error:  # 单个坏文件不应阻断整库同步。
                    failed.append({"path": relative, "error": str(error)})
            removed = 0
            for relative in sorted(set(manifest) - set(current)):
                try:
                    connection.execute("SAVEPOINT mw_sync_item")
                    try:
                        removed_item = self.remove_markdown_file(relative, commit=False)
                    except Exception:
                        connection.execute("ROLLBACK TO SAVEPOINT mw_sync_item")
                        connection.execute("RELEASE SAVEPOINT mw_sync_item")
                        raise
                    connection.execute("RELEASE SAVEPOINT mw_sync_item")
                    if removed_item:
                        removed += 1
                except Exception as error:
                    failed.append({"path": relative, "error": str(error)})
            if connection.in_transaction:
                connection.commit()
            self.last_result = {
                "total": len(current),
                "indexed": indexed,
                "skipped": skipped,
                "removed": removed,
                "failed": failed,
            }
            return self.last_result

    def rebuild(self) -> dict[str, Any]:
        """原地清空派生行后重建；绝不删除可能被其他进程占用的数据库文件。"""
        if not self.active:
            return self.start()
        with self._lock:
            connection = self._connection
            assert connection is not None
            with connection:
                for table in ("documents_fts", "documents", "observations", "relations"):
                    connection.execute(f"DELETE FROM {table}")
            return self.sync_all()

    # -- 检索 ---------------------------------------------------------------

    @staticmethod
    def _match_expression(query: str) -> str | None:
        normalized = unicodedata.normalize("NFKC", query)
        tokens = WORD_PATTERN.findall(normalized)
        kept = [token for token in tokens if token.casefold() not in STOPWORDS]
        clauses = []
        if kept or tokens:
            clauses.append(" ".join(f'"{token}"' for token in (kept or tokens)))
        for run in script_runs(normalized):
            grams = script_run_grams(run)
            if not grams:
                continue
            clauses.append('script_grams:"' + " ".join(grams) + '"')
        return " AND ".join(clauses) if clauses else None

    def _filters(
        self,
        note_type: str | None,
        scope: str | None,
        project_id: str | None,
        task_id: str | None,
        status: str | None,
    ) -> tuple[list[str], list[Any]]:
        clauses = []
        parameters: list[Any] = []
        for column, value in (
            ("note_type", note_type),
            ("scope", scope),
            ("project_id", project_id),
            ("task_id", task_id),
            ("status", status),
        ):
            if value is not None:
                clauses.append(f"d.{column} = ?")
                parameters.append(value)
        return clauses, parameters

    def search(
        self,
        query: str = "",
        *,
        note_type: str | None = None,
        scope: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """在单一 FTS5 表上检索，并把 bm25 负分转换为可排序的正分。"""
        if not self.active:
            raise RuntimeError("MemWeave search index is not running.")
        columns = (
            "d.file_path, d.id, d.title, d.permalink, d.note_type AS type, "
            "d.body AS content"
        )
        filters, parameters = self._filters(note_type, scope, project_id, task_id, status)
        with self._lock:
            connection = self._connection
            assert connection is not None
            try:
                if str(query or "").strip():
                    expression = self._match_expression(str(query))
                    if expression is None:
                        return []
                    where = ["documents_fts MATCH ?", *filters]
                    rows = connection.execute(
                        f"""
                        SELECT {columns},
                               bm25(documents_fts, 0.0, 2.0, 1.0, 1.5) AS rank
                        FROM documents_fts
                        JOIN documents d ON d.file_path = documents_fts.file_path
                        WHERE {' AND '.join(where)}
                        ORDER BY rank ASC, d.updated_at DESC, d.file_path ASC
                        LIMIT ?
                        """,
                        [expression, *parameters, limit],
                    ).fetchall()
                else:
                    where = filters or ["1 = 1"]
                    rows = connection.execute(
                        f"""
                        SELECT {columns}, 0.0 AS rank
                        FROM documents d
                        WHERE {' AND '.join(where)}
                        ORDER BY d.updated_at DESC, d.file_path ASC
                        LIMIT ?
                        """,
                        [*parameters, limit],
                    ).fetchall()
            except sqlite3.OperationalError:
                return []
        return [
            {
                "file_path": row["file_path"],
                "id": row["id"],
                "title": row["title"],
                "permalink": row["permalink"],
                "type": row["type"],
                "content": row["content"],
                "score": round(abs(float(row["rank"])), 6),
            }
            for row in rows
        ]

    # -- 上下文 -------------------------------------------------------------

    def _document(self, permalink: str) -> sqlite3.Row | None:
        connection = self._connection
        assert connection is not None
        return connection.execute(
            "SELECT * FROM documents WHERE permalink = ? ORDER BY file_path LIMIT 1",
            (permalink,),
        ).fetchone()

    def _document_by_name(self, name: str) -> sqlite3.Row | None:
        connection = self._connection
        assert connection is not None
        return connection.execute(
            "SELECT * FROM documents WHERE title = ? OR permalink = ? "
            "ORDER BY file_path LIMIT 1",
            (name, name),
        ).fetchone()

    def context(self, permalink: str, depth: int = 1) -> ContextResult:
        """按 permalink 返回主记录、关联记录与观测。"""
        if not self.active:
            raise RuntimeError("MemWeave search index is not running.")
        with self._lock:
            connection = self._connection
            assert connection is not None
            primary = self._document(permalink)
            if primary is None:
                return ContextResult(
                    results=(),
                    metadata=ContextMetadata(
                        uri=f"memory://{permalink}", depth=depth, primary_count=0,
                        related_count=0, total_observations=0, total_relations=0,
                        has_more=False,
                    ),
                )
            observations = tuple(
                ContextObservation(
                    category=row["category"], content=row["content"],
                    permalink=primary["permalink"],
                )
                for row in connection.execute(
                    "SELECT category, content FROM observations WHERE file_path = ? "
                    "ORDER BY id",
                    (primary["file_path"],),
                )
            )
            related: list[ContextRelation] = []
            seen = {primary["file_path"]}
            frontier = [(primary, 1)]
            total_relations = len(connection.execute(
                "SELECT id FROM relations WHERE from_path = ?", (primary["file_path"],),
            ).fetchall())
            while frontier and len(related) < MAX_CONTEXT_RELATED:
                document, level = frontier.pop(0)
                if level > depth:
                    continue
                rows = connection.execute(
                    "SELECT to_name, relation_type FROM relations WHERE from_path = ? "
                    "ORDER BY id",
                    (document["file_path"],),
                ).fetchall()
                for row in rows:
                    target = self._document_by_name(row["to_name"])
                    if target is None or target["file_path"] in seen:
                        continue
                    seen.add(target["file_path"])
                    related.append(ContextRelation(
                        type=target["note_type"],
                        title=target["title"],
                        permalink=target["permalink"],
                        file_path=target["file_path"],
                        depth=level,
                        relation_type=row["relation_type"],
                        to_name=row["to_name"],
                    ))
                    if level < depth:
                        frontier.append((target, level + 1))
                    if len(related) >= MAX_CONTEXT_RELATED:
                        break
            item = ContextItem(
                primary_result=ContextEntity(
                    type=primary["note_type"],
                    title=primary["title"],
                    permalink=primary["permalink"],
                    file_path=primary["file_path"],
                ),
                related_results=tuple(related),
                observations=observations,
            )
            return ContextResult(
                results=(item,),
                metadata=ContextMetadata(
                    uri=f"memory://{primary['permalink']}",
                    depth=depth,
                    primary_count=1,
                    related_count=len(related),
                    total_observations=len(observations),
                    total_relations=total_relations,
                    has_more=total_relations > len(related),
                ),
            )
