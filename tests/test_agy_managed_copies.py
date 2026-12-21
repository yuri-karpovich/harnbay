from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from harnbay.catalog import load_catalog
from harnbay.cli import run_cli
from harnbay.reconciler import state_file_for_scope
from harnbay.store import agy_globs, render_agy_rule
from tests.fixtures import make_fixture_home


class AgyManagedCopiesTests(unittest.TestCase):
    """AGY only loads workspace customizations that physically live inside the project (no symlinks, no outside paths)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_fixture_home(Path(self._tmp.name))
        (self.home / ".harnbay.toml").write_text('[rules]\nterminal = true\n', encoding="utf-8")
        self.proj = self.home / "projects/corp/api"
        self.proj.mkdir(parents=True)
        (self.proj / ".harnbay.toml").write_text(
            '[plugins]\ntracker-toolkit = true\n[skills]\n"acme-suite:acme-tickets" = true\n[rules]\nruby-style = true\n',
            encoding="utf-8",
        )
        rc, _, err = self._run(["build"])
        self.assertEqual(rc, 0, err)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, args: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        rc = run_cli(["--home", str(self.home), *args], out_stream=out, err_stream=err, interactive_override=False)
        return rc, out.getvalue(), err.getvalue()

    def _up(self, *extra: str) -> tuple[int, str, str]:
        return self._run(["-C", str(self.proj), "up", *extra])

    @property
    def plugin_copy(self) -> Path:
        return self.proj / ".agents/harnbay/plugins/tracker-toolkit"

    @property
    def skill_copy(self) -> Path:
        return self.proj / ".agents/harnbay/skills/acme-tickets"

    @property
    def rule_copy(self) -> Path:
        return self.proj / ".agents/rules/harnbay--ruby-style.md"

    def _rule_source(self) -> Path:
        cat = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)
        return next(iter(cat.rules["ruby-style"].variants.values())).path

    def _agy_rule(self) -> bytes:
        return render_agy_rule(self._rule_source(), ()).encode("utf-8")

    def _skill_source(self) -> Path:
        return self.home / "mps/acme-tools/plugins/acme-suite/skills/acme-tickets"

    def test_project_plugins_skills_and_rules_are_real_copies_inside_project(self) -> None:
        rc, _, err = self._up()
        self.assertEqual(rc, 0, err)

        self.assertTrue((self.plugin_copy / "plugin.json").is_file())
        self.assertTrue((self.plugin_copy / "mcp_config.json").is_file())
        self.assertTrue((self.skill_copy / "SKILL.md").is_file())
        self.assertEqual(self.rule_copy.read_bytes(), self._agy_rule())
        for root, dirs, files in os.walk(self.proj / ".agents/harnbay"):
            for name in [*dirs, *files]:
                self.assertFalse((Path(root) / name).is_symlink(), f"{Path(root) / name} must not be a symlink")
        self.assertFalse(self.rule_copy.is_symlink())

        plugins_json = json.loads((self.proj / ".agents/plugins.json").read_text(encoding="utf-8"))
        self.assertEqual(plugins_json["entries"], [{"path": ".agents/harnbay/plugins", "include_only": ["tracker-toolkit"]}])
        skills_json = json.loads((self.proj / ".agents/skills.json").read_text(encoding="utf-8"))
        self.assertEqual(skills_json["entries"], [{"path": ".agents/harnbay/skills", "include_only": ["acme-tickets"]}])

        rc, out, err = self._up("--json")
        self.assertEqual(rc, 0, err)
        self.assertFalse(json.loads(out)["results"][0]["changed"], "second run must be idempotent")

        rc, out, _ = self._run(["-C", str(self.proj), "doctor", "--json"])
        agy_errors = [c for c in json.loads(out)["checks"] if c["area"] == "agy" and c["level"] == "error"]
        self.assertEqual(agy_errors, [])

    def test_rules_are_rendered_in_agy_format(self) -> None:
        self._up()
        self.assertEqual(self.rule_copy.read_text(encoding="utf-8"), "---\ntrigger: glob\nglobs: **/*.rb\n---\n\n# Ruby Style\nAdd YARD docs.\n")
        self.assertEqual(agy_globs(["db/migrate/*.rb", "**/*.{ts,tsx}", "/abs/*.md"]), "**/db/migrate/*.rb, **/*.ts, **/*.tsx, /abs/*.md")

    def test_edited_copy_is_skipped_reported_and_adopted_once_source_matches(self) -> None:
        rc, _, err = self._up()
        self.assertEqual(rc, 0, err)
        edited = (self.skill_copy / "SKILL.md").read_text(encoding="utf-8") + "\nLocal improvement.\n"
        (self.skill_copy / "SKILL.md").write_text(edited, encoding="utf-8")

        rc, _, err = self._run(["-C", str(self.proj), "set", "mcp.github=@corp"])
        self.assertEqual(rc, 0, err)
        rc, out, err = self._up()
        self.assertEqual(rc, 0, err)
        self.assertIn("Skipped edited managed copy", out)
        self.assertEqual((self.skill_copy / "SKILL.md").read_text(encoding="utf-8"), edited)
        agy_mcp = json.loads((self.proj / ".agents/mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("github", agy_mcp["mcpServers"], "other changes in the project must still be applied")

        rc, out, err = self._run(["-C", str(self.proj), "status", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            json.loads(out)["managed_copy_drift"],
            [{"path": str(self.skill_copy), "source": str(self._skill_source())}],
        )
        rc, out, _ = self._run(["-C", str(self.proj), "doctor", "--json"])
        self.assertTrue(any(c["area"] == "copies" for c in json.loads(out)["checks"]))

        (self._skill_source() / "SKILL.md").write_text(edited, encoding="utf-8")
        rc, _, err = self._run(["build"])
        self.assertEqual(rc, 0, err)
        rc, out, err = self._up()
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Skipped edited managed copy", out)
        rc, out, _ = self._run(["-C", str(self.proj), "status", "--json"])
        self.assertEqual(json.loads(out)["managed_copy_drift"], [])

    def test_force_overwrites_edited_copy(self) -> None:
        self._up()
        self.rule_copy.write_text("# hand edit\n", encoding="utf-8")
        rc, _, err = self._up("--force")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rule_copy.read_bytes(), self._agy_rule())

    def test_build_refreshes_unmodified_copies_from_updated_sources(self) -> None:
        self._up()
        src = self._rule_source()
        src.write_text(src.read_text(encoding="utf-8") + "Prefer keyword arguments.\n", encoding="utf-8")
        rc, out, err = self._run(["build"])
        self.assertEqual(rc, 0, err)
        self.assertIn("refreshed", out)
        self.assertEqual(self.rule_copy.read_bytes(), self._agy_rule())
        self.assertIn(b"Prefer keyword arguments.", self.rule_copy.read_bytes())

    def test_disabling_removes_copies_and_undo_restores_them(self) -> None:
        self._up()
        rc, _, err = self._run(["-C", str(self.proj), "set", "plugins.tracker-toolkit=off"])
        self.assertEqual(rc, 0, err)
        rc, _, err = self._up()
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.plugin_copy.exists())

        rc, _, err = self._run(["-C", str(self.proj), "undo"])
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.plugin_copy / "plugin.json").is_file())

    def test_legacy_symlinks_from_previous_versions_are_migrated_to_copies(self) -> None:
        rules_dir = (self.proj / ".agents/rules").resolve() if (self.proj / ".agents").exists() else self.proj / ".agents/rules"
        rules_dir.mkdir(parents=True, exist_ok=True)
        src = self._rule_source().resolve()
        (rules_dir / "harnbay--ruby-style.md").symlink_to(src)
        state_path = state_file_for_scope(self.home, self.proj)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "scope": str(self.proj.resolve()),
                    "files": {str(rules_dir.resolve()): {"kind": "symlink_dir", "symlinks": {"harnbay--ruby-style.md": str(src)}}},
                }
            ),
            encoding="utf-8",
        )
        rc, out, err = self._up()
        self.assertEqual(rc, 0, err)
        self.assertNotIn("⚠", out)
        self.assertFalse(self.rule_copy.is_symlink())
        self.assertEqual(self.rule_copy.read_bytes(), self._agy_rule())

    def test_doctor_flags_customization_paths_outside_the_project(self) -> None:
        self._up()
        agents = self.proj / ".agents"
        (agents / "plugins.json").write_text(
            json.dumps({"entries": [{"path": str(self.home / ".harnbay/store/agy-plugins")}]}), encoding="utf-8"
        )
        (agents / "rules/linked.md").symlink_to(self._rule_source())
        rc, out, _ = self._run(["-C", str(self.proj), "doctor", "--json"])
        self.assertEqual(rc, 1)
        agy_checks = [c for c in json.loads(out)["checks"] if c["area"] == "agy"]
        self.assertTrue(any(c["level"] == "error" and "outside the project" in c["message"] for c in agy_checks))
        self.assertTrue(any(c["level"] == "warn" and "linked.md" in c["message"] for c in agy_checks))

    def test_git_tracked_copy_target_is_refused(self) -> None:
        tracked = self.skill_copy / "SKILL.md"
        tracked.parent.mkdir(parents=True)
        tracked.write_text("# committed by the team\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.proj)], check=True)
        subprocess.run(["git", "-C", str(self.proj), "add", "-f", str(tracked)], check=True)
        rc, _, err = self._up()
        self.assertNotEqual(rc, 0)
        self.assertIn("git-tracked", err)
        self.assertEqual(tracked.read_text(encoding="utf-8"), "# committed by the team\n")


if __name__ == "__main__":
    unittest.main()
