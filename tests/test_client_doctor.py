import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tomlkit

from memweave.client_doctor import doctor_clients
from memweave.clients.antigravity import (
    PLUGIN_DIR as ANTIGRAVITY_PLUGIN_DIR, RULE as ANTIGRAVITY_RULE,
    setup_antigravity,
)
from memweave.clients.claude_code import SKILL as CLAUDE_SKILL, setup_claude_code
from memweave.codex_installation import setup_codex
from memweave.devin_installation import devin_config_path, setup_devin
from memweave.integrations import codex_server_command, server_command
from memweave.installation import fingerprint, setup_cursor
from memweave.services import Service


class ClientDoctorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "memory home"
        self.global_base = base / "global"
        self.global_base.mkdir()

    def snapshot(self):
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in self.root.rglob("*") if path.is_file()
        }

    def write_codex_global(self, server=None, include_root=False):
        directory = self.global_base / ".codex"
        directory.mkdir(parents=True, exist_ok=True)
        document = tomlkit.document()
        if include_root:
            projects = tomlkit.table()
            projects[str(self.root)] = {"trust_level": "trusted"}
            document["projects"] = projects
        if server is not None:
            servers = tomlkit.table()
            servers["memweave"] = server
            document["mcp_servers"] = servers
        (directory / "config.toml").write_text(tomlkit.dumps(document), encoding="utf-8")

    def test_healthy_installations_are_reported_without_writes(self):
        setup_cursor(self.root, self.home)
        setup_codex(self.root, self.home)
        setup_devin(self.root, self.home, global_base=self.global_base)
        setup_claude_code(self.root, self.home)
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        self.write_codex_global(server=server_command(self.home))
        first = doctor_clients(self.home, global_base=self.global_base)
        self.assertEqual(first["state"], "ready")
        self.assertEqual(first["summary"]["ready"], 6)
        self.assertEqual(first["coverage"]["state"], "complete")
        before = self.snapshot()
        second = doctor_clients(self.home, global_base=self.global_base)
        self.assertEqual(second, first)
        self.assertEqual(before, self.snapshot())

    def test_claude_code_project_drift_is_detected_and_repaired(self):
        setup_claude_code(self.root, self.home)
        skill = self.root / CLAUDE_SKILL
        skill.unlink()

        found = doctor_clients(
            self.home, clients=("claude-code",), global_base=self.global_base,
        )
        target = next(item for item in found["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "needs_attention")
        self.assertIn("skill_drift", {issue["code"] for issue in target["issues"]})

        repaired = doctor_clients(
            self.home, clients=("claude-code",), fix=True, global_base=self.global_base,
        )
        target = next(item for item in repaired["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "repaired")
        self.assertTrue(skill.is_file())
        self.assertEqual(
            doctor_clients(
                self.home, clients=("claude-code",), global_base=self.global_base,
            )["state"],
            "ready",
        )

    def test_devin_local_install_does_not_require_global_config(self):
        setup_devin(self.root, self.home, global_base=self.global_base)
        global_config = devin_config_path(self.global_base)
        self.assertFalse(global_config.exists())

        found = doctor_clients(
            self.home, clients=("devin",), global_base=self.global_base,
        )
        self.assertEqual(found["state"], "ready")
        self.assertEqual(found["coverage"]["state"], "complete")
        self.assertEqual(len(found["targets"]), 1)
        self.assertEqual(found["targets"][0]["scope"], "project")
        self.assertEqual(found["targets"][0]["state"], "ready")

    def test_devin_project_resources_are_repaired_without_creating_global_config(self):
        setup_devin(self.root, self.home, global_base=self.global_base)
        global_config = devin_config_path(self.global_base)
        self.assertFalse(global_config.exists())
        local_config = self.root / ".devin/mcp_config.local.json"
        before_local = local_config.read_bytes()
        skill = self.root / ".devin/skills/memweave-continuity/SKILL.md"
        skill.unlink()

        found = doctor_clients(
            self.home, clients=("devin",), global_base=self.global_base,
        )
        target = next(item for item in found["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "needs_attention")
        self.assertTrue(target["fixable"])

        repaired = doctor_clients(
            self.home, clients=("devin",), fix=True, global_base=self.global_base,
        )
        target = next(item for item in repaired["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "repaired")
        self.assertTrue(skill.is_file())
        self.assertEqual(before_local, local_config.read_bytes())
        self.assertFalse(global_config.exists())

    def test_devin_legacy_user_scope_remains_visible_to_doctor(self):
        setup_devin(
            self.root, self.home, global_base=self.global_base, mcp_scope="user",
        )
        found = doctor_clients(
            self.home, clients=("devin",), global_base=self.global_base,
        )
        self.assertEqual(found["state"], "ready")
        scopes = {target["scope"] for target in found["targets"]}
        self.assertEqual(scopes, {"global", "project"})

    def test_fix_continues_when_one_project_root_is_unwritable(self):
        bad = Path(self.temporary.name).resolve() / "bad project"
        bad.mkdir()
        for root in (self.root, bad):
            setup_cursor(root, self.home)
            (root / ".cursor" / ".gitignore").unlink()
        original = setup_cursor

        def flaky_setup_cursor(root, home, toolset="universal", **kwargs):
            if Path(root) == bad:
                raise PermissionError(13, "Access is denied", str(bad / ".cursor"))
            return original(root, home, toolset, **kwargs)

        with mock.patch("memweave.client_doctor.setup_cursor", side_effect=flaky_setup_cursor):
            repaired = doctor_clients(
                self.home, roots=[bad, self.root], clients=("cursor",),
                fix=True, global_base=self.global_base,
            )

        good = next(item for item in repaired["targets"] if item["root"] == str(self.root))
        failed = next(item for item in repaired["targets"] if item["root"] == str(bad))
        self.assertEqual(good["state"], "repaired")
        self.assertTrue((self.root / ".cursor" / ".gitignore").is_file())
        self.assertEqual(failed["state"], "needs_attention")
        self.assertEqual(failed["repair"]["state"], "failed")
        self.assertEqual(failed["repair"]["error_code"], "FIX_FAILED")
        self.assertIn("denied", failed["repair"]["message"].lower())
        self.assertIn("fix_failed", {issue["code"] for issue in failed["issues"]})
        self.assertEqual(repaired["state"], "needs_attention")

    def test_missing_cursor_local_ignore_is_reported_and_repaired(self):
        setup_cursor(self.root, self.home)
        ignore = self.root / ".cursor" / ".gitignore"
        ignore.unlink()
        found = doctor_clients(self.home, clients=("cursor",), global_base=self.global_base)
        target = next(item for item in found["targets"] if item["scope"] == "project")
        self.assertIn("local_ignore_missing", {issue["code"] for issue in target["issues"]})

        repaired = doctor_clients(
            self.home, clients=("cursor",), fix=True, global_base=self.global_base,
        )
        target = next(item for item in repaired["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "repaired")
        self.assertIn("/mcp.json", ignore.read_text(encoding="utf-8"))

    def test_codex_known_project_with_stale_home_is_repaired_and_idempotent(self):
        old_home = Path(self.temporary.name) / "old home"
        setup_codex(self.root, old_home)
        Service(self.home).initialize()
        self.write_codex_global(include_root=True)

        found = doctor_clients(self.home, clients=("codex",), global_base=self.global_base)
        self.assertEqual(found["state"], "needs_attention")
        target = next(item for item in found["targets"] if item["scope"] == "project")
        codes = {issue["code"] for issue in target["issues"]}
        self.assertTrue({"stale_home", "project_unregistered"}.issubset(codes))

        repaired = doctor_clients(
            self.home, clients=("codex",), fix=True, global_base=self.global_base,
        )
        self.assertEqual(repaired["state"], "repaired")
        target = next(item for item in repaired["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "repaired")
        self.assertTrue(target["restart_required"])
        self.assertTrue(Path(target["repair"]["backup_directory"]).is_dir())
        manifest = json.loads((self.root / ".codex/memweave.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["home"], str(self.home.resolve()))
        registered = Service(self.home).project_list()["items"]
        self.assertIn(str(self.root.resolve()), {item["root"] for item in registered})

        self.assertEqual(
            doctor_clients(self.home, clients=("codex",), global_base=self.global_base)["state"],
            "ready",
        )

    def test_uninstalled_codex_known_root_is_not_a_memweave_coverage_gap(self):
        Service(self.home).initialize()
        self.write_codex_global(include_root=True)
        result = doctor_clients(self.home, clients=("codex",), global_base=self.global_base)
        self.assertEqual(result["coverage"]["state"], "complete")
        self.assertEqual(result["coverage"]["missing_count"], 0)
        self.assertEqual(result["summary"]["not_installed"], 0)

    def test_global_project_conflict_is_reported_but_never_rewritten(self):
        setup_codex(self.root, self.home)
        old_home = Path(self.temporary.name) / "old home"
        self.write_codex_global(server=server_command(old_home, "core"), include_root=True)
        global_config = self.global_base / ".codex/config.toml"
        before = global_config.read_bytes()

        result = doctor_clients(self.home, clients=("codex",), global_base=self.global_base)
        global_target = next(item for item in result["targets"] if item["scope"] == "global")
        project_target = next(item for item in result["targets"] if item["scope"] == "project")
        self.assertIn("stale_home", {item["code"] for item in global_target["issues"]})
        self.assertIn("duplicate_mcp", {item["code"] for item in project_target["issues"]})

        repaired = doctor_clients(
            self.home, clients=("codex",), fix=True, global_base=self.global_base,
        )
        self.assertEqual(repaired["state"], "needs_attention")
        self.assertEqual(before, global_config.read_bytes())
        project_target = next(item for item in repaired["targets"] if item["scope"] == "project")
        self.assertNotIn("repair", project_target)

    def test_modified_managed_resource_is_preserved_when_fix_is_requested(self):
        setup_cursor(self.root, self.home)
        skill = self.root / ".cursor/skills/memweave-continuity/SKILL.md"
        skill.write_text("locally customized", encoding="utf-8")
        found = doctor_clients(self.home, clients=("cursor",), global_base=self.global_base)
        target = found["targets"][0]
        self.assertIn("skill_drift", {item["code"] for item in target["issues"]})

        before = self.snapshot()
        repaired = doctor_clients(
            self.home, clients=("cursor",), fix=True, global_base=self.global_base,
        )
        self.assertEqual(repaired["state"], "needs_attention")
        self.assertEqual(skill.read_text(encoding="utf-8"), "locally customized")
        self.assertEqual(before, self.snapshot())
        target = repaired["targets"][0]
        self.assertEqual(target["repair"]["state"], "failed")
        self.assertIn("modified", target["repair"]["message"].lower())

    def test_old_managed_resources_are_reported_and_refreshed_from_current_package(self):
        setup_cursor(self.root, self.home)
        skill = self.root / ".cursor/skills/memweave-continuity/SKILL.md"
        rule = self.root / ".cursor/rules/memweave.mdc"
        expected_skill = skill.read_bytes()
        expected_rule = rule.read_bytes()
        old_skill = b"old managed skill"
        old_rule = b"old managed rule"
        skill.write_bytes(old_skill)
        rule.write_bytes(old_rule)
        manifest_path = self.root / ".cursor/memweave.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["resources"]["skills/memweave-continuity/SKILL.md"]["sha256"] = fingerprint(old_skill)
        manifest["resources"]["rules/memweave.mdc"]["sha256"] = fingerprint(old_rule)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        found = doctor_clients(self.home, clients=("cursor",), global_base=self.global_base)
        target = found["targets"][0]
        self.assertEqual(found["state"], "needs_attention")
        self.assertTrue({"skill_drift", "rule_drift"}.issubset(
            {item["code"] for item in target["issues"]}
        ))

        repaired = doctor_clients(
            self.home, clients=("cursor",), fix=True, global_base=self.global_base,
        )
        self.assertEqual(repaired["state"], "repaired")
        self.assertEqual(skill.read_bytes(), expected_skill)
        self.assertEqual(rule.read_bytes(), expected_rule)
        self.assertEqual(
            doctor_clients(self.home, clients=("cursor",), global_base=self.global_base)["state"],
            "ready",
        )

    def test_registered_missing_client_is_a_coverage_gap_and_is_repairable(self):
        Service(self.home).initialize()
        self.write_codex_global(server=server_command(self.home))
        setup_codex(self.root, self.home)
        Service(self.home).project_register(
            str(self.root), "coverage gap", "register-coverage-gap",
        )

        found = doctor_clients(self.home, clients=("cursor", "codex"), global_base=self.global_base)
        cursor_target = next(
            item for item in found["targets"]
            if item["scope"] == "project" and item["client"] == "cursor"
        )
        self.assertEqual(cursor_target["state"], "not_installed")
        self.assertTrue(cursor_target["fixable"])
        self.assertEqual(found["coverage"]["state"], "incomplete")
        self.assertEqual(found["coverage"]["missing_count"], 1)
        self.assertFalse(found["coverage"]["missing"][0]["global_fallback"])
        self.assertEqual(found["state"], "needs_attention")

        before = self.snapshot()
        self.assertEqual(
            doctor_clients(self.home, clients=("cursor", "codex"), global_base=self.global_base),
            found,
        )
        self.assertEqual(before, self.snapshot())

        repaired = doctor_clients(
            self.home, clients=("cursor", "codex"), fix=True, global_base=self.global_base,
        )
        cursor_target = next(
            item for item in repaired["targets"]
            if item["scope"] == "project" and item["client"] == "cursor"
        )
        self.assertEqual(cursor_target["state"], "repaired")
        self.assertEqual(repaired["coverage"]["state"], "complete")
        self.assertEqual(repaired["state"], "repaired")
        self.assertTrue((self.root / ".cursor/mcp.json").is_file())

        final = doctor_clients(self.home, clients=("cursor", "codex"), global_base=self.global_base)
        self.assertEqual(final["state"], "ready")
        self.assertEqual(final["coverage"]["state"], "complete")
        self.assertEqual(final["summary"]["not_installed"], 0)

    def test_cli_json_reports_registered_missing_client_as_needs_attention(self):
        Service(self.home).initialize()
        Service(self.home).project_register(
            str(self.root), "cli coverage", "register-cli-coverage",
        )
        environment = {
            **os.environ, "PYTHONUTF8": "1", "USERPROFILE": str(self.global_base),
            "HOME": str(self.global_base),
        }
        completed = subprocess.run(
            [sys.executable, "-m", "memweave", "clients", "doctor",
             "--home", str(self.home), "--client", "cursor", "--json"],
            capture_output=True, encoding="utf-8", env=environment,
            cwd=self.temporary.name, timeout=30,
        )
        self.assertEqual(completed.returncode, 1, completed.stderr)
        data = json.loads(completed.stdout)["data"]
        self.assertEqual(data["state"], "needs_attention")
        self.assertEqual(data["coverage"]["state"], "incomplete")
        self.assertEqual(data["targets"][0]["state"], "not_installed")
        self.assertEqual(data["targets"][0]["root"], str(self.root.resolve()))

    def test_explicit_uninstalled_root_is_read_only(self):
        Service(self.home).initialize()
        result = doctor_clients(
            self.home, roots=[self.root], clients=("cursor", "codex"),
            fix=True, global_base=self.global_base,
        )
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["summary"]["not_installed"], 2)
        self.assertEqual(result["coverage"]["state"], "incomplete")
        self.assertEqual(result["coverage"]["missing_count"], 2)
        self.assertTrue(all(not item["fixable"] for item in result["coverage"]["missing"]))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cli_json_discovers_explicit_project(self):
        setup_cursor(self.root, self.home)
        environment = {
            **os.environ, "PYTHONUTF8": "1", "USERPROFILE": str(self.global_base),
            "HOME": str(self.global_base),
        }
        completed = subprocess.run(
            [sys.executable, "-m", "memweave", "clients", "doctor",
             "--home", str(self.home), "--root", str(self.root),
             "--client", "cursor", "--json"],
            capture_output=True, encoding="utf-8", env=environment,
            cwd=self.temporary.name, timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        data = json.loads(completed.stdout)["data"]
        self.assertEqual(data["state"], "ready")
        self.assertEqual(data["targets"][0]["scope"], "project")

    def test_cursor_and_codex_user_scope_are_ready_and_preserved_on_fix(self):
        global_base = self.global_base
        (global_base / ".cursor").mkdir(parents=True)
        (global_base / ".codex").mkdir(parents=True)
        server = server_command(self.home)
        (global_base / ".cursor/mcp.json").write_text(
            json.dumps({"mcpServers": {"memweave": server}}), encoding="utf-8",
        )
        skill_bytes = (
            Path(__file__).resolve().parents[1] / "src/memweave/skills/memweave-continuity/SKILL.md"
        ).read_bytes()
        for target in (
            global_base / ".cursor/skills/memweave-continuity/SKILL.md",
            global_base / ".codex/skills/memweave-continuity/SKILL.md",
        ):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(skill_bytes)
        codex_server = codex_server_command(self.home)
        (global_base / ".codex/config.toml").write_text(
            tomlkit.dumps({"mcp_servers": {"memweave": codex_server}}),
            encoding="utf-8",
        )

        setup_cursor(self.root, self.home, global_base=global_base, mcp_scope="user")
        setup_codex(self.root, self.home, global_base=global_base, mcp_scope="user")
        result = doctor_clients(
            self.home, clients=("cursor", "codex"), global_base=global_base,
        )
        self.assertEqual(result["state"], "ready")
        project_targets = [item for item in result["targets"] if item["scope"] == "project"]
        self.assertTrue(project_targets)
        self.assertTrue(all(item["state"] == "ready" for item in project_targets))
        self.assertFalse((self.root / ".cursor/mcp.json").exists())
        self.assertFalse((self.root / ".codex/config.toml").read_text(encoding="utf-8").find("memweave") >= 0)

        (self.root / ".cursor/.gitignore").unlink()
        repaired = doctor_clients(
            self.home, clients=("cursor", "codex"), global_base=global_base, fix=True,
        )
        self.assertEqual(repaired["state"], "repaired")
        self.assertFalse((self.root / ".cursor/mcp.json").exists())
        self.assertNotIn(
            "memweave", (self.root / ".codex/config.toml").read_text(encoding="utf-8"),
        )
        self.assertEqual(
            doctor_clients(self.home, clients=("cursor", "codex"), global_base=global_base)["state"],
            "ready",
        )

    def test_antigravity_global_plugin_covers_every_project(self):
        setup_antigravity(
            self.root, self.home, global_base=self.global_base, mcp_scope="user",
        )
        result = doctor_clients(
            self.home, clients=("antigravity",), global_base=self.global_base,
        )
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["summary"]["not_installed"], 1)
        self.assertFalse(result["coverage"]["missing"][0]["fixable"])
        self.assertTrue(result["coverage"]["missing"][0]["global_fallback"])

    def test_antigravity_project_drift_is_detected_and_repaired(self):
        setup_antigravity(self.root, self.home, global_base=self.global_base)
        (self.root / ANTIGRAVITY_PLUGIN_DIR / ANTIGRAVITY_RULE).unlink()

        found = doctor_clients(
            self.home, clients=("antigravity",), global_base=self.global_base,
        )
        target = next(item for item in found["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "needs_attention")
        self.assertIn("rule_drift", {issue["code"] for issue in target["issues"]})

        repaired = doctor_clients(
            self.home, clients=("antigravity",), fix=True, global_base=self.global_base,
        )
        target = next(item for item in repaired["targets"] if item["scope"] == "project")
        self.assertEqual(target["state"], "repaired")
        self.assertTrue((self.root / ANTIGRAVITY_PLUGIN_DIR / ANTIGRAVITY_RULE).is_file())
        self.assertEqual(
            doctor_clients(
                self.home, clients=("antigravity",), global_base=self.global_base,
            )["state"],
            "ready",
        )

    def test_missing_registered_root_is_reported_without_aborting_scan(self):
        Service(self.home).initialize()
        Service(self.home).project_register(
            str(self.root), "temporary", "register-missing-root",
        )
        self.root.rmdir()
        result = doctor_clients(self.home, clients=("cursor",), global_base=self.global_base)
        self.assertEqual(result["state"], "needs_attention")
        target = next(item for item in result["targets"] if item["scope"] == "project")
        self.assertEqual(target["issues"][0]["code"], "root_invalid")

    def test_malformed_global_memweave_entry_is_reported(self):
        Service(self.home).initialize()
        directory = self.global_base / ".codex"
        directory.mkdir()
        (directory / "config.toml").write_text(
            '[mcp_servers]\nmemweave = "invalid"\n', encoding="utf-8",
        )
        result = doctor_clients(self.home, clients=("codex",), global_base=self.global_base)
        target = next(item for item in result["targets"] if item["scope"] == "global")
        self.assertEqual(target["state"], "needs_attention")
        self.assertEqual(target["issues"][0]["code"], "config_invalid")

    def test_empty_global_mcp_config_file_is_not_reported_as_invalid(self):
        Service(self.home).initialize()
        config_dir = self.global_base / ".gemini/config"
        config_dir.mkdir(parents=True)
        (config_dir / "mcp_config.json").write_text("", encoding="utf-8")
        result = doctor_clients(
            self.home, clients=("antigravity",), global_base=self.global_base,
        )
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["targets"], [])

    def test_global_codex_agents_block_is_reported_as_global_startup_rule(self):
        Service(self.home).initialize()
        setup_codex(self.root, self.home, global_base=self.global_base, mcp_scope="project")
        codex_global = self.global_base / ".codex"
        codex_global.mkdir(parents=True, exist_ok=True)
        agents_path = codex_global / "AGENTS.md"
        agents_path.write_text(
            "# Global Rules\n\n<!-- memweave:begin -->\nold\n<!-- memweave:end -->\n",
            encoding="utf-8",
        )
        result = doctor_clients(
            self.home, clients=("codex",), global_base=self.global_base,
        )
        self.assertEqual(result["state"], "needs_attention")
        global_target = next(item for item in result["targets"] if item["scope"] == "global")
        self.assertEqual(global_target["state"], "needs_attention")
        self.assertEqual(global_target["config_path"], str(agents_path))
        self.assertIn(
            "global_startup_rule",
            {issue["code"] for issue in global_target["issues"]},
        )
