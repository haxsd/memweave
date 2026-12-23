"""Managed MemWeave installation for Claude Code.

Claude Code reads a project-level ``.mcp.json`` for MCP servers, ``CLAUDE.md``
for always-on project instructions and ``.claude/skills/`` for Skills.  Those
three surfaces are this adapter's activation channel: a connected tool list
alone is not a complete MemWeave installation.
"""

import asyncio
from pathlib import Path

from filelock import FileLock, Timeout

from memweave import __version__
from memweave.clients.base import (
    MANAGED_INSTRUCTIONS_BLOCK,
    canonical_block,
    extract_managed_block,
    fingerprint,
    is_sha256,
    managed_host_config,
    merge_managed_block,
    merged_ignore,
    packaged_skill_bytes,
    read_utf8_text,
    remove_managed_block,
    remove_managed_host_config,
    validate_managed_block,
)
from memweave.diagnostics import (
    CLIENT_BOOTSTRAP_CHANNELS, UNIVERSAL_TOOL_COUNT, DiagnosticError, Diagnostics,
)
from memweave.installation import (
    ProjectFiles,
    apply_plan,
    apply_uninstall_plan,
    json_bytes,
    probe_installation,
    selected_home,
)
from memweave.integrations import server_command
from memweave.services import Service


CLIENT = "claude-code"
MANIFEST = ".claude/memweave.json"
MCP_CONFIG = ".mcp.json"
SKILL = ".claude/skills/memweave-continuity/SKILL.md"
CLAUDE_MD = "CLAUDE.md"
CLAUDE_BLOCK = MANAGED_INSTRUCTIONS_BLOCK
GITIGNORE = ".claude/.gitignore"
IGNORE_LINES = [
    "/memweave.json", "/memweave-backups/", "/.memweave-setup.lock",
    "/skills/memweave-continuity/", "/.gitignore",
]
REQUIRED_ACTIONS = [
    "在 Claude Code 中批准本项目级 .mcp.json，并确认工具列表出现 memweave_* 工具。",
    "重载当前会话或新开一个会话，让 CLAUDE.md 的受管启动块生效；本命令不会打开窗口。",
    "确认 MEMWEAVE 记忆库与项目根目录一致；配置自检不等于桌面验收。",
]
CHECK_FIX = "检查并保留自定义内容后，运行 memweave setup --client claude-code --root <目录>。"


def report(project, home, toolset=None, **fields):
    return dict(
        version=__version__, client=CLIENT, root=str(project.root), home=str(home),
        toolset="universal", tool_count=UNIVERSAL_TOOL_COUNT,
        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS[CLIENT],
        protocol_verification="not_run", desktop_verification="unverified",
        required_actions=list(REQUIRED_ACTIONS), **fields,
    )


def manifest_data(project):
    """Return a validated manifest; an empty dict means "not installed yet"."""
    manifest = project.load(MANIFEST)
    if not manifest:
        if project.read(MANIFEST) is not None:
            raise DiagnosticError("CONFIG_INVALID", "Empty Claude Code installation manifest.")
        return {}
    resources = manifest.get("resources")
    if (
        manifest.get("format") != 1
        or manifest.get("client") != CLIENT
        or manifest.get("root") != str(project.root)
        or manifest.get("toolset") not in (None, "core", "full", "universal")
        or not isinstance(manifest.get("version"), str)
        or not isinstance(manifest.get("home"), str)
        or not Path(manifest["home"]).is_absolute()
        or not isinstance(manifest.get("server"), dict)
        or not isinstance(resources, dict)
        or set(resources) != {SKILL, CLAUDE_MD}
        or any(
            not isinstance(resource, dict)
            or resource.get("managed") is not True
            or not is_sha256(resource.get("sha256"))
            for resource in resources.values()
        )
    ):
        raise DiagnosticError(
            "CONFIG_INVALID",
            "Invalid Claude Code installation manifest; preserve it before repairing.",
        )
    return manifest


def _claude_text(project):
    return read_utf8_text(project, CLAUDE_MD, CLAUDE_MD)


def installation_plan(project, home, toolset, manifest):
    server = server_command(home)
    servers = managed_host_config(project, MCP_CONFIG, server, manifest.get("server"))
    skill = packaged_skill_bytes()
    current_skill = project.read(SKILL)
    previous_skill = manifest.get("resources", {}).get(SKILL, {}).get("sha256")
    if current_skill is not None and current_skill != skill and fingerprint(current_skill) != previous_skill:
        raise DiagnosticError("SETUP_CONFLICT", "Skill was modified; preserve and merge it before setup.")
    previous_block = manifest.get("resources", {}).get(CLAUDE_MD, {}).get("sha256")
    validate_managed_block(project, CLAUDE_MD, CLAUDE_BLOCK, previous_block, CLAUDE_MD)
    merged_claude = merge_managed_block(project, CLAUDE_MD, CLAUDE_BLOCK, CLAUDE_MD)
    desired = {
        MCP_CONFIG: json_bytes(servers),
        SKILL: skill,
        CLAUDE_MD: merged_claude.encode("utf-8"),
        GITIGNORE: merged_ignore(project, GITIGNORE, IGNORE_LINES),
        MANIFEST: json_bytes(dict(
            format=1, client=CLIENT, version=__version__, root=str(project.root),
            home=str(home), toolset="universal", server=server,
            resources={
                SKILL: dict(sha256=fingerprint(skill), managed=True),
                CLAUDE_MD: dict(sha256=fingerprint(CLAUDE_BLOCK.encode("utf-8")), managed=True),
            },
        )),
    }
    return {
        relative: (project.read(relative), content)
        for relative, content in desired.items()
        if project.read(relative) != content
    }


def setup_claude_code(root, home=None, toolset=None):
    project = ProjectFiles(root, directory=".")
    selected = selected_home(home, {})
    try:
        manifest = manifest_data(project)
        selected = selected_home(home, manifest)
        installation_plan(project, selected, toolset, manifest)
        project.path(".claude").mkdir(parents=True, exist_ok=True)
        with FileLock(project.path(".claude/.memweave-setup.lock"), timeout=3):
            manifest = manifest_data(project)
            selected = selected_home(home, manifest)
            plan = installation_plan(project, selected, toolset, manifest)
            service = Service(selected)
            service.initialize()
            service.project_register(
                str(project.root), project.root.name,
                "setup-" + fingerprint(str(project.root).encode("utf-8")),
            )
            backup = apply_plan(project, plan, backup_prefix=".claude/memweave-backups")
        return report(
            project, selected, toolset,
            state="installed" if plan else "up_to_date",
            changed_files=list(plan), backup_directory=backup,
        )
    except Timeout as error:
        raise DiagnosticError("LOCK_BUSY", "Another setup is running; retry after it finishes.") from error
    except DiagnosticError as error:
        return report(
            project, selected, toolset, state="needs_attention", changed_files=[], checks=[dict(
                name="configuration", state="error", message=str(error),
                fix="保留并合并自定义配置后，使用同一解释器重新执行 setup --client claude-code。",
            )],
        )


def check_claude_code(root, home=None, probe=False):
    project = ProjectFiles(root, directory=".")
    checks = []
    selected = selected_home(home, {})

    def check(name, passed, message):
        checks.append(dict(
            name=name, state="ok" if passed else "error", message=message,
            fix="" if passed else CHECK_FIX,
        ))

    try:
        manifest = manifest_data(project)
        selected = selected_home(home, manifest)
        mcp = project.load(MCP_CONFIG)
        servers = mcp.get("mcpServers")
        existing = servers.get("memweave") if isinstance(servers, dict) else None
        server = server_command(selected)
        check("mcp", existing == server, "项目 MCP 必须匹配当前解释器、参数和记忆库。")
        check(
            "interpreter",
            isinstance((existing or {}).get("command"), str)
            and Path(existing["command"]).is_file(),
            "配置中的 Python 解释器路径存在。",
        )
        check("skill", project.read(SKILL) == packaged_skill_bytes(), "当前 Skill 存在且与包内资源一致。")
        block = extract_managed_block(_claude_text(project), CLAUDE_MD)
        check(
            "claude_md",
            block is not None and canonical_block(block) == CLAUDE_BLOCK,
            "CLAUDE.md 必须包含受管的首轮 workspace_prepare 指令。",
        )
        ignore = project.read(GITIGNORE) or b""
        ignore_lines = set(ignore.decode("utf-8-sig", "replace").splitlines())
        check("gitignore", all(line in ignore_lines for line in IGNORE_LINES),
              "Claude Code 本机受管文件已加入 .claude/.gitignore。")
        if manifest:
            check(
                "manifest",
                manifest["version"] == __version__
                and manifest["server"] == server
                and manifest["home"] == str(selected)
                and manifest.get("toolset") == "universal"
                and manifest["resources"][SKILL]["sha256"] == fingerprint(packaged_skill_bytes())
                and manifest["resources"][CLAUDE_MD]["sha256"]
                == fingerprint(CLAUDE_BLOCK.encode("utf-8")),
                "安装清单与当前版本和配置一致。",
            )
        else:
            check("manual_configuration", existing is not None, "按实际配置检查手动接入，无受管清单。")
        status = Diagnostics(selected).status()["data"]
        check("memory_home", status["initialized"] and status["task_memory"] == "available",
              "记忆库已初始化。")
        if status["initialized"] and status["task_memory"] == "available":
            prepared = Service(selected).workspace_prepare(str(project.root), intent="inspect")
            check("project", prepared["state"] == "ready", "项目根目录或同仓库 worktree 已登记。")
    except (DiagnosticError, ValueError, KeyError, TypeError, AttributeError, OSError) as error:
        check(
            "configuration", False,
            str(error) if isinstance(error, DiagnosticError) else "Invalid configuration.",
        )
    output = report(
        project, selected,
        state="ready" if all(item["state"] == "ok" for item in checks) else "needs_attention",
        checks=checks,
    )
    if probe and output["state"] == "ready":
        try:
            verified = asyncio.run(probe_installation(server, project.root))
            valid = (
                verified["version"] == __version__
                and verified["toolset"] == "universal"
                and verified["tool_count"] == output["tool_count"]
                and Path(verified["home"]) == selected
            )
            check("protocol", valid, "已验证配置中的 stdio 服务版本、工具面和记忆库。")
            if valid:
                output.update(
                    protocol_verification="stdlib_stdio",
                    active_task_count=verified["active_task_count"],
                )
        except Exception:
            check("protocol", False, "配置中的 stdio 服务未完成协议自检。")
        output["state"] = (
            "ready" if all(item["state"] == "ok" for item in checks) else "needs_attention"
        )
    return output


def uninstall_claude_code(root, home=None, *, dry_run=False, force=False):
    project = ProjectFiles(root, directory=".")
    manifest = manifest_data(project)
    selected = selected_home(home, manifest)
    base_report = dict(
        version=__version__, client=CLIENT, root=str(project.root), home=str(selected),
        toolset="universal", tool_count=UNIVERSAL_TOOL_COUNT,
        bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS[CLIENT],
        desktop_verification="unverified", data_preserved=True,
    )
    if not manifest:
        return dict(
            **base_report, state="not_installed", dry_run=bool(dry_run),
            removed_files=[], updated_files=[], backup_directory=None,
            notes=["No MemWeave installation manifest found for this project."],
        )
    plan = {}
    mcp_old = project.read(MCP_CONFIG)
    if mcp_old is not None:
        mcp_new = remove_managed_host_config(project, MCP_CONFIG, manifest.get("server"), force=force)
        if mcp_new != mcp_old:
            plan[MCP_CONFIG] = (mcp_old, mcp_new)
    claude_old = project.read(CLAUDE_MD)
    if claude_old is not None:
        previous_block = manifest.get("resources", {}).get(CLAUDE_MD, {}).get("sha256")
        claude_new = remove_managed_block(project, CLAUDE_MD, previous_block, CLAUDE_MD, force=force)
        if claude_new != claude_old:
            plan[CLAUDE_MD] = (claude_old, claude_new)
    skill_old = project.read(SKILL)
    if skill_old is not None:
        previous_skill = manifest.get("resources", {}).get(SKILL, {}).get("sha256")
        if not force and previous_skill and fingerprint(skill_old) != previous_skill:
            raise DiagnosticError("SETUP_CONFLICT", "Skill was modified; preserve it before uninstall or pass --force.")
        plan[SKILL] = (skill_old, None)
    manifest_old = project.read(MANIFEST)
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
    backup = apply_uninstall_plan(project, plan, backup_prefix=".claude/memweave-backups")
    return dict(
        **base_report, state="uninstalled" if plan else "not_installed",
        dry_run=False, removed_files=removed, updated_files=updated,
        backup_directory=backup, notes=[],
    )


__all__ = [
    "MANIFEST", "MCP_CONFIG", "SKILL", "CLAUDE_MD", "CLAUDE_BLOCK", "GITIGNORE",
    "installation_plan", "manifest_data", "setup_claude_code", "check_claude_code",
    "uninstall_claude_code",
]
