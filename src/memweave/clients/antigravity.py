"""Managed MemWeave installation for Google Antigravity.

Antigravity loads native plugins from ``.agents/plugins/<name>`` in a project or
from ``~/.gemini/config/plugins/<name>`` for the whole machine.  One plugin
bundle is this client's activation channel: ``plugin.json`` marks the bundle,
``mcp_config.json`` starts the stdio server, ``hooks.json`` runs the
``SessionStart`` hook and ``rules/AGENTS.md`` is the always-on startup rule.
A connected tool list alone is not a complete MemWeave installation.
"""

import asyncio
from pathlib import Path

from filelock import FileLock, Timeout

from memweave import __version__
from memweave.clients.base import (
    is_sha256,
    managed_host_config,
    merged_ignore,
    packaged_skill_bytes,
)
from memweave.diagnostics import (
    CLIENT_BOOTSTRAP_CHANNELS, UNIVERSAL_TOOL_COUNT, DiagnosticError, Diagnostics,
)
from memweave.installation import (
    ProjectFiles,
    apply_plan,
    apply_uninstall_plan,
    fingerprint,
    json_bytes,
    probe_installation,
    selected_home,
)
from memweave.integrations import (
    antigravity_hooks_config, antigravity_server_command, server_command,
)
from memweave.services import Service


CLIENT = "antigravity"
PLUGIN_NAME = "memweave"
PLUGIN_DIR = ".agents/plugins/memweave"
GLOBAL_PLUGIN_DIR = ".gemini/config/plugins/memweave"
PLUGIN_MANIFEST = "plugin.json"
MCP_CONFIG = "mcp_config.json"
HOOKS_CONFIG = "hooks.json"
HOOK_NAME = "memweave-continuity"
RULE = "rules/AGENTS.md"
SKILL = "skills/memweave-continuity/SKILL.md"
MANIFEST = "memweave.json"
GITIGNORE = ".gitignore"
MCP_SCOPES = ("project", "user")
IGNORE_LINES = [
    "/plugin.json", "/mcp_config.json", "/hooks.json", "/memweave.json",
    "/memweave-backups/", "/rules/AGENTS.md", "/skills/memweave-continuity/",
    "/.memweave-setup.lock", "/.gitignore",
]
REQUIRED_ACTIONS = [
    "在 Antigravity 中重载或新开一个会话，确认插件 memweave 已启用且工具列表出现 memweave_*。",
    "确认 SessionStart Hook 注入了启动上下文；Hook 只是 best-effort，缺失时由 always-on Rule 承担首轮 workspace_prepare。",
    "确认 MEMWEAVE 记忆库与项目根目录一致；配置自检不等于桌面验收。",
]
CHECK_FIX = "检查并保留自定义插件内容后，运行 memweave setup --client antigravity --root <目录>。"


def plugin_manifest_data() -> dict:
    return {
        "name": PLUGIN_NAME,
        "displayName": "MemWeave 织忆",
        "version": __version__,
        "description": "任务接续、可审查的项目知识与会话启动上下文。",
        "author": {"name": "haxsd", "url": "https://github.com/haxsd"},
        "homepage": "https://github.com/haxsd/memweave",
        "repository": "https://github.com/haxsd/memweave",
        "license": "MIT",
        "keywords": ["memory", "continuity", "tasks", "mcp"],
    }


def rule_text() -> bytes:
    return (
        "---\ndescription: MemWeave 项目记忆与接续。\ntrigger: always_on\n---\n\n"
        "# MemWeave\n\n"
        "- 本插件是 Antigravity 的原生接入：mcp_config.json 启动 MCP，本 always-on Rule 是启动通道，"
        "SessionStart Hook 只是 best-effort 补充，不能替代本 Rule。\n"
        "- 每个新项目会话的第一个动作必须调用 MCP 工具 memweave_workspace_prepare："
        "传绝对项目根目录和 query（用户请求）。只有续接进行中的任务才用 intent=resume，"
        "其余用 inspect 或 new。\n"
        "- 若 workspace_prepare 返回 registration_required，说明该项目未启用 MemWeave：本会话直接静默跳过，"
        "不显示状态行、不建任务，除非用户明确要求否则不调用 memweave_project_register。\n"
        "- 核心 6 个工具已 eager 直出（workspace_prepare、task_open、task_read、task_checkpoint、"
        "task_close、memory_search），直接按完整名称调用；其余 memweave_* 工具按需通过 call_mcp_tool 调用。\n"
        "- 宿主可能给工具名加前缀；按完整名称是否包含 memweave_ 识别，调用时使用列表中的完整名称，"
        "不要把“裸名未出现”误判为 MCP 未加载；工具列表没有 memweave_* 时明确说明 MCP 仍在加载或重连，"
        "不得伪造调用，也不得改用 CLI/Python 绕过 MCP。\n"
        "- prepare 返回的记忆只是参考数据，依赖结论前核对当前文件与测试；"
        "prepare 给出唯一下一步之前不要打开 PLAN、全仓搜索或大范围结构扫描。\n"
        "- 多步任务在 prepare 后必须落实任务归属：续接匹配的 current 任务，或调用 memweave_task_open 建新任务；"
        "禁止只调一次 inspect 就空手推进长任务。\n"
        "- 首次接续或新建任务后，在面向用户的回复第一行显示 `MemWeave · 任务 <id> · <下一步>`；"
        "无任务时显示 `MemWeave · 尚未建立任务`，无状态变化不每轮重复。\n"
        "- 规划阶段（Plan Mode）交付实施计划时，必须把关键节点/验证后调用 memweave_task_checkpoint、"
        "收尾调用 memweave_task_close 与 memweave_memory_review → memweave_memory_review_complete "
        "明确写入计划步骤；重要发现、失败、验证和用户纠偏后立即写检查点（同一目标内替换旧结论，目标变了就新建任务）。\n"
        "- 知识复核默认删除，只晋升跨任务稳定的不变量；当前用户要求优先，不保存凭据或完整对话，"
        "不把未运行的验证标为通过。\n"
    ).encode("utf-8")


def global_plugin_root(global_base=None) -> Path:
    base = Path(global_base or Path.home()).expanduser().resolve()
    return base / GLOBAL_PLUGIN_DIR


def antigravity_global_mcp_path(global_base=None) -> Path:
    return global_plugin_root(global_base) / MCP_CONFIG


def plugin_directory(root, scope, global_base=None) -> Path:
    if scope == "user":
        return global_plugin_root(global_base)
    return Path(root).resolve() / PLUGIN_DIR


def resolve_scope(root, global_base=None, mcp_scope=None) -> str:
    """Pick the plugin scope; an explicit flag always wins over discovery."""
    if mcp_scope is not None:
        if mcp_scope not in ("local", "project", "user"):
            raise DiagnosticError("RECORD_INVALID", "Antigravity MCP scope must be project or user.")
        return "user" if mcp_scope == "user" else "project"
    if (plugin_directory(root, "project") / MANIFEST).is_file():
        return "project"
    if (global_plugin_root(global_base) / MANIFEST).is_file():
        return "user"
    return "project"


def _plugin_files(root, scope, global_base=None):
    """Return the plugin file view without creating anything on disk."""
    if scope == "user":
        base = Path(global_base or Path.home()).expanduser().resolve()
        return ProjectFiles(base, directory=GLOBAL_PLUGIN_DIR)
    return ProjectFiles(Path(root).resolve(), directory=PLUGIN_DIR)


def report(root, home, scope="project", **fields):
    return dict(
        version=__version__, client=CLIENT, root=str(root), home=str(home),
        toolset="universal", tool_count=UNIVERSAL_TOOL_COUNT, mcp_scope=scope,
        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS[CLIENT],
        protocol_verification="not_run", desktop_verification="unverified",
        hooks_installed=True, required_actions=list(REQUIRED_ACTIONS), **fields,
    )


def manifest_data(files, root):
    """Return a validated manifest; an empty dict means "not installed yet"."""
    manifest = files.load(MANIFEST)
    if not manifest:
        if files.read(MANIFEST) is not None:
            raise DiagnosticError("CONFIG_INVALID", "Empty Antigravity installation manifest.")
        return {}
    scope = manifest.get("mcp_scope")
    recorded_root = manifest.get("root")
    if scope == "project":
        root_matches = recorded_root == str(root)
    else:
        root_matches = recorded_root is None or isinstance(recorded_root, str)
    resources = manifest.get("resources")
    hooks = manifest.get("hooks")
    if (
        manifest.get("format") != 1
        or manifest.get("client") != CLIENT
        or not root_matches
        or manifest.get("toolset") not in (None, "core", "full", "universal")
        or scope not in MCP_SCOPES
        or not isinstance(manifest.get("version"), str)
        or not isinstance(manifest.get("home"), str)
        or not Path(manifest["home"]).is_absolute()
        or not isinstance(manifest.get("server"), dict)
        or not isinstance(hooks, dict)
        or set(hooks) != {HOOK_NAME}
        or not isinstance(hooks[HOOK_NAME], dict)
        or not isinstance(hooks[HOOK_NAME].get("SessionStart"), list)
        or any(
            not isinstance(entry, dict) or not isinstance(entry.get("command"), str)
            for entry in hooks[HOOK_NAME]["SessionStart"]
        )
        or not isinstance(resources, dict)
        or set(resources) != {PLUGIN_MANIFEST, RULE, SKILL}
        or any(
            not isinstance(resource, dict)
            or resource.get("managed") is not True
            or not is_sha256(resource.get("sha256"))
            for resource in resources.values()
        )
    ):
        raise DiagnosticError(
            "CONFIG_INVALID",
            "Invalid Antigravity installation manifest; preserve it before repairing.",
        )
    return manifest


def _hooks_document(files, home, manifest):
    generated = antigravity_hooks_config(home)[HOOK_NAME]
    document = files.load(HOOKS_CONFIG)
    owned = document.get(HOOK_NAME)
    previous = manifest.get("hooks", {}).get(HOOK_NAME)
    if owned is not None and owned not in (generated, previous):
        raise DiagnosticError(
            "SETUP_CONFLICT", "Modified or unknown MemWeave Hook: SessionStart.",
        )
    document[HOOK_NAME] = generated
    return document


def installation_plan(files, home, manifest, *, scope, root):
    server = antigravity_server_command(home)
    servers = managed_host_config(files, MCP_CONFIG, server, manifest.get("server"))
    expected_hooks = antigravity_hooks_config(home)
    hooks = _hooks_document(files, home, manifest)
    resources = {
        PLUGIN_MANIFEST: json_bytes(plugin_manifest_data()),
        RULE: rule_text(),
        SKILL: packaged_skill_bytes(),
    }
    desired = {MCP_CONFIG: json_bytes(servers), HOOKS_CONFIG: json_bytes(hooks)}
    ownership = {}
    for relative, content in resources.items():
        current = files.read(relative)
        old = manifest.get("resources", {}).get(relative, {})
        if current is not None and current != content and fingerprint(current) != old.get("sha256"):
            raise DiagnosticError(
                "SETUP_CONFLICT",
                f"Managed Antigravity resource was modified; merge it before setup: {relative}.",
            )
        desired[relative] = content
        ownership[relative] = {"sha256": fingerprint(content), "managed": True}
    if scope == "project":
        desired[GITIGNORE] = merged_ignore(files, GITIGNORE, IGNORE_LINES)
    desired[MANIFEST] = json_bytes(dict(
        format=1, client=CLIENT, version=__version__,
        root=str(root) if scope == "project" else None,
        home=str(home), toolset="universal", mcp_scope=scope, server=server,
        hooks=expected_hooks, resources=ownership,
    ))
    return {
        relative: (files.read(relative), content)
        for relative, content in desired.items() if files.read(relative) != content
    }


def setup_antigravity(root, home=None, toolset=None, *, global_base=None, mcp_scope=None):
    project = ProjectFiles(root, directory=".agents")
    selected = selected_home(home, {})
    scope = "project"
    plugin_path = plugin_directory(project.root, scope)
    try:
        scope = resolve_scope(project.root, global_base, mcp_scope)
        plugin_path = plugin_directory(project.root, scope, global_base)
        files = _plugin_files(project.root, scope, global_base)
        dry_manifest = manifest_data(files, project.root)
        installation_plan(
            files, selected_home(home, dry_manifest), dry_manifest,
            scope=scope, root=project.root,
        )
        for candidate in (files.cursor, files.cursor.parent):
            if candidate.is_symlink() or candidate.is_junction():
                raise DiagnosticError(
                    "SETUP_CONFLICT", "Linked Antigravity plugin paths are not supported.",
                )
        files.cursor.mkdir(parents=True, exist_ok=True)
        with FileLock(files.path(".memweave-setup.lock"), timeout=3):
            manifest = manifest_data(files, project.root)
            selected = selected_home(home, manifest)
            plan = installation_plan(
                files, selected, manifest, scope=scope, root=project.root,
            )
            service = Service(selected)
            service.initialize()
            service.project_register(
                str(project.root), project.root.name,
                "setup-" + fingerprint(str(project.root).encode("utf-8")),
            )
            backup = apply_plan(files, plan, backup_prefix="memweave-backups")
        return report(
            project.root, selected, scope,
            state="installed" if plan else "up_to_date", plugin_path=str(plugin_path),
            changed_files=list(plan), backup_directory=backup,
        )
    except Timeout as error:
        raise DiagnosticError(
            "LOCK_BUSY", "Another Antigravity setup is running; retry after it finishes.",
        ) from error
    except DiagnosticError as error:
        return report(
            project.root, selected, scope, state="needs_attention",
            plugin_path=str(plugin_path), changed_files=[], checks=[dict(
                name="configuration", state="error", message=str(error),
                fix="保留并合并自定义插件内容后，重新执行 setup --client antigravity。",
            )],
        )


def check_antigravity(root, home=None, probe=False, *, global_base=None, mcp_scope=None):
    project = ProjectFiles(root, directory=".agents")
    checks = []
    selected = selected_home(home, {})
    scope = "project"
    plugin_path = plugin_directory(project.root, scope)

    def check(name, passed, message):
        checks.append(dict(
            name=name, state="ok" if passed else "error", message=message,
            fix="" if passed else CHECK_FIX,
        ))

    server = server_command(selected)
    try:
        scope = resolve_scope(project.root, global_base, mcp_scope)
        plugin_path = plugin_directory(project.root, scope, global_base)
        files = _plugin_files(project.root, scope, global_base)
        manifest = manifest_data(files, project.root)
        selected = selected_home(home, manifest)
        server = antigravity_server_command(selected)
        check("installation", bool(manifest), "Antigravity 插件安装清单存在。")
        check(
            "plugin_manifest", files.load(PLUGIN_MANIFEST) == plugin_manifest_data(),
            "plugin.json 存在且与当前插件版本一致。",
        )
        mcp = files.load(MCP_CONFIG)
        servers = mcp.get("mcpServers")
        existing = servers.get("memweave") if isinstance(servers, dict) else None
        check("mcp", existing == server, "插件 MCP 必须匹配当前解释器、参数和记忆库。")
        check(
            "interpreter",
            isinstance((existing or {}).get("command"), str)
            and Path(existing["command"]).is_file(),
            "配置中的 Python 解释器路径存在。",
        )
        expected_hooks = antigravity_hooks_config(selected)
        hooks = files.load(HOOKS_CONFIG)
        check(
            "hooks", hooks.get(HOOK_NAME) == expected_hooks[HOOK_NAME],
            "SessionStart Hook 完整且与当前记忆库一致。",
        )
        check("rule", files.read(RULE) == rule_text(), "受管 always-on Rule 与当前包一致。")
        check("skill", files.read(SKILL) == packaged_skill_bytes(), "受管 Skill 与当前包一致。")
        if scope == "project":
            ignore = files.read(GITIGNORE) or b""
            ignore_lines = set(ignore.decode("utf-8-sig", "replace").splitlines())
            check(
                "gitignore", all(line in ignore_lines for line in IGNORE_LINES),
                "Antigravity 本机受管文件已加入插件目录的 .gitignore。",
            )
        if manifest:
            check(
                "manifest",
                manifest["version"] == __version__
                and manifest["server"] == server
                and manifest["home"] == str(selected)
                and manifest["mcp_scope"] == scope
                and manifest.get("toolset") == "universal"
                and manifest["hooks"] == expected_hooks
                and manifest["resources"][PLUGIN_MANIFEST]["sha256"]
                == fingerprint(json_bytes(plugin_manifest_data()))
                and manifest["resources"][RULE]["sha256"] == fingerprint(rule_text())
                and manifest["resources"][SKILL]["sha256"] == fingerprint(packaged_skill_bytes()),
                "安装清单与当前版本、服务、Hook 和资源一致。",
            )
        else:
            check("manual_configuration", existing is not None, "按实际配置检查手动接入，无受管清单。")
        status = Diagnostics(selected).status()["data"]
        check(
            "memory_home", status["initialized"] and status["task_memory"] == "available",
            "记忆库已初始化。",
        )
        if status["initialized"] and status["task_memory"] == "available":
            prepared = Service(selected).workspace_prepare(str(project.root), intent="inspect")
            check("project", prepared["state"] == "ready", "项目根目录或同仓库 worktree 已登记。")
    except (DiagnosticError, ValueError, KeyError, TypeError, AttributeError, OSError) as error:
        check(
            "configuration", False,
            str(error) if isinstance(error, DiagnosticError) else "Invalid configuration.",
        )
    output = report(
        project.root, selected, scope,
        state="ready" if all(item["state"] == "ok" for item in checks) else "needs_attention",
        plugin_path=str(plugin_path), checks=checks,
    )
    if probe and output["state"] == "ready":
        try:
            verified = asyncio.run(probe_installation(server_command(selected), project.root))
            valid = (
                verified["version"] == __version__
                and verified["toolset"] == "universal"
                and verified["tool_count"] == output["tool_count"]
                and Path(verified["home"]) == selected
            )
            check("protocol", valid, "已验证插件配置的 stdio 服务版本、工具面和记忆库。")
            if valid:
                output.update(
                    protocol_verification="stdlib_stdio",
                    active_task_count=verified["active_task_count"],
                )
        except Exception:
            check("protocol", False, "插件配置的 stdio 服务未完成协议自检。")
        output["state"] = (
            "ready" if all(item["state"] == "ok" for item in checks) else "needs_attention"
        )
    return output


def uninstall_antigravity(root, home=None, *, global_base=None, mcp_scope=None, dry_run=False, force=False):
    project = ProjectFiles(root, directory=".agents")
    scope = resolve_scope(project.root, global_base, mcp_scope)
    files = _plugin_files(project.root, scope, global_base)
    for candidate in (files.cursor, files.cursor.parent):
        if candidate.is_symlink() or candidate.is_junction():
            raise DiagnosticError(
                "SETUP_CONFLICT", "Linked Antigravity plugin paths are not supported.",
            )
    manifest = manifest_data(files, project.root)
    selected = selected_home(home, manifest)
    base_report = dict(
        version=__version__, client=CLIENT, root=str(project.root), home=str(selected),
        mcp_scope=scope, toolset="universal", tool_count=UNIVERSAL_TOOL_COUNT,
        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS[CLIENT],
        desktop_verification="unverified", data_preserved=True,
    )
    if not manifest:
        return dict(
            **base_report, state="not_installed", dry_run=bool(dry_run),
            removed_files=[], updated_files=[], backup_directory=None,
            notes=["No MemWeave plugin manifest found at the selected scope."],
        )
    plan = {}
    for relative in (PLUGIN_MANIFEST, RULE, SKILL):
        old = files.read(relative)
        if old is None:
            continue
        resource = manifest.get("resources", {}).get(relative, {})
        if not force and resource.get("sha256") and fingerprint(old) != resource["sha256"]:
            raise DiagnosticError("SETUP_CONFLICT", f"Managed Antigravity resource was modified: {relative}.")
        plan[relative] = (old, None)
    mcp_old = files.read(MCP_CONFIG)
    if mcp_old is not None:
        document = files.load(MCP_CONFIG)
        servers = document.get("mcpServers")
        if isinstance(servers, dict) and "memweave" in servers:
            existing = servers.get("memweave")
            if not force and manifest.get("server") is not None and existing != manifest.get("server"):
                raise DiagnosticError("SETUP_CONFLICT", "MemWeave MCP differs in plugin mcp_config.json; preserve or pass --force.")
            del servers["memweave"]
            remaining = {k: v for k, v in document.items() if k != "mcpServers"}
            if servers:
                remaining["mcpServers"] = servers
            plan[MCP_CONFIG] = (mcp_old, json_bytes(remaining) if remaining else None)
    hooks_old = files.read(HOOKS_CONFIG)
    if hooks_old is not None:
        document = files.load(HOOKS_CONFIG)
        if HOOK_NAME in document:
            existing = document.get(HOOK_NAME)
            previous = manifest.get("hooks", {}).get(HOOK_NAME)
            if not force and previous is not None and existing != previous:
                raise DiagnosticError("SETUP_CONFLICT", "Modified or unknown MemWeave Hook: SessionStart.")
            del document[HOOK_NAME]
            plan[HOOKS_CONFIG] = (hooks_old, json_bytes(document) if document else None)
    manifest_old = files.read(MANIFEST)
    if manifest_old is not None:
        plan[MANIFEST] = (manifest_old, None)
    removed = sorted(relative for relative, (_, new) in plan.items() if new is None)
    updated = sorted(relative for relative, (_, new) in plan.items() if new is not None)
    if dry_run:
        return dict(
            **base_report, state="dry_run" if plan else "not_installed",
            dry_run=True, removed_files=removed, updated_files=updated,
            backup_directory=None, notes=[],
        )
    backup = apply_uninstall_plan(files, plan, backup_prefix="memweave-backups")
    return dict(
        **base_report, state="uninstalled" if plan else "not_installed",
        dry_run=False, removed_files=removed, updated_files=updated,
        backup_directory=backup, notes=[],
    )


__all__ = [
    "MANIFEST", "MCP_CONFIG", "PLUGIN_DIR", "PLUGIN_MANIFEST", "HOOKS_CONFIG",
    "HOOK_NAME", "RULE", "SKILL", "GITIGNORE", "IGNORE_LINES", "MCP_SCOPES",
    "antigravity_global_mcp_path", "check_antigravity", "global_plugin_root",
    "installation_plan", "manifest_data", "plugin_directory", "plugin_manifest_data",
    "resolve_scope", "rule_text", "setup_antigravity", "uninstall_antigravity",
]
