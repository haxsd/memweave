import json
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

import tomlkit

from memweave.clients.antigravity import (
    HOOKS_CONFIG as ANTIGRAVITY_HOOKS_CONFIG,
    MANIFEST as ANTIGRAVITY_MANIFEST, MCP_CONFIG as ANTIGRAVITY_MCP_CONFIG,
    PLUGIN_DIR as ANTIGRAVITY_PLUGIN_DIR, PLUGIN_MANIFEST as ANTIGRAVITY_PLUGIN_MANIFEST,
    RULE as ANTIGRAVITY_RULE, SKILL as ANTIGRAVITY_SKILL,
    antigravity_global_mcp_path, check_antigravity as _antigravity_check,
    manifest_data as _antigravity_manifest_data, setup_antigravity,
)
from memweave.clients.claude_code import (
    MANIFEST as CLAUDE_MANIFEST, MCP_CONFIG as CLAUDE_MCP_CONFIG,
    check_claude_code as _claude_check, manifest_data as _claude_manifest_data,
    setup_claude_code,
)
from memweave.codex_installation import check_codex, setup_codex
from memweave.devin_installation import (
    MANIFEST as DEVIN_MANIFEST, RULE as DEVIN_RULE, SKILL as DEVIN_SKILL,
    check_devin, devin_config_path, setup_devin,
)
from memweave.diagnostics import DiagnosticError, Diagnostics
from memweave.installation import ProjectFiles, check_installation, load_manifest, setup_cursor
from memweave.storage import Vault
from memweave.worktrees import linked_worktrees, same_repository


CLIENTS = ("cursor", "codex", "devin", "claude-code", "antigravity")
PROJECT_MANIFEST = {
    "cursor": "memweave.json", "codex": ".codex/memweave.json",
    "devin": ".devin/memweave.json", "claude-code": CLAUDE_MANIFEST,
    "antigravity": ANTIGRAVITY_MANIFEST,
}
PROJECT_CONFIG = {
    "cursor": "mcp.json", "codex": ".codex/config.toml",
    "devin": ".devin/memweave.json", "claude-code": CLAUDE_MCP_CONFIG,
    "antigravity": ANTIGRAVITY_MCP_CONFIG,
}
JSON_CLIENTS = ("cursor", "devin", "claude-code", "antigravity")
CHECK_ISSUES = {
    "version": ("version_mismatch", "安装清单版本落后于当前包。", True),
    "server_command": ("server_mismatch", "服务命令或参数与清单不一致。", True),
    "interpreter": ("interpreter_missing", "清单中的 Python 解释器不存在。", True),
    "mcp": ("mcp_mismatch", "项目 MCP 配置与安装清单不一致。", True),
    "features": ("hooks_disabled", "项目尚未启用 Codex Hooks。", True),
    "hooks": ("hooks_missing", "受管 Hook 定义缺失或已变化。", True),
    "inline_hooks": ("duplicate_hooks", "存在重复的内联 Hook 定义，需人工合并。", False),
    "skill": ("skill_drift", "受管 Skill 缺失、落后于当前包或已被人工修改。", True),
    "agents": ("agents_drift", "AGENTS.md 受管指令块缺失、落后于当前包或已被人工修改。", True),
    "rule": ("rule_drift", "受管 Cursor Rule 缺失、落后于当前包或已被人工修改。", True),
    "plugin_manifest": ("plugin_manifest_drift", "Antigravity 插件清单缺失、落后于当前包或已被人工修改。", True),
    "claude_md": ("claude_md_drift", "受管 CLAUDE.md 启动块缺失、落后于当前包或已被人工修改。", True),
    "gitignore": ("local_ignore_missing", "Cursor 本机受管文件尚未被项目内忽略规则覆盖。", True),
    "manifest": ("manifest_drift", "安装清单与当前服务或资源不一致。", True),
    "memory_home": ("memory_home_unavailable", "清单指向的记忆库不可用。", True),
    "project": ("project_unregistered", "项目根目录或同仓库 worktree 尚未登记到活动记忆库。", True),
    "configuration": ("config_invalid", "客户端配置无法安全解析或合并。", False),
    "protocol": ("protocol_failed", "协议自检失败。", False),
}


def _normal_path(value, label):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise DiagnosticError("RECORD_INVALID", f"{label} must be an absolute path.")
    return path.resolve()


def _key(path):
    return str(Path(path).resolve()).casefold()


def _registered_project(root, registered):
    path = Path(root).resolve()
    if _key(path) in registered:
        return True
    return any(same_repository(path, Path(value)) for value in registered)


def _add_issue(issues, code, message, fixable):
    if not any(item["code"] == code for item in issues):
        issues.append({"code": code, "message": message, "fixable": bool(fixable)})


def _server_home(server):
    if not isinstance(server, Mapping):
        return None
    args = server.get("args")
    if not isinstance(args, list) or "--home" not in args:
        return None
    index = args.index("--home")
    if index + 1 >= len(args) or not isinstance(args[index + 1], str):
        return None
    return Path(args[index + 1]).expanduser().resolve()


def _server_toolset(server):
    return "universal"


def _registered_roots(home):
    return [
        str(_normal_path(record["root"], "Registered project root"))
        for record in Vault(home).list_records("project")
    ]


def _codex_global_info(global_base):
    path = global_base / ".codex" / "config.toml"
    info = {
        "path": path, "server": None, "present": False, "roots": [], "error": None,
        "global_agents_block": None,
    }
    global_agents = global_base / ".codex" / "AGENTS.md"
    try:
        if global_agents.is_file():
            agents_text = global_agents.read_text(encoding="utf-8-sig")
            if "<!-- memweave:begin -->" in agents_text or "<!-- memweave:end -->" in agents_text:
                info["global_agents_block"] = str(global_agents)
    except (OSError, UnicodeError):
        pass
    if not path.is_file():
        return info
    try:
        document = tomlkit.parse(path.read_text(encoding="utf-8-sig"))
        servers = document.get("mcp_servers", {})
        if isinstance(servers, Mapping):
            server = servers.get("memweave")
            info["present"] = "memweave" in servers
            if info["present"] and not isinstance(server, Mapping):
                raise ValueError("mcp_servers.memweave must be an object")
            info["server"] = dict(server) if isinstance(server, Mapping) else None
        elif "mcp_servers" in document:
            raise ValueError("mcp_servers must be a table")
        projects = document.get("projects", {})
        if isinstance(projects, Mapping):
            for root in projects:
                candidate = Path(str(root)).expanduser()
                if candidate.is_absolute() and candidate.is_dir():
                    info["roots"].append(candidate.resolve())
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        info["error"] = str(error)
    return info


def _cursor_global_info(global_base):
    path = global_base / ".cursor" / "mcp.json"
    info = {"path": path, "server": None, "present": False, "roots": [], "error": None}
    if not path.is_file():
        return info
    try:
        raw = path.read_text(encoding="utf-8-sig")
        document = {} if not raw.strip() else json.loads(raw)
        if not isinstance(document, dict):
            raise ValueError("mcp_config.json must contain an object")
        servers = document.get("mcpServers", {}) if isinstance(document, dict) else {}
        server = servers.get("memweave") if isinstance(servers, dict) else None
        info["present"] = isinstance(servers, dict) and "memweave" in servers
        if info["present"] and not isinstance(server, Mapping):
            raise ValueError("mcpServers.memweave must be an object")
        info["server"] = dict(server) if isinstance(server, Mapping) else None
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        info["error"] = str(error)
    return info


def _claude_code_global_info(global_base):
    """Read Claude Code's user-level MCP entry; never create or modify it."""
    path = global_base / ".claude.json"
    info = {"path": path, "server": None, "present": False, "roots": [], "error": None}
    if not path.is_file():
        return info
    try:
        raw = path.read_text(encoding="utf-8-sig")
        document = {} if not raw.strip() else json.loads(raw)
        servers = document.get("mcpServers", {}) if isinstance(document, dict) else {}
        if not isinstance(servers, Mapping):
            raise ValueError("mcpServers must be an object")
        info["present"] = "memweave" in servers
        server = servers.get("memweave")
        if info["present"] and not isinstance(server, Mapping):
            raise ValueError("mcpServers.memweave must be an object")
        info["server"] = dict(server) if isinstance(server, Mapping) else None
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        info["error"] = str(error)
    return info


def _antigravity_global_info(global_base):
    """Read the machine-wide MemWeave plugin entry; never create or modify it."""
    for path in (
        antigravity_global_mcp_path(global_base),
        global_base / ".gemini" / "config" / "mcp_config.json",
    ):
        if not path.is_file():
            continue
        info = {"path": path, "server": None, "present": False, "roots": [], "error": None}
        try:
            raw = path.read_text(encoding="utf-8-sig")
            document = {} if not raw.strip() else json.loads(raw)
            if not isinstance(document, dict):
                raise ValueError("mcp_config.json must contain an object")
            servers = document.get("mcpServers", {})
            if not isinstance(servers, Mapping):
                raise ValueError("mcpServers must be an object")
            info["present"] = "memweave" in servers
            server = servers.get("memweave")
            if info["present"] and not isinstance(server, Mapping):
                raise ValueError("mcpServers.memweave must be an object")
            info["server"] = dict(server) if isinstance(server, Mapping) else None
        except (OSError, UnicodeError, ValueError, TypeError) as error:
            info["error"] = str(error)
        return info
    return {
        "path": antigravity_global_mcp_path(global_base), "server": None,
        "present": False, "roots": [], "error": None,
    }


def _global_target(client, info, expected_home, required=False):
    if info["error"]:
        return dict(
            client=client, scope="global", root=None, config_path=str(info["path"]),
            state="needs_attention", home=None, toolset=None, fixable=False,
            issues=[{
                "code": "config_invalid",
                "message": "全局客户端配置无法安全解析。",
                "fixable": False,
            }],
            required_actions=["保留自定义内容并修复全局配置；本命令不会擅自改写全局设置。"],
        )
    global_agents_block = info.get("global_agents_block")
    if not info["present"]:
        if global_agents_block:
            return dict(
                client=client, scope="global", root=None, config_path=str(global_agents_block),
                state="needs_attention", home=None, toolset=None, fixable=False,
                issues=[{
                    "code": "global_startup_rule",
                    "message": "全局 AGENTS.md 包含 MemWeave 启动块，会在所有未启用项目触发首轮调用。",
                    "fixable": False,
                }],
                required_actions=[
                    "移除全局 ~/.codex/AGENTS.md 中的 <!-- memweave:begin --> ... <!-- memweave:end --> 块，只保留项目级 AGENTS.md。"
                ],
            )
        if not required:
            return None
        return dict(
            client=client, scope="global", root=None, config_path=str(info["path"]),
            state="not_installed", home=str(expected_home), toolset=None, fixable=False,
            source="global",
            issues=[{
                "code": "client_not_installed",
                "message": "Devin 缺少全局 MemWeave MCP 配置。",
                "fixable": False,
            }],
            required_actions=["显式运行 memweave setup --client devin；clients doctor --fix 不会改写全局配置。"],
        )
    server = info["server"]
    home = _server_home(server)
    issues = []
    command = server.get("command")
    if not isinstance(command, str) or not Path(command).is_file():
        _add_issue(issues, "interpreter_missing", "全局 MemWeave 入口的解释器不存在。", False)
    if home is None:
        _add_issue(issues, "home_missing", "全局 MemWeave 入口没有有效的 --home 参数。", False)
    elif home != expected_home:
        _add_issue(
            issues, "stale_home",
            f"全局入口使用 {home}，活动记忆库是 {expected_home}。", False,
        )
    if global_agents_block:
        _add_issue(
            issues, "global_startup_rule",
            "全局 AGENTS.md 包含 MemWeave 启动块，会在所有未启用项目触发首轮调用。", False,
        )
    actions = []
    if any(issue["code"] != "global_startup_rule" for issue in issues):
        actions.append("人工合并或移除本机全局重复入口，然后重启客户端。")
    if global_agents_block:
        actions.append(
            "移除全局 ~/.codex/AGENTS.md 中的 <!-- memweave:begin --> ... <!-- memweave:end --> 块，只保留项目级 AGENTS.md。"
        )
    return dict(
        client=client, scope="global", root=None, config_path=str(info["path"]),
        state="ready" if not issues else "needs_attention", home=str(home) if home else None,
        toolset=_server_toolset(server), fixable=False, issues=issues,
        required_actions=actions,
    )


def _invalid_root_target(client, root, source, message):
    relative = {
        "cursor": ".cursor/mcp.json", "codex": ".codex/config.toml",
        "devin": ".devin/memweave.json", "claude-code": ".mcp.json",
        "antigravity": ".agents/plugins/memweave/mcp_config.json",
    }[client]
    return dict(
        client=client, scope="project", source=source, root=str(root),
        config_path=str(Path(root) / relative), state="needs_attention",
        home=None, toolset=None, fixable=False,
        issues=[{"code": "root_invalid", "message": message, "fixable": False}],
    )


def _project_server(root, client):
    if client in ("codex", "claude-code"):
        project = ProjectFiles(root, directory=".")
        if client == "claude-code":
            mcp = project.load(PROJECT_CONFIG[client])
            servers = mcp.get("mcpServers", {})
            return servers.get("memweave") if isinstance(servers, Mapping) else None
    else:
        project = ProjectFiles(root, directory=".cursor")
    if client == "cursor":
        mcp = project.load("mcp.json")
        servers = mcp.get("mcpServers", {})
        return servers.get("memweave") if isinstance(servers, Mapping) else None
    content = project.read(PROJECT_CONFIG[client])
    if content is None:
        return None
    document = tomlkit.parse(content.decode("utf-8-sig"))
    servers = document.get("mcp_servers", {})
    return dict(servers.get("memweave")) if isinstance(servers, Mapping) and isinstance(
        servers.get("memweave"), Mapping
    ) else None


def _same_server(left, right, client):
    policy = {
        "codex": {"required", "startup_readiness"},
        "antigravity": {"tools"},
    }.get(client)
    if policy is None:
        return left == right
    return {key: value for key, value in left.items() if key not in policy} == {
        key: value for key, value in right.items() if key not in policy
    }


def _devin_global_info(global_base):
    path = devin_config_path(global_base)
    info = {"path": path, "server": None, "present": False, "roots": [], "error": None}
    if not path.is_file():
        return info
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        servers = document.get("mcpServers", {}) if isinstance(document, dict) else {}
        if not isinstance(servers, Mapping):
            raise ValueError("mcpServers must be an object")
        info["present"] = "memweave" in servers
        server = servers.get("memweave")
        if info["present"] and not isinstance(server, Mapping):
            raise ValueError("mcpServers.memweave must be an object")
        info["server"] = dict(server) if isinstance(server, Mapping) else None
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        info["error"] = str(error)
    return info


DEVIN_ISSUES = {
    "version": ("version_mismatch", "安装清单版本落后于当前包。", True),
    "server_command": ("server_mismatch", "清单中的服务命令或参数与当前环境不一致。", True),
    "interpreter": ("interpreter_missing", "清单中的 Python 解释器不存在。", True),
    "home": ("stale_home", "安装清单使用的记忆库与活动记忆库不一致。", True),
    "mcp_config": ("mcp_config_invalid", "Devin MCP 配置不存在或无法解析。", True),
    "mcp_entry": ("mcp_entry_mismatch", "Devin MCP 条目与清单不一致。", True),
    "mcp_path": ("manifest_drift", "安装清单指向的 Devin 配置路径已变化。", True),
    "manifest": ("manifest_drift", "安装清单与当前服务或资源不一致。", True),
    "skill": ("skill_drift", "受管 Skill 缺失、落后于当前包或已被人工修改。", True),
    "rule": ("rule_drift", "受管 Rule 缺失、落后于当前包或已被人工修改。", True),
    "gitignore": ("local_ignore_missing", "Devin 本机受管文件尚未被项目内忽略规则覆盖。", True),
    "project": ("project_unregistered", "项目根目录或同仓库 worktree 尚未登记到活动记忆库。", True),
    "configuration": ("config_invalid", "Devin 项目配置无法安全解析或合并。", False),
    "protocol": ("protocol_failed", "协议自检失败。", False),
}


def _inspect_devin_project(root, expected_home, source, global_base, global_server):
    project = ProjectFiles(root, directory=".devin")
    manifest_bytes = project.read(DEVIN_MANIFEST)
    has_resource = any(
        project.read(relative) is not None for relative in (DEVIN_SKILL, DEVIN_RULE)
    )
    if manifest_bytes is None and not has_resource:
        if source == "codex_known":
            return None
        fixable = source != "explicit"
        return dict(
            client="devin", scope="project", source=source, root=str(project.root),
            config_path=str(project.path(DEVIN_MANIFEST)), state="not_installed",
            home=str(expected_home), toolset=None, fixable=fixable,
            issues=[] if not fixable else [{
                "code": "client_not_installed",
                "message": "已发现的项目根缺少 Devin 项目级 Skill 与 Rule。",
                "fixable": True,
            }],
        )
    checked = check_devin(
        project.root, expected_home, probe=False, global_base=global_base,
    )
    issues = []
    checks = []
    for item in checked.get("checks", []):
        if item.get("state") == "ok":
            continue
        checks.append(dict(name=item["name"], message=item["message"]))
        mapped = DEVIN_ISSUES.get(item["name"])
        if mapped:
            if checked.get("mcp_scope") == "user" and item["name"] in ("mcp_config", "mcp_entry"):
                _add_issue(issues, mapped[0], mapped[1], False)
            else:
                _add_issue(issues, *mapped)
    if manifest_bytes is None:
        _add_issue(issues, "unmanaged_installation", "存在 Devin 项目资源，但没有受管安装清单。", True)
    fixable = any(item["fixable"] for item in issues)
    return dict(
        client="devin", scope="project", source=source, root=str(project.root),
        config_path=str(project.path(DEVIN_MANIFEST)),
        state="ready" if not issues else "needs_attention",
        home=str(expected_home), toolset="universal" if manifest_bytes is not None else None,
        fixable=fixable, issues=issues, checks=checks,
    )


def _inspect_claude_code_project(root, expected_home, source, registered, global_server):
    """Inspect one Claude Code project root without writing anything."""
    project = ProjectFiles(root, directory=".")
    manifest_bytes = project.read(CLAUDE_MANIFEST)
    if manifest_bytes is None and project.read(".mcp.json") is None:
        if source == "codex_known":
            return None
        fixable = source != "explicit"
        return dict(
            client="claude-code", scope="project", source=source, root=str(project.root),
            config_path=str(project.path(CLAUDE_MCP_CONFIG)), state="not_installed",
            home=str(expected_home), toolset=None, fixable=fixable,
            issues=[] if not fixable else [{
                "code": "client_not_installed",
                "message": "已发现的项目根缺少 Claude Code 项目级 .mcp.json 入口。",
                "fixable": True,
            }],
        )
    issues = []
    checks = []
    manifest = None
    if manifest_bytes is not None:
        try:
            manifest = _claude_manifest_data(project)
        except (DiagnosticError, KeyError, TypeError, AttributeError):
            _add_issue(issues, "config_invalid", "安装清单无法安全解析，修复前需人工保留。", False)
    if manifest is not None:
        manifest_home = Path(manifest["home"]).expanduser().resolve()
        if manifest_home != expected_home:
            _add_issue(
                issues, "stale_home",
                f"项目清单使用 {manifest_home}，活动记忆库是 {expected_home}。", True,
            )
        if not _registered_project(project.root, registered):
            _add_issue(issues, "project_unregistered", "项目根目录尚未登记到活动记忆库。", True)
        checked = _claude_check(project.root)
        for item in checked.get("checks", []):
            if item["state"] == "ok":
                continue
            checks.append(dict(name=item["name"], message=item["message"]))
            mapped = CHECK_ISSUES.get(item["name"])
            if mapped:
                _add_issue(issues, *mapped)
        toolset = "universal"
        manifest_home_value = str(manifest_home)
    elif manifest_bytes is None:
        _add_issue(issues, "unmanaged_installation", "存在 MemWeave 入口，但没有受管安装清单。", True)
        manifest_home_value = None
        toolset = "universal"
    else:
        manifest_home_value = None
        toolset = "universal"
    try:
        server = _project_server(root, "claude-code")
    except (DiagnosticError, UnicodeError, ValueError, TypeError):
        server = None
    if manifest is not None and global_server is not None and not _same_server(
        global_server, manifest["server"], "claude-code",
    ):
        _add_issue(
            issues, "duplicate_mcp", "本机全局入口与项目安装清单指向不同服务。", False,
        )
    return dict(
        client="claude-code", scope="project", source=source, root=str(project.root),
        config_path=str(project.path(CLAUDE_MCP_CONFIG)),
        state="ready" if not issues else "needs_attention",
        home=manifest_home_value or (
            str(_server_home(server)) if _server_home(server) else None
        ),
        toolset=toolset, fixable=any(item["fixable"] for item in issues),
        issues=issues, checks=checks,
    )


def _inspect_antigravity_project(root, expected_home, source, registered, global_base, global_server):
    """Inspect one Antigravity plugin root without writing anything."""
    project = ProjectFiles(root, directory=ANTIGRAVITY_PLUGIN_DIR)
    manifest_bytes = project.read(ANTIGRAVITY_MANIFEST)
    has_resource = any(
        project.read(relative) is not None for relative in (
            ANTIGRAVITY_PLUGIN_MANIFEST, ANTIGRAVITY_MCP_CONFIG, ANTIGRAVITY_HOOKS_CONFIG,
            ANTIGRAVITY_RULE, ANTIGRAVITY_SKILL,
        )
    )
    if manifest_bytes is None and not has_resource:
        if source == "codex_known":
            return None
        if global_server is not None:
            return dict(
                client="antigravity", scope="project", source=source, root=str(project.root),
                config_path=str(project.path(ANTIGRAVITY_MCP_CONFIG)), state="not_installed",
                home=str(expected_home), toolset=None, fixable=False, issues=[], checks=[],
            )
        fixable = source != "explicit"
        return dict(
            client="antigravity", scope="project", source=source, root=str(project.root),
            config_path=str(project.path(ANTIGRAVITY_MCP_CONFIG)), state="not_installed",
            home=str(expected_home), toolset=None, fixable=fixable,
            issues=[] if not fixable else [{
                "code": "client_not_installed",
                "message": "已发现的项目根缺少 Antigravity 项目级插件 memweave。",
                "fixable": True,
            }],
        )
    issues = []
    checks = []
    manifest = None
    if manifest_bytes is not None:
        try:
            manifest = _antigravity_manifest_data(project, project.root)
        except (DiagnosticError, KeyError, TypeError, AttributeError):
            _add_issue(issues, "config_invalid", "安装清单无法安全解析，修复前需人工保留。", False)
    manifest_home_value = None
    if manifest is not None:
        manifest_home = Path(manifest["home"]).expanduser().resolve()
        manifest_home_value = str(manifest_home)
        if manifest_home != expected_home:
            _add_issue(
                issues, "stale_home",
                f"项目清单使用 {manifest_home}，活动记忆库是 {expected_home}。", True,
            )
        if not _registered_project(project.root, registered):
            _add_issue(issues, "project_unregistered", "项目根目录尚未登记到活动记忆库。", True)
    if manifest is None:
        _add_issue(issues, "unmanaged_installation", "存在 MemWeave 插件资源，但没有受管安装清单。", True)
    checked = _antigravity_check(
        project.root, expected_home, probe=False, global_base=global_base, mcp_scope="project",
    )
    for item in checked.get("checks", []):
        if item["state"] == "ok":
            continue
        checks.append(dict(name=item["name"], message=item["message"]))
        mapped = CHECK_ISSUES.get(item["name"])
        if mapped:
            _add_issue(issues, *mapped)
    try:
        servers = project.load(ANTIGRAVITY_MCP_CONFIG).get("mcpServers", {})
        server = servers.get("memweave") if isinstance(servers, Mapping) else None
    except (DiagnosticError, UnicodeError, ValueError, TypeError):
        server = None
    if global_server is not None and isinstance(server, Mapping) and not _same_server(
        global_server, dict(server), "antigravity",
    ):
        _add_issue(
            issues, "duplicate_mcp", "本机全局插件与项目插件指向不同服务，客户端可能发生遮蔽。", False,
        )
    return dict(
        client="antigravity", scope="project", source=source, root=str(project.root),
        config_path=str(project.path(ANTIGRAVITY_MCP_CONFIG)),
        state="ready" if not issues else "needs_attention",
        home=manifest_home_value or (
            str(_server_home(server)) if _server_home(server) else None
        ),
        toolset="universal" if manifest is not None else _server_toolset(server),
        fixable=any(item["fixable"] for item in issues), issues=issues, checks=checks,
    )


def _inspect_project(root, client, expected_home, source, registered, global_server, global_base):
    if client == "antigravity":
        return _inspect_antigravity_project(
            root, expected_home, source, registered, global_base, global_server,
        )
    if client == "devin":
        return _inspect_devin_project(
            root, expected_home, source, global_base, global_server,
        )
    if client == "claude-code":
        return _inspect_claude_code_project(
            root, expected_home, source, registered, global_server,
        )
    project = ProjectFiles(root, directory="." if client == "codex" else ".cursor")
    manifest_bytes = project.read(PROJECT_MANIFEST[client])
    try:
        server = _project_server(root, client)
    except (DiagnosticError, UnicodeError, ValueError, TypeError) as error:
        return dict(
            client=client, scope="project", source=source, root=str(project.root),
            config_path=str(project.path(PROJECT_CONFIG[client])), state="needs_attention",
            home=None, toolset=None, fixable=False,
            issues=[{
                "code": "config_invalid",
                "message": error.code if isinstance(error, DiagnosticError) else "项目配置无法解析。",
                "fixable": False,
            }],
        )
    if manifest_bytes is None and server is None:
        if source == "worktree":
            return dict(
                client=client, scope="project", source=source, root=str(project.root),
                config_path=str(project.path(PROJECT_CONFIG[client])), state="needs_attention",
                home=str(expected_home), toolset=None, fixable=True,
                issues=[{
                    "code": "worktree_unconfigured",
                    "message": "该 linked worktree 缺少项目级 MemWeave 安装，无法保证 MCP、Skill 与 Hook 在当前目录生效。",
                    "fixable": True,
                }],
            )
        if source == "codex_known":
            return None
        fixable = source != "explicit"
        return dict(
            client=client, scope="project", source=source, root=str(project.root),
            config_path=str(project.path(PROJECT_CONFIG[client])), state="not_installed",
            home=str(expected_home), toolset=None, fixable=fixable,
            issues=[] if not fixable else [{
                "code": "client_not_installed",
                "message": f"已发现的项目根缺少 {client} 项目级 MemWeave 入口。",
                "fixable": True,
            }],
        )

    issues = []
    checks = []
    manifest = None
    if manifest_bytes is not None:
        try:
            if client == "cursor":
                manifest = load_manifest(project)
            else:
                from memweave.codex_installation import manifest_data
                manifest = manifest_data(project)
        except (DiagnosticError, KeyError, TypeError, AttributeError):
            _add_issue(issues, "config_invalid", "安装清单无法安全解析，修复前需人工保留。", False)

    if manifest is not None:
        manifest_home = Path(manifest["home"]).expanduser().resolve()
        if manifest_home != expected_home:
            _add_issue(
                issues, "stale_home",
                f"项目清单使用 {manifest_home}，活动记忆库是 {expected_home}。", True,
            )
        if not _registered_project(project.root, registered):
            _add_issue(issues, "project_unregistered", "项目根目录尚未登记到活动记忆库。", True)
        checked = (
            check_codex(project.root, global_base=global_base)
            if client == "codex"
            else check_installation(project.root, global_base=global_base)
        )
        checks = [
            dict(name=item["name"], message=item["message"])
            for item in checked.get("checks", []) if item["state"] != "ok"
        ]
        for item in checked.get("checks", []):
            if item["state"] == "ok":
                continue
            mapped = CHECK_ISSUES.get(item["name"])
            if mapped:
                _add_issue(issues, *mapped)
        toolset = "universal"
        manifest_home_value = str(manifest_home)
    elif manifest_bytes is None:
        _add_issue(issues, "unmanaged_installation", "存在 MemWeave 入口，但没有受管安装清单。", True)
        manifest_home_value = None
        toolset = _server_toolset(server)
    else:
        manifest_home_value = None
        toolset = _server_toolset(server)

    if global_server is not None and server is not None and not _same_server(global_server, server, client):
        _add_issue(
            issues, "duplicate_mcp",
            "本机全局入口与项目入口指向不同服务，客户端可能发生遮蔽。", False,
        )
    if manifest is not None and global_server is not None and not _same_server(global_server, manifest["server"], client):
        _add_issue(
            issues, "duplicate_mcp",
            "本机全局入口与项目安装清单指向不同服务。", False,
        )
    return dict(
        client=client, scope="project", source=source, root=str(project.root),
        config_path=str(project.path(PROJECT_CONFIG[client])),
        state="ready" if not issues else "needs_attention",
        home=manifest_home_value or (str(_server_home(server)) if _server_home(server) else None),
        toolset=toolset, fixable=any(item["fixable"] for item in issues),
        issues=issues, checks=checks,
    )


def _repair(target, home, registered, global_server, global_base):
    if target["scope"] != "project" or not target.get("fixable"):
        return target
    root = Path(target["root"])
    toolset = "universal"
    try:
        if target["client"] == "cursor":
            existing_scope = "project"
            try:
                manifest = load_manifest(ProjectFiles(root, directory=".cursor"))
                existing_scope = manifest.get("mcp_scope", "project") if manifest else "project"
            except DiagnosticError:
                existing_scope = "project"
            repaired = setup_cursor(
                root, home, toolset, global_base=global_base, mcp_scope=existing_scope,
            )
        elif target["client"] == "claude-code":
            repaired = setup_claude_code(root, home, toolset)
        elif target["client"] == "devin":
            repaired = setup_devin(
                root, home, toolset, global_base=global_base, write_global=False,
            )
        elif target["client"] == "antigravity":
            repaired = setup_antigravity(
                root, home, toolset, global_base=global_base, mcp_scope="project",
            )
        else:
            from memweave.codex_installation import manifest_data as codex_manifest_data
            existing_scope = "project"
            try:
                manifest = codex_manifest_data(ProjectFiles(root, directory="."))
                existing_scope = manifest.get("mcp_scope", "project") if manifest else "project"
            except DiagnosticError:
                existing_scope = "project"
            repaired = setup_codex(
                root, home, toolset, global_base=global_base, mcp_scope=existing_scope,
            )
        registered_after = {_key(path) for path in _registered_roots(home)}
        refreshed = _inspect_project(
            root, target["client"], home, target["source"], registered_after, global_server,
            global_base,
        ) or target
        refreshed["repair"] = {
            "state": repaired.get("state"),
            "changed_files": repaired.get("changed_files", []),
            "backup_directory": repaired.get("backup_directory"),
            "message": "; ".join(
                item["message"] for item in repaired.get("checks", []) if item.get("state") == "error"
            ),
        }
        if repaired.get("state") == "installed" and refreshed["state"] == "ready":
            refreshed["state"] = "repaired"
        refreshed["restart_required"] = bool(repaired.get("changed_files"))
        return refreshed
    except (DiagnosticError, OSError) as error:
        message = str(error)[:500]
        target["repair"] = {
            "state": "failed", "changed_files": [], "backup_directory": None,
            "message": message, "error_code": "FIX_FAILED",
            "error_type": type(error).__name__,
        }
        _add_issue(target.setdefault("issues", []), "fix_failed", message, False)
        return target


def doctor_clients(home, roots=None, clients=CLIENTS, fix=False, global_base=None):
    home = _normal_path(home, "Memory home")
    status = Diagnostics(home).status()["data"]
    if not status["initialized"] or status["task_memory"] != "available":
        raise DiagnosticError("NOT_INITIALIZED", "Initialize the active memory home before client diagnosis.")
    if not isinstance(clients, (list, tuple)) or not clients or any(
        client not in CLIENTS for client in clients
    ):
        raise DiagnosticError("RECORD_INVALID", "Select at least one supported client.")

    explicit = [_normal_path(root, "Project root") for root in (roots or [])]
    registered_roots = _registered_roots(home)
    registered = {_key(root) for root in registered_roots}
    global_base = _normal_path(global_base or Path.home(), "Global client base")

    infos = {}
    for client in CLIENTS:
        if client == "codex":
            infos[client] = _codex_global_info(global_base)
        elif client == "devin":
            infos[client] = _devin_global_info(global_base)
        elif client == "claude-code":
            infos[client] = _claude_code_global_info(global_base)
        elif client == "antigravity":
            infos[client] = _antigravity_global_info(global_base)
        else:
            infos[client] = _cursor_global_info(global_base)

    root_sources = {}
    for root in registered_roots:
        root_sources.setdefault(_key(root), (root, "registered"))
    for root in infos["codex"]["roots"]:
        root_sources.setdefault(_key(root), (str(root), "codex_known"))
    for root in explicit:
        root_sources[_key(root)] = (str(root), "explicit")
    for root, _ in list(root_sources.values()):
        for worktree in linked_worktrees(Path(root)):
            root_sources.setdefault(_key(worktree), (str(worktree), "worktree"))

    targets = []
    for client in clients:
        global_target = _global_target(client, infos[client], home, required=False)
        if global_target is not None:
            targets.append(global_target)
        for _, (root, source) in sorted(root_sources.items()):
            try:
                target = _inspect_project(
                    root, client, home, source, registered, infos[client]["server"],
                    global_base,
                )
            except DiagnosticError as error:
                if source == "explicit":
                    raise
                target = _invalid_root_target(client, root, source, str(error))
            if target is not None:
                targets.append(target)

    if fix:
        targets = [
            _repair(
                target, home, registered, infos[target["client"]]["server"], global_base,
            )
            if target["scope"] == "project" else target
            for target in targets
        ]

    counts = Counter(target["state"] for target in targets)
    missing = [
        {
            "client": target["client"],
            "scope": target["scope"],
            "root": target["root"],
            "source": target["source"],
            "global_fallback": infos[target["client"]]["server"] is not None,
            "fixable": bool(target.get("fixable")),
        }
        for target in targets
        if target["state"] == "not_installed"
    ]
    coverage = {
        "state": "complete" if not missing else "incomplete",
        "missing_count": len(missing),
        "missing": missing,
    }
    hard_gap = any(
        item["source"] != "explicit" and not item["global_fallback"]
        for item in missing
    )
    state = (
        "needs_attention" if counts["needs_attention"] or hard_gap
        else "repaired" if counts["repaired"]
        else "ready"
    )
    return {
        "state": state,
        "version": status["version"],
        "home": str(home),
        "roots_scanned": len(root_sources),
        "targets_scanned": len(targets),
        "summary": {
            key: counts.get(key, 0)
            for key in ("ready", "repaired", "needs_attention", "not_installed")
        },
        "coverage": coverage,
        "targets": targets,
    }
