from __future__ import annotations

import json
from pathlib import Path


def make_fixture_home(root: Path) -> Path:
    home = (root / "home").resolve()
    home.mkdir()

    # Rules
    rules_dir = home / "dotfiles/ai/rules"
    rules_dir.mkdir(parents=True)
    (home / "dotfiles/ai/CLAUDE.md").write_text(
        "# Base\nFollow concise engineering standards.\n\n## Rules Directory\n- legacy\n",
        encoding="utf-8",
    )
    (rules_dir / "terminal.md").write_text("# Terminal\nInspect panes first.\n", encoding="utf-8")
    (rules_dir / "ruby-style.md").write_text(
        '---\npaths: ["**/*.rb"]\n---\n# Ruby Style\nAdd YARD docs.\n',
        encoding="utf-8",
    )
    (rules_dir / "remote-bridge.md").write_text("# Remote Bridge\nSSH tunnel active.\n", encoding="utf-8")
    (rules_dir / "ticket-attribution.md").write_text("# Ticket Attribution\nInclude author header.\n", encoding="utf-8")

    # Runner scripts
    bin_dir = home / "bin"
    bin_dir.mkdir()
    for fn in ("remote-mcp.sh", "index-hook.sh"):
        p = bin_dir / fn
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)

    # Marketplace 1: acme-tools (acme-suite, acme-triage, tracker-toolkit, github-corp)
    mp1 = home / "mps/acme-tools"
    (mp1 / ".claude-plugin").mkdir(parents=True)
    (mp1 / ".claude-plugin/marketplace.json").write_text(
        json.dumps(
            {
                "name": "acme-tools",
                "plugins": [
                    {"name": "acme-suite", "source": "./plugins/acme-suite"},
                    {"name": "acme-triage", "source": "./plugins/acme-triage"},
                    {"name": "tracker-toolkit", "source": "./plugins/tracker-toolkit"},
                    {"name": "github-corp", "source": "./plugins/github-corp"},
                ],
            }
        ),
        encoding="utf-8",
    )

    for pname, sks, mcps in (
        ("acme-suite", ("acme-tickets", "time-sheet"), {}),
        ("acme-triage", ("incident-investigation",), {}),
        ("tracker-toolkit", (), {"tracker": {"command": "ssh", "args": ["remote-box"]}}),
        ("github-corp", (), {"github": {"command": "ssh", "args": ["remote-box"]}}),
    ):
        pdir = mp1 / "plugins" / pname
        (pdir / ".claude-plugin").mkdir(parents=True)
        (pdir / ".claude-plugin/plugin.json").write_text(
            json.dumps({"name": pname, "version": "1.0.0"}),
            encoding="utf-8",
        )
        for sk in sks:
            sdir = pdir / "skills" / sk
            sdir.mkdir(parents=True)
            allowed = (
                "mcp__plugin_tracker-toolkit_tracker__*, Bash"
                if sk == "incident-investigation"
                else "Bash"
            )
            (sdir / "SKILL.md").write_text(
                f"---\nname: {sk}\ndescription: test skill\nallowed-tools: {allowed}\n---\n# {sk}\n",
                encoding="utf-8",
            )
        if mcps:
            (pdir / ".mcp.json").write_text(json.dumps({"mcpServers": mcps}), encoding="utf-8")

    # Marketplace 2 & 3: duplicate `code-review` across two marketplaces + escaping skill
    for mp_name, escapes in (("community-mp", False), ("official-mp", True)):
        mp = home / "mps" / mp_name
        (mp / ".claude-plugin").mkdir(parents=True)
        (mp / ".claude-plugin/marketplace.json").write_text(
            json.dumps({"name": mp_name, "plugins": [{"name": "code-review", "source": "./plugins/code-review"}]}),
            encoding="utf-8",
        )
        pdir = mp / "plugins/code-review"
        (pdir / ".claude-plugin").mkdir(parents=True)
        (pdir / ".claude-plugin/plugin.json").write_text(
            json.dumps({"name": "code-review", "version": "0.1.0"}),
            encoding="utf-8",
        )
        for sk in ("code-review", "extra-review"):
            sdir = pdir / "skills" / sk
            sdir.mkdir(parents=True)
            body = "See ../../references/foo.md" if (escapes and sk == "code-review") else "Self-contained."
            (sdir / "SKILL.md").write_text(f"---\nname: {sk}\ndescription: d\n---\n{body}\n", encoding="utf-8")

    hb_dir = home / ".harnbay"
    hb_dir.mkdir()
    (hb_dir / "catalog.toml").write_text(
        """
[settings]
clients = ["agy", "codex"]

[sources.rules]
base_file = "~/dotfiles/ai/CLAUDE.md"
ordered   = ["~/dotfiles/ai/rules/terminal.md", "~/dotfiles/ai/rules/ruby-style.md"]
extra     = ["~/dotfiles/ai/rules/ticket-attribution.md", "~/dotfiles/ai/rules/remote-bridge.md"]

[sources.marketplaces]
acme-tools   = { path = "~/mps/acme-tools", tags = ["corp"] }
community-mp = { path = "~/mps/community-mp" }
official-mp  = { path = "~/mps/official-mp" }

[runners.remote-box]
tags      = ["corp", "ssh"]
auto_rule = "remote-bridge"
command   = "~/bin/remote-mcp.sh"
args      = ["{service}"]

[mcp.notebook-cloud]
url  = "https://notebook.example.com/mcp"
tags = ["personal", "cloud-ai"]

[mcp.tracker]
runner  = "remote-box"
service = "tracker"

[mcp.github.variants.corp]
runner  = "remote-box"
service = "github"

[mcp.github.variants.personal]
command = "github-mcp-server"
args    = ["stdio"]
env     = ["GITHUB_PERSONAL_TOKEN"]

[mcp.browser-devtools.variants.corp]
runner  = "remote-box"
service = "browser-devtools"

[mcp.browser-devtools.variants.local]
command = "npx"
args    = ["-y", "chrome-devtools-mcp"]
tags    = ["personal"]

[policy]
exclusive_tags = ["corp", "personal"]
conflicts      = [["nda", "cloud-ai"]]
warn_over      = { ssh = 2 }

[compat]
plugin_mcp_variants = { github-corp = { github = "corp" } }

[deps."plugins.acme-triage"]
requires   = ["mcp.tracker"]
recommends = ["rules.ticket-attribution"]

[deps."skills.acme-suite:time-sheet"]
requires = ["mcp.tracker", "mcp.github"]
""",
        encoding="utf-8",
    )
    return home
