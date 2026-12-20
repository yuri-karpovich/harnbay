from __future__ import annotations

import io
import json
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from harnbay.catalog import load_catalog, resolve_github_url
from harnbay.cli import run_cli
from harnbay.history import HistoryManager
from harnbay.store import Store
from harnbay.tui import TuiModel

HARNBAY_REPO_ROOT = Path(__file__).resolve().parents[1]


def _init_git_repo_from_dir(src_dir: Path) -> None:
    subprocess.run(["git", "-C", str(src_dir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(src_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(src_dir), "config", "user.name", "Test Runner"], check=True)
    subprocess.run(["git", "-C", str(src_dir), "add", "-f", "."], check=True)
    subprocess.run(["git", "-C", str(src_dir), "commit", "-q", "-m", "initial"], check=True)


def _create_marketplace_git_repo(repo_dir: Path, mp_name: str, plugin_name: str, skill_name: str) -> str:
    (repo_dir / ".claude-plugin").mkdir(parents=True)
    (repo_dir / ".claude-plugin/marketplace.json").write_text(
        json.dumps(
            {
                "name": mp_name,
                "plugins": [
                    {
                        "name": plugin_name,
                        "source": f"./plugins/{plugin_name}",
                        "description": f"Plugin {plugin_name} from {mp_name}",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pdir = repo_dir / "plugins" / plugin_name
    (pdir / ".claude-plugin").mkdir(parents=True)
    (pdir / ".claude-plugin/plugin.json").write_text(
        json.dumps({"name": plugin_name, "version": "1.2.0", "description": f"Desc {plugin_name}"}),
        encoding="utf-8",
    )
    sdir = pdir / "skills" / skill_name
    sdir.mkdir(parents=True)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {skill_name}\ndescription: Lazy skill {skill_name}\n---\n# {skill_name}\n",
        encoding="utf-8",
    )
    _init_git_repo_from_dir(repo_dir)
    return repo_dir.as_uri()


class PortabilityAndPurityTests(unittest.TestCase):
    def test_repository_is_100_percent_english_and_free_of_personal_or_legacy_tokens(self) -> None:
        cyrillic_re = re.compile(r"[\u0400-\u04FF]")
        # Assemble tokens dynamically so this test file itself contains zero literal forbidden strings
        forbidden_everywhere = (
            "app" + "cast",
            "step" + "stone",
            "spoo" + "nest",
            "papa" + "rats",
            "click" + "cast",
            "work-" + "mac",
            "ai" + "ctl",
            "ai-" + "sync",
            "/us" + "ers/",
        )
        forbidden_in_code = (
            "karpo" + "vich",
            "yu" + "ri",
        )
        metadata_files = {"README.md", "LICENSE", "pyproject.toml"}
        offenders: list[str] = []
        ignored_local_dirs = {".git", "__pycache__", ".agents", ".codex", ".claude"}
        for fp in sorted(HARNBAY_REPO_ROOT.rglob("*")):
            rel = fp.relative_to(HARNBAY_REPO_ROOT)
            if (
                not fp.is_file()
                or bool(ignored_local_dirs & set(rel.parts))
                or fp.suffix == ".pyc"
                or fp.name in (".DS_Store", ".harnbay.toml")
            ):
                continue
            text = fp.read_text(encoding="utf-8")
            rel = fp.relative_to(HARNBAY_REPO_ROOT)
            check_author = rel.as_posix() not in metadata_files
            for lineno, line in enumerate(text.splitlines(), start=1):
                if cyrillic_re.search(line):
                    offenders.append(f"{rel}:{lineno}: Cyrillic text: {line.strip()}")
                low = line.lower()
                for tok in forbidden_everywhere:
                    if tok in low:
                        offenders.append(f"{rel}:{lineno}: Forbidden token {tok!r}: {line.strip()}")
                if check_author:
                    for tok in forbidden_in_code:
                        if tok in low:
                            offenders.append(f"{rel}:{lineno}: Author token in code {tok!r}: {line.strip()}")
        self.assertEqual(offenders, [], "Purity violations in harnbay repo:\n" + "\n".join(offenders))

        # Verify `hb --version` works cleanly for Homebrew `test do`
        proc = subprocess.run(
            ["python3", "-B", str(HARNBAY_REPO_ROOT / "bin/hb"), "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "harnbay 0.3.1")

    def test_init_lazy_on_demand_cloning_symlink_register_and_local_catalog_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            remotes = root / "remotes"
            mp_used_url = _create_marketplace_git_repo(remotes / "mp-used", "mp-used", "alpha-tool", "alpha-skill")
            mp_unused_url = _create_marketplace_git_repo(remotes / "mp-unused", "mp-unused", "beta-tool", "beta-skill")

            # Build a portable registry git repo with catalog.toml, catalog.index.json, ./rules, and profiles/
            reg_origin = remotes / "my-registry"
            (reg_origin / "rules").mkdir(parents=True)
            (reg_origin / "rules/base.md").write_text("# Base Rules\nStay deterministic.\n", encoding="utf-8")
            (reg_origin / "rules/git-hygiene.md").write_text("# Git Hygiene\nClean history.\n", encoding="utf-8")
            (reg_origin / "adapters").mkdir()
            (reg_origin / "adapters/bridge.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (reg_origin / "adapters/bridge.sh").chmod(0o755)
            (reg_origin / "profiles").mkdir()
            (reg_origin / "profiles/workstation.harnbay.toml").write_text(
                "[plugins]\nalpha-tool = true\n\n[rules]\ngit-hygiene = true\n",
                encoding="utf-8",
            )

            (reg_origin / "catalog.toml").write_text(
                f"""
[settings]
clients = ["agy", "codex"]

[sources.rules]
path      = "./rules"
base_file = "base.md"
ordered   = ["git-hygiene.md"]

[sources.marketplaces]
mp-used   = {{ git = "{mp_used_url}" }}
mp-unused = {{ git = "{mp_unused_url}" }}

[runners.bridge]
command = "./adapters/bridge.sh"
args    = ["{{service}}"]
""",
                encoding="utf-8",
            )
            (reg_origin / "catalog.index.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "marketplaces": {
                            "mp-used": {
                                "plugins": [
                                    {
                                        "name": "alpha-tool",
                                        "version": "1.2.0",
                                        "description": "Plugin alpha-tool from mp-used",
                                        "author": "",
                                        "skills": ["alpha-skill"],
                                        "mcp_servers": [],
                                        "has_hooks": False,
                                    }
                                ]
                            },
                            "mp-unused": {
                                "plugins": [
                                    {
                                        "name": "beta-tool",
                                        "version": "1.2.0",
                                        "description": "Plugin beta-tool from mp-unused",
                                        "author": "",
                                        "skills": ["beta-skill"],
                                        "mcp_servers": [],
                                        "has_hooks": False,
                                    }
                                ]
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            _init_git_repo_from_dir(reg_origin)

            # Fresh machine home directory!
            fresh_home = root / "fresh-home"
            proj = fresh_home / "projects/demo-app"
            proj.mkdir(parents=True)
            (proj / ".git").mkdir()

            def run_hb(*args: str) -> tuple[int, str, str]:
                out, err = io.StringIO(), io.StringIO()
                rc = run_cli(["--home", str(fresh_home), *args], out_stream=out, err_stream=err)
                return rc, out.getvalue(), err.getvalue()

            # 1. Bootstrap fresh machine with `hb init --registry <git-url>`
            rc, init_out, init_err = run_hb("init", "--registry", reg_origin.as_uri(), "--json")
            self.assertEqual(rc, 0, init_err)
            init_data = json.loads(init_out)
            self.assertTrue(init_data["ok"])
            self.assertEqual(init_data["profile"], "workstation")
            self.assertEqual(init_data["fetched_sources"], ["mp-used"])

            # Verify ONLY `mp-used` was cloned; `mp-unused` was NOT cloned!
            repos_cache = fresh_home / ".harnbay/cache/repos"
            self.assertTrue((repos_cache / "mp-used").is_dir())
            self.assertFalse((repos_cache / "mp-unused").exists(), "Unused marketplace must NOT be cloned during init!")
            self.assertTrue((fresh_home / ".harnbay/catalog.toml").is_symlink())
            self.assertTrue((fresh_home / ".config/ai/personal.env").is_file())
            self.assertIn(".harnbay.toml", (fresh_home / ".config/git/ignore").read_text(encoding="utf-8"))

            # Verify Codex global config does NOT emit nonexistent `[marketplaces.mp-unused]` while unfetched
            codex_global = tomllib.loads((fresh_home / ".codex/config.toml").read_text(encoding="utf-8"))
            self.assertIn("mp-used", codex_global["marketplaces"])
            self.assertNotIn("mp-unused", codex_global["marketplaces"])

            # 2. Verify `hb list` and `TuiModel` still show unfetched `beta-tool` and `beta-skill` offline via index!
            rc_l, list_out, _ = run_hb("-C", str(proj), "list", "plugins", "--json")
            self.assertEqual(rc_l, 0)
            plugin_keys = [it["key"] for it in json.loads(list_out)["items"]]
            self.assertEqual(plugin_keys, ["alpha-tool", "beta-tool"])

            cat = load_catalog(fresh_home / ".harnbay/catalog.toml", home_dir=fresh_home)
            store = Store(cat)
            hist = HistoryManager(fresh_home)
            tui = TuiModel(cat, proj, ("agy", "codex"), store, hist)

            # Previewing unfetched skill in TUI must NOT raise FileNotFoundError
            tui.switch_section(2, absolute=True)  # skills
            tui.search_query = "beta-skill"
            src_p, prev_lines = tui.current_source_and_preview()
            self.assertIsNone(src_p)
            self.assertIn("not fetched yet", "\n".join(prev_lines))

            # 3. Enable `beta-tool` in TUI and press Apply (`save_and_apply()`) -> clones `mp-unused` on demand!
            tui.switch_section(1, absolute=True)  # plugins
            tui.search_query = "beta-tool"
            tui.toggle_current()
            tui.save_and_apply()

            self.assertTrue((repos_cache / "mp-unused").is_dir(), "Enabling beta-tool must clone mp-unused on demand!")
            self.assertTrue((fresh_home / ".harnbay/store/agy-plugins/beta-tool/plugin.json").is_file())
            codex_global_after = tomllib.loads((fresh_home / ".codex/config.toml").read_text(encoding="utf-8"))
            self.assertIn("mp-unused", codex_global_after["marketplaces"])
            proj_plugins = json.loads((proj / ".agents/plugins.json").read_text(encoding="utf-8"))
            self.assertEqual(proj_plugins["entries"][0]["include_only"], ["beta-tool"])

            # 4. Symlink-safe `hb register`: `~/.harnbay/catalog.toml` stays a symlink and writes into registry
            rc_reg, _, reg_err = run_hb("register", "docs-api", "--url", "https://docs.example.com/mcp")
            self.assertEqual(rc_reg, 0, reg_err)
            self.assertTrue((fresh_home / ".harnbay/catalog.toml").is_symlink())
            self.assertIn("[mcp.docs-api]", (fresh_home / ".harnbay/registry/catalog.toml").read_text(encoding="utf-8"))

            # 5. Machine-only `catalog.local.toml` merges cleanly without modifying registry `catalog.toml`
            (fresh_home / ".harnbay/catalog.local.toml").write_text(
                '[mcp.local-only]\nurl = "https://local.example.com/mcp"\n',
                encoding="utf-8",
            )
            cat_merged = load_catalog(fresh_home / ".harnbay/catalog.toml", home_dir=fresh_home)
            self.assertIn("local-only", cat_merged.mcp)
            self.assertNotIn("local-only", (fresh_home / ".harnbay/registry/catalog.toml").read_text(encoding="utf-8"))

            # 6. `hb doctor` reports healthy
            rc_doc, doc_out, _ = run_hb("-C", str(proj), "doctor", "--json")
            self.assertEqual(rc_doc, 0)
            self.assertTrue(json.loads(doc_out)["ok"])

    def test_local_by_default_init_github_shorthand_and_registry_switching(self) -> None:
        # GitHub slug resolution (SSH default + HTTPS flag)
        self.assertEqual(resolve_github_url("octocat/my-registry"), "git@github.com:octocat/my-registry.git")
        self.assertEqual(
            resolve_github_url("github:octocat/my-registry", https=True),
            "https://github.com/octocat/my-registry.git",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()

            def run_hb(*args: str) -> tuple[int, str, str]:
                out, err = io.StringIO(), io.StringIO()
                rc = run_cli(["--home", str(home), *args], out_stream=out, err_stream=err)
                return rc, out.getvalue(), err.getvalue()

            # 1. `hb init` with NO arguments defaults to local registry!
            rc, out, err = run_hb("init", "--json")
            self.assertEqual(rc, 0, err)
            init_info = json.loads(out)
            self.assertEqual(init_info["mode"], "local")
            self.assertTrue(init_info["created_local_registry"])
            self.assertTrue((home / ".harnbay/registry/catalog.toml").is_file())
            self.assertTrue((home / ".harnbay.toml").is_file())

            # `hb registry` status shows local mode
            rc_s, st_out, _ = run_hb("registry", "--json")
            self.assertEqual(rc_s, 0)
            st_data = json.loads(st_out)
            self.assertEqual(st_data["mode"], "local")
            self.assertIsNone(st_data["git_remote"])

            # Registering an MCP works immediately in default local mode
            rc_r, _, err_r = run_hb("register", "local-docs", "--url", "https://docs.example.com/mcp")
            self.assertEqual(rc_r, 0, err_r)

            # 2. Switch to a custom local directory (`hb registry use ~/my-local-reg`)
            custom_local = home / "my-local-reg"
            rc_u1, u1_out, err_u1 = run_hb("registry", "use", str(custom_local), "--json")
            self.assertEqual(rc_u1, 0, err_u1)
            self.assertEqual(json.loads(u1_out)["mode"], "local")
            self.assertEqual((home / ".harnbay/catalog.toml").resolve(), (custom_local / "catalog.toml").resolve())

            # 3. Create a remote git registry, switch to it (`--force` needed because ~/.harnbay/registry had local starter),
            # then push an upstream change and test `hb registry pull`!
            remote_reg = root / "remote-reg"
            remote_reg.mkdir()
            (remote_reg / "catalog.toml").write_text(
                '[settings]\nclients = ["agy", "codex"]\n\n[mcp.remote-one]\nurl = "https://one.example.com/mcp"\n',
                encoding="utf-8",
            )
            _init_git_repo_from_dir(remote_reg)

            # Without --force, refuses to overwrite pre-existing local ~/.harnbay/registry
            rc_fail, _, _ = run_hb("registry", "use", remote_reg.as_uri(), "--json")
            self.assertEqual(rc_fail, 1)

            # With --force, clones remote registry into ~/.harnbay/registry
            rc_u2, u2_out, err_u2 = run_hb("registry", "use", remote_reg.as_uri(), "--force", "--json")
            self.assertEqual(rc_u2, 0, err_u2)
            self.assertEqual(json.loads(u2_out)["mode"], "git")

            # Push a new MCP to remote_reg and run `hb registry pull`
            (remote_reg / "catalog.toml").write_text(
                '[settings]\nclients = ["agy", "codex"]\n\n'
                '[mcp.remote-one]\nurl = "https://one.example.com/mcp"\n\n'
                '[mcp.remote-two]\nurl = "https://two.example.com/mcp"\n',
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(remote_reg), "add", "catalog.toml"], check=True)
            subprocess.run(["git", "-C", str(remote_reg), "commit", "-q", "-m", "add remote-two"], check=True)

            rc_pull, _, err_pull = run_hb("registry", "pull", "--json")
            self.assertEqual(rc_pull, 0, err_pull)
            cat_after_pull = load_catalog(home / ".harnbay/catalog.toml", home_dir=home)
            self.assertIn("remote-two", cat_after_pull.mcp)

            # 4. Switch back to local folder `custom_local` without losing anything
            rc_back, back_out, err_back = run_hb("registry", "use", str(custom_local), "--json")
            self.assertEqual(rc_back, 0, err_back)
            self.assertEqual(json.loads(back_out)["mode"], "local")


if __name__ == "__main__":
    unittest.main()
