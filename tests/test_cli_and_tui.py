from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harnbay.catalog import load_catalog
from harnbay.cli import run_cli
from harnbay.history import HistoryManager
from harnbay.models import PolicyConflictError
from harnbay.store import Store
from harnbay.tui import TuiModel, wrap_lines_to_width
from tests.fixtures import make_fixture_home


class CliAndTuiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_fixture_home(Path(self._tmp.name))
        (self.home / ".harnbay.toml").write_text(
            '[plugins]\ncode-review = "@community-mp"\n[rules]\nterminal = true\n',
            encoding="utf-8",
        )
        self.catalog_path = self.home / ".harnbay/catalog.toml"
        self.catalog = load_catalog(self.catalog_path, home_dir=self.home)
        self.store = Store(self.catalog)
        self.history = HistoryManager(self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, args: list[str], *, inputs: list[str] | None = None, interactive: bool = False) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        it = iter(inputs or [])
        rc = run_cli(
            ["--home", str(self.home), *args],
            input_fn=lambda _prompt: next(it),
            interactive_override=interactive,
            out_stream=out,
            err_stream=err,
        )
        return rc, out.getvalue(), err.getvalue()

    def test_cli_build_up_status_why_interactive_deps_and_undo(self) -> None:
        rc, out, err = self._run(["build", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["ok"])

        proj = self.home / "projects/corp/billing-api"
        proj.mkdir(parents=True)
        (self.home / "projects/corp/.harnbay.toml").write_text(
            '[plugins]\nacme-suite = true\ntracker-toolkit = true\n'
            '[skills]\n"acme-suite:time-sheet" = false\n',
            encoding="utf-8",
        )
        rc, _, err = self._run(["-C", str(proj), "set", "mcp.github=@corp", "rules.ruby-style=on"])
        self.assertEqual(rc, 0, err)

        rc, diag, _ = self._run(["-C", str(proj)])
        self.assertEqual(rc, 0)
        self.assertIn("⚠ drift", diag)
        self.assertIn("github ──▶ @corp", diag)
        self.assertIn("runner:remote-box", diag)

        # Bare `hb` in an interactive TTY opens the TUI directly (no `tui` subcommand required)
        with patch("harnbay.tui.run_curses_tui", return_value=0) as mock_curses:
            rc_tui, _, err_tui = self._run(["-C", str(proj)], interactive=True)
            self.assertEqual(rc_tui, 0, err_tui)
            mock_curses.assert_called_once()
            self.assertEqual(mock_curses.call_args[0][0].active_dir, proj.resolve())

        rc, _, err = self._run(["-C", str(proj), "up"])
        self.assertEqual(rc, 0, err)

        rc, diag_after, _ = self._run(["-C", str(proj)])
        self.assertEqual(rc, 0)
        self.assertNotIn("⚠ drift", diag_after)
        self.assertIn("✓ agy", diag_after)
        self.assertIn("✓ codex", diag_after)

        rc, why_out, _ = self._run(["-C", str(proj), "why", "github", "--json"])
        self.assertEqual(rc, 0)
        why_data = json.loads(why_out)
        self.assertEqual(why_data["variant"], "corp")
        self.assertTrue(why_data["enabled"])

        rc, _, err = self._run(["-C", str(proj), "undo"])
        self.assertEqual(rc, 0, err)
        self.assertFalse((proj / ".agents/mcp_config.json").exists())

        # Interactive dependency resolution (`[1] @corp  [2] @personal`)
        ts_dir = self.home / "projects/ts"
        ts_dir.mkdir(parents=True)
        (ts_dir / ".harnbay.toml").write_text('# Report project\n[skills]\n"acme-suite:time-sheet" = true\n', encoding="utf-8")

        rc, out_miss, _ = self._run(["-C", str(ts_dir), "up", "--json"], interactive=False)
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out_miss)["kind"], "missing_dependencies")

        rc, _, err = self._run(["-C", str(ts_dir), "up"], inputs=["1", "Y"], interactive=True)
        self.assertEqual(rc, 0, err)
        written = (ts_dir / ".harnbay.toml").read_text(encoding="utf-8")
        self.assertIn("# Report project", written)
        self.assertIn("tracker = true", written)
        self.assertIn('github = "@corp"', written)

    def test_tui_variants_previews_wrapping_and_layer_moves(self) -> None:
        self._run(["build"])
        self.catalog = load_catalog(self.catalog_path, home_dir=self.home)
        self.store = Store(self.catalog)

        proj = self.home / "projects/personal/notes"
        proj.mkdir(parents=True)
        model = TuiModel(self.catalog, proj, ("agy", "codex"), self.store, self.history)
        self.assertFalse(model.dirty)

        # Variant cycle: Off -> @corp -> @personal -> Off
        model.search_query = "github"
        rows = model.rows_for_section("mcp")
        self.assertEqual(rows[0].variants_available, ("corp", "personal"))
        model.toggle_current()
        self.assertEqual(model.selected_row().variant, "corp")  # type: ignore[union-attr]
        model.toggle_current()
        self.assertEqual(model.selected_row().variant, "personal")  # type: ignore[union-attr]
        self.assertFalse((proj / ".harnbay.toml").exists())

        overview_txt = "\n".join(model.render_overview_lines())
        self.assertIn("DRAFT PREVIEW", overview_txt)
        self.assertIn("@personal", overview_txt)

        model.reset_inherit_current()
        self.assertIsNone(model.selected_row().local_value)  # type: ignore[union-attr]

        # Right-panel preview + CLI `show` & `open --path`
        model.search_query = ""
        model.switch_section(2, absolute=True)
        src_path, prev_lines = model.current_source_and_preview()
        self.assertIsNotNone(src_path)
        self.assertEqual(src_path.name, "SKILL.md")  # type: ignore[union-attr]
        self.assertTrue(any("#" in ln for ln in prev_lines))

        rc, show_out, err = self._run(["show", "rules.terminal"])
        self.assertEqual(rc, 0, err)
        self.assertIn("Inspect panes first.", show_out)

        rc_p, open_out, err_p = self._run(["open", "--path", "skills.time-sheet"])
        self.assertEqual(rc_p, 0, err_p)
        self.assertTrue(open_out.strip().endswith("time-sheet/SKILL.md"))

        # `#tag` search in TUI and `--tag` in CLI
        model.switch_section(0, absolute=True)
        model.search_query = "#ssh"
        ssh_rows = model.rows_for_section("mcp")
        self.assertEqual({r.key for r in ssh_rows}, {"browser-devtools", "github", "tracker"})

        rc_l, list_out, _ = self._run(["list", "mcp", "--tag", "cloud-ai", "--json"])
        self.assertEqual(rc_l, 0)
        self.assertEqual([x["key"] for x in json.loads(list_out)["items"]], ["notebook-cloud"])

        # Word-wrap without truncation (`…`)
        long_desc = (
            "description: Workflow for reviewing pull requests. Use when asked to review a PR, "
            "check a PR, or comment on a PR/issue. Communicates with GitHub via the GitHub MCP."
        )
        long_path = "Source: ~/projects/personal/machine_setup/community-mp/plugins/code-review/skills/code-review/SKILL.md"
        wrapped = wrap_lines_to_width([long_desc, long_path], width=54)
        self.assertTrue(all(len(ln) <= 54 and "…" not in ln for ln in wrapped))
        self.assertIn("SKILL.md", "".join(wrapped))

        # Layer switching (`[` / `]`), Promote Up, Push Down, and Subtree Policy Guard
        corp = self.home / "projects/corp"
        svc_a = corp / "service-a"
        svc_b = corp / "service-b"
        svc_c = corp / "service-c"
        for p in (svc_a, svc_b, svc_c):
            p.mkdir(parents=True)
            (p / ".git").mkdir()
        (corp / ".harnbay.toml").write_text("[rules]\nruby-style = true\n", encoding="utf-8")
        (svc_a / ".harnbay.toml").write_text('[mcp]\ngithub = "@corp"\n', encoding="utf-8")

        m2 = TuiModel(self.catalog, svc_a, ("agy", "codex"), self.store, self.history)
        self.assertEqual(m2.scope_chain(), [self.home, corp, svc_a])
        self.assertEqual(m2.layer_display_title(self.home), "GLOBAL (~)")
        self.assertEqual(m2.layer_display_title(corp), "GROUP (corp)")
        self.assertEqual(m2.layer_display_title(svc_a), "PROJECT (service-a)")

        m2.search_query = "github"
        m2.move_current_to([corp])
        m2.switch_layer(-1)
        self.assertEqual(m2.active_dir, corp)
        self.assertEqual(m2.selected_row().local_value, "@corp")  # type: ignore[union-attr]

        m2.move_current_to([svc_b, svc_c])
        m2.save_and_apply()
        self.assertFalse((svc_a / ".harnbay.toml").exists())
        self.assertIn("@corp", (svc_b / ".harnbay.toml").read_text(encoding="utf-8"))
        self.assertIn("@corp", (svc_c / ".harnbay.toml").read_text(encoding="utf-8"))

        # Subtree policy guard on invalid move
        personal = self.home / "projects/personal"
        ts = personal / "timesheet-tool"
        ts.mkdir(parents=True, exist_ok=True)
        (personal / ".harnbay.toml").write_text("[mcp]\nnotebook-cloud = true\n", encoding="utf-8")
        (ts / ".harnbay.toml").write_text("[mcp]\nnotebook-cloud = false\n[plugins]\ntracker-toolkit = true\n", encoding="utf-8")
        m_ts = TuiModel(self.catalog, ts, ("agy", "codex"), self.store, self.history)
        m_ts.switch_section(1, absolute=True)
        m_ts.search_query = "tracker-toolkit"
        with self.assertRaises(PolicyConflictError):
            m_ts.move_current_to([personal])


if __name__ == "__main__":
    unittest.main()
