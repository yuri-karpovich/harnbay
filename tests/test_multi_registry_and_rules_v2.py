from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from harnbay.catalog import load_catalog
from harnbay.cli import run_cli
from harnbay.history import HistoryManager
from harnbay.models import ConfigError, PolicyConflictError
from harnbay.resolver import resolve_profile
from harnbay.store import Store
from harnbay.tui import TuiModel


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test Runner"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "-f", "."], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True)
    return repo_dir.as_uri()


class MultiRegistryAndRulesV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True)

        # 1. Core registry (priority 10)
        self.reg_core = self.root / "reg-core"
        (self.reg_core / "rules/references").mkdir(parents=True)
        (self.reg_core / "rules/base.md").write_text(
            "Verify answers before acting.\n\n## Rules Directory\nLegacy index that must be stripped.\n\n## Style\nBe concise.\n",
            encoding="utf-8",
        )
        (self.reg_core / "rules/ruby-style.md").write_text(
            '---\npaths:\n  - "**/*.rb"\n---\n# Ruby Style\nPrefer small objects.\nSee @./references/shared-guide.md for details.\n'
            "```\n@./do-not-expand-in-code-fence.md\n```\n"
            "Inline `@./do-not-expand-inline.md` example.\n",
            encoding="utf-8",
        )
        (self.reg_core / "rules/references/shared-guide.md").write_text(
            "Core shared guide v1.\n",
            encoding="utf-8",
        )
        (self.reg_core / "catalog.toml").write_text(
            """
[settings]
clients = ["agy", "codex", "claude"]

[rules.base]
path = "./rules/base.md"
base = true

[rules.ruby-style]
path = "./rules/ruby-style.md"

[mcp.docs-lookup]
url = "https://core-docs.example.com/mcp"
""",
            encoding="utf-8",
        )

        # 2. Corporate registry (priority 20)
        self.reg_corp = self.root / "reg-corp"
        (self.reg_corp / "rules/references").mkdir(parents=True)
        (self.reg_corp / "adapters").mkdir(parents=True)
        (self.reg_corp / "adapters/corp-bridge.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.reg_corp / "adapters/corp-bridge.sh").chmod(0o755)
        (self.reg_corp / "rules/git-corp.md").write_text(
            "# Git (Corporate)\nNever commit automatically; include ticket key.\n@./references/corp-checklist.md\n",
            encoding="utf-8",
        )
        (self.reg_corp / "rules/references/corp-checklist.md").write_text(
            "Verify CI pipeline before merge.\n",
            encoding="utf-8",
        )
        # Override shared-guide.md from core registry via higher priority!
        (self.reg_corp / "rules/references/shared-guide.md").write_text(
            "Corp override of shared guide v2.\n",
            encoding="utf-8",
        )
        (self.reg_corp / "catalog.toml").write_text(
            """
[rules.git.variants.corp]
path = "./rules/git-corp.md"
tags = ["corp"]

[runners.corp-ssh]
tags    = ["corp", "ssh"]
command = "./adapters/corp-bridge.sh"
args    = ["{service}"]

[mcp.github.variants.corp]
runner  = "corp-ssh"
service = "github"

[mcp.docs-lookup]
url = "https://corp-mirror-docs.example.com/mcp"
""",
            encoding="utf-8",
        )

        # 3. Personal registry (priority 30, git-backed remote to test pull & default_write)
        self.reg_personal_origin = self.root / "reg-personal-origin"
        (self.reg_personal_origin / "rules").mkdir(parents=True)
        (self.reg_personal_origin / "profiles").mkdir(parents=True)
        (self.reg_personal_origin / "rules/git-personal.md").write_text(
            "# Git (Personal)\nCommit only when asked; no Co-Authored-By trailers.\n",
            encoding="utf-8",
        )
        (self.reg_personal_origin / "profiles/laptop.harnbay.toml").write_text(
            "[mcp]\ndocs-lookup = true\n\n[rules]\nruby-style = true\n",
            encoding="utf-8",
        )
        (self.reg_personal_origin / "catalog.toml").write_text(
            """
[rules.git.variants.personal]
path = "./rules/git-personal.md"
tags = ["personal"]

[mcp.github.variants.personal]
command = "/usr/bin/true"
args    = ["personal-gh"]
tags    = ["personal"]

[policy]
exclusive_tags = ["corp", "personal"]
""",
            encoding="utf-8",
        )
        self.personal_git_url = _init_git_repo(self.reg_personal_origin)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        rc = run_cli(["--home", str(self.home), *args], out_stream=out, err_stream=err)
        return rc, out.getvalue(), err.getvalue()

    def test_multi_registry_composition_variants_overlays_imports_and_claude_global(self) -> None:
        # Prepare a pre-existing symlink at ~/.claude/CLAUDE.md and corporate keys in ~/.claude.json & settings.json
        (self.home / ".claude").mkdir(parents=True)
        legacy_dotfile = self.root / "legacy-dotfiles-claude.md"
        legacy_dotfile.write_text("# Legacy Dotfiles CLAUDE.md\n", encoding="utf-8")
        (self.home / ".claude/CLAUDE.md").symlink_to(legacy_dotfile)
        (self.home / ".claude/settings.json").write_text(
            json.dumps(
                {
                    "statusLine": {"type": "command", "command": "ccstatusline"},
                    "enabledPlugins": {"internal-ops@corp-internal": True},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (self.home / ".claude.json").write_text(
            json.dumps(
                {
                    "oauthAccount": {"secret": "NEVER_WRITE_TO_HISTORY"},
                    "mcpServers": {"ide-jetbrains": {"type": "stdio", "command": "/bin/ide"}},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        # Add 3 registries in priority order (10, 20, 30) and apply starter profile with --force
        rc, _, err = self._run("registry", "add", "core", str(self.reg_core), "--priority", "10", "--force")
        self.assertEqual(rc, 0, err)
        rc, _, err = self._run("registry", "add", "corp", str(self.reg_corp), "--priority", "20", "--force")
        self.assertEqual(rc, 0, err)
        rc, _, err = self._run(
            "registry",
            "add",
            "personal",
            self.personal_git_url,
            "--priority",
            "30",
            "--default",
            "--profile",
            "laptop",
            "--force",
        )
        self.assertEqual(rc, 0, err)

        # Check `hb registry status --json`
        rc, reg_out, _ = self._run("registry", "status", "--json")
        self.assertEqual(rc, 0)
        reg_info = json.loads(reg_out)
        self.assertTrue(reg_info["multi_registry"])
        self.assertEqual([r["name"] for r in reg_info["registries"]], ["core", "corp", "personal"])
        self.assertTrue(reg_info["registries"][2]["default_write"])

        # Verify additive @variant union on rules.git and mcp.github + priority override on mcp.docs-lookup
        cat = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
        self.assertEqual(set(cat.rules["git"].variants.keys()), {"corp", "personal"})
        self.assertIsNone(cat.rules["git"].default_variant)
        self.assertEqual(set(cat.mcp["github"].variants.keys()), {"corp", "personal"})
        self.assertEqual(cat.mcp["docs-lookup"].variants["default"].url, "https://corp-mirror-docs.example.com/mcp")
        self.assertEqual(cat.mcp["docs-lookup"].variants["default"].origin_registry, "corp")
        self.assertEqual(cat.mcp["docs-lookup"].variants["default"].overridden_registries, ("core",))

        # Verify `hb why docs-lookup --json` reports winning registry and overridden_registries
        rc, why_out, _ = self._run("why", "docs-lookup", "--json")
        self.assertEqual(rc, 0)
        why_doc = json.loads(why_out)
        self.assertEqual(why_doc["registry"], "corp")
        self.assertEqual(why_doc["overridden_registries"], ["core"])

        # Verify ClaudeDriver.plan_global results on home scope
        claude_md_path = self.home / ".claude/CLAUDE.md"
        self.assertFalse(claude_md_path.is_symlink(), "Legacy symlink must be replaced atomically, not written through")
        self.assertEqual(legacy_dotfile.read_text(encoding="utf-8"), "# Legacy Dotfiles CLAUDE.md\n")
        self.assertIn("Verify answers before acting.", claude_md_path.read_text(encoding="utf-8"))
        self.assertNotIn("Legacy index that must be stripped", claude_md_path.read_text(encoding="utf-8"))

        # Global `~/.claude/rules/ruby-style.md` symlink preserves YAML `paths:` frontmatter!
        global_ruby_link = self.home / ".claude/rules/ruby-style.md"
        self.assertTrue(global_ruby_link.is_symlink())
        self.assertIn('paths:\n  - "**/*.rb"', global_ruby_link.read_text(encoding="utf-8"))
        # Merged `references/` symlink exists and corp (prio 20) overrode core (prio 10) `shared-guide.md`!
        global_refs_link = self.home / ".claude/rules/references"
        self.assertTrue(global_refs_link.is_symlink())
        self.assertEqual(
            (global_refs_link / "shared-guide.md").read_text(encoding="utf-8").strip(),
            "Corp override of shared guide v2.",
        )

        # Global `~/.claude/settings.json` & `~/.claude.json` preserved unmanaged corporate entries + redacted history
        c_settings = json.loads((self.home / ".claude/settings.json").read_text(encoding="utf-8"))
        self.assertEqual(c_settings["statusLine"]["command"], "ccstatusline")
        self.assertTrue(c_settings["enabledPlugins"]["internal-ops@corp-internal"])

        c_account = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("ide-jetbrains", c_account["mcpServers"])
        self.assertEqual(c_account["mcpServers"]["docs-lookup"]["url"], "https://corp-mirror-docs.example.com/mcp")
        for hp in (self.home / ".harnbay/history").rglob("*"):
            if hp.is_file():
                self.assertNotIn("NEVER_WRITE_TO_HISTORY", hp.read_text(encoding="utf-8"))

        # Global Codex `AGENTS.md` expanded `@./references/shared-guide.md` WITHOUT expanding fenced/inline `@./...`!
        codex_agents = (self.home / ".codex/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Corp override of shared guide v2.", codex_agents)
        self.assertIn("@./do-not-expand-in-code-fence.md", codex_agents)
        self.assertIn("`@./do-not-expand-inline.md`", codex_agents)

        # Ambiguous `rules.git = true` without `@variant` must fail cleanly
        bad_proj = self.home / "projects/ambiguous"
        bad_proj.mkdir(parents=True)
        (bad_proj / ".harnbay.toml").write_text("[rules]\ngit = true\n", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "multiple variants"):
            resolve_profile(cat, bad_proj)
        (bad_proj / ".harnbay.toml").unlink()
        bad_proj.rmdir()

        # Mixing `rules.git = "@corp"` with `mcp.github = "@personal"` must trigger `[policy] exclusive_tags`!
        mix_proj = self.home / "projects/mixed"
        mix_proj.mkdir(parents=True)
        (mix_proj / ".harnbay.toml").write_text('[rules]\ngit = "@corp"\n[mcp]\ngithub = "@personal"\n', encoding="utf-8")
        with self.assertRaises(PolicyConflictError):
            resolve_profile(cat, mix_proj)
        (mix_proj / ".harnbay.toml").unlink()
        mix_proj.rmdir()

        # Canonical overlay symlinks per project: corp repo gets `git.md -> git-corp.md`, personal repo gets `git.md -> git-personal.md`,
        # and child override inside personal (`timesheet`) switches `git.md -> git-corp.md` cleanly!
        corp_repo = self.home / "projects/corp/api"
        oss_repo = self.home / "projects/personal/cli-tool"
        ts_repo = self.home / "projects/personal/timesheet"
        for p in (corp_repo, oss_repo, ts_repo):
            p.mkdir(parents=True)
        # Commit repo-native `.agents/rules/git.md` and `.claude/rules/git.md` in corp_repo to verify zero collision!
        (corp_repo / ".agents/rules").mkdir(parents=True)
        (corp_repo / ".claude/rules").mkdir(parents=True)
        (corp_repo / ".agents/rules/git.md").write_text("# Repo-committed AGY git rule\n", encoding="utf-8")
        (corp_repo / ".claude/rules/git.md").write_text("# Repo-committed Claude git rule\n", encoding="utf-8")
        _init_git_repo(corp_repo)
        for p in (oss_repo, ts_repo):
            (p / ".git").mkdir()

        (self.home / "projects/corp/.harnbay.toml").write_text(
            '[mcp]\ngithub = "@corp"\n[rules]\ngit = "@corp"\n', encoding="utf-8"
        )
        (self.home / "projects/personal/.harnbay.toml").write_text(
            '[mcp]\ngithub = "@personal"\n[rules]\ngit = "@personal"\n', encoding="utf-8"
        )
        (ts_repo / ".harnbay.toml").write_text(
            '[mcp]\ngithub = "@corp"\n[rules]\ngit = "@corp"\n', encoding="utf-8"
        )

        rc, _, err = self._run("up", "--all")
        self.assertEqual(rc, 0, err)

        # AGY gets `harnbay--git.md` and Claude gets `.claude/rules/harnbay/git.md` while repo's `git.md` stays untouched!
        self.assertEqual((corp_repo / ".agents/rules/git.md").read_text(encoding="utf-8"), "# Repo-committed AGY git rule\n")
        self.assertEqual((corp_repo / ".claude/rules/git.md").read_text(encoding="utf-8"), "# Repo-committed Claude git rule\n")
        self.assertFalse((corp_repo / ".agents/rules/harnbay--git.md").is_symlink())
        self.assertEqual(
            (corp_repo / ".agents/rules/harnbay--git.md").read_text(encoding="utf-8"),
            "---\ntrigger: always_on\n---\n\n# Git (Corporate)\n"
            "Never commit automatically; include ticket key.\nVerify CI pipeline before merge.\n",
            "AGY rule copies need `trigger:` frontmatter (no trigger = manual) and expanded @imports",
        )
        self.assertTrue((corp_repo / ".agents/rules/references/corp-checklist.md").is_file())
        self.assertFalse((corp_repo / ".agents/rules/references").is_symlink())
        self.assertEqual(Path(os.readlink(corp_repo / ".claude/rules/harnbay/git.md")).name, "git-corp.md")
        self.assertTrue((corp_repo / ".claude/rules/harnbay/references/corp-checklist.md").is_file())

        self.assertFalse((oss_repo / ".agents/rules/harnbay--git.md").is_symlink())
        self.assertIn(
            (oss_repo / ".claude/rules/harnbay/git.md").read_text(encoding="utf-8").strip(),
            (oss_repo / ".agents/rules/harnbay--git.md").read_text(encoding="utf-8"),
        )
        self.assertEqual(Path(os.readlink(oss_repo / ".claude/rules/harnbay/git.md")).name, "git-personal.md")

        self.assertEqual(
            (ts_repo / ".agents/rules/harnbay--git.md").read_bytes(),
            (corp_repo / ".agents/rules/harnbay--git.md").read_bytes(),
        )
        # Codex `developer_instructions` in corp_repo expanded `@./references/corp-checklist.md`!
        corp_codex = tomllib.loads((corp_repo / ".codex/config.toml").read_text(encoding="utf-8"))
        self.assertIn("Verify CI pipeline before merge.", corp_codex["developer_instructions"])

        # TUI cycles `@variants` on `rules.git` (`@personal` -> `Off` -> `@corp`...)
        store = Store(cat)
        hist = HistoryManager(self.home)
        tui = TuiModel(cat, oss_repo, ("agy", "codex", "claude"), store, hist)
        tui.switch_section(3, absolute=True)  # rules
        tui.search_query = "git"
        r_row = tui.selected_row()
        self.assertIsNotNone(r_row)
        self.assertEqual(r_row.variants_available, ("corp", "personal"))  # type: ignore[union-attr]
        self.assertEqual(r_row.variant, "personal")  # type: ignore[union-attr]

        # Cross-registry `hb register --registry core` using runner from `corp` registry!
        rc, reg_mcp_out, err = self._run(
            "register",
            "log-search",
            "--registry",
            "core",
            "--runner",
            "corp-ssh",
            "--service",
            "logs",
            "--json",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(reg_mcp_out)["registry"], "core")
        self.assertIn("[mcp.log-search]", (self.reg_core / "catalog.toml").read_text(encoding="utf-8"))

        # Broken `@./missing.md` link in a rule is flagged by `hb doctor`
        (self.reg_core / "rules/broken.md").write_text("# Broken\nSee [missing](./does-not-exist.md).\n", encoding="utf-8")
        (self.reg_core / "catalog.toml").write_text(
            (self.reg_core / "catalog.toml").read_text(encoding="utf-8")
            + '\n[rules.broken]\npath = "./rules/broken.md"\n',
            encoding="utf-8",
        )
        rc, doc_out, _ = self._run("doctor", "--json")
        self.assertEqual(rc, 0)
        rule_checks = [c for c in json.loads(doc_out)["checks"] if c["area"] == "rules"]
        self.assertTrue(any("does-not-exist.md" in c["message"] and c["level"] == "warn" for c in rule_checks))

        # Push an upstream commit to `reg_personal_origin` and verify `hb registry pull personal` pulls it!
        (self.reg_personal_origin / "rules/git-personal.md").write_text(
            "# Git (Personal)\nCommit only when asked; no Co-Authored-By trailers. Updated upstream.\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(self.reg_personal_origin), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.reg_personal_origin), "commit", "-q", "-m", "update rule"], check=True)

        rc, pull_out, err = self._run("registry", "pull", "personal", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(pull_out)["pulled_registries"], ["personal"])
        self.assertIn(
            "Updated upstream.",
            (self.home / ".harnbay/registries/personal/rules/git-personal.md").read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
