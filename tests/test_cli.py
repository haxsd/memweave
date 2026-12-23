import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

from memweave.integrations import mcp_python_executable


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name).resolve()
        self.home = base / "织忆 ' memory home"
        self.global_base = base / "global"
        self.global_base.mkdir()
        self.environment = {**os.environ, "PYTHONUTF8": "1"}

    def command(self, *arguments, input_text=None):
        return subprocess.run(
            [sys.executable, "-m", "memweave", *arguments, "--home", str(self.home)],
            input=input_text,
            capture_output=True,
            encoding="utf-8",
            env=self.environment,
            timeout=30,
            cwd=self.temporary.name,
        )

    def initialize(self):
        completed = self.command("init")
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_doctor_is_read_only_before_initialization(self):
        completed = self.command("doctor")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(json.loads(completed.stdout)["data"]["initialized"])
        self.assertFalse(self.home.exists())

    def test_init_handles_unicode_spaces_and_repeated_invocation(self):
        self.initialize()
        self.initialize()
        completed = self.command("doctor")
        self.assertTrue(json.loads(completed.stdout)["data"]["initialized"])
        self.assertTrue((self.home / "config.toml").is_file())

    def test_json_output_is_utf8_when_captured_without_pythonutf8(self):
        # Windows defaults to the ANSI code page for pipes.  Remove the test
        # helper's PYTHONUTF8 override so this covers the real Agent capture path.
        environment = {
            key: value for key, value in os.environ.items() if key != "PYTHONUTF8"
        }
        completed = subprocess.run(
            [sys.executable, "-m", "memweave", "init", "--home", str(self.home)],
            capture_output=True,
            encoding="utf-8",
            env=environment,
            timeout=20,
            cwd=self.temporary.name,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        output = json.loads(completed.stdout)
        self.assertEqual(
            Path(output["data"]["home"]).resolve(), self.home.resolve()
        )

    def test_export_cli_writes_a_markdown_archive(self):
        self.initialize()
        output = Path(self.temporary.name) / "cli-export.zip"
        completed = self.command("export", "--output", str(output))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)["data"]
        self.assertEqual(result["output"], str(output.resolve()))
        with zipfile.ZipFile(output) as archive:
            self.assertIn("manifest.json", archive.namelist())

    def test_import_cli_restores_a_clean_home(self):
        self.initialize()
        archive = Path(self.temporary.name) / "cli-import.zip"
        exported = self.command("export", "--output", str(archive))
        self.assertEqual(exported.returncode, 0, exported.stderr)
        preview = self.command("import", "--input", str(archive), "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(json.loads(preview.stdout)["data"]["dry_run"])
        restored = self.command("import", "--input", str(archive), "--strategy", "skip")
        self.assertEqual(restored.returncode, 0, restored.stderr)
        data = json.loads(restored.stdout)["data"]
        self.assertEqual(data["strategy"], "skip")
        self.assertEqual(data["total"], data["unchanged"])
        missing = self.command("import", "--input", str(archive.with_name("absent.zip")))
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stderr)["error"]["code"], "RECORD_INVALID")

    def test_call_reads_json_from_stdin_and_reports_domain_errors(self):
        self.initialize()
        registered = self.command("call", "project_register", input_text=json.dumps({
            "root": self.temporary.name, "name": "CLI 项目", "operation_id": "register",
        }))
        self.assertEqual(registered.returncode, 0, registered.stderr)
        project_id = json.loads(registered.stdout)["data"]["id"]
        listed = self.command("call", "project_list", "--input", "{}")
        self.assertEqual(json.loads(listed.stdout)["data"]["items"][0]["id"], project_id)
        invalid = self.command("call", "unknown", "--input", "{}")
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(json.loads(invalid.stderr)["error"]["code"], "RECORD_INVALID")

    def test_call_knowledge_index_returns_read_only_one_line_index(self):
        self.initialize()
        registered = self.command("call", "project_register", input_text=json.dumps({
            "root": self.temporary.name, "name": "索引项目", "operation_id": "register",
        }))
        self.assertEqual(registered.returncode, 0, registered.stderr)
        project_id = json.loads(registered.stdout)["data"]["id"]
        written = self.command("call", "memory_write", input_text=json.dumps({
            "project_id": project_id,
            "title": "CLI 索引知识",
            "body": "适用条件：CLI 可见",
            "sources": [{"type": "host", "reference": "cli"}],
            "status": "active",
            "operation_id": "cli-index-memory",
        }, ensure_ascii=False))
        self.assertEqual(written.returncode, 0, written.stderr)
        memory_id = json.loads(written.stdout)["data"]["id"]
        listed = self.command("call", "knowledge_index", "--input", json.dumps({
            "project_id": project_id,
        }))
        self.assertEqual(listed.returncode, 0, listed.stderr)
        data = json.loads(listed.stdout)["data"]
        self.assertEqual(data["format"], "one_line_per_record")
        self.assertEqual(data["active"]["total"], 1)
        self.assertEqual(data["active"]["returned"], 1)
        self.assertFalse(data["truncated"])
        line = data["active"]["items"][0]
        self.assertTrue(line.startswith(memory_id + " | "))
        self.assertIn("| fact |", line)
        self.assertIn("CLI 可见", line)
        self.assertLessEqual(len(line), 240)
        self.assertEqual(data["candidate"]["total"], 0)
        self.assertEqual(data["retired"]["total"], 0)

    def test_doctor_advertises_product_capabilities_after_initialization(self):
        self.initialize()
        completed = self.command("doctor")
        data = json.loads(completed.stdout)["data"]
        self.assertEqual(data["task_memory"], "available")
        self.assertEqual(data["long_term_memory"], "available")
        self.assertEqual(data["project_graph"], "available")

    def test_demo_accepts_current_directory_as_project_root(self):
        (Path(self.temporary.name) / "README.md").write_text("# 示例", encoding="utf-8")
        completed = self.command("demo", "--root", ".")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(json.loads(completed.stdout)["data"]["restart_readback"])

    def test_cursor_config_preserves_argument_boundaries_without_writing_files(self):
        completed = self.command("config", "--client", "cursor")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        server = json.loads(completed.stdout)["mcpServers"]["memweave"]
        self.assertEqual(server["args"], ["-m", "memweave", "serve", "--home", str(self.home)])
        self.assertEqual(Path(server["command"]), mcp_python_executable())
        self.assertFalse(self.home.exists())
        self.assertFalse((Path(self.temporary.name) / ".cursor").exists())

    def test_codex_config_is_valid_toml_with_absolute_interpreter(self):
        completed = self.command("config", "--client", "codex")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        server = tomllib.loads(completed.stdout)["mcp_servers"]["memweave"]
        self.assertEqual(server["args"][-1], str(self.home))
        self.assertEqual(Path(server["command"]), mcp_python_executable())
        self.assertEqual(server["env"]["PYTHONUTF8"], "1")
        self.assertTrue(server["required"])
        self.assertEqual(server["startup_readiness"], "catalog")

    def test_cursor_hook_command_quotes_powershell_literals(self):
        completed = self.command("config", "--client", "cursor", "--kind", "hooks")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        configuration = json.loads(completed.stdout)
        command = configuration["hooks"]["sessionStart"][0]["command"]
        self.assertEqual(configuration["version"], 1)
        if os.name == "nt":
            self.assertIn("'" + str(self.home).replace("'", "''") + "'", command)
            payload = json.dumps({"conversation_id": "ps-test"}, ensure_ascii=False)
            self.initialize()
            execution = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "$input | " + command],
                input=payload,
                capture_output=True,
                encoding="utf-8",
                env=self.environment,
                timeout=20,
            )
            self.assertEqual(execution.returncode, 0, execution.stderr)
            self.assertEqual(json.loads(execution.stdout), {})
            status = json.loads(self.command("doctor").stdout)["data"]
            self.assertEqual(status["hook_receipt_count"], 1)

    def test_codex_hooks_require_an_explicit_project_root(self):
        completed = self.command("config", "--client", "codex", "--kind", "hooks")
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(json.loads(completed.stderr)["error"]["code"], "RECORD_INVALID")

    def test_hook_records_minimal_event_and_returns_no_injected_context(self):
        self.initialize()
        completed = self.command(
            "hook", "--client", "cursor", "--event", "sessionStart",
            input_text=json.dumps({"conversation_id": "session-1", "prompt": "private"}),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {})
        status = json.loads(self.command("doctor").stdout)["data"]
        self.assertEqual(status["hook_receipt_count"], 1)
        self.assertEqual(status["clients"]["cursor"]["desktop_verification"], "unverified")

    def test_malformed_or_oversized_hook_input_does_not_block_host(self):
        self.initialize()
        for input_text in ["not-json", "[]", "x" * 65537, "[" * 20000 + "0" + "]" * 20000]:
            with self.subTest(size=len(input_text)):
                completed = self.command(
                    "hook", "--client", "cursor", "--event", "sessionStart",
                    input_text=input_text,
                )
                self.assertEqual(completed.returncode, 0)
                self.assertEqual(json.loads(completed.stdout), {})
                self.assertEqual(
                    json.loads(completed.stderr)["error"]["code"], "RECORD_INVALID"
                )
        self.assertEqual(json.loads(self.command("doctor").stdout)["data"]["hook_receipt_count"], 0)

    def test_claude_code_config_setup_and_check_work_via_cli(self):
        configured = self.command("config", "--client", "claude-code")
        self.assertEqual(configured.returncode, 0, configured.stderr)
        server = json.loads(configured.stdout)["mcpServers"]["memweave"]
        self.assertEqual(server["args"], ["-m", "memweave", "serve", "--home", str(self.home)])
        self.assertFalse(self.home.exists())

        project_root = Path(self.temporary.name).resolve() / "claude-proj"
        project_root.mkdir()
        installed = self.command(
            "setup", "--client", "claude-code", "--root", str(project_root), "--json",
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        data = json.loads(installed.stdout)["data"]
        self.assertEqual(data["state"], "installed")
        self.assertEqual(data["client"], "claude-code")
        self.assertTrue((project_root / "CLAUDE.md").is_file())
        self.assertTrue((project_root / ".mcp.json").is_file())

        checked = self.command(
            "check", "--client", "claude-code", "--root", str(project_root), "--json",
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["data"]["state"], "ready")

    def test_antigravity_config_setup_and_check_work_via_cli(self):
        mcp = self.command("config", "--client", "antigravity")
        self.assertEqual(mcp.returncode, 0, mcp.stderr)
        server = json.loads(mcp.stdout)["mcpServers"]["memweave"]
        self.assertEqual(server["args"], ["-m", "memweave", "serve", "--home", str(self.home)])
        self.assertEqual(server["tools"]["memweave_workspace_prepare"], {"eager": True})
        self.assertEqual(len(server["tools"]), 6)
        self.assertFalse(self.home.exists())

        hooks = self.command("config", "--client", "antigravity", "--kind", "hooks")
        self.assertEqual(hooks.returncode, 0, hooks.stderr)
        configuration = json.loads(hooks.stdout)
        entry = configuration["memweave-continuity"]["SessionStart"][0]
        self.assertIn("--client antigravity", entry["command"])

        project_root = Path(self.temporary.name).resolve() / "ag-proj"
        project_root.mkdir()
        installed = self.command(
            "setup", "--client", "antigravity", "--root", str(project_root),
            "--global-base", str(self.global_base), "--json",
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        data = json.loads(installed.stdout)["data"]
        self.assertEqual(data["state"], "installed")
        self.assertEqual(data["mcp_scope"], "project")
        self.assertTrue(
            (project_root / ".agents/plugins/memweave/mcp_config.json").is_file()
        )

        checked = self.command(
            "check", "--client", "antigravity", "--root", str(project_root),
            "--global-base", str(self.global_base), "--json",
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["data"]["state"], "ready")

    def test_antigravity_hook_accepts_camel_case_payload(self):
        project_root = Path(self.temporary.name).resolve() / "ag-hook-proj"
        project_root.mkdir()
        installed = self.command(
            "setup", "--client", "antigravity", "--root", str(project_root),
            "--global-base", str(self.global_base), "--json",
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        completed = self.command(
            "hook", "--client", "antigravity", "--event", "SessionStart",
            input_text=json.dumps({
                "conversationId": "ag-cli", "workspacePaths": [str(project_root)],
            }),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(set(json.loads(completed.stdout)), {"injectSteps"})
        status = json.loads(self.command("doctor").stdout)["data"]
        self.assertEqual(status["hook_receipt_count"], 1)

    def test_memory_refresh_sources_and_review_cli_commands(self):
        self.initialize()
        project_root = Path(self.temporary.name).resolve() / "review-proj"
        project_root.mkdir()
        (project_root / "guide.md").write_text("v1\n", encoding="utf-8")
        registered = self.command("call", "project_register", input_text=json.dumps({
            "root": str(project_root), "name": "CLI 复核项目", "operation_id": "cli-proj",
        }))
        self.assertEqual(registered.returncode, 0, registered.stderr)
        project_id = json.loads(registered.stdout)["data"]["id"]
        written = self.command("call", "memory_write", input_text=json.dumps({
            "project_id": project_id,
            "title": "CLI 刷新来源",
            "body": "刷新来源哈希不改变 memory_id。",
            "sources": [
                {"type": "file", "reference": "guide.md"},
                {"type": "user", "reference": "输入"},
            ],
            "evidence": [{"kind": "file", "reference": "guide.md", "summary": "ok"}],
            "status": "active",
            "operation_id": "cli-refresh-memory",
        }, ensure_ascii=False))
        self.assertEqual(written.returncode, 0, written.stderr)
        memory_id = json.loads(written.stdout)["data"]["id"]
        (project_root / "guide.md").write_text("v2\n", encoding="utf-8")

        dry = self.command("memory", "refresh-sources", "--project", str(project_root), "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_data = json.loads(dry.stdout)["data"]
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(dry_data["eligible_count"], 1)
        self.assertEqual(dry_data["items"][0]["id"], memory_id)

        applied = self.command("memory", "refresh-sources", "--project", str(project_root), "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        applied_data = json.loads(applied.stdout)["data"]
        self.assertFalse(applied_data["dry_run"])
        self.assertEqual(applied_data["refreshed_count"], 1)
        self.assertEqual(applied_data["refreshed"][0]["id"], memory_id)

        task_opened = self.command("call", "task_open", input_text=json.dumps({
            "project_id": project_id,
            "title": "待复核任务",
            "goal": "验证 CLI 空复核闭环",
            "acceptance": ["完成"],
            "operation_id": "cli-review-task",
        }, ensure_ascii=False))
        self.assertEqual(task_opened.returncode, 0, task_opened.stderr)
        task = json.loads(task_opened.stdout)["data"]
        closed = self.command("call", "task_close", input_text=json.dumps({
            "task_id": task["id"],
            "expected_revision": task["revision"],
            "expected_etag": task["etag"],
            "outcome": "completed",
            "summary": "完成",
            "acceptance_results": {"完成": "已确认"},
            "operation_id": "cli-review-close",
        }, ensure_ascii=False))
        self.assertEqual(closed.returncode, 0, closed.stderr)

        pending = self.command("review", "pending", "--project", str(project_root))
        self.assertEqual(pending.returncode, 0, pending.stderr)
        pending_data = json.loads(pending.stdout)["data"]
        self.assertEqual(pending_data["counts"]["pending_review_tasks"], 1)
        self.assertEqual(pending_data["tasks"][0]["id"], task["id"])

        closed_empty = self.command(
            "review", "close-empty", "--task", task["id"], "--summary", "无需沉淀新知识",
        )
        self.assertEqual(closed_empty.returncode, 0, closed_empty.stderr)
        reviewed = self.command("call", "task_read", input_text=json.dumps({"task_id": task["id"]}))
        self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
        self.assertEqual(json.loads(reviewed.stdout)["data"]["consolidation_status"], "reviewed")

    def test_serve_requires_an_initialized_home_and_keeps_stdout_clean(self):
        completed = self.command("serve")
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(json.loads(completed.stderr)["error"]["code"], "NOT_INITIALIZED")


if __name__ == "__main__":
    unittest.main()
