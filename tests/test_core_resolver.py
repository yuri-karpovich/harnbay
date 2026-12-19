from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harnbay.catalog import load_catalog
from harnbay.models import ConfigError, PolicyConflictError
from harnbay.resolver import resolve_profile
from tests.fixtures import make_fixture_home


class CoreResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_fixture_home(Path(self._tmp.name))
        self.catalog = load_catalog(self.home / ".harnbay/catalog.toml", home_dir=self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_allowed_tools_hint_and_rules_render(self) -> None:
        sk = self.catalog.skills["acme-triage:incident-investigation"]
        self.assertEqual(sk.allowed_mcp_hints, ("tracker",))
        md = self.catalog.render_rules_markdown(["terminal", "ruby-style"])
        self.assertIn("Follow concise engineering standards.", md)
        self.assertNotIn("Rules Directory", md)
        self.assertIn("## Ruby Style (applies to `**/*.rb`)", md)

    def test_disambiguation_required_for_multi_marketplace_and_multi_variant(self) -> None:
        (self.home / ".harnbay.toml").write_text("[plugins]\ncode-review = true\n", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "multiple marketplaces"):
            resolve_profile(self.catalog, self.home)

        (self.home / ".harnbay.toml").write_text(
            '[plugins]\ncode-review = "@community-mp"\n[mcp]\ngithub = true\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ConfigError, "multiple variants"):
            resolve_profile(self.catalog, self.home)

    def test_reject_inline_commands_and_bare_strings_in_harnbay_toml(self) -> None:
        proj = self.home / "projects/demo"
        proj.mkdir(parents=True)
        (proj / ".harnbay.toml").write_text('[mcp]\ngithub = "playwright"\n', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "@variant"):
            resolve_profile(self.catalog, proj)

        (proj / ".harnbay.toml").write_text('[mcp]\npostgres = { command = "psql" }\n', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "only true, false, or '@variant'"):
            resolve_profile(self.catalog, proj)

    def test_cascade_variant_replacement_and_partial_plugin_decomposition(self) -> None:
        (self.home / ".harnbay.toml").write_text(
            '[plugins]\ncode-review = "@community-mp"\n[rules]\nterminal = true\n',
            encoding="utf-8",
        )
        personal = self.home / "projects/personal"
        personal.mkdir(parents=True)
        (personal / ".harnbay.toml").write_text(
            '[mcp]\ngithub = "@personal"\nbrowser-devtools = "@local"\nnotebook-cloud = true\n',
            encoding="utf-8",
        )

        p_res = resolve_profile(self.catalog, personal)
        self.assertTrue(p_res.mcp["github"].enabled)
        self.assertEqual(p_res.mcp["github"].variant, "personal")
        self.assertNotIn("remote-bridge", p_res.auto_rules)

        timesheet = personal / "timesheet-tool"
        timesheet.mkdir()
        (timesheet / ".harnbay.toml").write_text(
            '[plugins]\ntracker-toolkit = true\n'
            '[mcp]\ngithub = "@corp"\nbrowser-devtools = false\nnotebook-cloud = false\n'
            '[skills]\n"acme-suite:time-sheet" = true\n',
            encoding="utf-8",
        )
        w_res = resolve_profile(self.catalog, timesheet)
        self.assertEqual(w_res.mcp["github"].variant, "corp")
        self.assertIn("remote-bridge", w_res.auto_rules)
        self.assertTrue(w_res.rules["remote-bridge"].enabled)
        self.assertTrue(w_res.skills["acme-suite:time-sheet"].enabled)
        self.assertFalse(w_res.skills["acme-suite:acme-tickets"].enabled)
        self.assertEqual(w_res.missing_deps, ())

        corp = self.home / "projects/corp"
        corp.mkdir(parents=True)
        (corp / ".harnbay.toml").write_text(
            '[plugins]\nacme-suite = true\ntracker-toolkit = true\nacme-triage = true\n'
            '[skills]\n"acme-suite:time-sheet" = false\n',
            encoding="utf-8",
        )
        a_res = resolve_profile(self.catalog, corp)
        self.assertIn("acme-suite", a_res.decomposed_plugins)
        self.assertIn("tracker-toolkit", a_res.whole_plugins)
        self.assertTrue(a_res.skills["acme-suite:acme-tickets"].enabled)
        self.assertFalse(a_res.skills["acme-suite:time-sheet"].enabled)
        self.assertEqual(len(a_res.missing_deps), 1)
        self.assertFalse(a_res.missing_deps[0].hard)
        self.assertEqual(a_res.missing_deps[0].target, "rules.ticket-attribution")

    def test_policy_guard_blocks_pure_skill_corp_plugin_with_personal_cloud_mcp(self) -> None:
        bad = self.home / "projects/mixed"
        bad.mkdir(parents=True)
        (bad / ".harnbay.toml").write_text(
            '[mcp]\nnotebook-cloud = true\n[skills]\n"acme-suite:time-sheet" = true\n',
            encoding="utf-8",
        )
        with self.assertRaises(PolicyConflictError) as ctx:
            resolve_profile(self.catalog, bad)
        self.assertEqual(ctx.exception.violations[0]["rule"], "exclusive_tags")
        items_by_tag = ctx.exception.violations[0]["items"]
        self.assertIn("skills.acme-suite:time-sheet", items_by_tag["corp"])
        self.assertIn("mcp.notebook-cloud", items_by_tag["personal"])

    def test_tag_paths_conflicts_and_warn_over_policies(self) -> None:
        cat_path = self.home / ".harnbay/catalog.toml"
        raw = cat_path.read_text(encoding="utf-8")
        raw += (
            '\n[tags.rules]\nruby-style = ["nda"]\n'
            '\n[policy.tag_paths]\n'
            'corp = ["~/projects/corp/**", "~/projects/personal/timesheet-tool"]\n'
            'personal = ["~/projects/personal/**", "!~/projects/personal/timesheet-tool"]\n'
        )
        cat_path.write_text(raw, encoding="utf-8")
        cat = load_catalog(cat_path, home_dir=self.home)

        rogue = self.home / "projects/personal/oss-lib"
        rogue.mkdir(parents=True)
        (rogue / ".harnbay.toml").write_text("[plugins]\ntracker-toolkit = true\n", encoding="utf-8")
        with self.assertRaises(PolicyConflictError) as ctx_path:
            resolve_profile(cat, rogue)
        self.assertEqual(ctx_path.exception.violations[0]["rule"], "tag_paths")
        self.assertEqual(ctx_path.exception.violations[0]["tag"], "corp")

        p_nda = self.home / "projects/personal/nda-notes"
        p_nda.mkdir(parents=True)
        (p_nda / ".harnbay.toml").write_text("[mcp]\nnotebook-cloud = true\n[rules]\nruby-style = true\n", encoding="utf-8")
        with self.assertRaises(PolicyConflictError) as ctx_conf:
            resolve_profile(cat, p_nda)
        self.assertEqual(ctx_conf.exception.violations[0]["rule"], "conflicts")

        corp_proj = self.home / "projects/corp/backend"
        corp_proj.mkdir(parents=True)
        (corp_proj / ".harnbay.toml").write_text(
            '[mcp]\ntracker = true\ngithub = "@corp"\nbrowser-devtools = "@corp"\n',
            encoding="utf-8",
        )
        prof = resolve_profile(cat, corp_proj)
        self.assertTrue(any("Tag #ssh has 3 active items" in w for w in prof.warnings))

    def test_escaping_skill_blocks_partial_decomposition(self) -> None:
        proj = self.home / "projects/escape"
        proj.mkdir(parents=True)
        (proj / ".harnbay.toml").write_text(
            '[plugins]\ncode-review = "@official-mp"\n[skills]\n"code-review:extra-review" = false\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ConfigError, "relative paths outside its folder"):
            resolve_profile(self.catalog, proj)


if __name__ == "__main__":
    unittest.main()
