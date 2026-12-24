import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from memweave import __version__
from memweave.clients.antigravity import (
    GITIGNORE, HOOKS_CONFIG, MANIFEST, MCP_CONFIG, PLUGIN_DIR, PLUGIN_MANIFEST,
    RULE, SKILL, check_antigravity, global_plugin_root, manifest_data, rule_text,
    setup_antigravity,
)
from memweave.diagnostics import DiagnosticError, Diagnostics
from memweave.hooks import AntigravityHooks
from memweave.installation import ProjectFiles
from memweave.integrations import (
    ANTIGRAVITY_EAGER_TOOLS, antigravity_hooks_config, antigravity_server_command,
    server_command,
)
from memweave.services import Service


class AntigravitySetupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name).resolve()
        self.base = base
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "memory home"
        self.global_base = base / "global"
        self.global_base.mkdir()

    @property
    def plugin(self):
        return self.root / PLUGIN_DIR

    def read(self, relative):
        return (self.plugin / relative).read_text(encoding="utf-8")

    def test_first_setup_writes_every_managed_surface(self):
        result = setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(result["client"], "antigravity")
        self.assertEqual(result["mcp_scope"], "project")
        self.assertEqual(
            result["bootstrap_channel"],
            "always_on_plugin_rule+lifecycle_hooks_best_effort",
        )
        servers = json.loads(self.read(MCP_CONFIG))["mcpServers"]
        self.assertEqual(servers["memweave"], antigravity_server_command(self.home))
        self.assertEqual(
            servers["memweave"]["tools"],
            {name: {"eager": True} for name in ANTIGRAVITY_EAGER_TOOLS},
        )
        self.assertEqual(json.loads(self.read(PLUGIN_MANIFEST))["name"], "memweave")
        hooks = json.loads(self.read(HOOKS_CONFIG))
        self.assertEqual(len(hooks["memweave-continuity"]["SessionStart"]), 1)
        self.assertTrue((self.plugin / RULE).is_file())
        self.assertTrue((self.plugin / SKILL).is_file())
        self.assertTrue((self.plugin / MANIFEST).is_file())
        self.assertIn("/mcp_config.json", self.read(GITIGNORE))
        self.assertEqual(check_antigravity(self.root, self.home, global_base=self.global_base)["state"], "ready")

    def test_second_setup_is_idempotent(self):
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        before = self.read(MANIFEST)
        again = setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(again["state"], "up_to_date")
        self.assertEqual(again["changed_files"], [])
        self.assertEqual(self.read(MANIFEST), before)

    def test_legacy_server_entry_without_tools_upgrades_cleanly(self):
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        legacy = server_command(self.home)
        mcp_document = json.loads(self.read(MCP_CONFIG))
        mcp_document["mcpServers"]["memweave"] = legacy
        (self.plugin / MCP_CONFIG).write_text(
            json.dumps(mcp_document, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        manifest = json.loads(self.read(MANIFEST))
        manifest["server"] = legacy
        (self.plugin / MANIFEST).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        self.assertEqual(check_antigravity(self.root, self.home, global_base=self.global_base)["state"], "needs_attention")
        upgraded = setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(upgraded["state"], "installed")
        servers = json.loads(self.read(MCP_CONFIG))["mcpServers"]
        self.assertEqual(servers["memweave"], antigravity_server_command(self.home))
        self.assertEqual(check_antigravity(self.root, self.home, global_base=self.global_base)["state"], "ready")

    def test_rule_text_requests_visible_status_and_plan_checkpoints(self):
        text = rule_text().decode("utf-8")
        self.assertLessEqual(len(text), 1450)
        for needle in (
            "MemWeave · 任务", "MemWeave · 尚未建立任务", "memweave_task_open",
            "Plan Mode", "memweave_task_checkpoint", "eager",
            "registration_required", "静默跳过",
        ):
            self.assertIn(needle, text)

    def test_other_servers_and_named_hooks_are_preserved(self):
        self.plugin.mkdir(parents=True)
        (self.plugin / MCP_CONFIG).write_text(json.dumps({"mcpServers": {
            "other": {"command": "node", "args": ["server.js"]},
        }}), encoding="utf-8")
        (self.plugin / HOOKS_CONFIG).write_text(json.dumps({
            "user-hook": {"SessionStart": [{"type": "command", "command": "echo hi"}]},
        }), encoding="utf-8")
        result = setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(result["state"], "installed")
        self.assertIsNotNone(result["backup_directory"])
        servers = json.loads(self.read(MCP_CONFIG))["mcpServers"]
        self.assertEqual(servers["other"]["command"], "node")
        self.assertIn("memweave", servers)
        hooks = json.loads(self.read(HOOKS_CONFIG))
        self.assertEqual(hooks["user-hook"]["SessionStart"][0]["command"], "echo hi")
        self.assertIn("memweave-continuity", hooks)
        self.assertEqual(check_antigravity(self.root, self.home, global_base=self.global_base)["state"], "ready")

    def test_hand_edited_managed_resources_are_not_overwritten(self):
        for relative in (RULE, PLUGIN_MANIFEST, SKILL):
            with self.subTest(relative=relative):
                temporary = self.base / ("case-" + relative.replace("/", "-"))
                (temporary / "project").mkdir(parents=True)
                root = temporary / "project"
                setup_antigravity(root, self.home, global_base=self.global_base)
                target = root / PLUGIN_DIR / relative
                target.write_text("locally customized", encoding="utf-8")
                result = setup_antigravity(root, self.home, global_base=self.global_base)
                self.assertEqual(result["state"], "needs_attention")
                self.assertIn("SETUP_CONFLICT", result["checks"][0]["message"])
                self.assertEqual(target.read_text(encoding="utf-8"), "locally customized")

    def test_edited_hook_entry_is_a_conflict(self):
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        hooks_path = self.plugin / HOOKS_CONFIG
        document = json.loads(hooks_path.read_text(encoding="utf-8"))
        document["memweave-continuity"]["SessionStart"][0]["command"] = "echo custom"
        hooks_path.write_text(json.dumps(document), encoding="utf-8")
        result = setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(result["state"], "needs_attention")
        self.assertIn("SETUP_CONFLICT", result["checks"][0]["message"])
        kept = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertEqual(
            kept["memweave-continuity"]["SessionStart"][0]["command"], "echo custom",
        )

    def test_different_mcp_entry_is_a_conflict(self):
        self.plugin.mkdir(parents=True)
        (self.plugin / MCP_CONFIG).write_text(json.dumps({"mcpServers": {
            "memweave": {"command": "python", "args": ["-m", "something.else"]},
        }}), encoding="utf-8")
        result = setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(result["state"], "needs_attention")
        servers = json.loads(self.read(MCP_CONFIG))["mcpServers"]
        self.assertEqual(servers["memweave"]["args"], ["-m", "something.else"])

    def test_removed_resources_are_reported_and_repaired(self):
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        (self.plugin / SKILL).unlink()
        (self.plugin / GITIGNORE).unlink()
        found = check_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(found["state"], "needs_attention")
        names = {item["name"] for item in found["checks"] if item["state"] == "error"}
        self.assertTrue({"skill", "gitignore"}.issubset(names))
        self.assertEqual(setup_antigravity(self.root, self.home, global_base=self.global_base)["state"], "installed")
        self.assertEqual(check_antigravity(self.root, self.home, global_base=self.global_base)["state"], "ready")

    def test_missing_installation_is_reported_without_writing(self):
        found = check_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(found["state"], "needs_attention")
        names = {item["name"] for item in found["checks"] if item["state"] == "error"}
        self.assertIn("installation", names)
        self.assertFalse(self.plugin.exists())

    def test_protocol_probe_verifies_the_stdio_service(self):
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        checked = check_antigravity(self.root, self.home, probe=True, global_base=self.global_base)
        self.assertEqual(checked["state"], "ready")
        self.assertEqual(checked["protocol_verification"], "stdlib_stdio")
        self.assertEqual(checked["tool_count"], 17)
        self.assertEqual(checked["version"], __version__)

    def test_manifest_is_validated(self):
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        manifest_path = self.plugin / MANIFEST
        original = manifest_path.read_text(encoding="utf-8")
        manifest_path.write_text(json.dumps({
            **json.loads(original), "format": 2,
}), encoding="utf-8")
        with self.assertRaises(DiagnosticError):
            manifest_data(ProjectFiles(self.plugin, directory="."), self.root)
        manifest_path.write_text(original, encoding="utf-8")
        self.assertEqual(manifest_data(ProjectFiles(self.plugin, directory="."), self.root)["client"],
                         "antigravity")

    def test_global_install_is_shared_across_registered_projects(self):
        result = setup_antigravity(
            self.root, self.home, global_base=self.global_base, mcp_scope="user",
        )
        self.assertEqual(result["state"], "installed")
        self.assertEqual(result["mcp_scope"], "user")
        plugin_root = global_plugin_root(self.global_base)
        self.assertTrue((plugin_root / MCP_CONFIG).is_file())
        self.assertFalse((self.root / PLUGIN_DIR).exists())

        other = self.base / "other project"
        other.mkdir()
        Service(self.home).initialize()
        Service(self.home).project_register(str(other), "other", "register-other")

        for root in (self.root, other):
            with self.subTest(root=str(root)):
                checked = check_antigravity(
                    root, self.home, probe=True, global_base=self.global_base,
                )
                self.assertEqual(checked["state"], "ready")
                self.assertEqual(checked["mcp_scope"], "user")
                self.assertEqual(checked["protocol_verification"], "stdlib_stdio")
                self.assertFalse((Path(root) / PLUGIN_DIR).exists())


class AntigravityHookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name).resolve()
        self.base = base
        self.root = base / "project"
        self.root.mkdir()
        (self.root / "README.md").write_text("# 示例项目", encoding="utf-8")
        self.home = base / "memory home"
        self.global_base = base / "global"
        self.global_base.mkdir()
        self.setup = setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.assertEqual(self.setup["state"], "installed")

    def hooks(self):
        return AntigravityHooks(Diagnostics(self.home), service=Service(self.home))

    def payload(self, **overrides):
        value = {
            "conversationId": "conv-1",
            "workspacePaths": [str(self.root)],
            "lastUserInput": "继续推进 MemWeave",
            "hookEventName": "SessionStart",
            "cwd": str(self.root),
        }
        value.update(overrides)
        return value

    def test_session_start_returns_strict_protojson(self):
        hooks = self.hooks()
        try:
            response = hooks.handle("SessionStart", self.payload())
        finally:
            hooks.close()
        self.assertEqual(set(response), {"injectSteps"})
        step = response["injectSteps"][0]
        self.assertEqual(set(step), {"systemMessage"})
        self.assertEqual(set(step["systemMessage"]), {"systemMessage"})
        self.assertIn("MemWeave", step["systemMessage"]["systemMessage"])

    def test_unregistered_or_anonymous_events_return_empty_object(self):
        unknown = self.base / "unregistered"
        unknown.mkdir()
        hooks = self.hooks()
        try:
            cases = {
                "unregistered root": self.payload(workspacePaths=[str(unknown)], cwd=str(unknown)),
                "missing conversation": {k: v for k, v in self.payload().items()
                                         if k != "conversationId"},
                "empty conversation": self.payload(conversationId=""),
            }
            for label, payload in cases.items():
                with self.subTest(label=label):
                    self.assertEqual(hooks.handle("SessionStart", payload), {})
            self.assertEqual(hooks.handle("Stop", self.payload()), {})
            self.assertEqual(hooks.handle("PreToolUse", self.payload()), {})
        finally:
            hooks.close()

    def test_workspace_paths_fall_back_to_cwd(self):
        hooks = self.hooks()
        try:
            response = hooks.handle("SessionStart", self.payload(workspacePaths=[]))
        finally:
            hooks.close()
        self.assertIn("injectSteps", response)

    def test_non_string_session_id_is_ignored(self):
        hooks = self.hooks()
        try:
            self.assertEqual(hooks.handle("SessionStart", self.payload(conversationId=17)), {})
        finally:
            hooks.close()

    @unittest.skipUnless(os.name == "nt", "cmd /c execution is Windows specific")
    def test_windows_hook_command_runs_through_cmd(self):
        hooks = json.loads((self.root / PLUGIN_DIR / HOOKS_CONFIG).read_text(encoding="utf-8"))
        command = hooks["memweave-continuity"]["SessionStart"][0]["command"]
        execution = subprocess.run(
            "cmd /c " + command,
            input=json.dumps(self.payload(), ensure_ascii=False),
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(execution.returncode, 0, execution.stderr)
        response = json.loads(execution.stdout)
        self.assertEqual(set(response), {"injectSteps"})
        receipt = Diagnostics(self.home).status()["data"]["hook_receipt_count"]
        self.assertEqual(receipt, 1)

    def test_hooks_config_points_at_this_memory_home(self):
        configuration = antigravity_hooks_config(self.home)
        entry = configuration["memweave-continuity"]["SessionStart"][0]
        self.assertEqual(entry["type"], "command")
        self.assertEqual(entry["timeout"], 20)
        self.assertIn(str(self.home), entry["command"])
        self.assertIn("--client antigravity", entry["command"])
        self.assertIn("--event SessionStart", entry["command"])


if __name__ == "__main__":
    unittest.main()
