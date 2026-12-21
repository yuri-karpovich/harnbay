from __future__ import annotations

import json
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from harnbay.catalog import load_catalog
from harnbay.drivers import AgyDriver, ClaudeDriver, CodexDriver
from harnbay.history import HistoryManager
from harnbay.models import OwnershipConflictError
from harnbay.reconciler import build_reconcile_plan
from harnbay.resolver import resolve_profile
from harnbay.store import Store
from tests.fixtures import make_fixture_home


class StoreDriversAndReconcilerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_fixture_home(Path(self._tmp.name))

        env_dir = self.home / ".config/ai"
        env_dir.mkdir(parents=True)
        (env_dir / "personal.env").write_text(
            'GITHUB_PERSONAL_TOKEN="ghp_secret_$123"\n'
            'UNRELATED_SECRET="should_never_leak"\n'
            'REPORT_OUTPUT_DIR="/tmp/reports"\n',
            encoding="utf-8",
        )

        cat_path = self.home / ".harnbay/catalog.toml"
        raw = cat_path.read_text(encoding="utf-8")
        raw = raw.replace(
            '[settings]\nclients = ["agy", "codex"]',
            '[settings]\nclients = ["agy", "codex", "claude"]\n'
            '[settings.codex]\nenv_keys = ["REPORT_OUTPUT_DIR"]\nretired_env_keys = ["LEGACY_LEAKED_KEY"]',
        )
        raw = raw.replace(
            'command = "github-mcp-server"\nargs    = ["stdio"]\nenv     = ["GITHUB_PERSONAL_TOKEN"]',
            'command = "/usr/bin/env"\nargs    = []\nenv     = []\n'
            'env_map = { GITHUB_PERSONAL_ACCESS_TOKEN = "GITHUB_PERSONAL_TOKEN" }',
        )
        raw = raw.replace(
            "[compat]\n",
            '[compat]\nretired_marketplaces = ["legacy-mp"]\nretired_plugins = ["legacy-helper"]\n',
        )
        cat_path.write_text(raw, encoding="utf-8")

        self.catalog = load_catalog(cat_path, home_dir=self.home)
        self.store = Store(self.catalog)
        self.store.ensure_launchers()
        self.history = HistoryManager(self.home)
        (self.home / ".harnbay.toml").write_text(
            '[plugins]\ncode-review = "@community-mp"\n[rules]\nterminal = true\n',
            encoding="utf-8",
        )
        self.base = resolve_profile(self.catalog, self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _plan_all(self, project: Path, *, force: bool = False):
        prof = resolve_profile(self.catalog, project)
        ops = []
        for drv in (AgyDriver(), CodexDriver(), ClaudeDriver()):
            ops.extend(drv.plan_project(self.catalog, project, prof, self.base, self.store))
        inputs = [self.catalog.catalog_path, *prof.layer_files]
        return build_reconcile_plan(home_dir=self.home, scope=project, ops=ops, input_files=inputs, force=force)

    def test_isolated_launcher_exports_only_declared_secret(self) -> None:
        vspec = self.catalog.mcp["github"].variants["personal"]
        lp = self.store.launcher_path(vspec)
        self.assertTrue(lp.is_file())

        proc = subprocess.run([str(lp)], capture_output=True, text=True, check=True, env={"PATH": "/usr/bin:/bin"})
        env_out = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
        self.assertEqual(env_out.get("GITHUB_PERSONAL_ACCESS_TOKEN"), "ghp_secret_$123")
        self.assertNotIn("GITHUB_PERSONAL_TOKEN", env_out)
        self.assertNotIn("UNRELATED_SECRET", env_out)

    def test_agy_and_codex_stores_separate_base_and_prune_retired(self) -> None:
        agy_global = self.home / ".gemini/config/plugins"
        (agy_global / "tracker-toolkit").mkdir(parents=True)
        (agy_global / "tracker-toolkit/plugin.json").write_text('{"name": "tracker-toolkit"}', encoding="utf-8")
        (agy_global / "legacy-helper").mkdir(parents=True)
        (agy_global / "legacy-helper/plugin.json").write_text('{"name": "legacy-helper"}', encoding="utf-8")
        (agy_global / "third-party-unmanaged").mkdir(parents=True)
        (agy_global / "third-party-unmanaged/plugin.json").write_text('{"name": "third-party-unmanaged"}', encoding="utf-8")

        stale_codex_cache = self.home / ".codex/plugins/cache/legacy-mp/old/1.0"
        stale_codex_cache.mkdir(parents=True)

        self.store.build_agy_plugins(self.base)
        self.store.build_codex_plugins()

        self.assertTrue((agy_global / "code-review/plugin.json").is_file())
        self.assertFalse((agy_global / "tracker-toolkit").exists())
        self.assertFalse((agy_global / "legacy-helper").exists())
        self.assertTrue((agy_global / "third-party-unmanaged").is_dir())
        self.assertTrue((self.store.agy_catalog_dir / "tracker-toolkit/mcp_config.json").is_file())
        self.assertFalse((self.home / ".codex/plugins/cache/legacy-mp").exists())

    def test_drivers_global_and_project_plans(self) -> None:
        codex_dir = self.home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text(
            '[shell_environment_policy.set]\nLEGACY_LEAKED_KEY = "leaked"\n\n'
            '[marketplaces.legacy-mp]\nsource_type = "local"\nsource = "/old"\n\n'
            '[projects."/tmp/trusted-repo"]\ntrust_level = "trusted"\n',
            encoding="utf-8",
        )

        corp = self.home / "projects/corp"
        corp.mkdir(parents=True)
        (corp / ".harnbay.toml").write_text(
            '[plugins]\nacme-suite = true\ntracker-toolkit = true\n'
            '[mcp]\ngithub = "@corp"\nbrowser-devtools = "@corp"\n'
            '[skills]\n"acme-suite:time-sheet" = false\n'
            '[rules]\nruby-style = true\nticket-attribution = true\n',
            encoding="utf-8",
        )
        prof = resolve_profile(self.catalog, corp)

        codex_drv = CodexDriver()
        g_ops = {op.path.name: op for op in codex_drv.plan_global(self.catalog, self.base, self.store)}
        parsed_global = tomllib.loads(g_ops["config.toml"].payload)
        self.assertEqual(parsed_global["desktop"]["external-agent-import-sync-enabled"], False)
        self.assertNotIn("LEGACY_LEAKED_KEY", parsed_global["shell_environment_policy"]["set"])
        self.assertNotIn("legacy-mp", parsed_global.get("marketplaces", {}))
        self.assertEqual(parsed_global["shell_environment_policy"]["set"]["REPORT_OUTPUT_DIR"], "/tmp/reports")
        self.assertNotIn(str(corp), parsed_global.get("projects", {}))
        self.assertTrue(parsed_global["plugins"]["code-review@community-mp"]["enabled"])
        self.assertFalse(parsed_global["plugins"]["tracker-toolkit@acme-tools"]["enabled"])

        p_ops = {op.path: op for op in codex_drv.plan_project(self.catalog, corp, prof, self.base, self.store)}
        proj_toml = tomllib.loads(p_ops[corp / ".codex/config.toml"].payload)
        self.assertIn("Ruby Style", proj_toml["developer_instructions"])
        self.assertIn("Remote Bridge", proj_toml["developer_instructions"])
        self.assertTrue(proj_toml["plugins"]["tracker-toolkit@acme-tools"]["enabled"])
        self.assertNotIn("acme-suite@acme-tools", proj_toml.get("plugins", {}))
        self.assertIn("github", proj_toml["mcp_servers"])
        self.assertEqual(list(p_ops[corp / ".agents/skills"].payload.keys()), ["acme-tickets"])

        agy_drv = AgyDriver()
        a_ops = {op.path: op for op in agy_drv.plan_project(self.catalog, corp, prof, self.base, self.store)}
        self.assertEqual(
            a_ops[corp / ".agents/plugins.json"].list_merges["entries"],
            [{"path": ".agents/harnbay/plugins", "include_only": ["tracker-toolkit"]}],
        )
        self.assertEqual(a_ops[corp / ".agents/harnbay/plugins"].kind, "vendor_dir")
        self.assertEqual(
            a_ops[corp / ".agents/harnbay/plugins"].payload,
            {"tracker-toolkit": self.store.agy_catalog_dir / "tracker-toolkit"},
        )
        self.assertEqual(a_ops[corp / ".agents/rules"].kind, "vendor_dir")
        self.assertNotIn(corp / ".agents/skills", a_ops, "AGY must not rely on symlinks in .agents/skills")
        agy_mcps = a_ops[corp / ".agents/mcp_config.json"].payload["mcpServers"]
        self.assertEqual(set(agy_mcps.keys()), {"browser-devtools", "github"})
        self.assertIn(corp / ".agents/rules", a_ops)
        self.assertEqual(
            set(a_ops[corp / ".agents/rules"].payload.keys()),
            {"harnbay--remote-bridge.md", "harnbay--ruby-style.md", "harnbay--ticket-attribution.md"},
        )

        claude_drv = ClaudeDriver()
        c_ops = {op.path: op for op in claude_drv.plan_project(self.catalog, corp, prof, self.base, self.store)}
        self.assertNotIn(corp / ".mcp.json", c_ops)
        self.assertIn(self.home / ".claude.json", c_ops)
        self.assertIn(corp / ".claude/rules/harnbay", c_ops)
        self.assertEqual(
            set(c_ops[corp / ".claude/rules/harnbay"].payload.keys()),
            {"remote-bridge.md", "ruby-style.md", "ticket-attribution.md"},
        )

    def test_preserves_unmanaged_permissions_and_redacts_claude_json_in_history(self) -> None:
        proj = self.home / "projects/billing-service"
        (proj / ".claude").mkdir(parents=True)
        (proj / ".claude/settings.local.json").write_text(
            json.dumps({"permissions": {"allow": ["Bash(bundle exec rspec:*)"]}}, indent=2) + "\n",
            encoding="utf-8",
        )
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"secretToken": "DO_NOT_ARCHIVE"}, "mcpServers": {"drawio": {}}}, indent=2) + "\n",
            encoding="utf-8",
        )
        (proj / ".harnbay.toml").write_text(
            '[plugins]\ntracker-toolkit = true\n[mcp]\ngithub = "@corp"\n[rules]\nruby-style = true\n',
            encoding="utf-8",
        )

        plan = self._plan_all(proj)
        self.assertTrue(plan.has_changes)
        hid = self.history.commit(plan)
        self.assertIsNotNone(hid)

        plan2 = self._plan_all(proj)
        self.assertFalse(plan2.has_changes)

        local_settings = json.loads((proj / ".claude/settings.local.json").read_text(encoding="utf-8"))
        self.assertEqual(local_settings["permissions"], {"allow": ["Bash(bundle exec rspec:*)"]})
        self.assertTrue(local_settings["enabledPlugins"]["tracker-toolkit@acme-tools"])

        hist_dir = self.home / ".harnbay/history" / str(hid)
        for p in hist_dir.rglob("*"):
            if p.is_file():
                self.assertNotIn("DO_NOT_ARCHIVE", p.read_text(encoding="utf-8"))

        self.history.undo(proj)
        restored_settings = json.loads((proj / ".claude/settings.local.json").read_text(encoding="utf-8"))
        self.assertNotIn("enabledPlugins", restored_settings)
        self.assertEqual(restored_settings["permissions"], {"allow": ["Bash(bundle exec rspec:*)"]})
        self.assertFalse((proj / ".agents/mcp_config.json").exists())
        claude_root = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertNotIn("projects", claude_root)
        self.assertEqual(claude_root["oauthAccount"]["secretToken"], "DO_NOT_ARCHIVE")

    def test_manual_edit_detection_rollback_and_git_tracked_guard(self) -> None:
        proj = self.home / "projects/manual"
        proj.mkdir(parents=True)
        (proj / ".harnbay.toml").write_text('[mcp]\ngithub = "@corp"\n', encoding="utf-8")
        self.history.commit(self._plan_all(proj))

        mcp_file = proj / ".agents/mcp_config.json"
        doc = json.loads(mcp_file.read_text(encoding="utf-8"))
        doc["mcpServers"]["github"]["command"] = "/custom/hand-edited"
        mcp_file.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        (proj / ".harnbay.toml").write_text("[mcp]\ngithub = false\n", encoding="utf-8")
        with self.assertRaisesRegex(OwnershipConflictError, "Manual edit detected"):
            self._plan_all(proj, force=False)

        self.history.commit(self._plan_all(proj, force=True))
        self.assertFalse(mcp_file.exists())

        # Mid-publish rollback
        rb_proj = self.home / "projects/rollback"
        (rb_proj / ".codex").mkdir(parents=True)
        original = '# preserve user comment\n[model]\nname = "o3"\n'
        (rb_proj / ".codex/config.toml").write_text(original, encoding="utf-8")
        (rb_proj / ".harnbay.toml").write_text('[mcp]\ngithub = "@corp"\n[rules]\nruby-style = true\n', encoding="utf-8")
        rb_plan = self._plan_all(rb_proj)
        with self.assertRaisesRegex(RuntimeError, "Injected mid-publish failure"):
            self.history.commit(rb_plan, _inject_fail_after=1)
        self.assertEqual((rb_proj / ".codex/config.toml").read_text(encoding="utf-8"), original)
        self.assertFalse((rb_proj / ".agents/mcp_config.json").exists())

        # Git-tracked file protection (`git add -f` in case user has global ~/.config/git/ignore)
        git_proj = self.home / "projects/gitrepo"
        (git_proj / ".agents").mkdir(parents=True)
        subprocess.run(["git", "-C", str(git_proj), "init", "-q"], check=True)
        tracked = git_proj / ".agents/mcp_config.json"
        tracked.write_text('{"mcpServers": {}}\n', encoding="utf-8")
        subprocess.run(["git", "-C", str(git_proj), "add", "-f", ".agents/mcp_config.json"], check=True)
        (git_proj / ".harnbay.toml").write_text('[mcp]\ngithub = "@corp"\n', encoding="utf-8")
        with self.assertRaisesRegex(OwnershipConflictError, "git-tracked"):
            self._plan_all(git_proj)


if __name__ == "__main__":
    unittest.main()
