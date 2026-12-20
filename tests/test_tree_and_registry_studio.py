from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harnbay.catalog import load_catalog
from harnbay.cli import run_cli
from harnbay.history import HistoryManager
from harnbay.models import OwnershipConflictError
from harnbay.preview import resolve_editor_command
from harnbay.store import Store
from harnbay.tui import TuiModel
from tests.fixtures import make_fixture_home


class TreeAndRegistryStudioTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = make_fixture_home(self.root)

        # Split into 2 registries (core p10 + personal p20) to test multi-registry Studio & CLI operations
        self.reg_core = self.root / "reg-core"
        (self.reg_core / "rules").mkdir(parents=True)
        (self.reg_core / "adapters").mkdir(parents=True)
        (self.reg_core / "profiles").mkdir(parents=True)
        (self.reg_core / "adapters/remote.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.reg_core / "adapters/remote.sh").chmod(0o755)
        (self.reg_core / "rules/base.md").write_text("# Core Base\nBe accurate.\n", encoding="utf-8")
        (self.reg_core / "rules/style.md").write_text("# Style\nKeep functions concise.\n", encoding="utf-8")
        (self.reg_core / "profiles/starter.harnbay.toml").write_text("[rules]\nstyle = true\n", encoding="utf-8")
        mp_acme = self.home / "mps/acme-tools"
        mp_comm = self.home / "mps/community-mp"
        (self.reg_core / "catalog.toml").write_text(
            f"""
[settings]
clients = ["agy", "codex", "claude"]

[rules.base]
path = "./rules/base.md"
base = true

[rules.style]
path = "./rules/style.md"

[rules.git.variants.corp]
path = "./rules/style.md"
tags = ["corp"]

[sources.marketplaces]
acme-tools   = {{ path = "{mp_acme}", tags = ["corp"] }}
community-mp = {{ path = "{mp_comm}" }}

[runners.remote-box]
tags    = ["corp", "ssh"]
command = "./adapters/remote.sh"
args    = ["{{service}}"]

[mcp.drawio]
command = "npx"
args    = ["-y", "@drawio/mcp"]

[mcp.github.variants.corp]
runner  = "remote-box"
service = "github"
""",
            encoding="utf-8",
        )

        self.reg_personal = self.root / "reg-personal"
        (self.reg_personal / "rules").mkdir(parents=True)
        (self.reg_personal / "rules/git-personal.md").write_text(
            "# Git Personal\nCommit only on request.\n", encoding="utf-8"
        )
        (self.reg_personal / "catalog.toml").write_text(
            """
[rules.git.variants.personal]
path = "./rules/git-personal.md"
tags = ["personal"]

[mcp.github.variants.personal]
command = "github-mcp-server"
args    = ["stdio"]
tags    = ["personal"]

[mcp.notebook-cloud]
url  = "https://notebook.example.com/mcp"
tags = ["personal", "cloud-ai"]

[policy]
exclusive_tags = ["corp", "personal"]
""",
            encoding="utf-8",
        )

        # Configure multi-registry manifest
        (self.home / ".harnbay/catalog.toml").unlink(missing_ok=True)
        (self.home / ".harnbay/registries.toml").write_text(
            f"""
default_write = "personal"

[[registries]]
name     = "core"
path     = "{self.reg_core}"
priority = 10

[[registries]]
name     = "personal"
path     = "{self.reg_personal}"
priority = 20
""",
            encoding="utf-8",
        )
        (self.home / ".harnbay.toml").write_text("[rules]\nstyle = true\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        rc = run_cli(["--home", str(self.home), *args], out_stream=out, err_stream=err)
        return rc, out.getvalue(), err.getvalue()

    def test_unified_hierarchy_tree_in_project_tui(self) -> None:
        proj = self.home / "projects/demo"
        proj.mkdir(parents=True)
        (proj / ".harnbay.toml").write_text(
            '[plugins]\nacme-suite = true\n[mcp]\ngithub = "@corp"\n[rules]\ngit = "@corp"\n',
            encoding="utf-8",
        )
        cat = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
        store = Store(cat)
        hist = HistoryManager(self.home)
        tui = TuiModel(cat, proj, ("agy", "codex"), store, hist)

        # Expand entire tree and inspect parent -> child hierarchy
        tui.set_all_tree_expanded(True)
        nodes = tui.tree_nodes()
        ids = [n.node_id for n in nodes]
        self.assertIn("mp:acme-tools", ids)
        self.assertIn("plugin:acme-suite@acme-tools", ids)
        self.assertIn("plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet", ids)
        self.assertIn("plugin_mcp:tracker-toolkit@acme-tools:tracker", ids)
        self.assertIn("mcp:github", ids)
        self.assertIn("mcp_var:github@corp", ids)
        self.assertIn("mcp_var:github@personal", ids)
        self.assertIn("rule:git", ids)
        self.assertIn("rule_var:git@corp", ids)
        self.assertIn("rule_var:git@personal", ids)

        # Disabling a single child skill inside `acme-suite` transitions parent plugin to PARTIAL 1/2!
        sk_idx = ids.index("plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet")
        tui.tree_cursor = sk_idx
        tui.toggle_tree_node()

        nodes_after = tui.tree_nodes()
        pl_node = next(n for n in nodes_after if n.node_id == "plugin:acme-suite@acme-tools")
        self.assertEqual(pl_node.partial_summary, "1/2")

        # Toggling `@personal` variant child under `rules.git` (after turning off corp plugins) switches variant directly!
        (proj / ".harnbay.toml").write_text("", encoding="utf-8")
        tui.reload_from_disk()
        tui.set_all_tree_expanded(True)
        nodes_clean = tui.tree_nodes()
        rv_idx = [n.node_id for n in nodes_clean].index("rule_var:git@personal")
        tui.tree_cursor = rv_idx
        tui.toggle_tree_node()
        self.assertEqual(tui.profile.rules["git"].variant, "personal")
        self.assertTrue(tui.profile.rules["git"].enabled)

        # Search query auto-expands collapsed subtrees to reveal deep skill match
        tui.set_all_tree_expanded(False)
        tui.search_query = "time-sheet"
        matched_ids = [n.node_id for n in tui.tree_nodes()]
        self.assertIn("plugin:acme-suite@acme-tools", matched_ids)
        self.assertIn("plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet", matched_ids)

    def test_strict_readonly_marketplaces_vs_editable_native_items_and_studio_ops(self) -> None:
        # Verify micro +<line> command formatting
        with patch.dict(os.environ, {"EDITOR": "micro"}, clear=False):
            self.assertEqual(
                resolve_editor_command(Path("/tmp/catalog.toml"), 42),
                ["micro", "/tmp/catalog.toml", "+42"],
            )

        cat = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
        store = Store(cat)
        hist = HistoryManager(self.home)
        proj = self.home / "projects/demo"
        proj.mkdir(parents=True)

        tui = TuiModel(cat, proj, ("agy", "codex"), store, hist, initial_mode="studio")
        tui.set_all_tree_expanded(True)
        nodes = tui.tree_nodes()

        # 1. Marketplace plugins, plugin skills, and plugin MCPs MUST be strictly read-only (`is_native=False`)
        pl_node = next(n for n in nodes if n.node_id == "plugin:acme-suite@acme-tools")
        sk_node = next(n for n in nodes if n.node_id == "plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet")
        pm_node = next(n for n in nodes if n.node_id == "plugin_mcp:tracker-toolkit@acme-tools:tracker")
        self.assertFalse(pl_node.is_native)
        self.assertFalse(sk_node.is_native)
        self.assertFalse(pm_node.is_native)
        for ro_node in (pl_node, sk_node, pm_node):
            with self.assertRaisesRegex(OwnershipConflictError, "read-only"):
                tui.studio_check_editable(ro_node)

        # 2. Native rules, MCPs, runners, adapters, policy, and profiles ARE editable (`is_native=True`)
        base_node = next(n for n in nodes if n.node_id == "rule_base:base")
        mcp_node = next(n for n in nodes if n.node_id == "mcp:drawio")
        pol_node = next(n for n in nodes if n.node_id == "cfg:policy")
        prof_node = next(n for n in nodes if n.node_id.startswith("cfg_profile:"))
        for nat_node in (base_node, mcp_node, pol_node, prof_node):
            self.assertTrue(nat_node.is_native)
            fp, ln = tui.studio_check_editable(nat_node)
            self.assertTrue(fp.is_file())
            self.assertGreaterEqual(ln, 1)
        self.assertGreater(mcp_node.edit_line or 0, 1)

        # 3. CLI & Studio authoring: `new-rule`, `tag` (both native & marketplace override), `mv` between registries, and safe `rm`
        rc, out_tree, err = self._run("registry", "tree", "personal", "--json")
        self.assertEqual(rc, 0, err)
        tree_doc = json.loads(out_tree)
        self.assertEqual(tree_doc["registry_filter"], "personal")
        self.assertTrue(any(n["title"] == "notebook-cloud" and n["native"] for n in tree_doc["nodes"]))

        # Create a new native rule in `personal`
        rc, new_out, err = self._run("registry", "new-rule", "testing-guide", "--tag", "personal", "--json")
        self.assertEqual(rc, 0, err)
        new_doc = json.loads(new_out)
        self.assertEqual(new_doc["registry"], "personal")
        self.assertTrue((self.reg_personal / "rules/testing-guide.md").is_file())

        # Override tags on an external marketplace plugin via `hb registry tag`
        rc, tag_out, err = self._run("registry", "tag", "plugins.code-review", "review,qa", "--registry", "personal", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(tag_out)["tags"], ["review", "qa"])
        reloaded = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
        self.assertEqual(reloaded.plugins_by_name["code-review"][0].tags, ("qa", "review"))

        # Move `rules.testing-guide` (with its `.md` file!) from `personal` -> `core`!
        rc, _, err = self._run("registry", "tag", "rules.testing-guide", "")
        self.assertEqual(rc, 0, err)
        rc, mv_out, err = self._run("registry", "mv", "rules.testing-guide", "--to", "core", "--json")
        self.assertEqual(rc, 0, err)
        mv_doc = json.loads(mv_out)
        self.assertEqual(mv_doc["from_registry"], "personal")
        self.assertEqual(mv_doc["to_registry"], "core")
        self.assertFalse((self.reg_personal / "rules/testing-guide.md").exists())
        self.assertTrue((self.reg_core / "rules/testing-guide.md").is_file())

        # Reference `rules.testing-guide` in a project `.harnbay.toml` -> `hb registry rm` MUST block without `--clean-refs`!
        (proj / ".harnbay.toml").write_text("[rules]\ntesting-guide = true\n", encoding="utf-8")
        rc_fail, fail_out, _ = self._run("registry", "rm", "rules.testing-guide", "--json")
        self.assertEqual(rc_fail, 1)
        self.assertEqual(json.loads(fail_out)["kind"], "ownership_conflict")
        self.assertTrue((self.reg_core / "rules/testing-guide.md").is_file())

        # With `--clean-refs`, removes rule from `core`, cleans `proj/.harnbay.toml`, AND snapshots `.harnbay.toml` in history!
        rc_ok, rm_out, err = self._run("registry", "rm", "rules.testing-guide", "--clean-refs", "--json")
        self.assertEqual(rc_ok, 0, err)
        rm_doc = json.loads(rm_out)
        self.assertIsNotNone(rm_doc["history_id"])
        self.assertFalse((self.reg_core / "rules/testing-guide.md").exists())
        self.assertNotIn("testing-guide", (proj / ".harnbay.toml").read_text(encoding="utf-8") if (proj / ".harnbay.toml").exists() else "")


if __name__ == "__main__":
    unittest.main()
