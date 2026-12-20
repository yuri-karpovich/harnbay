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
from harnbay.tui import (
    TuiModel,
    _format_tree_left_line,
    _pad_cols,
    _tail_fit,
    disp_cols,
    wrap_lines_to_width,
)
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

        # Inspecting inactive sibling `@corp` variant node must show `@corp`'s own `#corp` tags & `registry: core` (not `#personal`)!
        tui.drafts[proj / ".harnbay.toml"] = '[mcp]\ngithub = "@personal"\n'
        tui._refresh_profile()
        nodes_v = tui.tree_nodes()
        corp_var_node = next(n for n in nodes_v if n.node_id == "mcp_var:github@corp")
        pers_var_node = next(n for n in nodes_v if n.node_id == "mcp_var:github@personal")
        hdr_corp, _, _, _, prev_corp = tui.tree_node_header_and_preview(corp_var_node)
        hdr_pers, _, _, _, prev_pers = tui.tree_node_header_and_preview(pers_var_node)
        self.assertIn("mcp.github@corp  [OFF · active: @personal]", hdr_corp[0])
        self.assertIn("registry: core", "\n".join(hdr_corp))
        self.assertIn("#corp #ssh", "\n".join(hdr_corp))
        self.assertNotIn("#personal", "\n".join(hdr_corp))
        self.assertIn("Variant @corp:", "\n".join(prev_corp))
        self.assertNotIn("Variant @personal:", "\n".join(prev_corp))
        self.assertIn("mcp.github@personal  [ON]", hdr_pers[0])
        self.assertIn("registry: personal", "\n".join(hdr_pers))
        self.assertIn("#personal", "\n".join(hdr_pers))
        # Inactive variant row right column must say `Off` (not registry name!), and marketplace row `{reg:core}`
        self.assertEqual(corp_var_node.source_label, "Off")
        mp_acme_node = next(n for n in nodes_v if n.node_id == "mp:acme-tools")
        self.assertTrue(_format_tree_left_line(mp_acme_node, "project", 72).endswith("{reg:core}"))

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

    def test_per_skill_driver_targets_in_whole_plugins_and_standalone_projects(self) -> None:
        # 1. Restrict `acme-suite:time-sheet` to `agy,claude` (excluding `codex`, like an "ask-codex" skill!)
        rc, t_out, err = self._run(
            "registry", "targets", "skills.acme-suite:time-sheet", "agy,claude", "--registry", "core", "--json"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(t_out)["targets"], ["agy", "claude"])

        # Case A: Whole plugin `acme-suite = true` enabled in a project
        whole_proj = self.home / "projects/whole-demo"
        whole_proj.mkdir(parents=True)
        (whole_proj / ".harnbay.toml").write_text("[plugins]\nacme-suite = true\n", encoding="utf-8")

        rc, _, err = self._run("build")
        self.assertEqual(rc, 0, err)
        rc, _, err = self._run("-C", str(whole_proj), "up")
        self.assertEqual(rc, 0, err)

        # AGY staged plugin MUST contain both skills (`acme-tickets` and `time-sheet`)
        agy_pl = self.home / ".harnbay/store/agy-plugins/acme-suite/skills"
        self.assertTrue((agy_pl / "acme-tickets/SKILL.md").is_file())
        self.assertTrue((agy_pl / "time-sheet/SKILL.md").is_file())

        # Codex staged plugin MUST omit `time-sheet` while keeping `acme-tickets`!
        codex_pl = self.home / ".codex/plugins/cache/acme-tools/acme-suite/1.0.0/skills"
        self.assertTrue((codex_pl / "acme-tickets/SKILL.md").is_file())
        self.assertFalse((codex_pl / "time-sheet").exists(), "Codex must not receive a skill restricted to agy,claude!")

        # Claude keeps `acme-suite@acme-tools = True` in `.claude/settings.local.json`
        c_local = json.loads((whole_proj / ".claude/settings.local.json").read_text(encoding="utf-8"))
        self.assertTrue(c_local["enabledPlugins"]["acme-suite@acme-tools"])

        # Case B: Only `skills."acme-suite:time-sheet" = true` enabled per-project (without whole plugin)
        solo_proj = self.home / "projects/solo-agy-claude"
        solo_proj.mkdir(parents=True)
        (solo_proj / ".harnbay.toml").write_text('[skills]\n"acme-suite:time-sheet" = true\n', encoding="utf-8")
        rc, _, err = self._run("-C", str(solo_proj), "up")
        self.assertEqual(rc, 0, err)

        # Shared `.agents/skills/time-sheet` MUST NOT exist (otherwise Codex would discover it!);
        # instead AGY loads it via `.agents/skills.json` -> `~/.harnbay/store/agy-skills/time-sheet`, and Claude via `.claude/skills/time-sheet`!
        self.assertFalse((solo_proj / ".agents/skills/time-sheet").exists())
        agy_skills_json = json.loads((solo_proj / ".agents/skills.json").read_text(encoding="utf-8"))
        self.assertEqual(agy_skills_json["entries"][0]["include_only"], ["time-sheet"])
        self.assertTrue((self.home / ".harnbay/store/agy-skills/time-sheet/SKILL.md").is_file())
        self.assertTrue((solo_proj / ".claude/skills/time-sheet").is_symlink())
        self.assertFalse((solo_proj / ".codex/skills/time-sheet").exists())

        # Case C: Restrict `acme-suite:acme-tickets` to `codex` ONLY (excluding BOTH `agy` and `claude`!)
        rc, _, err = self._run(
            "registry", "targets", "skills.acme-suite:acme-tickets", "codex", "--registry", "core", "--json"
        )
        self.assertEqual(rc, 0, err)

        codex_only_proj = self.home / "projects/solo-codex"
        codex_only_proj.mkdir(parents=True)
        (codex_only_proj / ".harnbay.toml").write_text('[skills]\n"acme-suite:acme-tickets" = true\n', encoding="utf-8")
        rc, _, err = self._run("-C", str(codex_only_proj), "up")
        self.assertEqual(rc, 0, err)

        # Codex gets `.codex/skills/acme-tickets`, while `.agents/skills/` and `.claude/skills/` stay empty!
        self.assertTrue((codex_only_proj / ".codex/skills/acme-tickets").is_symlink())
        self.assertFalse((codex_only_proj / ".agents/skills/acme-tickets").exists())
        self.assertFalse((codex_only_proj / ".claude/skills/acme-tickets").exists())

        # Reconciling `whole_proj` (`acme-suite = true`) now auto-decomposes `acme-suite` for Claude Code
        # so Claude receives ONLY `time-sheet` in `.claude/skills/` and NOT `acme-tickets`!
        rc, _, err = self._run("build")
        self.assertEqual(rc, 0, err)
        rc, _, err = self._run("-C", str(whole_proj), "up")
        self.assertEqual(rc, 0, err)
        self.assertFalse((self.home / ".harnbay/store/agy-plugins/acme-suite/skills/acme-tickets").exists())
        self.assertFalse((whole_proj / ".claude/settings.local.json").exists())
        self.assertTrue((whole_proj / ".claude/skills/time-sheet").is_symlink())
        self.assertFalse((whole_proj / ".claude/skills/acme-tickets").exists())

        # Verify TUI tree shows `[drivers:agy,claude]` subtitle and reset via `all` works cleanly
        cat = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
        tui = TuiModel(cat, whole_proj, ("agy", "codex", "claude"), Store(cat), HistoryManager(self.home), initial_mode="studio")
        tui.set_all_tree_expanded(True)
        ts_node = next(n for n in tui.tree_nodes() if n.key == "acme-suite:time-sheet")
        self.assertEqual(ts_node.targets, ("agy", "claude"))
        self.assertIn("drivers:agy,claude", ts_node.subtitle)

        tui.studio_set_targets(["all"], reg_name="core", node=ts_node)
        self.assertEqual(tui.catalog.skills["acme-suite:time-sheet"].targets, ("agy", "codex", "claude"))

        # Verify SKILL.md YAML frontmatter `targets: [agy, claude]` works automatically when no override is set
        fm_skill_md = self.home / "mps/acme-tools/plugins/acme-suite/skills/time-sheet/SKILL.md"
        orig_md = fm_skill_md.read_text(encoding="utf-8")
        fm_skill_md.write_text(
            "---\nname: time-sheet\ndescription: Track hours\ntargets: [agy, claude]\n---\nBody\n",
            encoding="utf-8",
        )
        try:
            cat_fm = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
            self.assertEqual(cat_fm.skills["acme-suite:time-sheet"].targets, ("agy", "claude"))
        finally:
            fm_skill_md.write_text(orig_md, encoding="utf-8")

    def test_display_width_emoji_padding_adaptive_layout_and_pick_transparency(self) -> None:
        # 1. Wide emoji (`🌐`, `🔒`) occupy 2 terminal columns; `_pad_cols` & `wrap_lines_to_width` must never overflow!
        self.assertEqual(disp_cols("🌐"), 2)
        self.assertEqual(disp_cols("🔒"), 2)
        self.assertEqual(disp_cols(_pad_cols("  ▼ 🌐 acme-tools [1/2 picked]", 44)), 44)
        self.assertEqual(disp_cols(_pad_cols("  • [ON ] acme-suite (2 sk)", 44)), 44)
        tail_s = _tail_fit("New MCP in personal (very-long-command --with-many-flags-and-arguments)█", 32)
        self.assertTrue(tail_s.endswith("█"))
        self.assertLessEqual(disp_cols(tail_s), 32)

        wrapped_emoji = wrap_lines_to_width(["🔒 MARKETPLACE (read-only content) 🌐 with multiple wide glyphs on one line"], 28)
        self.assertTrue(all(disp_cols(ln) <= 28 for ln in wrapped_emoji))

        # 2. Marketplace `pick` filter reports `[1/2 picked]` and lists hidden plugins in preview!
        orig_core_cat = (self.reg_core / "catalog.toml").read_text(encoding="utf-8")
        mp_acme = self.home / "mps/acme-tools"
        (self.reg_core / "catalog.toml").write_text(
            orig_core_cat.replace(
                f'acme-tools   = {{ path = "{mp_acme}", tags = ["corp"] }}',
                f'acme-tools   = {{ path = "{mp_acme}", tags = ["corp"], pick = ["acme-suite"] }}',
            ),
            encoding="utf-8",
        )
        try:
            cat_picked = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
            mp_src = cat_picked.marketplaces["acme-tools"]
            self.assertEqual(mp_src.total_local_plugins, 4)
            self.assertEqual(mp_src.unpicked_plugins, ("acme-triage", "github-corp", "tracker-toolkit"))

            proj = self.home / "projects/layout-demo"
            proj.mkdir(parents=True)
            tui = TuiModel(cat_picked, proj, ("agy", "codex"), Store(cat_picked), HistoryManager(self.home))
            tui.set_all_tree_expanded(True)
            nodes = tui.tree_nodes()
            mp_node = next(n for n in nodes if n.node_id == "mp:acme-tools")
            self.assertEqual(mp_node.subtitle, "[1/4 picked]")
            self.assertIn(
                "Not picked  : acme-triage, github-corp, tracker-toolkit (3 hidden by pick)",
                mp_node.preview_body,
            )

            # Every rendered tree line in both narrow (46c) and wide (84c) widths fits exact column budget
            for w_test in (46, 84):
                for node in nodes:
                    line = _pad_cols(_format_tree_left_line(node, "project", w_test), w_test)
                    self.assertEqual(disp_cols(line), w_test)

            # 2b. Toggle `[a]` (`toggle_show_unpicked_plugins`) reveals all unpicked plugins & their skills in tree!
            self.assertFalse(any(n.node_id == "unpicked_plugin:acme-triage@acme-tools" for n in nodes))
            self.assertTrue(tui.toggle_show_unpicked_plugins())
            tui.set_all_tree_expanded(True)
            nodes_all = tui.tree_nodes()
            unpicked_pl = next(n for n in nodes_all if n.node_id == "unpicked_plugin:acme-triage@acme-tools")
            unpicked_sk = next(
                n for n in nodes_all if n.node_id == "unpicked_skill:acme-triage@acme-tools:incident-investigation"
            )
            self.assertIn("not in pick", unpicked_pl.subtitle)
            self.assertIn("incident-investigation", unpicked_sk.preview_body)
            for node in nodes_all:
                self.assertEqual(disp_cols(_pad_cols(_format_tree_left_line(node, "project", 52), 52)), 52)

            # 2c. `[i]` in Studio (`studio_toggle_plugin_in_pick`) & `hb registry pick` add/remove plugins in `pick`!
            tui.switch_mode("studio")
            _, new_pick = tui.studio_toggle_plugin_in_pick(unpicked_pl)
            self.assertEqual(new_pick, ("acme-suite", "acme-triage"))
            self.assertIn("acme-triage", tui.catalog.plugins_by_name)

            rc_pk, pk_out, err_pk = self._run("registry", "pick", "acme-tools", "~acme-triage", "--json")
            self.assertEqual(rc_pk, 0, err_pk)
            self.assertEqual(json.loads(pk_out)["pick"], ["acme-suite"])

            rc_tr, tr_out, err_tr = self._run("registry", "tree", "--all-plugins", "--json")
            self.assertEqual(rc_tr, 0, err_tr)
            self.assertTrue(any(n["kind"] == "unpicked_plugin" and n["title"] == "acme-triage" for n in json.loads(tr_out)["nodes"]))

            # 2d. Persistent `[settings] show_unpicked_plugins = true` in `catalog.local.toml` works automatically
            local_cat = self.home / ".harnbay/catalog.local.toml"
            local_cat.write_text("[settings]\nshow_unpicked_plugins = true\n", encoding="utf-8")
            try:
                cat_def_all = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
                self.assertTrue(cat_def_all.show_unpicked_plugins)
                tui_auto = TuiModel(cat_def_all, proj, ("agy", "codex"), Store(cat_def_all), HistoryManager(self.home))
                self.assertTrue(tui_auto.show_unpicked_plugins)
            finally:
                local_cat.unlink(missing_ok=True)

            # 3. Adaptive layout switches from Side-by-Side (`split` >=118c) to Stacked Top/Bottom (`stacked` <118c)
            self.assertEqual(tui.effective_layout(140, 40), "split")
            self.assertEqual(tui.effective_layout(100, 36), "stacked")
            self.assertEqual(tui.cycle_layout_mode(), "split")
            self.assertEqual(tui.cycle_layout_mode(), "stacked")
            self.assertEqual(tui.cycle_layout_mode(), "tree")
            self.assertEqual(tui.effective_layout(140, 40), "tree")
            self.assertAlmostEqual(tui.adjust_split_ratio(0.05), 0.53)
        finally:
            (self.reg_core / "catalog.toml").write_text(orig_core_cat, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
