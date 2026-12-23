import asyncio
import hashlib
import json
import os
import re
import tempfile
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

from filelock import FileLock, Timeout

from memweave import __version__
from memweave.diagnostics import (
    CLIENT_BOOTSTRAP_CHANNELS, UNIVERSAL_TOOL_COUNT, DiagnosticError, Diagnostics,
)
from memweave.integrations import (
    CURSOR_HOOK_EVENTS, CURSOR_LEGACY_HOOK_EVENTS, client_configuration, server_command,
)
from memweave.services import Service


UNIVERSAL_TOOLSET = "universal"
INSTALLED_TOOLSETS = (None, "core", "full", UNIVERSAL_TOOLSET)


def fingerprint(content):
    return hashlib.sha256(content).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class ProjectFiles:
    def __init__(self, root, directory=".cursor"):
        root = Path(root).expanduser()
        if not root.is_absolute() or not root.is_dir() or root.is_symlink() or root.is_junction():
            raise DiagnosticError("RECORD_INVALID", "Use an existing absolute project root without links.")
        self.root = root.resolve()
        self.cursor = self.root / directory

    def path(self, relative):
        path = self.cursor / relative
        chain = []
        for parent in (path, *path.parents):
            if parent == self.root:
                break
            chain.append(parent)
        for candidate in reversed(chain):
            if candidate.is_symlink() or candidate.is_junction():
                raise DiagnosticError("SETUP_CONFLICT", "Linked configuration paths are not supported.")
        if not path.resolve().is_relative_to(self.cursor.resolve()):
            raise DiagnosticError("SETUP_CONFLICT", "Project configuration path escapes .cursor.")
        return path

    def read(self, relative):
        path = self.path(relative)
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > 262144:
            raise DiagnosticError("CONFIG_INVALID", f"Invalid or oversized project file: {relative}.")
        return path.read_bytes()

    def load(self, relative):
        content = self.read(relative)
        if content is None:
            return {}
        try:
            value = json.loads(content.decode("utf-8-sig"))
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, UnicodeError, RecursionError) as error:
            raise DiagnosticError("CONFIG_INVALID", f"Invalid UTF-8 JSON object: {relative}.") from error


def cursor_global_mcp_path(global_base=None):
    base = Path(global_base or Path.home()).expanduser().resolve()
    return base / ".cursor" / "mcp.json"


def cursor_global_skill_path(global_base=None):
    base = Path(global_base or Path.home()).expanduser().resolve()
    return base / ".cursor" / "skills" / "memweave-continuity" / "SKILL.md"


def cursor_manifest_scope(manifest):
    return manifest.get("mcp_scope") or "project"


def resolve_cursor_scope(manifest, mcp_scope=None):
    if mcp_scope is None:
        return cursor_manifest_scope(manifest)
    if mcp_scope not in ("local", "project", "user"):
        raise DiagnosticError("RECORD_INVALID", "Cursor MCP scope must be project or user.")
    return "user" if mcp_scope == "user" else "project"


def load_manifest(project):
    manifest = project.load("memweave.json")
    allowed_events = set(CURSOR_HOOK_EVENTS) | set(CURSOR_LEGACY_HOOK_EVENTS)
    if manifest and (
        manifest.get("format") != 1 or manifest.get("toolset") not in INSTALLED_TOOLSETS
        or manifest.get("mcp_scope", "project") not in ("project", "user")
        or manifest.get("root") != str(project.root)
        or not isinstance(manifest.get("home"), str)
        or not isinstance(manifest.get("resources"), dict)
        or not isinstance(manifest.get("hooks"), dict)
        or not isinstance(manifest.get("version"), str)
        or not isinstance(manifest.get("server"), dict)
    ):
        raise DiagnosticError("CONFIG_INVALID", "Invalid MemWeave installation manifest; preserve it before repairing.")
    if manifest and (
        not Path(manifest["home"]).is_absolute()
        or (
            cursor_manifest_scope(manifest) == "user"
            and len(manifest["resources"]) != 1
        )
        or (
            cursor_manifest_scope(manifest) != "user"
            and (len(manifest["resources"]) != 2
                 or "skills/memweave-continuity/SKILL.md" not in manifest["resources"])
        )
        or not set(manifest["hooks"]).issubset(allowed_events)
        or any(not entries for entries in manifest["hooks"].values())
        or any(not isinstance(entries, list) or any(
            not isinstance(entry, dict) or not isinstance(entry.get("command"), str) for entry in entries
        ) for entries in manifest["hooks"].values())
        or any(relative not in (
            "skills/memweave-continuity/SKILL.md", "rules/memweave.mdc", "rules/memweave-trial.mdc"
        ) or not isinstance(resource, dict) or type(resource.get("managed")) is not bool
            or not isinstance(resource.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", resource["sha256"])
            for relative, resource in manifest["resources"].items())
    ):
        raise DiagnosticError("CONFIG_INVALID", "Invalid nested installation metadata; preserve it before repairing.")
    return manifest


def selected_home(home, manifest):
    return Path(home or manifest.get("home") or Path.home() / ".memweave").expanduser().resolve()


STARTUP_FALLBACK = (
    "- 如果本回合没有看到 MemWeave 启动块，不要假设没有任务或等待 Hook：确认工具列表，"
    "再 system_status → workspace_prepare（必要时 task_read 当前任务），核对实际文件/测试后继续。\n"
)

CORRECTION_CHECKPOINT = (
    "- 用户纠正、取消旧决定或新证据推翻当前方案时，先对比目标与验收：同一目标内写检查点替换旧结论；"
    "目标变了就关闭旧任务并新建，再修正受影响的知识。\n"
)


def rule_text(root, mcp_scope="project"):
    skill_ref = (
        "全局 memweave-continuity SKILL"
        if mcp_scope == "user"
        else ".cursor/skills/memweave-continuity/SKILL.md"
    )
    return (
        "---\ndescription: MemWeave 项目记忆与接续。\nalwaysApply: true\n---\n\n"
        "# MemWeave\n\n"
        f"- 项目根目录为 `{root}`，遵守项目及子项目已有规则。\n"
        f"- MemWeave 的 {UNIVERSAL_TOOL_COUNT} 工具核心、任务与知识模型、项目身份与客户端无关；Cursor 的项目资源和 Hook "
        "只是适配。本 always-on Rule 是必需的启动通道，sessionStart Hook 只是 best-effort，不能替代本 Rule；"
        "仅出现 memweave_* 工具而没有本 Rule 时，不算完整接入。这不是额外功能层级。\n"
        "- 首次接续或新建任务后在回复开头显示一行 `MemWeave · 任务 <id> · <下一步>`；"
        "无任务时显示 `MemWeave · 尚未建立任务`，不要每轮重复。\n"
        "- 宿主可能给工具名加前缀；按完整名称是否以 memweave_system_status / "
        "memweave_workspace_prepare 结尾判断可用性，调用时用完整名称，"
        "不要把“裸名未出现”误判为 MCP 未加载。\n"
        "- 任何状态、接续请求和首轮/恢复路径，必须先确认当前工具列表已出现 "
        "memweave_system_status → memweave_workspace_prepare（必要时 task_read）再调用；"
        "尚未出现时不得凭本规则凭空发起工具调用。prepare 给出唯一下一步之前，"
        "禁止打开 PLAN.md、全仓搜索或大范围结构扫描，不得用 CLI/Python 绕过 MCP 硬门，"
        "未 prepare 前其他项目工具返回 PREPARE_REQUIRED。\n"
        "- 多步任务在 prepare 后必须落实任务归属：续接匹配的 current 任务，或调用 memweave_task_open 建新任务；"
        "禁止只调一次 inspect 就空手推进长任务。\n"
        "- 返回 registration_required 时静默跳过：不显示状态行、不建任务，除非用户要求否则不调用 project_register。\n"
        "- 默认删除，不默认保留：只晋升跨任务稳定、删掉会明显更容易重复犯错的约束，"
        "并重写为单一不变量；任务进度、版本快照留在任务记录。状态、接续先用 reboot 摘要与 task_read。\n"
        + STARTUP_FALLBACK +
        CORRECTION_CHECKPOINT +
        "- Hook 只做会话开始/结束与中断清理；检索与检查点直接用常驻 MCP。"
        "Cursor 没有压缩 Hook，恢复依赖首轮回退，不声称与有 Hook 的宿主完全等价。\n"
        "- 同一请求内的非破坏性步骤要连续完成，不因完成一个子步骤或保存检查点就交回控制权；"
        "只有完成、真实阻塞、必须决策或破坏性操作才返回，检查点静默维护。\n"
        f"- 按 {skill_ref} 在重要发现、失败和验证后写检查点；"
        "当前用户要求优先；不保存凭据或完整对话，不把未运行的验证标为通过。\n"
    ).encode("utf-8")


def owns_cursor_hook(entry):
    command = entry.get("command", "") if isinstance(entry, dict) else ""
    return isinstance(command, str) and bool(
        re.search(r"""['"]?memweave['"]?\s+['"]?hook\b""", command)
    )


def merged_ignore(project, relative, lines):
    """Append only missing ignore lines; never rewrite the user's own entries."""
    content = project.read(relative)
    try:
        text = content.decode("utf-8-sig") if content is not None else ""
    except UnicodeError as error:
        raise DiagnosticError("CONFIG_INVALID", f"Cannot merge non-UTF-8 ignore file: {relative}.") from error
    additions = [line for line in lines if line not in text.splitlines()]
    if additions:
        text += ("" if not text or text.endswith("\n") else "\n") + "\n".join(additions) + "\n"
    return text.encode("utf-8")


def cursor_ignore_lines(manifest, rule_managed=None, mcp_scope=None):
    scope = mcp_scope or cursor_manifest_scope(manifest)
    if scope == "user":
        lines = ["/.gitignore", "/hooks.json", "/memweave.json", "/memweave-backups/"]
    else:
        lines = [
            "/.gitignore", "/mcp.json", "/hooks.json", "/memweave.json",
            "/memweave-backups/", "/skills/memweave-continuity/",
        ]
    if rule_managed is None:
        rule_managed = "rules/memweave.mdc" in manifest.get("resources", {})
    if rule_managed:
        lines.append("/rules/memweave.mdc")
    return lines


def installation_plan(project, home, toolset, manifest, mcp_scope=None):
    scope = mcp_scope or cursor_manifest_scope(manifest)
    server = server_command(home)
    if scope != "user":
        mcp = project.load("mcp.json")
        servers = mcp.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise DiagnosticError("CONFIG_INVALID", "mcpServers must be an object.")
        existing = servers.get("memweave")
        if existing is not None and existing not in (server, manifest.get("server")):
            raise DiagnosticError("SETUP_CONFLICT", "MemWeave MCP entry differs; preserve or merge the existing entry.")
        servers["memweave"] = server
    configuration = project.load("hooks.json")
    if configuration.get("version", 1) != 1:
        raise DiagnosticError("CONFIG_INVALID", "Unsupported Cursor Hooks version.")
    configuration["version"] = 1
    hooks = configuration.setdefault("hooks", {})
    if not isinstance(hooks, dict) or any(
        not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries)
        for entries in hooks.values()
    ):
        raise DiagnosticError("CONFIG_INVALID", "Hook events must contain arrays of objects.")
    generated = json.loads(client_configuration("cursor", "hooks", home))["hooks"]
    previous = manifest.get("hooks", {})
    for event in set(previous) - set(generated):
        retained = []
        for entry in hooks.get(event, []):
            if entry in previous[event]:
                continue
            if owns_cursor_hook(entry):
                raise DiagnosticError("SETUP_CONFLICT", f"Modified or unknown MemWeave Hook: {event}.")
            retained.append(entry)
        if retained:
            hooks[event] = retained
        else:
            hooks.pop(event, None)
    for event, entries in generated.items():
        known = previous.get(event, []) + entries
        retained = []
        for entry in hooks.get(event, []):
            if entry in known:
                continue
            if owns_cursor_hook(entry):
                raise DiagnosticError("SETUP_CONFLICT", f"Modified or unknown MemWeave Hook: {event}.")
            retained.append(entry)
        hooks[event] = retained + entries
    skill_path = "skills/memweave-continuity/SKILL.md"
    rule_path = "rules/memweave.mdc"
    external_rule = (
        rule_path not in manifest.get("resources", {}) and project.read(rule_path) is None
        and project.read("rules/memweave-trial.mdc") is not None
    )
    if external_rule:
        rule_path = "rules/memweave-trial.mdc"
    resources = {
        rule_path: project.read(rule_path) if external_rule else rule_text(project.root, mcp_scope=scope),
    }
    if scope != "user":
        resources = {
            skill_path: files("memweave").joinpath("skills", "memweave-continuity", "SKILL.md").read_bytes(),
            **resources,
        }
    ownership = {}
    ignored = cursor_ignore_lines(manifest, rule_managed=not external_rule, mcp_scope=scope)
    desired = {
        ".gitignore": merged_ignore(project, ".gitignore", ignored),
        "hooks.json": json_bytes(configuration),
    }
    if scope != "user":
        desired["mcp.json"] = json_bytes(mcp)
    for relative, content in resources.items():
        current = project.read(relative)
        old = manifest.get("resources", {}).get(relative, {})
        managed = not (relative == rule_path and external_rule)
        if managed and current is not None and current != content and fingerprint(current) != old.get("sha256"):
            raise DiagnosticError("SETUP_CONFLICT", f"Resource was modified; merge it before setup: {relative}.")
        desired[relative] = content
        ownership[relative] = {"sha256": fingerprint(content), "managed": managed}
    updated = dict(
        format=1, version=__version__, root=str(project.root), home=str(home),
        toolset=UNIVERSAL_TOOLSET,
        server=server, hooks=generated, resources=ownership,
    )
    if scope == "user":
        updated["mcp_scope"] = "user"
    desired["memweave.json"] = json_bytes(updated)
    return {relative: (project.read(relative), content) for relative, content in desired.items()
            if project.read(relative) != content}


def replace_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".memweave-", dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def apply_plan(project, plan, backup_prefix="memweave-backups"):
    backup = backup_prefix + "/" + uuid4().hex if any(old is not None for old, _ in plan.values()) else None
    for relative, (old, content) in plan.items():
        if project.read(relative) != old:
            raise DiagnosticError("SETUP_CONFLICT", "Project configuration changed during setup; retry.")
        if backup and old is not None:
            replace_file(project.path(backup + "/" + relative), old)
    applied = []
    try:
        for relative, (old, content) in plan.items():
            if project.read(relative) != old:
                raise DiagnosticError("SETUP_CONFLICT", "Project configuration changed during setup; retry.")
            replace_file(project.path(relative), content)
            applied.append(relative)
    except (OSError, DiagnosticError):
        for relative in reversed(applied):
            old, content = plan[relative]
            if project.read(relative) == content:
                if old is None:
                    project.path(relative).unlink()
                else:
                    replace_file(project.path(relative), old)
        raise
    return str(project.path(backup)) if backup else None


def apply_uninstall_plan(project, plan, backup_prefix="memweave-backups"):
    backup = backup_prefix + "/" + uuid4().hex if any(old is not None for old, _ in plan.values()) else None
    if backup:
        for relative, (old, _) in plan.items():
            if old is not None:
                replace_file(project.path(backup + "/" + relative), old)
    applied = []
    try:
        for relative, (old, new) in plan.items():
            if project.read(relative) != old:
                raise DiagnosticError("SETUP_CONFLICT", "Project configuration changed during uninstall; retry.")
            path = project.path(relative)
            if new is None:
                path.unlink(missing_ok=True)
                parent = path.parent
                stop = project.cursor.resolve()
                while parent != stop and parent.is_relative_to(stop):
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            else:
                replace_file(path, new)
            applied.append((relative, old, new))
    except (OSError, DiagnosticError):
        for relative, old, new in reversed(applied):
            path = project.path(relative)
            if old is not None:
                replace_file(path, old)
            elif new is not None:
                path.unlink(missing_ok=True)
        raise
    return str(project.path(backup)) if backup else None


def setup_cursor(root, home=None, toolset=None, *, global_base=None, mcp_scope=None):
    project = ProjectFiles(root)
    manifest = load_manifest(project)
    home = selected_home(home, manifest)
    scope = resolve_cursor_scope(manifest, mcp_scope)
    installation_plan(project, home, toolset, manifest, mcp_scope=scope)
    project.cursor.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(project.path(".memweave-setup.lock"), timeout=3):
            manifest = load_manifest(project)
            scope = resolve_cursor_scope(manifest, mcp_scope)
            plan = installation_plan(project, home, toolset, manifest, mcp_scope=scope)
            service = Service(home)
            service.initialize()
            service.project_register(
                str(project.root), project.root.name,
                "setup-" + fingerprint(str(project.root).encode("utf-8")),
            )
            backup = apply_plan(project, plan)
    except Timeout as error:
        raise DiagnosticError("LOCK_BUSY", "Another setup is running; retry after it finishes.") from error
    return dict(state="installed" if plan else "up_to_date", version=__version__, root=str(project.root),
                home=str(home), toolset=UNIVERSAL_TOOLSET, tool_count=UNIVERSAL_TOOL_COUNT,
                mcp_scope=scope,
                bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["cursor"],
                changed_files=list(plan), backup_directory=backup, desktop_verification="unverified")


def uninstall_cursor(root, home=None, *, global_base=None, mcp_scope=None, dry_run=False, force=False):
    from memweave.clients.base import remove_managed_host_config

    project = ProjectFiles(root)
    manifest = load_manifest(project)
    scope = resolve_cursor_scope(manifest, mcp_scope)
    selected = selected_home(home, manifest)
    base_report = dict(
        version=__version__, client="cursor", root=str(project.root), home=str(selected),
        mcp_scope=scope, toolset=UNIVERSAL_TOOLSET, tool_count=UNIVERSAL_TOOL_COUNT,
        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["cursor"],
        desktop_verification="unverified", data_preserved=True,
    )
    if not manifest:
        return dict(
            **base_report, state="not_installed", dry_run=bool(dry_run),
            removed_files=[], updated_files=[], backup_directory=None,
            notes=["No MemWeave installation manifest found for this project."],
        )
    plan = {}
    notes = []
    for relative, resource in manifest.get("resources", {}).items():
        if not resource.get("managed", True):
            continue
        old = project.read(relative)
        if old is None:
            continue
        if not force and fingerprint(old) != resource["sha256"]:
            raise DiagnosticError("SETUP_CONFLICT", f"Managed resource was modified: {relative}.")
        plan[relative] = (old, None)
    hooks_old = project.read("hooks.json")
    if hooks_old is not None:
        configuration = project.load("hooks.json")
        hooks = configuration.get("hooks")
        if isinstance(hooks, dict):
            previous = manifest.get("hooks", {})
            generated = json.loads(client_configuration("cursor", "hooks", selected))["hooks"]
            changed = False
            for event in list(hooks):
                entries = hooks.get(event) if isinstance(hooks.get(event), list) else []
                retained = []
                for entry in entries:
                    if entry in previous.get(event, []) or entry in generated.get(event, []):
                        changed = True
                        continue
                    if owns_cursor_hook(entry):
                        if not force:
                            raise DiagnosticError("SETUP_CONFLICT", f"Modified or unknown MemWeave Hook: {event}.")
                        changed = True
                        continue
                    retained.append(entry)
                if retained:
                    hooks[event] = retained
                else:
                    hooks.pop(event, None)
                    changed = True
            if changed:
                if not hooks and set(configuration.keys()) <= {"version", "hooks"}:
                    plan["hooks.json"] = (hooks_old, None)
                else:
                    plan["hooks.json"] = (hooks_old, json_bytes(configuration))
    if scope != "user":
        mcp_old = project.read("mcp.json")
        if mcp_old is not None:
            mcp_new = remove_managed_host_config(project, "mcp.json", manifest.get("server"), force=force)
            if mcp_new != mcp_old:
                plan["mcp.json"] = (mcp_old, mcp_new)
    else:
        notes.append("Global Cursor MCP and Skill are left untouched; remove manually if no longer needed.")
    manifest_old = project.read("memweave.json")
    if manifest_old is not None:
        plan["memweave.json"] = (manifest_old, None)
    removed = sorted(relative for relative, (_, new) in plan.items() if new is None)
    updated = sorted(relative for relative, (_, new) in plan.items() if new is not None)
    if dry_run:
        return dict(
            **base_report, state="dry_run" if plan else "not_installed",
            dry_run=True, removed_files=removed, updated_files=updated,
            backup_directory=None, notes=notes,
        )
    backup = apply_uninstall_plan(project, plan)
    return dict(
        **base_report, state="uninstalled" if plan else "not_installed",
        dry_run=False, removed_files=removed, updated_files=updated,
        backup_directory=backup, notes=notes,
    )


async def probe_installation(server, root):
    from memweave.stdio_client import StdioMCPClient

    async with asyncio.timeout(25):
        async with StdioMCPClient(server, read_timeout=10.0, cwd=str(root)) as client:
            tools = (await client.list_tools()).tools
            status = await client.call_tool("memweave_system_status")
            prepared = await client.call_tool("memweave_workspace_prepare", {"root": str(root), "intent": "inspect"})
            if status.is_error or prepared.is_error:
                raise DiagnosticError("PROBE_FAILED", "Configured service rejected the read-only self-check.")
            data = status.structured_content["data"]
            workspace = prepared.structured_content["data"]
            if workspace["state"] != "ready":
                raise DiagnosticError("PROBE_FAILED", "Configured service cannot prepare the registered workspace.")
            return dict(version=data["version"], toolset=data["toolset"], tool_count=len(tools),
                        home=data["home"], active_task_count=len(workspace["tasks"]))


def check_installation(root, home=None, probe=False, *, global_base=None, mcp_scope=None):
    project = ProjectFiles(root)
    checks = []
    scope = "user" if mcp_scope == "user" else "project"

    def check(name, passed, message, fix=None):
        checks.append(dict(name=name, state="ok" if passed else "error", message=message,
                           fix="" if passed else fix or "使用同一记忆库重新运行 memweave setup --root <项目目录>。"))

    try:
        manifest = load_manifest(project)
        scope = resolve_cursor_scope(manifest, mcp_scope)
        home = selected_home(home, manifest)
        check("installation", bool(manifest), "项目安装清单存在。")
        if not manifest:
            return dict(state="needs_attention", version=__version__, root=str(project.root), home=str(home),
                        checks=checks, mcp_scope=scope,
                        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["cursor"],
                        protocol_verification="not_run", desktop_verification="unverified")
        check("version", manifest["version"] == __version__, "接入资源版本与当前安装包一致。")
        server = manifest.get("server", {})
        check("server_command", server == server_command(home),
              "服务命令、参数和环境必须匹配当前 MemWeave 安装环境。")
        check("interpreter", isinstance(server.get("command"), str) and Path(server["command"]).is_file(),
              "配置中的 Python 解释器路径存在。")
        check("home", str(home) == manifest["home"], "当前记忆库与安装清单一致。")
        if scope == "user":
            global_mcp_path = cursor_global_mcp_path(global_base)
            global_server = None
            try:
                document = json.loads(global_mcp_path.read_text(encoding="utf-8-sig")) if global_mcp_path.is_file() else {}
                global_servers = document.get("mcpServers", {}) if isinstance(document, dict) else {}
                global_server = global_servers.get("memweave") if isinstance(global_servers, dict) else None
            except (OSError, UnicodeError, ValueError, TypeError):
                global_server = None
            project_mcp = project.load("mcp.json")
            project_servers = project_mcp.get("mcpServers", {}) if isinstance(project_mcp, dict) else {}
            project_entry = project_servers.get("memweave") if isinstance(project_servers, dict) else None
            check(
                "mcp",
                global_server == server and project_entry in (None, server),
                "全局 Cursor MCP 配置与安装清单一致，且项目内无冲突条目。",
            )
        else:
            mcp = project.load("mcp.json")
            check("mcp", mcp.get("mcpServers", {}).get("memweave") == server, "项目 MCP 配置与安装清单一致。")
        hooks = project.load("hooks.json")
        expected_hooks = json.loads(client_configuration("cursor", "hooks", home))["hooks"]
        check(
            "hooks",
            manifest["hooks"] == expected_hooks
            and hooks.get("version") == 1
            and isinstance(hooks.get("hooks"), dict)
            and all(
                all(entry in hooks["hooks"].get(event, []) for entry in entries)
                for event, entries in expected_hooks.items()
            )
            and all(
                not owns_cursor_hook(entry) or entry in expected_hooks.get(event, [])
                for event, entries in hooks.get("hooks", {}).items() for entry in entries
            ),
            "受管 Hook 定义完整、与安装清单一致且没有旧的高频事件。",
        )
        ignore_content = project.read(".gitignore")
        try:
            ignore_text = ignore_content.decode("utf-8-sig") if ignore_content is not None else ""
        except UnicodeError:
            ignore_text = ""
        ignore_lines = set(ignore_text.splitlines())
        check(
            "gitignore",
            all(line in ignore_lines for line in cursor_ignore_lines(manifest, mcp_scope=scope)),
            "Cursor 本机受管文件与备份目录已加入 .cursor/.gitignore。",
        )
        expected_skill = files("memweave").joinpath(
            "skills", "memweave-continuity", "SKILL.md"
        ).read_bytes()
        expected_rule = rule_text(project.root, mcp_scope=scope)
        expected_hashes = {
            "rules/memweave.mdc": fingerprint(expected_rule),
        }
        if scope != "user":
            expected_hashes["skills/memweave-continuity/SKILL.md"] = fingerprint(expected_skill)
        manifest_resources_match = all(
            resource["sha256"]
            == expected_hashes.get(relative, fingerprint(project.read(relative) or b""))
            for relative, resource in manifest["resources"].items()
        )
        check(
            "manifest",
            manifest["version"] == __version__
            and manifest["server"] == server
            and manifest["hooks"] == expected_hooks
            and manifest["home"] == str(home)
            and manifest.get("toolset") == UNIVERSAL_TOOLSET
            and cursor_manifest_scope(manifest) == scope
            and manifest_resources_match,
            "安装清单与当前服务、Hook、通用工具面和包内资源一致。",
        )
        if scope == "user":
            global_skill = cursor_global_skill_path(global_base)
            check(
                "skill",
                global_skill.is_file() and global_skill.read_bytes() == expected_skill,
                "全局 Cursor Skill 存在且与当前包内资源一致。",
            )
        for relative, resource in manifest["resources"].items():
            content = project.read(relative)
            name = "skill" if relative.endswith("SKILL.md") else "rule"
            expected = expected_hashes.get(relative)
            passed = content is not None and (
                not resource["managed"]
                or (fingerprint(content) == expected if expected else
                    fingerprint(content) == resource["sha256"])
            )
            if scope == "user" and name == "skill":
                continue
            check(name, passed, "资源存在且受管内容与当前包一致。",
                  "资源缺失时运行 setup；如有自定义修改，请先备份合并，再运行 setup。")
        status = Diagnostics(home).status()["data"]
        check("memory_home", status["initialized"] and status["task_memory"] == "available",
              "记忆库已经初始化且业务存储可用。")
        if status["initialized"] and status["task_memory"] == "available":
            prepared = Service(home).workspace_prepare(str(project.root), intent="inspect")
            check("project", prepared["state"] == "ready", "项目根目录或同仓库 worktree 已登记。")
    except (DiagnosticError, KeyError, TypeError, AttributeError) as error:
        check("configuration", False, error.code if isinstance(error, DiagnosticError) else "Invalid installation data.")
    output = dict(state="ready" if all(item["state"] == "ok" for item in checks) else "needs_attention",
                  version=__version__, root=str(project.root), home=str(home) if home else None,
                  toolset=UNIVERSAL_TOOLSET if "manifest" in locals() and manifest else None,
                  tool_count=UNIVERSAL_TOOL_COUNT, mcp_scope=scope,
                  bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["cursor"],
                  checks=checks, protocol_verification="not_run", desktop_verification="unverified",
                  required_actions=[
                      "在 Cursor 当前项目首次启用一次 MemWeave MCP；同一项目后续会话应复用该开关。"
                      "Cursor 可能给工具名加项目前缀（如 "
                      "project-0-<project>-memweave-memweave_*）；按完整名称的 memweave_* 后缀识别，"
                      "调用时使用列表中的完整名称。若没有任何工具名以 memweave_* 结尾，再检查项目级 MCP 开关；"
                      "本 always-on Rule 是启动通道，sessionStart Hook 是 best-effort；"
                      "启动 Hook 的会话状态只表示上下文已由 Hook 输出，不代表模型已收到；"
                      "只有 MCP 工具而 Rule 缺失时不算完整接入；"
                      "工具可用时首轮调用 workspace_prepare。"
                  ])
    if probe and output["state"] == "ready":
        try:
            verified = asyncio.run(probe_installation(server, project.root))
            valid = (verified["version"] == __version__ and verified["toolset"] == UNIVERSAL_TOOLSET
                     and verified["tool_count"] == output["tool_count"] and Path(verified["home"]) == home)
            check("protocol", valid, "Configured service version, universal tool surface, root and memory home verified.")
            if valid:
                output.update(protocol_verification="stdlib_stdio", active_task_count=verified["active_task_count"])
        except Exception:
            check("protocol", False, "Configured stdio service could not complete the self-check.")
        output["state"] = "ready" if all(item["state"] == "ok" for item in checks) else "needs_attention"
    return output
