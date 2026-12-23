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
    _UiPalette,
    _build_tree_row_segments,
    _colorize_preview_header_line,
    _format_tree_left_line,
    _pad_cols,
    _style_Wrapped_preview_body,
    _tail_fit,
    disp_cols,
    normalize_hotkey,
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

        # Default Project TUI: flat plugins (no marketplace wrapper nodes!), active project items auto-expanded at top!
        default_nodes = tui.tree_nodes()
        default_ids = [n.node_id for n in default_nodes]
        self.assertNotIn("mp:acme-tools", default_ids)
        self.assertIn("plugin:acme-suite@acme-tools", default_ids)
        # `acme-suite` is enabled in `proj/.harnbay.toml` (`● Here`), so its skills are auto-expanded immediately!
        self.assertIn("plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet", default_ids)
        self.assertIn("mcp_var:github@corp", default_ids)
        self.assertIn("rule_var:git@corp", default_ids)
        # Active plugin `acme-suite` sorts above disabled plugins (`acme-triage`, `code-review`, etc.)
        self.assertLess(
            default_ids.index("plugin:acme-suite@acme-tools"),
            default_ids.index("plugin:acme-triage@acme-tools"),
        )
        # Disabled plugins from the same `@marketplace` / registry group together contiguously (not interleaved by title!)
        off_plugin_mps = [
            n.variant
            for n in default_nodes
            if n.kind == "plugin" and not n.enabled and not n.partial_summary
        ]
        seen_mps: list[str] = []
        for mp_v in off_plugin_mps:
            if not seen_mps or seen_mps[-1] != mp_v:
                self.assertNotIn(mp_v, seen_mps, f"Plugins of @{mp_v} must stay grouped contiguously: {off_plugin_mps}")
                seen_mps.append(mp_v or "")

        # Expand entire tree and inspect parent -> child hierarchy
        tui.set_all_tree_expanded(True)
        nodes = tui.tree_nodes()
        ids = [n.node_id for n in nodes]
        self.assertNotIn("mp:acme-tools", ids)
        self.assertIn("plugin:acme-suite@acme-tools", ids)
        self.assertIn("plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet", ids)
        self.assertIn("plugin_mcp:tracker-toolkit@acme-tools:tracker", ids)
        self.assertIn("mcp:github", ids)
        self.assertIn("mcp_var:github@corp", ids)
        self.assertIn("mcp_var:github@personal", ids)
        self.assertIn("rule:git", ids)
        self.assertIn("rule_var:git@corp", ids)
        self.assertIn("rule_var:git@personal", ids)

        # Stable row ordering + pending unapplied highlight on toggle:
        # Toggling disabled `mcp:drawio` ON must NOT jump its position, must flag `is_pending=True`,
        # and toggling it OFF again must revert draft cleanly (`dirty=False`, `is_pending=False`)!
        top_before = [n.node_id for n in tui.tree_nodes() if n.depth == 1]
        drawio_idx = [n.node_id for n in tui.tree_nodes()].index("mcp:drawio")
        tui.tree_cursor = drawio_idx
        tui.toggle_tree_node()
        top_after_on = [n.node_id for n in tui.tree_nodes() if n.depth == 1]
        self.assertEqual(top_before, top_after_on, "Row order must remain stable while toggling in TUI!")
        drawio_on_node = next(n for n in tui.tree_nodes() if n.node_id == "mcp:drawio")
        self.assertTrue(drawio_on_node.is_pending)
        self.assertEqual(tui.pending_change_count(), 1)
        self.assertTrue(_format_tree_left_line(drawio_on_node, "project", 60).startswith("*"))
        hdr_pend, _, _, _, _ = tui.tree_node_header_and_preview(drawio_on_node)
        self.assertIn("UNAPPLIED", hdr_pend[0])

        # Toggling `mcp:drawio` back OFF normalizes back to inherited empty state (zero dirty leftovers!)
        tui.toggle_tree_node()
        self.assertFalse(tui.dirty)
        self.assertEqual(tui.pending_change_count(), 0)
        drawio_off_node = next(n for n in tui.tree_nodes() if n.node_id == "mcp:drawio")
        self.assertFalse(drawio_off_node.is_pending)
        self.assertEqual(drawio_off_node.source_label, "")

        # Disabling a single child skill inside `acme-suite` transitions parent plugin to PARTIAL 1/2 and marks BOTH pending!
        sk_idx = [n.node_id for n in tui.tree_nodes()].index("plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet")
        tui.tree_cursor = sk_idx
        tui.toggle_tree_node()

        nodes_after = tui.tree_nodes()
        pl_node = next(n for n in nodes_after if n.node_id == "plugin:acme-suite@acme-tools")
        sk_after = next(n for n in nodes_after if n.node_id == "plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet")
        root_pl = next(n for n in nodes_after if n.node_id == "root:plugins")
        self.assertEqual(pl_node.partial_summary, "1/2")
        self.assertTrue(sk_after.is_pending)
        self.assertEqual(sk_after.pending_label, "-> off")
        self.assertTrue(_format_tree_left_line(sk_after, "project", 64).endswith("-> off"))
        self.assertTrue(pl_node.is_pending)
        self.assertTrue(root_pl.is_pending)
        self.assertGreaterEqual(tui.pending_change_count(), 1)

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
        # Inactive variant row right column is blank (no noisy "Off" or registry label!), while Studio marketplace row shows `{reg:core}`
        self.assertEqual(corp_var_node.source_label, "")
        self.assertTrue(pers_var_node.is_pending)
        tui.save_and_apply()
        self.assertEqual(tui.pending_change_count(), 0)
        self.assertFalse(any(n.is_pending for n in tui.tree_nodes()))

        tui.switch_mode("studio")
        mp_acme_node = next(n for n in tui.tree_nodes() if n.node_id == "mp:acme-tools")
        self.assertTrue(_format_tree_left_line(mp_acme_node, "studio", 72).endswith("{reg:core}"))
        tui.switch_mode("project")

        # Enabling a single skill without its parent plugin auto-expands the plugin and shows `1/2` partial badge
        (proj / ".harnbay.toml").write_text('[skills]\n"acme-suite:time-sheet" = true\n', encoding="utf-8")
        tui.reload_from_disk()
        tui._tree_initialized = False
        solo_nodes = tui.tree_nodes()
        solo_pl = next(n for n in solo_nodes if n.node_id == "plugin:acme-suite@acme-tools")
        self.assertEqual(solo_pl.partial_summary, "1/2")
        self.assertTrue(solo_pl.expanded)
        self.assertIn("plugin_skill:acme-suite@acme-tools:acme-suite:time-sheet", [n.node_id for n in solo_nodes])

        # Verify `@marketplace` badge appears on Project Mode plugin rows with distinct marketplace color matching Preview!
        pal = _UiPalette(
            on=10,
            partial=15,
            title=20,
            variant=21,
            pending=30,
            err=40,
            native=50,
            meta_key=60,
            tag=70,
            muted=80,
            active_name=90,
            mp_colors=(101, 102, 103, 104),
            mp_index_map={nm: i for i, nm in enumerate(sorted(tui.catalog.marketplaces))},
        )
        pl_acme_node = next(n for n in tui.tree_nodes() if n.node_id == "plugin:acme-suite@acme-tools")
        tree_segs = _build_tree_row_segments(pl_acme_node, "project", 72, pal)
        mp_seg_attr = next(attr for txt, attr in tree_segs if "@acme-tools" in txt)
        self.assertEqual(mp_seg_attr, pal.mp_attr("acme-tools", active=True))
        self.assertNotEqual(pal.mp_attr("acme-tools", active=True), pal.mp_attr("community-mp", active=True))

        hdr_pl, _, _, _, body_pl = tui.tree_node_header_and_preview(pl_acme_node)
        hdr0_segs = _colorize_preview_header_line(hdr_pl[0], True, False, pal, set(tui.catalog.marketplaces))
        hdr_mp_attr = next(attr for txt, attr in hdr0_segs if txt == "@acme-tools")
        self.assertEqual(hdr_mp_attr, mp_seg_attr)
        styled_body = _style_Wrapped_preview_body(body_pl, pal, set(tui.catalog.marketplaces))
        flat_body_segs = [seg for row_s in styled_body for seg in row_s]
        self.assertTrue(any(txt == "@acme-tools" and attr == mp_seg_attr for txt, attr in flat_body_segs))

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
        # instead AGY loads a real in-project copy via `.agents/skills.json` -> `.agents/harnbay/skills/time-sheet`,
        # and Claude via `.claude/skills/time-sheet`!
        self.assertFalse((solo_proj / ".agents/skills/time-sheet").exists())
        agy_skills_json = json.loads((solo_proj / ".agents/skills.json").read_text(encoding="utf-8"))
        self.assertEqual(
            agy_skills_json["entries"], [{"path": ".agents/harnbay/skills", "include_only": ["time-sheet"]}]
        )
        agy_copy = solo_proj / ".agents/harnbay/skills/time-sheet"
        self.assertTrue((agy_copy / "SKILL.md").is_file())
        self.assertFalse(agy_copy.is_symlink())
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

        # 2. Marketplace `include` / `pick` filter reports `[1/4 in registry]` and lists `not in registry` plugins!
        orig_core_cat = (self.reg_core / "catalog.toml").read_text(encoding="utf-8")
        mp_acme = self.home / "mps/acme-tools"
        (self.reg_core / "catalog.toml").write_text(
            orig_core_cat.replace(
                f'acme-tools   = {{ path = "{mp_acme}", tags = ["corp"] }}',
                f'acme-tools   = {{ path = "{mp_acme}", tags = ["corp"], include = ["acme-suite"] }}',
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
            # Project mode omits marketplace wrapper nodes for a clean tree
            self.assertFalse(any(n.node_id == "mp:acme-tools" for n in nodes))

            # Registry Studio groups plugins by marketplace AND provides an expandable `Available in marketplace` folder!
            tui.switch_mode("studio")
            studio_default_nodes = tui.tree_nodes()
            mp_node = next(n for n in studio_default_nodes if n.node_id == "mp:acme-tools")
            self.assertEqual(mp_node.subtitle, "[1/4 in registry]")
            self.assertIn(
                "Not in reg  : acme-triage, github-corp, tracker-toolkit (3 not in registry)",
                mp_node.preview_body,
            )
            unp_grp = next(n for n in studio_default_nodes if n.node_id == "unpicked_group:acme-tools")
            self.assertEqual(unp_grp.title, "Available in marketplace")
            self.assertIn("3 not in registry", unp_grp.subtitle)
            # Expanding `Available in marketplace` in Studio reveals all uncataloged plugins & SKILL.md previews without needing `[a]`!
            tui.set_all_tree_expanded(True)
            studio_exp_nodes = tui.tree_nodes()
            studio_unp_triage = next(
                n for n in studio_exp_nodes if n.node_id == "unpicked_plugin:acme-triage@acme-tools"
            )
            self.assertEqual(studio_unp_triage.parent_id, "unpicked_group:acme-tools")
            self.assertEqual(studio_unp_triage.depth, 3)

            tui.switch_mode("project")

            # Every rendered tree line in both narrow (46c) and wide (84c) widths fits exact column budget
            for w_test in (46, 84):
                for node in nodes:
                    line = _pad_cols(_format_tree_left_line(node, "project", w_test), w_test)
                    self.assertEqual(disp_cols(line), w_test)

            # 2b. Toggle `[a]` (`toggle_show_unpicked_plugins`) also reveals all unpicked plugins & their skills in Project tree!
            self.assertFalse(any(n.node_id == "unpicked_plugin:acme-triage@acme-tools" for n in nodes))
            self.assertTrue(tui.toggle_show_unpicked_plugins())
            tui.set_all_tree_expanded(True)
            nodes_all = tui.tree_nodes()
            unpicked_pl = next(n for n in nodes_all if n.node_id == "unpicked_plugin:acme-triage@acme-tools")
            unpicked_sk = next(
                n for n in nodes_all if n.node_id == "unpicked_skill:acme-triage@acme-tools:incident-investigation"
            )
            self.assertIn("not in registry", unpicked_pl.subtitle)
            rendered_unp = _format_tree_left_line(unpicked_pl, "project", 68)
            self.assertIn("@acme-tools", rendered_unp)
            self.assertIn("not in registry", rendered_unp)
            self.assertNotIn("[skip]", rendered_unp)
            self.assertIn("incident-investigation", unpicked_sk.preview_body)
            for node in nodes_all:
                self.assertEqual(disp_cols(_pad_cols(_format_tree_left_line(node, "project", 52), 52)), 52)

            # 2c. Pressing `Space` (`toggle_tree_node`) directly on a `not in registry` plugin in Project TUI
            # automatically adds it to the registry AND enables it in the project draft, then `save_and_apply()` stages Store & project!
            triage_idx = [n.node_id for n in nodes_all].index("unpicked_plugin:acme-triage@acme-tools")
            tui.tree_cursor = triage_idx
            tui.toggle_tree_node()
            self.assertIn("acme-triage", tui.catalog.plugins_by_name)
            self.assertTrue(tui.profile.plugins["acme-triage"].enabled)
            cur_after_space = tui.selected_tree_node()
            self.assertIsNotNone(cur_after_space)
            self.assertEqual(cur_after_space.node_id, "plugin:acme-triage@acme-tools")  # type: ignore[union-attr]
            self.assertTrue(cur_after_space.is_pending)  # type: ignore[union-attr]
            tui.save_and_apply()
            self.assertTrue((self.home / ".harnbay/store/agy-plugins/acme-triage/skills/incident-investigation/SKILL.md").is_file())
            self.assertTrue((proj / ".agents/plugins.json").is_file())

            # Clean `proj/.harnbay.toml` and remove `acme-triage` via `hb registry include` CLI alias, then re-add via `[i]` in Studio!
            (proj / ".harnbay.toml").unlink(missing_ok=True)
            rc_pk0, _, err_pk0 = self._run("registry", "include", "acme-tools", "~acme-triage", "--json")
            self.assertEqual(rc_pk0, 0, err_pk0)
            tui.reload_from_disk(reload_catalog=True)

            # `[i]` in Studio (`studio_toggle_plugin_in_pick`) works directly on plugins inside `Available in marketplace`!
            tui.toggle_show_unpicked_plugins()  # turn AllMP off so Studio uses `unpicked_group:acme-tools`
            tui.switch_mode("studio")
            tui.set_all_tree_expanded(True)
            grouped_unp_pl = next(
                n for n in tui.tree_nodes() if n.node_id == "unpicked_plugin:acme-triage@acme-tools"
            )
            _, new_pick = tui.studio_toggle_plugin_in_pick(grouped_unp_pl)
            self.assertEqual(new_pick, ("acme-suite", "acme-triage"))
            self.assertIn("acme-triage", tui.catalog.plugins_by_name)
            # And `include = [...]` key name in `catalog.toml` was preserved!
            self.assertIn("include = ", (self.reg_core / "catalog.toml").read_text(encoding="utf-8"))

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

            # 4. Shift-free, case-insensitive, layout-agnostic hotkeys (Russian / Ukrainian / Belarusian -> lowercase QWERTY)!
            self.assertFalse(tui.toggle_all_tree_expanded())
            self.assertTrue(tui.toggle_all_tree_expanded())
            expected_pairs = (
                ("\u043e", "j"),  # down
                ("\u041e", "j"),  # down (Shift/Caps)
                ("\u043b", "k"),  # up
                ("\u0440", "h"),  # collapse / left
                ("\u0420", "h"),  # collapse / left (Shift/Caps never opens history!)
                ("\u0434", "l"),  # expand / right
                ("\u0445", "["),  # prev layer / registry
                ("\u0425", "["),  # prev layer (Shift)
                ("\u044a", "]"),  # next layer / registry
                ("\u042a", "]"),  # next layer (Shift)
                ("{", "["),       # US Shift+[
                ("}", "]"),       # US Shift+]
                ("\u0444", "a"),  # All MP
                ("\u0448", "i"),  # +/–Registry
                ("\u043f", "g"),  # Project <-> Studio
                ("\u0437", "p"),  # Apply
                ("\u0417", "p"),  # Apply (Shift/Caps)
                ("\u0439", "q"),  # Quit
                ("\u0419", "q"),  # Quit (Shift/Caps)
                ("\u044f", "z"),  # Toggle fold/expand
                ("\u042f", "z"),  # Toggle fold/expand (Shift/Caps)
                ("\u043c", "v"),  # Diff
                ("\u044b", "s"),  # Diagram / Save
                ("\u042b", "s"),  # Diagram (Shift/Caps)
                ("\u044c", "m"),  # Move
                ("\u043a", "r"),  # Inherit / Restore
                ("\u0432", "d"),  # Deps / Don't save
                ("\u0430", "f"),  # Filter
                ("\u0449", "o"),  # Open in editor
                ("\u0443", "e"),  # Edit TOML snippet
                ("\u0442", "n"),  # New native item
                ("\u0435", "t"),  # Tags
                ("\u0415", "t"),  # Tags (Shift/Caps never triggers Drivers!)
                ("\u0441", "c"),  # Client drivers
                ("\u0421", "c"),  # Client drivers (Shift/Caps)
                ("C", "c"),       # ASCII Caps normalized
                ("\u0438", "b"),  # Backups / Write history
                ("\u0447", "x"),  # Delete
                ("\u0433", "u"),  # Undo
                ("\u0431", ","),  # Split narrower (no Shift)
                ("\u044e", "."),  # Split wider (no Shift)
                ("\u0411", "<"),  # Split narrower (Shift)
                ("\u042e", ">"),  # Split wider (Shift)
                ("\x04", "\x04"), # Ctrl+D preview scroll
                ("\x15", "\x15"), # Ctrl+U preview scroll
                ("\u2116", "#"),  # Russian Shift+3 -> # (Toggle tags)
                ("#", "#"),       # ASCII # unchanged
                ("j", "j"),       # ASCII unchanged
                (259, 259),       # curses int keycode unchanged
            )
            for raw_k, want_k in expected_pairs:
                self.assertEqual(normalize_hotkey(raw_k), want_k)
        finally:
            (self.reg_core / "catalog.toml").write_text(orig_core_cat, encoding="utf-8")

    def test_tree_colored_tags_toggle_and_driver_badges(self) -> None:
        proj = self.home / "projects/tagged-drivers"
        proj.mkdir(parents=True)
        (proj / ".harnbay.toml").write_text('[plugins]\ntracker-toolkit = true\n', encoding="utf-8")

        orig_core_cat = (self.reg_core / "catalog.toml").read_text(encoding="utf-8")
        try:
            # Restrict `tracker-toolkit` (which bundles `mcp: tracker`) to `agy, codex` and give it multiple tags
            rc, _, err = self._run(
                "registry", "targets", "plugins.tracker-toolkit", "agy,codex", "--registry", "core", "--json"
            )
            self.assertEqual(rc, 0, err)
            rc, _, err = self._run(
                "registry", "tag", "plugins.tracker-toolkit", "corp,ssh", "--registry", "core", "--json"
            )
            self.assertEqual(rc, 0, err)

            cat = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
            tui = TuiModel(cat, proj, ("agy", "codex"), Store(cat), HistoryManager(self.home), initial_mode="project")
            tui.set_all_tree_expanded(True)
            self.assertTrue(tui.show_tags)

            nodes = tui.tree_nodes()
            pl_node = next(n for n in nodes if n.node_id == "plugin:tracker-toolkit@acme-tools")
            pm_node = next(n for n in nodes if n.node_id == "plugin_mcp:tracker-toolkit@acme-tools:tracker")
            self.assertEqual(pl_node.targets, ("agy", "codex"))
            self.assertEqual(pm_node.targets, ("agy", "codex"))
            self.assertIn("drivers:agy,codex", pm_node.subtitle)

            pal = _UiPalette(
                meta_key=50,
                pending=40,
                muted=10,
                mp_colors=(101, 102),
                mp_index_map={"acme-tools": 0},
                tag_colors=(201, 202, 203, 204),
                tag_index_map={"corp": 0, "personal": 1, "ssh": 2},
            )

            # 1. Each tag renders in its own unique color in Project mode & Preview, and driver badge uses meta_key
            segs_on = _build_tree_row_segments(pl_node, "project", 92, pal, show_tags=True)
            corp_attr = next(a for t, a in segs_on if "#corp" in t)
            ssh_attr = next(a for t, a in segs_on if "#ssh" in t)
            drv_attr = next(a for t, a in segs_on if "agy,codex" in t)
            self.assertEqual(corp_attr, pal.tag_attr("corp"))
            self.assertEqual(ssh_attr, pal.tag_attr("ssh"))
            self.assertNotEqual(corp_attr, ssh_attr)
            self.assertEqual(drv_attr, pal.meta_key)

            # Preview inline `#tag` tokens share the same unique per-tag colors
            hdr_segs = _colorize_preview_header_line("tags: #corp #ssh", is_first=False, is_studio_mode=False, pal=pal, known_mps=set())
            self.assertEqual(next(a for t, a in hdr_segs if t == "#corp"), pal.tag_attr("corp"))
            self.assertEqual(next(a for t, a in hdr_segs if t == "#ssh"), pal.tag_attr("ssh"))

            # 2. Toggling `show_tags` off hides tags in both Project and Studio modes while keeping driver badges visible
            self.assertFalse(tui.toggle_show_tags())
            line_proj_off = _format_tree_left_line(pl_node, "project", 92, show_tags=tui.show_tags)
            self.assertNotIn("#corp", line_proj_off)
            self.assertNotIn("#ssh", line_proj_off)
            self.assertIn("agy,codex", line_proj_off)
            self.assertIn("agy,codex", _format_tree_left_line(pm_node, "project", 72, show_tags=tui.show_tags))

            # 3. Narrow width still preserves the driver badge (compacted to `[agy,codex]`)
            narrow_line = _format_tree_left_line(pl_node, "project", 52, show_tags=True)
            self.assertIn("[agy,codex]", narrow_line)
            self.assertLessEqual(disp_cols(narrow_line), 52)

            # 4. Studio mode shows colored tags (toggleable), highlighted driver badge, and multi-variant parent tags
            self.assertTrue(tui.toggle_show_tags())
            tui.switch_mode("studio")
            tui.set_all_tree_expanded(True)
            s_nodes = tui.tree_nodes()
            s_pl = next(n for n in s_nodes if n.node_id == "plugin:tracker-toolkit@acme-tools")
            s_segs = _build_tree_row_segments(s_pl, "studio", 92, pal, show_tags=True)
            self.assertEqual(next(a for t, a in s_segs if "agy,codex" in t), pal.meta_key)
            self.assertEqual(next(a for t, a in s_segs if "#corp" in t), pal.tag_attr("corp"))
            self.assertEqual(next(a for t, a in s_segs if "#ssh" in t), pal.tag_attr("ssh"))
            s_off = _format_tree_left_line(s_pl, "studio", 92, show_tags=False)
            self.assertNotIn("#corp", s_off)
            self.assertIn("agy,codex", s_off)

            s_git = next(n for n in s_nodes if n.node_id == "rule:git")
            self.assertTrue(s_git.tags, "Multi-variant rule parent in Studio should aggregate its variant tags")

            # 5. Persistent `[settings] show_tags = false` in catalog.local.toml is honored by TuiModel
            local_cat = self.home / ".harnbay/catalog.local.toml"
            local_cat.write_text("[settings]\nshow_tags = false\n", encoding="utf-8")
            try:
                cat_no_tags = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
                self.assertFalse(cat_no_tags.show_tags)
                tui_nt = TuiModel(cat_no_tags, proj, ("agy", "codex"), Store(cat_no_tags), HistoryManager(self.home))
                self.assertFalse(tui_nt.show_tags)
            finally:
                local_cat.unlink(missing_ok=True)
        finally:
            (self.reg_core / "catalog.toml").write_text(orig_core_cat, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
