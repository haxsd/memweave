import json
import tempfile
import unittest
from pathlib import Path

from memweave.clients import get_adapter, managed_clients
from memweave.clients.antigravity import check_antigravity, setup_antigravity, uninstall_antigravity
from memweave.clients.claude_code import check_claude_code, setup_claude_code, uninstall_claude_code
from memweave.codex_installation import check_codex, setup_codex, uninstall_codex
from memweave.devin_installation import check_devin, setup_devin, uninstall_devin
from memweave.diagnostics import DiagnosticError
from memweave.installation import check_installation, setup_cursor, uninstall_cursor
from memweave.services import Service


class UninstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "home"
        self.global_base = base / "global"
        self.global_base.mkdir()
        with Service(self.home) as service:
            service.initialize()
            self.project = service.project_register(
                str(self.root), "项目", "test-register",
            )
            service.task_open(
                project_id=self.project["id"], title="保留数据",
                goal="卸载客户端不删除记忆库数据", acceptance=["数据保留"],
                operation_id="keep-task",
            )

    def test_all_adapters_register_uninstall(self):
        for client in managed_clients():
            adapter = get_adapter(client)
            self.assertTrue(callable(adapter.uninstall), client)

    def test_cursor_uninstall_lifecycle_and_custom_servers_preserved(self):
        cursor = self.root / ".cursor"
        cursor.mkdir(parents=True)
        (cursor / "mcp.json").write_text(json.dumps({
            "mcpServers": {"other": {"command": "echo"}},
        }), encoding="utf-8")
        setup_cursor(self.root, home=self.home)
        self.assertEqual(check_installation(self.root, home=self.home)["state"], "ready")

        preview = uninstall_cursor(self.root, home=self.home, dry_run=True)
        self.assertEqual(preview["state"], "dry_run")
        self.assertTrue(preview["data_preserved"])
        self.assertIn("memweave.json", preview["removed_files"])
        self.assertTrue((cursor / "memweave.json").is_file())

        removed = uninstall_cursor(self.root, home=self.home)
        self.assertEqual(removed["state"], "uninstalled")
        self.assertTrue(removed["data_preserved"])
        self.assertFalse((cursor / "memweave.json").exists())
        self.assertTrue((cursor / ".gitignore").is_file())
        mcp = json.loads((cursor / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("other", mcp["mcpServers"])
        self.assertNotIn("memweave", mcp["mcpServers"])
        self.assertEqual(check_installation(self.root, home=self.home)["state"], "needs_attention")
        self.assertEqual(uninstall_cursor(self.root, home=self.home)["state"], "not_installed")
        with Service(self.home) as service:
            self.assertEqual(service.vault.counts()["task"], 1)

    def test_codex_uninstall_preserves_agents_and_config_and_blocks_modified(self):
        (self.root / "AGENTS.md").write_text("# My rules\n\nKeep me\n", encoding="utf-8")
        codex_dir = self.root / ".codex"
        codex_dir.mkdir()
        (codex_dir / "config.toml").write_text(
            'model = "test"\n[mcp_servers.other]\ncommand = "echo"\n', encoding="utf-8",
        )
        setup_codex(self.root, home=self.home)
        self.assertEqual(check_codex(self.root, home=self.home)["state"], "ready")

        agents_text = (self.root / "AGENTS.md").read_text(encoding="utf-8")
        (self.root / "AGENTS.md").write_text(
            agents_text.replace("MemWeave continuity", "MemWeave custom"), encoding="utf-8",
        )
        with self.assertRaises(DiagnosticError) as caught:
            uninstall_codex(self.root, home=self.home)
        self.assertEqual(caught.exception.code, "SETUP_CONFLICT")

        removed = uninstall_codex(self.root, home=self.home, force=True)
        self.assertEqual(removed["state"], "uninstalled")
        agents_after = (self.root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Keep me", agents_after)
        self.assertNotIn("MemWeave continuity", agents_after)
        self.assertIn("other", (codex_dir / "config.toml").read_text(encoding="utf-8"))
        self.assertNotIn("memweave", (codex_dir / "config.toml").read_text(encoding="utf-8"))
        self.assertFalse((codex_dir / "memweave.json").exists())
        self.assertEqual(check_codex(self.root, home=self.home)["state"], "needs_attention")

    def test_devin_claude_and_antigravity_uninstall_closed_loop(self):
        setup_devin(self.root, home=self.home, global_base=str(self.global_base))
        self.assertEqual(check_devin(self.root, home=self.home, global_base=str(self.global_base))["state"], "ready")
        self.assertEqual(uninstall_devin(self.root, home=self.home, global_base=str(self.global_base))["state"], "uninstalled")
        self.assertEqual(check_devin(self.root, home=self.home, global_base=str(self.global_base))["state"], "needs_attention")

        (self.root / "CLAUDE.md").write_text("# Team instructions\n", encoding="utf-8")
        setup_claude_code(self.root, home=self.home)
        self.assertEqual(check_claude_code(self.root, home=self.home)["state"], "ready")
        self.assertEqual(uninstall_claude_code(self.root, home=self.home)["state"], "uninstalled")
        self.assertEqual((self.root / "CLAUDE.md").read_text(encoding="utf-8"), "# Team instructions\n")
        self.assertEqual(check_claude_code(self.root, home=self.home)["state"], "needs_attention")

        setup_antigravity(self.root, home=self.home, global_base=str(self.global_base))
        self.assertEqual(check_antigravity(self.root, home=self.home, global_base=str(self.global_base))["state"], "ready")
        self.assertEqual(uninstall_antigravity(self.root, home=self.home, global_base=str(self.global_base))["state"], "uninstalled")
        self.assertFalse((self.root / ".agents/plugins/memweave/memweave.json").exists())
        self.assertEqual(check_antigravity(self.root, home=self.home, global_base=str(self.global_base))["state"], "needs_attention")
        with Service(self.home) as service:
            self.assertEqual(service.vault.counts()["task"], 1)


if __name__ == "__main__":
    unittest.main()
