import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from memweave.diagnostics import CLIENT_BOOTSTRAP_CHANNELS, UNIVERSAL_TOOL_COUNT, Diagnostics
from memweave.integrations import (
    ANTIGRAVITY_EAGER_TOOLS, client_configuration, mcp_python_executable, server_command,
)
from memweave.server import create_server


ROOT = Path(__file__).resolve().parents[1]


class ServerStartupTests(unittest.TestCase):
    def test_server_instructions_declare_one_universal_core(self):
        with tempfile.TemporaryDirectory() as directory:
            server = create_server(Diagnostics(Path(directory)))
        self.assertIn(f"{UNIVERSAL_TOOL_COUNT}-tool core is identical for every stdio MCP client", server.instructions)
        self.assertIn("never capability tiers", server.instructions)
        self.assertIn("workspace_prepare recovery contract", server.instructions)
        self.assertIn("connected tool list alone is not a complete MemWeave experience", server.instructions)
        self.assertIn("startup channel (lifecycle Hook, always-on rule", server.instructions)
        self.assertIn("Skill is on-demand and does not by itself guarantee activation", server.instructions)
        self.assertIn("identify MemWeave tools by the memweave_* suffix", server.instructions)
        self.assertIn("do not treat a missing bare name", server.instructions)
        self.assertIn("do not assume there is no task", server.instructions)
        self.assertIn("verify actual files/tests before continuing", server.instructions)
        self.assertIn("When the user corrects the direction", server.instructions)
        self.assertIn("checkpoint the correction", server.instructions)
        self.assertIn("durable cross-task invariants", server.instructions)
        self.assertIn(
            "Task progress, version snapshots and one-off implementation details stay in task history",
            server.instructions,
        )
        self.assertEqual(
            CLIENT_BOOTSTRAP_CHANNELS["generic"],
            "manual_host_instruction_required",
        )

    def test_token_tax_stays_within_budget(self):
        from memweave.clients.antigravity import rule_text as antigravity_rule
        from memweave.clients.base import packaged_skill_bytes
        from memweave.devin_installation import rule_text as devin_rule
        from memweave.installation import rule_text as cursor_rule

        with tempfile.TemporaryDirectory() as directory:
            server = create_server(Diagnostics(Path(directory)))
            tools = asyncio.run(server.list_tools())
        tools_json = json.dumps(
            [tool.model_dump(by_alias=True) for tool in tools], ensure_ascii=False,
        )
        skill = packaged_skill_bytes().decode("utf-8").replace("\r\n", "\n")
        cursor_text = cursor_rule("D:/project").decode("utf-8")
        devin_text = devin_rule("D:/project").decode("utf-8")
        antigravity_text = antigravity_rule().decode("utf-8")
        self.assertEqual(len(tools), UNIVERSAL_TOOL_COUNT)
        self.assertEqual(UNIVERSAL_TOOL_COUNT, 17)
        self.assertLessEqual(len(tools_json), 21000)
        self.assertLessEqual(len(server.instructions), 2200)
        self.assertLessEqual(len(skill), 10500)
        self.assertLessEqual(len(skill.splitlines()), 135)
        self.assertLessEqual(len(cursor_text), 1450)
        self.assertLessEqual(len(devin_text), 1450)
        self.assertLessEqual(len(antigravity_text), 1450)

    def test_json_clients_share_the_same_mcp_server_core(self):
        home = (Path(tempfile.gettempdir()) / "memweave-shared-home").resolve()
        expected = server_command(home)
        for client in ("cursor", "devin", "claude-code", "antigravity", "generic"):
            with self.subTest(client=client):
                configured = json.loads(client_configuration(client, "mcp", home))
                entry = configured["mcpServers"]["memweave"]
                if client == "antigravity":
                    self.assertEqual(
                        {key: value for key, value in entry.items() if key != "tools"},
                        expected,
                    )
                    self.assertEqual(
                        entry["tools"],
                        {name: {"eager": True} for name in ANTIGRAVITY_EAGER_TOOLS},
                    )
                else:
                    self.assertEqual(entry, expected)

    def test_server_import_does_not_load_the_heavy_service(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from memweave.server import create_server; "
                "print('SERVICES_IMPORTED=' + str('memweave.services' in sys.modules))",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SERVICES_IMPORTED=False", result.stdout)


    def test_service_submodules_import_without_the_service_facade(self):
        for module in (
            "memweave.service_helpers",
            "memweave.service_migrations",
            "memweave.service_tasks",
            "memweave.service_knowledge",
        ):
            with self.subTest(module=module):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        f"import sys, {module}; "
                        "print('SERVICES_IMPORTED=' + str('memweave.services' in sys.modules))",
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("SERVICES_IMPORTED=False", result.stdout)

    def test_service_facade_stays_bounded(self):
        facade = ROOT / "src" / "memweave" / "services.py"
        lines = facade.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 750)

    def test_unexpected_service_start_failure_surfaces_as_tool_error(self):
        script = (
            "import asyncio, tempfile; from pathlib import Path; from unittest.mock import patch; "
            "from memweave.diagnostics import Diagnostics; from memweave.server import create_server; "
            "import memweave.services as s\n"
            "home = Path(tempfile.mkdtemp())\n"
            "server = create_server(Diagnostics(home))\n"
            "with patch.object(s.Service, 'start', side_effect=RuntimeError('boom')):\n"
            "    try:\n"
            "        asyncio.run(server.call_tool('memweave_system_status', {}))\n"
            "    except Exception as e:\n"
            "        print('ERR=' + type(e).__name__ + ':' + str(e))\n"
        )
        result = subprocess.run([sys.executable, "-c", script], cwd=ROOT,
                                capture_output=True, text=True, check=False)
        self.assertIn("boom", result.stdout + result.stderr)
        self.assertNotIn("ERR=RuntimeError", result.stdout, result.stdout + result.stderr)

    def test_mcp_python_executable_prefers_pythonw_only_on_windows_when_present(self):
        with tempfile.TemporaryDirectory() as directory:
            scripts = Path(directory) / "Scripts"
            scripts.mkdir()
            python_exe = scripts / "python.exe"
            python_exe.write_bytes(b"")
            self.assertEqual(mcp_python_executable(python_exe, is_windows=True), python_exe)

            pythonw_exe = scripts / "pythonw.exe"
            pythonw_exe.write_bytes(b"")
            self.assertEqual(mcp_python_executable(python_exe, is_windows=True), pythonw_exe)
            self.assertEqual(mcp_python_executable(python_exe, is_windows=False), python_exe)

    def test_hooks_keep_console_python_while_mcp_server_uses_gui_interpreter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / ".memweave"
            expected_hook_python = str(Path(sys.executable).absolute())
            cursor_hooks = json.loads(client_configuration("cursor", "hooks", home))
            for entries in cursor_hooks["hooks"].values():
                self.assertIn(expected_hook_python, entries[0]["command"])
                self.assertNotIn("pythonw.exe", entries[0]["command"].lower())
            codex_hooks = json.loads(client_configuration("codex", "hooks", home, root=root))
            for groups in codex_hooks["hooks"].values():
                command = groups[0]["hooks"][0]["command"]
                self.assertIn(expected_hook_python, command)
                self.assertNotIn("pythonw.exe", command.lower())


if __name__ == "__main__":
    unittest.main()
