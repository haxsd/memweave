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
        self.assertIn("On registration_required, skip MemWeave silently", server.instructions)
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

    def test_server_catalog_does_not_import_mcp_sdk_or_pydantic(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            script = (
                "import asyncio, sys; "
                "from pathlib import Path; "
                "from memweave.diagnostics import Diagnostics; "
                "from memweave.server import create_server; "
                f"server = create_server(Diagnostics(Path({str(home)!r}))); "
                "tools = asyncio.run(server.list_tools()); "
                "assert len(tools) == 17; "
                "print('MCP=' + str('mcp' in sys.modules) + "
                "' PYDANTIC=' + str('pydantic' in sys.modules) + "
                "' SERVICES=' + str('memweave.services' in sys.modules))"
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("MCP=False PYDANTIC=False SERVICES=False", result.stdout)

    def test_stdlib_client_cleans_up_when_handshake_fails(self):
        from memweave.stdio_client import StdioMCPClient

        async def run():
            client = StdioMCPClient({
                "command": sys.executable,
                "args": ["-c", "import sys; sys.exit(2)"],
            }, read_timeout=5.0)
            with self.assertRaises(RuntimeError):
                async with client:
                    pass
            self.assertIsNone(client._process)

        asyncio.run(run())

    def test_stdio_server_handles_ping_unknown_tool_and_malformed_json(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve() / "home"
            Diagnostics(home).initialize()
            process = subprocess.Popen(
                [sys.executable, "-m", "memweave", "serve", "--home", str(home)],
                cwd=ROOT,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.addCleanup(lambda: process.kill() if process.poll() is None else None)

            def send(message):
                process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
                process.stdin.flush()

            def recv():
                line = process.stdout.readline()
                if not line:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
                    stderr = process.stderr.read().decode("utf-8", "replace")
                    self.fail(f"Server closed stdout unexpectedly. stderr={stderr}")
                return json.loads(line.decode("utf-8"))

            try:
                send({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                })
                initialized = recv()
                self.assertEqual(initialized["result"]["protocolVersion"], "2025-11-25")
                self.assertEqual(initialized["result"]["serverInfo"]["name"], "MemWeave")
                self.assertFalse(initialized["result"]["capabilities"]["tools"]["listChanged"])

                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                self.assertEqual(recv()["result"], {})

                send({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
                listed = recv()
                self.assertEqual(len(listed["result"]["tools"]), UNIVERSAL_TOOL_COUNT)

                process.stdin.write(b"{not-json\n")
                process.stdin.flush()
                parse_error = recv()
                self.assertEqual(parse_error["error"]["code"], -32700)

                send({"jsonrpc": "2.0", "id": 4, "method": "server/discover", "params": {}})
                discover_error = recv()
                self.assertEqual(discover_error["error"]["code"], -32601)

                send({"jsonrpc": "2.0", "id": 5, "method": "unknown/method", "params": {}})
                unknown_error = recv()
                self.assertEqual(unknown_error["error"]["code"], -32601)

                send({
                    "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "memweave_recover", "arguments": {}},
                })
                unknown_tool = recv()
                self.assertTrue(unknown_tool["result"]["isError"])
                self.assertIn("Unknown tool", unknown_tool["result"]["content"][0]["text"])

                process.stdin.close()
                stderr = process.stderr.read().decode("utf-8", "replace")
                self.assertEqual(process.wait(timeout=10), 0, stderr)
            finally:
                if process.poll() is None:
                    process.kill()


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
