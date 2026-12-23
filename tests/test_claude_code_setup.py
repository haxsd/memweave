import json
import tempfile
import unittest
from pathlib import Path

from memweave.clients.base import MANAGED_INSTRUCTIONS_BLOCK
from memweave.clients.claude_code import (
    CLAUDE_MD, MCP_CONFIG, SKILL, check_claude_code, manifest_data, setup_claude_code,
)
from memweave.diagnostics import DiagnosticError
from memweave.installation import ProjectFiles
from memweave.integrations import server_command


class ClaudeCodeSetupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "project"
        self.root.mkdir()
        self.home = Path(self.temporary.name) / "memory home"

    def read(self, relative):
        return (self.root / relative).read_text(encoding="utf-8")

    def test_first_setup_writes_every_managed_surface(self):
        result = setup_claude_code(self.root, self.home)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(result["client"], "claude-code")
        self.assertEqual(result["bootstrap_channel"], "always_on_claude_md")
        servers = json.loads(self.read(MCP_CONFIG))["mcpServers"]
        self.assertEqual(servers["memweave"], server_command(self.home))
        self.assertIn(MANAGED_INSTRUCTIONS_BLOCK, self.read(CLAUDE_MD))
        self.assertIn("On registration_required, skip MemWeave silently", MANAGED_INSTRUCTIONS_BLOCK)
        self.assertTrue((self.root / SKILL).is_file())
        self.assertTrue((self.root / ".claude/memweave.json").is_file())
        self.assertIn("/memweave.json", self.read(".claude/.gitignore"))
        self.assertEqual(check_claude_code(self.root, self.home)["state"], "ready")

    def test_second_setup_is_idempotent(self):
        setup_claude_code(self.root, self.home)
        before = self.read(CLAUDE_MD)
        again = setup_claude_code(self.root, self.home)
        self.assertEqual(again["state"], "up_to_date")
        self.assertEqual(again["changed_files"], [])
        self.assertEqual(self.read(CLAUDE_MD), before)

    def test_user_content_and_other_servers_are_preserved(self):
        (self.root / MCP_CONFIG).write_text(json.dumps({"mcpServers": {
            "other": {"command": "node", "args": ["server.js"]},
        }}), encoding="utf-8")
        (self.root / CLAUDE_MD).write_bytes(
            b"# My project\r\n\r\nKeep this note.\r\n"
        )
        setup_claude_code(self.root, self.home)
        servers = json.loads(self.read(MCP_CONFIG))["mcpServers"]
        self.assertEqual(servers["other"]["command"], "node")
        self.assertIn("memweave", servers)
        text = self.read(CLAUDE_MD)
        self.assertIn("Keep this note.", text)
        self.assertIn(MANAGED_INSTRUCTIONS_BLOCK.splitlines()[1], text)
        self.assertIn(b"\r\n", (self.root / CLAUDE_MD).read_bytes())

    def test_hand_edited_resources_are_not_overwritten(self):
        setup_claude_code(self.root, self.home)
        skill = self.root / SKILL
        skill.write_text("locally customized", encoding="utf-8")
        result = setup_claude_code(self.root, self.home)
        self.assertEqual(result["state"], "needs_attention")
        self.assertEqual(skill.read_text(encoding="utf-8"), "locally customized")

    def test_edited_managed_block_blocks_setup(self):
        setup_claude_code(self.root, self.home)
        (self.root / CLAUDE_MD).write_text(
            "# Notes\n\n<!-- memweave:begin -->\nlocal edit\n<!-- memweave:end -->\n",
            encoding="utf-8",
        )
        result = setup_claude_code(self.root, self.home)
        self.assertEqual(result["state"], "needs_attention")
        self.assertIn("local edit", self.read(CLAUDE_MD))

    def test_different_mcp_entry_is_a_conflict(self):
        (self.root / MCP_CONFIG).write_text(json.dumps({"mcpServers": {
            "memweave": {"command": "python", "args": ["-m", "something.else"]},
        }}), encoding="utf-8")
        result = setup_claude_code(self.root, self.home)
        self.assertEqual(result["state"], "needs_attention")
        self.assertEqual(json.loads(self.read(MCP_CONFIG))["mcpServers"]["memweave"]["args"],
                         ["-m", "something.else"])

    def test_removed_resources_are_reported_and_repaired(self):
        setup_claude_code(self.root, self.home)
        (self.root / SKILL).unlink()
        (self.root / ".claude/.gitignore").unlink()
        found = check_claude_code(self.root, self.home)
        self.assertEqual(found["state"], "needs_attention")
        names = {item["name"] for item in found["checks"] if item["state"] == "error"}
        self.assertTrue({"skill", "gitignore"}.issubset(names))
        self.assertEqual(setup_claude_code(self.root, self.home)["state"], "installed")
        self.assertEqual(check_claude_code(self.root, self.home)["state"], "ready")

    def test_removed_managed_block_is_reported_and_protected(self):
        setup_claude_code(self.root, self.home)
        (self.root / CLAUDE_MD).write_bytes(b"# Only notes\n")
        found = check_claude_code(self.root, self.home)
        self.assertEqual(found["state"], "needs_attention")
        names = {item["name"] for item in found["checks"] if item["state"] == "error"}
        self.assertIn("claude_md", names)
        self.assertEqual(setup_claude_code(self.root, self.home)["state"], "needs_attention")
        self.assertEqual((self.root / CLAUDE_MD).read_bytes(), b"# Only notes\n")

    def test_protocol_probe_verifies_the_stdio_service(self):
        setup_claude_code(self.root, self.home)
        checked = check_claude_code(self.root, self.home, probe=True)
        self.assertEqual(checked["state"], "ready")
        self.assertEqual(checked["protocol_verification"], "stdlib_stdio")

    def test_manifest_is_validated(self):
        setup_claude_code(self.root, self.home)
        manifest_path = self.root / ".claude/memweave.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["client"], "claude-code")
        manifest["format"] = 2
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(setup_claude_code(self.root, self.home)["state"], "needs_attention")
        with self.assertRaises(DiagnosticError):
            manifest_data(ProjectFiles(self.root, directory="."))


if __name__ == "__main__":
    unittest.main()
