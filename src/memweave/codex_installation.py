import asyncio
import json
from collections.abc import Mapping
from pathlib import Path

import tomlkit
from filelock import FileLock, Timeout

from memweave import __version__
from memweave.clients.base import (
    MANAGED_BLOCK_PATTERN, MANAGED_INSTRUCTIONS_BLOCK, canonical_block, extract_managed_block,
    is_sha256, merge_managed_block, merged_ignore, packaged_skill_bytes, read_utf8_text,
    remove_managed_block, validate_managed_block,
)
from memweave.diagnostics import (
    CLIENT_BOOTSTRAP_CHANNELS, UNIVERSAL_TOOL_COUNT, DiagnosticError, Diagnostics,
)
from memweave.installation import (
    ProjectFiles, apply_plan, apply_uninstall_plan, fingerprint, json_bytes,
    probe_installation, selected_home,
)
from memweave.integrations import (
    CODEX_HOOK_EVENTS, CODEX_LEGACY_HOOK_EVENTS, client_configuration, codex_server_command,
    server_command,
)
from memweave.services import Service


MANIFEST = ".codex/memweave.json"
CONFIG = ".codex/config.toml"
HOOKS = ".codex/hooks.json"
SKILL = ".agents/skills/memweave-continuity/SKILL.md"
AGENTS = "AGENTS.md"
# One managed instruction block and one merge rule, shared with every Markdown
# host adapter; Codex only supplies the relative path and the label.
AGENTS_BLOCK = MANAGED_INSTRUCTIONS_BLOCK
AGENTS_PATTERN = MANAGED_BLOCK_PATTERN
EVENTS = set(CODEX_HOOK_EVENTS)
LEGACY_EVENTS = set(CODEX_LEGACY_HOOK_EVENTS)
REQUIRED_ACTIONS = [
    "在 Codex 中确认本项目可信，使项目级 .codex/config.toml 可以加载。",
    "在支持 Hooks 的 Codex 中通过 /hooks 审查并信任本次 Hook 定义；更新定义后需重新审查。",
    "在现有客户端重载 MemWeave MCP，并核对自动 Hook 触发；配置自检不等于桌面验收。",
]


def codex_global_config_path(global_base=None):
    base = Path(global_base or Path.home()).expanduser().resolve()
    return base / ".codex" / "config.toml"


def codex_global_skill_path(global_base=None):
    base = Path(global_base or Path.home()).expanduser().resolve()
    return base / ".codex" / "skills" / "memweave-continuity" / "SKILL.md"


def codex_manifest_scope(manifest):
    return manifest.get("mcp_scope") or "project"


def resolve_codex_scope(manifest, mcp_scope=None):
    if mcp_scope is None:
        return codex_manifest_scope(manifest)
    if mcp_scope not in ("local", "project", "user"):
        raise DiagnosticError("RECORD_INVALID", "Codex MCP scope must be project or user.")
    return "user" if mcp_scope == "user" else "project"


def report(project, home, toolset=None, mcp_scope="project", **fields):
    return dict(
        version=__version__, client="codex", root=str(project.root), home=str(home),
        toolset="universal", tool_count=UNIVERSAL_TOOL_COUNT, mcp_scope=mcp_scope,
        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["codex"],
        protocol_verification="not_run", desktop_verification="unverified",
        hook_trust="requires_host_review", required_actions=list(REQUIRED_ACTIONS), **fields,
    )


def manifest_data(project):
    manifest = project.load(MANIFEST)
    if not manifest:
        if project.read(MANIFEST) is not None:
            raise DiagnosticError("CONFIG_INVALID", "Empty Codex installation manifest.")
        return {}
    resources = manifest.get("resources")
    hooks = manifest.get("hooks")
    scope = codex_manifest_scope(manifest)
    if (
        manifest.get("format") != 1 or manifest.get("client") != "codex"
        or manifest.get("mcp_scope", "project") not in ("project", "user")
        or manifest.get("root") != str(project.root)
        or manifest.get("toolset") not in (None, "core", "full", "universal")
        or not isinstance(manifest.get("version"), str)
        or not isinstance(manifest.get("home"), str)
        or not Path(manifest["home"]).is_absolute()
        or not isinstance(manifest.get("server"), dict)
        or not isinstance(resources, dict)
        or (scope == "user" and set(resources) != {AGENTS})
        or (scope != "user" and SKILL not in resources)
        or not set(resources).issubset({SKILL, AGENTS})
        or any(
            not isinstance(resource, dict)
            or resource.get("managed") is not True
            or not is_sha256(resource.get("sha256"))
            for resource in resources.values()
        )
        or not isinstance(hooks, dict) or not set(hooks).issubset(EVENTS | LEGACY_EVENTS)
        or any(not isinstance(groups, list) or not groups for groups in hooks.values())
        or any(not isinstance(group, dict) or not isinstance(group.get("hooks"), list)
               or not group["hooks"] or any(
                   not isinstance(hook, dict) or hook.get("type") != "command"
                   or not isinstance(hook.get("command"), str)
                   for hook in group["hooks"]
               ) for groups in hooks.values() for group in groups)
    ):
        raise DiagnosticError("CONFIG_INVALID", "Invalid Codex installation manifest; preserve it before repairing.")
    return manifest


def read_config(project):
    content = project.read(CONFIG)
    try:
        return tomlkit.parse(content.decode("utf-8-sig")) if content is not None else tomlkit.document()
    except (ValueError, UnicodeError, RecursionError) as error:
        raise DiagnosticError("CONFIG_INVALID", "Codex config.toml must contain valid UTF-8 TOML.") from error


def table(parent, key):
    if key not in parent:
        parent[key] = tomlkit.table()
    value = parent[key]
    if not isinstance(value, Mapping):
        raise DiagnosticError("CONFIG_INVALID", f"Codex {key} must be a table.")
    return value


def owns_hook(value):
    if isinstance(value, str):
        return "memweave" in value.lower() and "hook" in value.lower()
    if isinstance(value, Mapping):
        return any(owns_hook(item) for item in value.values())
    if isinstance(value, list):
        return any(owns_hook(item) for item in value)
    return False


def hook_data(project):
    configuration = project.load(HOOKS)
    hooks = configuration.setdefault("hooks", {})
    if not isinstance(hooks, dict) or any(
        not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups)
        for groups in hooks.values()
    ):
        raise DiagnosticError("CONFIG_INVALID", "Codex Hook events must contain arrays of groups.")
    return configuration


def generated_hooks(project, home, toolset=None):
    return json.loads(client_configuration("codex", "hooks", home, root=project.root))["hooks"]


def merged_agents(project):
    return merge_managed_block(project, AGENTS, AGENTS_BLOCK, AGENTS)


def validate_agents_block(project, manifest):
    """Refuse to overwrite an AGENTS.md block the user edited or removed."""
    previous = manifest.get("resources", {}).get(AGENTS, {}).get("sha256")
    validate_managed_block(project, AGENTS, AGENTS_BLOCK, previous, AGENTS)


def installation_plan(project, home, toolset, manifest, mcp_scope=None):
    scope = mcp_scope or codex_manifest_scope(manifest)
    config = read_config(project)
    server = codex_server_command(home)
    if scope == "user":
        servers = config.get("mcp_servers", {})
        if isinstance(servers, Mapping) and "memweave" in servers:
            existing = servers.get("memweave")
            if existing not in (server, manifest.get("server")):
                raise DiagnosticError("SETUP_CONFLICT", "Existing MemWeave MCP differs; preserve or merge it first.")
            del servers["memweave"]
        elif "mcp_servers" in config and not isinstance(servers, Mapping):
            raise DiagnosticError("CONFIG_INVALID", "Codex mcp_servers must be a table.")
    else:
        servers = table(config, "mcp_servers")
        if servers.get("memweave") not in (None, server, manifest.get("server")):
            raise DiagnosticError("SETUP_CONFLICT", "Existing MemWeave MCP differs; preserve or merge it first.")
        if servers.get("memweave") != server:
            servers["memweave"] = server
    if owns_hook(config.get("hooks", {})):
        raise DiagnosticError("SETUP_CONFLICT", "Inline MemWeave Hooks already exist; merge them into hooks.json first.")
    features = table(config, "features")
    if features.get("hooks") is not True:
        features["hooks"] = True
    configuration = hook_data(project)
    hooks = configuration["hooks"]
    generated = generated_hooks(project, home)
    for event, groups in generated.items():
        previous = manifest.get("hooks", {}).get(event, [])
        retained = []
        for group in hooks.get(event, []):
            if group in groups or group in previous:
                continue
            if owns_hook(group):
                raise DiagnosticError("SETUP_CONFLICT", f"Modified or unknown MemWeave Hook: {event}.")
            retained.append(group)
        hooks[event] = retained + groups
    previous = manifest.get("hooks", {})
    for event in set(hooks) - set(generated):
        retained = []
        for group in hooks[event]:
            if group in previous.get(event, []):
                continue
            if owns_hook(group):
                raise DiagnosticError("SETUP_CONFLICT", f"Unexpected MemWeave Hook event: {event}.")
            retained.append(group)
        if retained:
            hooks[event] = retained
        else:
            hooks.pop(event, None)
    skill = packaged_skill_bytes()
    current = project.read(SKILL)
    previous_hash = manifest.get("resources", {}).get(SKILL, {}).get("sha256")
    if scope != "user" and current is not None and current != skill and fingerprint(current) != previous_hash:
        raise DiagnosticError("SETUP_CONFLICT", "Skill was modified; preserve and merge it before setup.")
    validate_agents_block(project, manifest)
    merged_agents_content = merged_agents(project)
    desired = {
        CONFIG: tomlkit.dumps(config).encode("utf-8"),
        HOOKS: json_bytes(configuration),
        SKILL: skill,
        AGENTS: merged_agents_content.encode("utf-8"),
        ".codex/.gitignore": merged_ignore(project, ".codex/.gitignore", [
            "/config.toml", "/hooks.json", "/memweave.json", "/memweave-backups/",
            "/.memweave-setup.lock", "/.gitignore",
        ]),
        ".agents/skills/memweave-continuity/.gitignore": merged_ignore(
            project, ".agents/skills/memweave-continuity/.gitignore", ["*"],
        ),
        MANIFEST: json_bytes(dict(
            format=1, client="codex", version=__version__, root=str(project.root),
            home=str(home), toolset="universal", server=server, hooks=generated,
            resources={
                SKILL: dict(sha256=fingerprint(skill), managed=True),
                AGENTS: dict(sha256=fingerprint(AGENTS_BLOCK.encode("utf-8")), managed=True),
            },
        )),
    }
    if scope == "user":
        desired.pop(SKILL)
        desired.pop(".agents/skills/memweave-continuity/.gitignore")
        desired[MANIFEST] = json_bytes(dict(
            format=1, client="codex", version=__version__, root=str(project.root),
            home=str(home), toolset="universal", mcp_scope="user", server=server,
            hooks=generated,
            resources={
                AGENTS: dict(sha256=fingerprint(AGENTS_BLOCK.encode("utf-8")), managed=True),
            },
        ))
    return {relative: (project.read(relative), content) for relative, content in desired.items()
            if project.read(relative) != content}


def setup_codex(root, home=None, toolset=None, *, global_base=None, mcp_scope=None):
    project = ProjectFiles(root, directory=".")
    selected = selected_home(home, {})
    try:
        manifest = manifest_data(project)
        selected = selected_home(home, manifest)
        scope = resolve_codex_scope(manifest, mcp_scope)
        installation_plan(project, selected, toolset, manifest, mcp_scope=scope)
        project.path(".codex").mkdir(parents=True, exist_ok=True)
        with FileLock(project.path(".codex/.memweave-setup.lock"), timeout=3):
            manifest = manifest_data(project)
            selected = selected_home(home, manifest)
            scope = resolve_codex_scope(manifest, mcp_scope)
            plan = installation_plan(project, selected, toolset, manifest, mcp_scope=scope)
            service = Service(selected)
            service.initialize()
            service.project_register(
                str(project.root), project.root.name,
                "setup-" + fingerprint(str(project.root).encode("utf-8")),
            )
            backup = apply_plan(project, plan, backup_prefix=".codex/memweave-backups")
        return report(project, selected, toolset, mcp_scope=scope,
                      state="installed" if plan else "up_to_date",
                      changed_files=list(plan), backup_directory=backup)
    except Timeout as error:
        raise DiagnosticError("LOCK_BUSY", "Another setup is running; retry after it finishes.") from error
    except DiagnosticError as error:
        return report(project, selected, toolset, state="needs_attention", changed_files=[], checks=[dict(
            name="configuration", state="error", message=str(error),
            fix="保留并合并自定义配置后，使用同一解释器重新执行 setup --client codex。",
        )])


def check_codex(root, home=None, probe=False, *, global_base=None, mcp_scope=None):
    project = ProjectFiles(root, directory=".")
    checks = []
    selected = selected_home(home, {})
    scope = "user" if mcp_scope == "user" else "project"

    def check(name, passed, message):
        checks.append(dict(name=name, state="ok" if passed else "error", message=message,
                           fix="" if passed else "检查并保留自定义内容，重新运行 setup --client codex --root <目录>。"))

    try:
        manifest = manifest_data(project)
        scope = resolve_codex_scope(manifest, mcp_scope)
        selected = selected_home(home, manifest)
        config = read_config(project)
        servers = config.get("mcp_servers", {})
        if not isinstance(servers, Mapping):
            raise DiagnosticError("CONFIG_INVALID", "Codex mcp_servers must be a table.")
        existing = servers.get("memweave")
        server = codex_server_command(selected)
        if scope == "user":
            global_path = codex_global_config_path(global_base)
            global_existing = None
            try:
                if global_path.is_file():
                    global_doc = tomlkit.parse(global_path.read_text(encoding="utf-8-sig"))
                    global_servers = global_doc.get("mcp_servers", {})
                    if isinstance(global_servers, Mapping):
                        raw_global = global_servers.get("memweave")
                        if isinstance(raw_global, Mapping):
                            global_existing = dict(raw_global)
                            if "required" not in global_existing:
                                global_existing["required"] = server["required"]
                            if "startup_readiness" not in global_existing:
                                global_existing["startup_readiness"] = server["startup_readiness"]
            except (OSError, UnicodeError, ValueError, TypeError):
                global_existing = None
            check(
                "mcp",
                global_existing == server and existing is None,
                "全局 Codex MCP 必须匹配当前安装，且项目内无重复条目。",
            )
        else:
            check("mcp", existing == server, "MCP 必须匹配当前安装的解释器、参数、记忆库和通用工具面。")
        features = config.get("features", {})
        check("features", isinstance(features, Mapping) and features.get("hooks") is True, "项目已启用 Hooks。")
        check("inline_hooks", not owns_hook(config.get("hooks", {})), "没有重复的内联 MemWeave Hooks。")
        expected = generated_hooks(project, selected)
        hooks = hook_data(project)["hooks"]
        check("hooks", all(
            all(group in hooks.get(event, []) for group in groups) for event, groups in expected.items()
        ) and all(
            not owns_hook(group) or group in expected.get(event, [])
            for event, groups in hooks.items() for group in groups
        ), "受管 Hook 定义完整且匹配当前安装。")
        skill = packaged_skill_bytes()
        if scope == "user":
            global_skill = codex_global_skill_path(global_base)
            check(
                "skill",
                global_skill.is_file() and global_skill.read_bytes() == skill,
                "全局 Codex Skill 存在且与包内资源一致。",
            )
        else:
            check("skill", project.read(SKILL) == skill, "当前 Skill 存在且与包内资源一致。")
        block = extract_managed_block(read_utf8_text(project, AGENTS, AGENTS), AGENTS)
        check(
            "agents",
            block is not None and canonical_block(block) == AGENTS_BLOCK,
            "AGENTS.md 必须包含受管的首轮 workspace_prepare 指令。",
        )
        if manifest:
            resources_ok = (
                manifest["resources"].get(AGENTS, {}).get("sha256")
                == fingerprint(AGENTS_BLOCK.encode("utf-8"))
            )
            if scope != "user":
                resources_ok = resources_ok and (
                    manifest["resources"][SKILL]["sha256"] == fingerprint(skill)
                )
            check("manifest", manifest["version"] == __version__ and manifest["server"] == server
                  and manifest["hooks"] == expected and manifest["home"] == str(selected)
                  and manifest.get("toolset") == "universal"
                  and codex_manifest_scope(manifest) == scope
                  and resources_ok,
                  "安装清单与当前版本和配置一致。")
        else:
            check("manual_configuration", existing is not None, "按实际配置检查手动接入，无受管清单。")
        status = Diagnostics(selected).status()["data"]
        check("memory_home", status["initialized"] and status["task_memory"] == "available", "记忆库已初始化。")
        if status["initialized"] and status["task_memory"] == "available":
            prepared = Service(selected).workspace_prepare(str(project.root), intent="inspect")
            check("project", prepared["state"] == "ready", "项目根目录或同仓库 worktree 已登记。")
    except (DiagnosticError, ValueError, KeyError, TypeError, AttributeError, OSError) as error:
        check("configuration", False, str(error) if isinstance(error, DiagnosticError) else "Invalid configuration.")
    output = report(project, selected, mcp_scope=scope, state="ready" if all(
        item["state"] == "ok" for item in checks
    ) else "needs_attention", checks=checks)
    if probe and output["state"] == "ready":
        try:
            verified = asyncio.run(probe_installation(server_command(selected), project.root))
            valid = (verified["version"] == __version__ and verified["toolset"] == "universal"
                     and verified["tool_count"] == output["tool_count"]
                     and Path(verified["home"]) == selected)
            check("protocol", valid, "已验证配置中的 stdio 服务版本、通用工具面、根目录和记忆库。")
            if valid:
                output.update(protocol_verification="stdlib_stdio", active_task_count=verified["active_task_count"])
        except Exception:
            check("protocol", False, "配置中的 stdio 服务未完成协议自检。")
        output["state"] = "ready" if all(item["state"] == "ok" for item in checks) else "needs_attention"
    return output


def uninstall_codex(root, home=None, *, global_base=None, mcp_scope=None, dry_run=False, force=False):
    project = ProjectFiles(root, directory=".")
    manifest = manifest_data(project)
    scope = resolve_codex_scope(manifest, mcp_scope)
    selected = selected_home(home, manifest)
    base_report = dict(
        version=__version__, client="codex", root=str(project.root), home=str(selected),
        mcp_scope=scope, toolset="universal", tool_count=UNIVERSAL_TOOL_COUNT,
        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["codex"],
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
    agents_old = project.read(AGENTS)
    if agents_old is not None:
        previous_agents = manifest.get("resources", {}).get(AGENTS, {}).get("sha256")
        agents_new = remove_managed_block(project, AGENTS, previous_agents, AGENTS, force=force)
        if agents_new != agents_old:
            plan[AGENTS] = (agents_old, agents_new)
    if scope != "user":
        for relative in (SKILL, ".agents/skills/memweave-continuity/.gitignore"):
            old = project.read(relative)
            if old is None:
                continue
            if relative == SKILL:
                previous_hash = manifest.get("resources", {}).get(SKILL, {}).get("sha256")
                if not force and previous_hash and fingerprint(old) != previous_hash:
                    raise DiagnosticError("SETUP_CONFLICT", "Skill was modified; preserve it before uninstall or pass --force.")
            plan[relative] = (old, None)
    hooks_old = project.read(HOOKS)
    if hooks_old is not None:
        configuration = project.load(HOOKS)
        hooks = configuration.get("hooks")
        if isinstance(hooks, dict):
            previous = manifest.get("hooks", {})
            generated = generated_hooks(project, selected)
            changed = False
            for event in list(hooks):
                groups = hooks.get(event) if isinstance(hooks.get(event), list) else []
                retained = []
                for group in groups:
                    if group in previous.get(event, []) or group in generated.get(event, []):
                        changed = True
                        continue
                    if owns_hook(group):
                        if not force:
                            raise DiagnosticError("SETUP_CONFLICT", f"Modified or unknown MemWeave Hook: {event}.")
                        changed = True
                        continue
                    retained.append(group)
                if retained:
                    hooks[event] = retained
                else:
                    hooks.pop(event, None)
                    changed = True
            if changed:
                if not hooks and set(configuration.keys()) <= {"hooks"}:
                    plan[HOOKS] = (hooks_old, None)
                else:
                    plan[HOOKS] = (hooks_old, json_bytes(configuration))
    if scope != "user":
        config_old = project.read(CONFIG)
        if config_old is not None:
            config = read_config(project)
            servers = config.get("mcp_servers")
            if isinstance(servers, Mapping) and "memweave" in servers:
                existing = servers.get("memweave")
                if not force and manifest.get("server") is not None and existing != manifest.get("server"):
                    raise DiagnosticError("SETUP_CONFLICT", "Existing MemWeave MCP differs in .codex/config.toml; preserve or pass --force.")
                del servers["memweave"]
                plan[CONFIG] = (config_old, tomlkit.dumps(config).encode("utf-8"))
    else:
        notes.append("Global Codex config.toml and global Skill are left untouched; remove manually if no longer needed.")
    manifest_old = project.read(MANIFEST)
    if manifest_old is not None:
        plan[MANIFEST] = (manifest_old, None)
    removed = sorted(relative for relative, (_, new) in plan.items() if new is None)
    updated = sorted(relative for relative, (_, new) in plan.items() if new is not None)
    if dry_run:
        return dict(
            **base_report, state="dry_run" if plan else "not_installed",
            dry_run=True, removed_files=removed, updated_files=updated,
            backup_directory=None, notes=notes,
        )
    backup = apply_uninstall_plan(project, plan, backup_prefix=".codex/memweave-backups")
    return dict(
        **base_report, state="uninstalled" if plan else "not_installed",
        dry_run=False, removed_files=removed, updated_files=updated,
        backup_directory=backup, notes=notes,
    )
