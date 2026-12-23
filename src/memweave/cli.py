import argparse
import json
import sys
from pathlib import Path

from memweave import __version__
from memweave.diagnostics import Diagnostics, DiagnosticError, result


COMMAND_HELP = {
    "init": "初始化记忆库目录与本地元数据",
    "doctor": "只读检查记忆库初始化状态和版本",
    "serve": "以 stdio MCP 服务运行（通常由客户端启动）",
    "config": "输出某个客户端的 MCP/Hook 配置片段",
    "hook": "处理客户端生命周期 Hook 事件",
    "probe": "通过真实 stdio MCP 做一次读写自检",
    "call": "直接调用一个 Service action（调试/脚本）",
    "ui": "打开本地 Web 控制台（查看与维护）",
    "recover": "恢复中断的写入操作",
    "rebuild": "从 Markdown 重建派生搜索索引",
    "demo": "在临时记忆中跑一遍最小演示",
    "setup": "把 MemWeave 接入一个项目",
    "check": "检查项目接入并可选执行协议探测",
    "export": "导出规范 Markdown 与校验清单 ZIP",
    "import": "从导出的 ZIP 备份校验并导入记忆库",
    "memory": "知识库维护（原地刷新来源哈希）",
    "review": "待复核任务列表与无新知识收口",
    "uninstall": "安全卸载项目级或全局 MemWeave 接入（不动记忆库）",
    "archive": "预览并归档旧已归档任务及其检查点/阶段/并行单元",
}


def configure_pipe_encoding() -> None:
    """Keep CLI JSON and diagnostics readable when stdout is a pipe.

    Windows decodes text pipes with the active ANSI code page by default, so
    agents that capture ``memweave --json`` as UTF-8 otherwise see mojibake or
    a UnicodeDecodeError.  Interactive consoles keep their local encoding;
    captured output uses the explicit UTF-8 contract documented for JSON.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def emit_error(error: DiagnosticError) -> None:
    print(json.dumps({
        "status": "error",
        "error": {"code": error.code, "message": str(error)},
    }, ensure_ascii=False), file=sys.stderr)


def emit_installation(data: dict) -> None:
    state = data["state"]
    labels = {"installed": "接入已更新", "up_to_date": "接入已是当前版本",
              "ready": "本机接入检查通过", "needs_attention": "本机接入需要修复",
              "uninstalled": "接入已卸载（记忆库已保留）", "not_installed": "未发现 MemWeave 接入",
              "dry_run": "卸载预览（未写入）"}
    print(f"织忆 {data.get('version', __version__)} · {labels[state]}")
    print(f"项目：{data['root']}")
    if data.get("home"):
        print(f"记忆库：{data['home']}")
    if data.get("data_preserved"):
        print("记忆库数据已保留，未删除。")
    if data.get("toolset"):
        print(f"工具：{data['tool_count']} 个（通用）")
    for check in data.get("checks", []):
        if check["state"] != "ok":
            print(f"- {check['name']}: {check['message']}")
            print(f"  修复：{check['fix']}")
    if data.get("backup_directory"):
        print(f"原配置备份：{data['backup_directory']}")
    if data.get("protocol_verification") == "stdlib_stdio":
        print("协议自检：通过；桌面加载和自动触发仍须在客户端核对。")
    elif state in ("installed", "up_to_date"):
        print("在已有客户端中重新加载 MemWeave 后核对工具列表；本命令不会打开窗口。")
    for action in data.get("required_actions", []):
        print(f"- 待处理：{action}")


def emit_client_diagnosis(data: dict) -> None:
    labels = {
        "ready": "正常",
        "repaired": "已修复，需重载客户端",
        "needs_attention": "需要处理",
        "not_installed": "未安装",
    }
    print(f"织忆 {data['version']} · 客户端巡检：{labels[data['state']]}")
    print(f"记忆库：{data['home']}")
    summary = data["summary"]
    print(
        f"扫描：{data['roots_scanned']} 个项目根目录，{data['targets_scanned']} 个接入目标；"
        f"正常 {summary['ready']}，已修复 {summary['repaired']}，"
        f"待处理 {summary['needs_attention']}，未安装 {summary['not_installed']}。"
    )
    coverage = data.get("coverage", {})
    if coverage:
        coverage_label = "完整" if coverage.get("state") == "complete" else "不完整"
        print(f"覆盖：{coverage_label}；缺失 {coverage.get('missing_count', 0)} 个选定客户端入口。")
        for gap in coverage.get("missing", []):
            fallback = "有全局回退" if gap.get("global_fallback") else "无全局回退"
            action = "可修复" if gap.get("fixable") else "显式只读"
            location = gap.get("root") or "全局配置"
            print(f"- 覆盖缺口：{gap['client']} · {location}（{fallback}，{action}）")
    for target in data["targets"]:
        scope = "全局" if target["scope"] == "global" else "项目"
        location = target["root"] or target["config_path"]
        print(f"[{labels[target['state']]}] {target['client']} {scope} · {location}")
        for issue in target.get("issues", []):
            fixable = "，可修复" if issue["fixable"] else "，需人工处理"
            print(f"- {issue['code']}：{issue['message']}（{fixable}）")
        repair = target.get("repair")
        if repair:
            if repair.get("backup_directory"):
                print(f"  原配置备份：{repair['backup_directory']}")
            if repair.get("message"):
                print(f"  修复说明：{repair['message']}")
        for action in target.get("required_actions", []):
            print(f"- 待处理：{action}")
    fixable_gap = any(gap.get("fixable") for gap in coverage.get("missing", []))
    if data["state"] == "needs_attention" or fixable_gap:
        print(f'项目级可修复项：memweave clients doctor --home "{data["home"]}" --fix')


def run_hook(arguments: argparse.Namespace, diagnostics: Diagnostics) -> int:
    response = {}
    hooks = None
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise DiagnosticError("RECORD_INVALID", "Hook input exceeds 65536 bytes.")
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
            raise DiagnosticError("RECORD_INVALID", "Hook input must be UTF-8 JSON.") from error
        if arguments.client == "codex" and arguments.event == "UserPromptSubmit":
            session_id = payload.get("session_id")
            root = arguments.root.expanduser().resolve() if arguments.root is not None else None
            state = (
                diagnostics.hook_state("codex:" + session_id)
                if isinstance(session_id, str) and session_id else {}
            )
            if root is None or state.get("root") != str(root) or not state.get("compaction_pending"):
                print("{}")
                return 0
        diagnostics.record_hook(arguments.client, arguments.event, payload)
        from memweave.services import Service
        service = Service(diagnostics.home)
        if arguments.client == "codex":
            from memweave.codex_hooks import CodexHooks
            hooks = CodexHooks(diagnostics, arguments.root, service=service)
        elif arguments.client == "antigravity":
            from memweave.hooks import AntigravityHooks
            hooks = AntigravityHooks(diagnostics, service=service)
        else:
            from memweave.hooks import CursorHooks
            hooks = CursorHooks(diagnostics, service=service)
        response = hooks.handle(arguments.event, payload)
    except DiagnosticError as error:
        emit_error(error)
    except OSError:
        emit_error(DiagnosticError("STORAGE_ERROR", "Hook storage unavailable; continue the host task."))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        emit_error(DiagnosticError("RECORD_INVALID", "Invalid hook event; continue the host task."))
    except Exception:
        emit_error(DiagnosticError("STORAGE_ERROR", "Hook runtime unavailable; continue the host task."))
    finally:
        if hooks is not None:
            try:
                hooks.close()
            except Exception:
                pass
    print(json.dumps(response, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    configure_pipe_encoding()
    parser = argparse.ArgumentParser(
        prog="memweave",
        description="MemWeave 织忆：给本地编码 Agent 提供任务接续与可审查的项目知识。",
        epilog=(
            "常用流程：init → setup --client <cursor|codex|devin|claude-code|antigravity> --root <项目> → "
            "check --probe → 重载客户端。导出一份可迁移备份："
            "memweave export --home <记忆库> --output <文件.zip>。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "doctor", "serve", "config", "hook", "probe", "call", "ui", "recover", "rebuild", "demo", "setup", "check", "export", "import", "uninstall", "archive"):
        subparser = subparsers.add_parser(
            command,
            help=COMMAND_HELP[command],
            description=COMMAND_HELP[command],
        )
        subparser.add_argument(
            "--home", required=command not in ("setup", "check", "uninstall"), type=Path,
            help="记忆库目录；默认由 setup 写入的项目清单记录",
        )
        if command in ("serve", "config", "setup"):
            subparser.add_argument("--toolset", choices=("core", "full", "universal"), default=None,
                                   help=argparse.SUPPRESS)
        if command == "serve":
            subparser.add_argument("--diagnostic", action="store_true", help=argparse.SUPPRESS)
        if command == "config":
            subparser.add_argument("--client", required=True, choices=("cursor", "codex", "devin", "claude-code", "antigravity", "generic"))
            subparser.add_argument("--kind", choices=("mcp", "hooks"), default="mcp")
            subparser.add_argument("--root", type=Path)
        elif command == "hook":
            subparser.add_argument("--client", required=True, choices=("cursor", "codex", "antigravity"))
            subparser.add_argument("--event", required=True)
            subparser.add_argument("--root", type=Path)
        elif command == "call":
            subparser.add_argument("action")
            subparser.add_argument("--input")
        elif command == "ui":
            subparser.add_argument("--port", type=int, default=8765)
            subparser.add_argument("--no-browser", action="store_true")
            subparser.add_argument("--root", type=Path, default=Path.cwd())
        elif command == "demo":
            subparser.add_argument("--root", type=Path, default=Path.cwd())
        elif command == "export":
            subparser.add_argument("--output", required=True, type=Path, help="ZIP 输出路径")
            subparser.add_argument("--force", action="store_true", help="允许覆盖已有输出")
        elif command == "import":
            subparser.add_argument("--input", required=True, type=Path, help="待导入的 ZIP 路径")
            subparser.add_argument(
                "--strategy", choices=("fail", "skip", "overwrite"), default="fail",
                help="目标已有不同内容时的处理策略",
            )
            subparser.add_argument("--dry-run", action="store_true", help="只校验并预览结果，不写入文件")
            subparser.add_argument("--no-rebuild", action="store_true", help="跳过导入后的搜索索引重建")
        elif command in ("setup", "check"):
            subparser.add_argument("--root", type=Path, default=Path.cwd())
            subparser.add_argument("--json", action="store_true")
            subparser.add_argument("--client", choices=("cursor", "codex", "devin", "claude-code", "antigravity"), default="cursor")
            subparser.add_argument("--global-base", type=Path, help=argparse.SUPPRESS)
            subparser.add_argument(
                "--mcp-scope", choices=("local", "project", "user"), default=None,
                help="MCP scope for cursor/codex/devin/antigravity (antigravity accepts project or user).",
            )
            if command == "check":
                subparser.add_argument("--probe", action="store_true")
        elif command == "uninstall":
            subparser.add_argument("--root", type=Path, default=Path.cwd())
            subparser.add_argument("--client", choices=("cursor", "codex", "devin", "claude-code", "antigravity"), default="cursor")
            subparser.add_argument("--global-base", type=Path, help=argparse.SUPPRESS)
            subparser.add_argument("--mcp-scope", choices=("local", "project", "user"), default=None)
            subparser.add_argument("--dry-run", action="store_true", help="仅预览卸载计划，不修改文件")
            subparser.add_argument("--force", action="store_true", help="允许卸载时覆盖或移除非标准受管改动")
            subparser.add_argument("--json", action="store_true")
        elif command == "archive":
            subparser.add_argument("--older-than", required=True, type=int, help="仅归档早于指定天数的已归档任务")
            subparser.add_argument("--output", type=Path, help="--apply 必填：归档备份 ZIP 路径")
            archive_mode = subparser.add_mutually_exclusive_group()
            archive_mode.add_argument("--dry-run", action="store_true", help="仅预览，不写入")
            archive_mode.add_argument("--apply", action="store_true", help="先导出校验 ZIP 再删除旧记录")
            subparser.add_argument("--force", action="store_true", help="允许覆盖已有 ZIP 输出")
    clients_parser = subparsers.add_parser("clients", help="批量巡检客户端接入")
    clients_subparsers = clients_parser.add_subparsers(dest="clients_command", required=True)
    clients_doctor = clients_subparsers.add_parser("doctor")
    clients_doctor.add_argument("--home", type=Path, default=Path.home() / ".memweave")
    clients_doctor.add_argument("--root", action="append", type=Path)
    clients_doctor.add_argument("--client", choices=("all", "cursor", "codex", "devin", "claude-code", "antigravity"), default="all")
    clients_doctor.add_argument("--fix", action="store_true")
    clients_doctor.add_argument("--json", action="store_true")
    memory_parser = subparsers.add_parser("memory", help=COMMAND_HELP["memory"])
    memory_subparsers = memory_parser.add_subparsers(dest="memory_command", required=True)
    memory_refresh = memory_subparsers.add_parser("refresh-sources", help="原地刷新 active 知识的文件来源哈希")
    memory_refresh.add_argument("--home", required=True, type=Path, help="记忆库目录")
    memory_refresh.add_argument("--project", type=Path, help="仅处理指定项目根目录")
    refresh_mode = memory_refresh.add_mutually_exclusive_group()
    refresh_mode.add_argument("--dry-run", action="store_true", help="仅预览变化，不写入")
    refresh_mode.add_argument("--apply", action="store_true", help="写入刷新后的来源哈希")
    review_parser = subparsers.add_parser("review", help=COMMAND_HELP["review"])
    review_subparsers = review_parser.add_subparsers(dest="review_command", required=True)
    review_pending = review_subparsers.add_parser("pending", help="列出待复核的任务与阶段")
    review_pending.add_argument("--home", required=True, type=Path, help="记忆库目录")
    review_pending.add_argument("--project", type=Path, help="仅查看指定项目根目录")
    review_close_empty = review_subparsers.add_parser("close-empty", help="人工确认无需沉淀新经验并完成空复核")
    review_close_empty.add_argument("--home", required=True, type=Path, help="记忆库目录")
    review_close_empty.add_argument("--task", required=True, help="任务 ID")
    review_close_empty.add_argument("--summary", default="人工确认该任务无需沉淀新知识，完成空复核。", help="复核说明")
    arguments = parser.parse_args(argv)
    diagnostics = Diagnostics(arguments.home) if arguments.home is not None else None
    if arguments.command == "hook":
        return run_hook(arguments, diagnostics)
    try:
        if arguments.command == "config":
            from memweave.integrations import client_configuration

            print(client_configuration(arguments.client, arguments.kind, arguments.home, arguments.toolset, root=arguments.root))
            return 0
        if arguments.command == "uninstall":
            from memweave.clients import get_adapter
            adapter = get_adapter(arguments.client)
            if arguments.client in ("cursor", "codex", "devin", "antigravity"):
                data = adapter.uninstall(
                    arguments.root, arguments.home, global_base=arguments.global_base,
                    mcp_scope=arguments.mcp_scope, dry_run=arguments.dry_run, force=arguments.force,
                )
            else:
                data = adapter.uninstall(
                    arguments.root, arguments.home, dry_run=arguments.dry_run, force=arguments.force,
                )
            output = result(data)
            if arguments.json:
                print(json.dumps(output, ensure_ascii=False, indent=2))
            else:
                emit_installation(output["data"])
            return 0
        if arguments.command == "clients":
            from memweave.client_doctor import CLIENTS, doctor_clients
            selected_clients = CLIENTS if arguments.client == "all" else (arguments.client,)
            output = result(doctor_clients(
                arguments.home, roots=arguments.root, clients=selected_clients,
                fix=arguments.fix,
            ))
            if arguments.json:
                print(json.dumps(output, ensure_ascii=False, indent=2))
            else:
                emit_client_diagnosis(output["data"])
            return 1 if output["data"]["state"] == "needs_attention" else 0
        if arguments.command == "memory":
            from memweave.services import Service
            service = Service(arguments.home)
            project_id = None
            if arguments.project is not None:
                project = service._project_for_root(arguments.project)
                if project is None:
                    raise DiagnosticError("RECORD_NOT_FOUND", "Project root is not registered in this memory home.")
                project_id = project["id"]
            with service:
                output = result(service.refresh_knowledge_sources(
                    project_id=project_id, apply=bool(arguments.apply),
                ))
            print(json.dumps(output, ensure_ascii=False, indent=2))
            return 0
        if arguments.command == "review":
            from memweave.services import Service
            service = Service(arguments.home)
            with service:
                if arguments.review_command == "pending":
                    project_id = None
                    if arguments.project is not None:
                        project = service._project_for_root(arguments.project)
                        if project is None:
                            raise DiagnosticError("RECORD_NOT_FOUND", "Project root is not registered in this memory home.")
                        project_id = project["id"]
                    output = result(service.pending_reviews(project_id=project_id))
                else:
                    task = service.task_read(arguments.task)
                    output = result(service.memory_review_complete(
                        task_id=task["id"],
                        expected_revision=task["revision"],
                        expected_etag=task["etag"],
                        memory_ids=[],
                        summary=arguments.summary,
                        operation_id=f"cli-close-empty-{task['id']}-{task['revision']}",
                    ))
            print(json.dumps(output, ensure_ascii=False, indent=2))
            return 0
        if arguments.command in ("setup", "check"):
            from memweave.clients import get_adapter
            if arguments.client == "devin":
                from memweave.devin_installation import check_devin, setup_devin
                if arguments.command == "setup":
                    output = result(setup_devin(
                        arguments.root, arguments.home, arguments.toolset,
                        global_base=arguments.global_base,
                        mcp_scope=arguments.mcp_scope,
                    ))
                else:
                    output = result(check_devin(
                        arguments.root, arguments.home, arguments.probe,
                        global_base=arguments.global_base,
                    ))
            elif arguments.client == "antigravity":
                from memweave.clients.antigravity import check_antigravity, setup_antigravity
                if arguments.command == "setup":
                    output = result(setup_antigravity(
                        arguments.root, arguments.home, arguments.toolset,
                        global_base=arguments.global_base,
                        mcp_scope=arguments.mcp_scope,
                    ))
                else:
                    output = result(check_antigravity(
                        arguments.root, arguments.home, arguments.probe,
                        global_base=arguments.global_base,
                        mcp_scope=arguments.mcp_scope,
                    ))
            else:
                adapter = get_adapter(arguments.client)
                if arguments.command == "setup":
                    if arguments.client in ("cursor", "codex"):
                        output = result(adapter.setup(
                            arguments.root, arguments.home, arguments.toolset,
                            global_base=arguments.global_base,
                            mcp_scope=arguments.mcp_scope,
                        ))
                    else:
                        output = result(adapter.setup(arguments.root, arguments.home, arguments.toolset))
                else:
                    if arguments.client in ("cursor", "codex"):
                        output = result(adapter.check(
                            arguments.root, arguments.home, arguments.probe,
                            global_base=arguments.global_base,
                            mcp_scope=arguments.mcp_scope,
                        ))
                    else:
                        output = result(adapter.check(arguments.root, arguments.home, arguments.probe))
            if arguments.json:
                print(json.dumps(output, ensure_ascii=False, indent=2))
            else:
                emit_installation(output["data"])
            return 1 if output["data"]["state"] == "needs_attention" else 0
        elif arguments.command == "init":
            from memweave.services import Service
            output = Service(arguments.home).initialize()
            output = {"status": "ok", "data": output}
        elif arguments.command == "doctor":
            output = diagnostics.status()
        elif arguments.command == "serve":
            diagnostics.ensure_initialized()
            from memweave.server import create_server
            create_server(
                diagnostics, arguments.toolset, diagnostic=arguments.diagnostic,
            ).run(transport="stdio")
            return 0
        elif arguments.command in ("call", "ui", "recover", "rebuild"):
            from memweave.services import Service
            service = Service(arguments.home)
            if arguments.command == "ui":
                from memweave.web import serve_ui
                with service:
                    serve_ui(
                        service, port=arguments.port, open_browser=not arguments.no_browser,
                        preferred_root=arguments.root,
                    )
                return 0
            if arguments.command == "call":
                raw = arguments.input if arguments.input is not None else sys.stdin.buffer.read(262145).decode("utf-8-sig")
                if len(raw.encode("utf-8")) > 262144:
                    raise DiagnosticError("RECORD_INVALID", "JSON input exceeds 256 KiB.")
                try:
                    parameters = json.loads(raw)
                except (ValueError, RecursionError) as error:
                    raise DiagnosticError("RECORD_INVALID", "Input must be a JSON object.") from error
                with service:
                    output = service.dispatch(arguments.action, parameters)
            else:
                with service:
                    output = service.dispatch(arguments.command)
        elif arguments.command == "demo":
            import asyncio

            from memweave.demo import run_demo
            output = asyncio.run(run_demo(arguments.home, arguments.root))
        elif arguments.command == "export":
            from memweave.export import export_home
            output = result(export_home(
                arguments.home, arguments.output, force=arguments.force,
            ))
        elif arguments.command == "import":
            from memweave.importing import import_home
            output = result(import_home(
                arguments.home, arguments.input, strategy=arguments.strategy,
                dry_run=arguments.dry_run, rebuild_index=not arguments.no_rebuild,
            ))
        elif arguments.command == "archive":
            from memweave.archiving import archive_history
            output = result(archive_history(
                arguments.home, older_than_days=arguments.older_than,
                output=arguments.output, apply=bool(arguments.apply), force=arguments.force,
            ))
        else:
            import asyncio

            from memweave.probe import run_probe

            output = asyncio.run(run_probe(arguments.home))
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except DiagnosticError as error:
        emit_error(error)
        return 1
    except OSError:
        emit_error(DiagnosticError("STORAGE_ERROR", "Cannot access the configured local path."))
        return 1
    except TimeoutError:
        emit_error(DiagnosticError("PROBE_TIMEOUT", "The stdio probe exceeded its time limit."))
        return 1
    except UnicodeError:
        emit_error(DiagnosticError("RECORD_INVALID", "Input must be UTF-8."))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
