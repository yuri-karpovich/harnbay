# harnbay (`hb`)

**Per-directory MCP, plugin, skill, and rule manager for AI coding agents.**  
Think `direnv` + `.editorconfig` for **Claude Code**, **OpenAI Codex**, and **Google Antigravity** — zero external dependencies (Python 3.11+ standard library).

---

## Why `harnbay`?

Using more than one AI coding tool across dozens of repositories quickly runs into four problems:

1. **Global bloat & context noise.** Enabling 20+ MCP servers and 40+ skills globally slows down agent startup, burns context window tokens on irrelevant tool schemas, and distracts the model.
2. **Client config fragmentation.** Claude Code, Codex, and Antigravity each expect different JSON/TOML files, plugin manifests, rule locations, and skill symlink directories. Updating them per repository by hand does not scale.
3. **Same tool name, different backend.** Your skills and instructions refer to `github`, `postgres`, or `chrome-devtools` — yet an open-source repo needs your personal GitHub token and local Postgres, while a client monorepo needs a corporate account or an SSH bridge.
4. **Boundary & secret leaks.** Exporting a single `.env` file to every MCP process exposes unrelated API keys, and nothing prevents accidentally mixing NDA/corporate tools with personal cloud tools in the same folder.

`harnbay` solves all four with **one trusted catalog** and **tiny cascading `.harnbay.toml` files** along your directory tree.

---

## How It Works in 30 Seconds

`harnbay` separates **mechanism** (*what exists and how it launches*) from **policy** (*where it is active*):

1. **Registry (`~/.harnbay/catalog.toml`)** — your catalog of MCP servers (including `@variants`), plugin marketplaces, rules, dependencies, and tag guardrails. Works **locally by default**, and can optionally live in a private GitHub repository to sync multiple machines.
2. **Cascading `.harnbay.toml` layers** — placed at `~`, folder groups (`~/projects/work`, `~/projects/oss`), or individual repositories. Child folders inherit parent settings and override only what differs using `true`, `false`, or `"@variant"`.
3. **Drivers + Safe Reconciler (`hb` / `hb up`)** — compiles the resolved profile into native configs for each AI client, isolates secrets per MCP server, protects manual edits via SHA-256 ownership tracking, and records reversible history snapshots (`hb undo`).

```text
~/.harnbay.toml                      # Global base: context7, code-review, git rules
 ├── ~/projects/oss/.harnbay.toml    # github = "@personal", notebook-lm = true
 │    └── ~/projects/oss/my-cli/     # inherits oss + global automatically
 └── ~/projects/acme/.harnbay.toml   # github = "@acme", tracker = true, ruby-style = true
      └── ~/projects/acme/billing/
           └── .harnbay.toml         # postgres = "@acme-staging"
```

What `.harnbay.toml` looks like in practice:

```toml
# ~/projects/acme/.harnbay.toml
[plugins]
issue-tracker = true

[mcp]
github   = "@acme"
postgres = "@acme"

[rules]
ruby-style        = true
production-safety = true
```

No shell commands or secrets are allowed inside project `.harnbay.toml` files — executable commands live exclusively in your trusted `catalog.toml`.

---

## What It Looks Like

### Interactive Terminal UI (`hb`)

Run `hb` in any folder to open the interactive TUI — toggle plugins, individual skills, MCP `@variants`, and rules, see unapplied draft edits highlighted in Amber/Yellow before pressing `[p] Apply`, switch across parent/child `.harnbay.toml` layers (`[` / `]`), promote or push down settings (`m`), and read syntax-highlighted `SKILL.md` / rule / TOML previews side-by-side:

```text
 LAYERS  [ 1: GLOBAL (~) ] ──▶ [ 2: GROUP (acme) ] ──▶  ● 3: PROJECT (billing) *   [[/]] layer · [g] Studio
 PROJECT MODE: PROJECT (billing) · File: ~/projects/acme/billing/.harnbay.toml · ★ 1 unapplied ([p] Apply)
────────────────────────────────────────────────────────────────────────────────────────────────────────
 Jump: [1] Plugins  [2] MCP  [3] Rules  ·  [#] Tags  [a] All MP  [z] Fold  [Tab] Split       Filter:All
────────────────────────────────────────────────────────────────────────────────────────────────────────
  ▼ 1: Plugins (5 active)                       │ mcp.postgres  [ON (@acme-staging)]  (✎ native)  [★ UNAPPLIED]
    ▼ ● issue-tracker @team-plugins       acme  │ In PROJECT (billing): '@acme-staging'
      • ● triage-ticket                         │ registry: work · variants: @acme/@acme-staging/@local
    ▶ ● context7 @official                   ~  │ Origin: ~/projects/acme/billing/.harnbay.toml='@acme-staging'
    ▶ ● pr-review @team-plugins              ~  │ ── Preview (14 lines) · [^D/^U] scroll · [Tab] layout · [o] edit
 *▼ 2: Standalone MCP (2 active)                │ Variant @acme-staging:
    ▼ ● github (@acme)                    acme  │   Registry  : work
      • ● @acme                           acme  │   Transport : stdio (runner:devbox-ssh)
      • ○ @personal                             │   Command   : ~/.config/mcp/devbox-ssh.sh postgres-stg
 *  ▼ ● postgres (@acme-staging)      ● Here *  │   Tags      : #acme #ssh
```

Press `[g]` inside the TUI (or run `hb registry tui`) to switch to **Registry Studio** — browse plugins grouped by marketplace (including `Available in marketplace` plugins not yet added to your registry), add/remove marketplace plugins in your registry with `[i]`, and create or edit native rules, MCPs, `#tags`, and target drivers.

### Instant Project Topology (`hb status`)

Run `hb status` (or pipe `hb | cat` / `hb --json`) to inspect which layers contributed to the environment, whether client configs are in sync, and where every active MCP server routes:

```text
$ hb status
PROJECT : ~/projects/acme/billing
BASE    : ~/.harnbay.toml (4 plugins, 2 mcp, 3 rules hidden · `hb status --all` to expand)
SYNC    : ✓ agy   ✓ codex (trusted)

LAYER CASCADE & BINDINGS (overrides above ~/.harnbay.toml)
  ~/.harnbay.toml  (base layer hidden)
     └─ ~/projects/acme/.harnbay.toml
         │ + plugins: issue-tracker
         │ + mcp    : github ──▶ @acme
         │ + rules  : production-safety, ruby-style
        └─ ./.harnbay.toml
            │ + mcp    : postgres ──▶ @acme-staging

SESSION TOPOLOGY & ROUTES (4 MCP: 1 local · 3 runner:devbox-ssh)
  ┌───────────────────────────┐         ┌────────────────────────────────────────────────┐
  │ Local Workspace           │         │ Target [local] (1 MCP)                         │
  │  • Skills : 12 (+4 proj)  │         │  • context7                                    │
  │  • Rules  : 5 (+2 proj)   │ ══════▶ └────────────────────────────────────────────────┘
  │  • Hooks  : plan-review   │         ┌────────────────────────────────────────────────┐
  └───────────────────────────┘         │ Target [runner:devbox-ssh] (3 MCP)             │
                                        │  • github@acme, issue-tracker,                 │
                                        │  • postgres@acme-staging                       │
                                        └────────────────────────────────────────────────┘
```

---

## Features

- **Cascading `.harnbay.toml` layers** — configure once for an entire folder of 50 microservices (`~/projects/acme/.harnbay.toml`), override single keys in special repos, or reset inheritance with `inherit = false`.
- **`@variant` polymorphism for MCPs and Rules** — bind `mcp.github = "@work"` and `rules.git = "@work"` in one directory and `@personal` in another. Prompts, skills, and relative rule links (`./git.md`) keep referencing the same canonical name everywhere.
- **Canonical rule overlays & `@./...` imports** — links active rules under canonical `<rule>.md` filenames inside `.claude/rules/` and `.agents/rules/` (preserving Claude Code `paths:` frontmatter and `./references/...` links without custom syntax), while expanding standard `@./path.md` imports for single-file clients like Codex.
- **Composable multi-registry layering (`registries.toml`)** — layer multiple independent catalogs (e.g. `core` priority 10, `work` priority 20, `personal` priority 30) via `hb registry add`. Registries add `@variants` to shared MCPs/rules without clobbering each other, higher priority wins on exact collisions, and work laptops never need to clone personal registries.
- **Multi-client drivers with per-skill target routing** — compiles one profile into native files for **Antigravity (`agy`)**, **OpenAI Codex (`codex`)**, and **Claude Code (`claude`)** simultaneously, including partial plugin decomposition and per-skill client filtering (`[compat.skill_targets]` / `hb registry targets`, e.g. loading an `"ask-codex"` skill only in `agy` and `claude`, never inside `codex` itself).
- **Interactive multi-color TUI (`hb` & `hb registry tui`)** — running `hb` opens a streamlined hierarchical tree (`Plugins -> Skills & bundled MCPs`, `Standalone MCP -> @variants`, `Rules -> @variants`) with color-coded `@marketplace` origin badges, Amber/Yellow highlighting for unapplied pending changes, adaptive Split/Stacked layouts (`Tab`), syntax-highlighted Markdown/JSON/TOML previews, layout-agnostic hotkeys (shortcuts work seamlessly even in non-Latin keyboard layouts), `$VISUAL`/`$EDITOR` integration (`o` jumping to `+<line>` with post-save TOML validation), and **Registry Studio** (`g`) for browsing all marketplace plugins (`[i]` to add/remove in registry) and authoring native rules & MCPs while keeping external marketplace files strictly read-only.
- **Strict per-MCP secret isolation** — generates `0700` wrapper launchers in `~/.harnbay/store/launchers/` that export *only* the exact environment variables declared by that specific MCP server (with optional `env_map` renaming), rather than dumping your entire secrets file into every subprocess.
- **Declarative tag policies & dependencies** — prevent incompatible tool combinations (`exclusive_tags = ["corp", "personal"]`, `conflicts = [["nda", "cloud-ai"]]`, `tag_paths` directory allow/deny globs) and declare `[deps]` (`requires` / `recommends`) with interactive auto-installation.
- **Local-first + GitHub portable registries** — works locally out of the box (`hb init`), or syncs your catalog across laptops via a private GitHub repo (`hb init --github <owner>/<repo>`).
- **Lazy on-demand marketplace cloning** — `catalog.index.json` lets `hb`, `hb list`, and `hb status` browse every plugin and skill offline immediately; `hb` runs `git clone --depth 1` **only** for marketplaces that have at least one enabled item on the current machine.
- **Safe reconciler & undo history** — tracks SHA-256 checksums of managed keys/blocks, refuses to clobber manual edits or Git-tracked files, never auto-grants Codex folder trust, and stores atomic `before/after` snapshots in `~/.harnbay/history/` for one-command `hb undo` / `hb restore`.

---

## Requirements

- **macOS** or **Linux**
- **Python 3.11+** (standard library only — zero `pip` packages required)
- **Git** (optional; used for Git-backed marketplaces, GitHub registries, and Git-tracked file protection)

---

## Installation

### Homebrew (macOS / Linux)

```bash
brew install yuri-karpovich/tap/harnbay
```

### From Source (zero build step)

```bash
git clone https://github.com/yuri-karpovich/harnbay.git ~/.local/share/harnbay
mkdir -p ~/.local/bin
ln -sf ~/.local/share/harnbay/bin/hb ~/.local/bin/hb
```

Ensure `~/.local/bin` is on your `PATH`, then verify with `hb --help`.

---

## Quick Start

### 1. Initialize (Local by Default)

```bash
hb init
```

This creates:
- `~/.harnbay/registry/catalog.toml` (symlinked at `~/.harnbay/catalog.toml`)
- `~/.harnbay.toml` (your global base layer)
- `~/.config/ai/personal.env` (`chmod 600`, for API tokens)
- Global `~/.config/git/ignore` entries so `.harnbay.toml` and generated `.agents/*` / `.codex/*` files never pollute `git status` in your repositories.

### 2. Register an MCP Server (or Add a Plugin Marketplace)

```bash
# Register a standalone stdio MCP server requiring BRAVE_API_KEY from personal.env
hb register brave-search \
  --command npx \
  --arg=-y \
  --arg=@modelcontextprotocol/server-brave-search \
  --env BRAVE_API_KEY

# Register two @variants under the same `github` tool name
hb register github --variant personal \
  --command github-mcp-server --arg stdio \
  --env GITHUB_PERSONAL_ACCESS_TOKEN

hb register github --variant work \
  --command ~/.config/mcp/work-ssh.sh --arg github \
  --tag work
```

### 3. Enable Tools Per Folder and Apply

```bash
cd ~/projects/my-app

# Launch the interactive TUI (toggle items with Space, press p to Save & Apply)...
hb

# ...or configure scriptably via CLI:
hb set mcp.github=@personal mcp.brave-search=on
hb diff
hb up
```

### 4. Inspect Provenance Anytime

```bash
hb status       # ASCII layer cascade & MCP routing diagram
hb why github   # Show every layer that touched `mcp.github` + resolved command
hb show github  # Preview definition
hb undo         # Revert the last write operation in this folder
```

---

## Syncing Across Multiple Machines (Optional GitHub Registry)

By default `harnbay` uses a local registry on disk. When you want to share your catalog, custom rules, and starter profiles across machines (without pushing secrets):

1. Keep your registry folder (`catalog.toml`, `catalog.index.json`, `rules/`, `profiles/`) in a private GitHub repository.
2. On a new machine, bootstrap directly from GitHub:

```bash
hb init --github <your-github-user>/harnbay-registry --profile laptop
```

`hb init` clones your lightweight registry, applies the `laptop` starter profile to `~/.harnbay.toml`, and shallow-clones **only** the plugin marketplaces actually enabled in that profile.

Manage, switch, or compose multiple registries anytime (`~/.harnbay/registries.toml`):

```bash
hb registry                                   # Inspect active registries & priorities
hb registry add core --github <user>/hb-core --priority 10
hb registry add work --github <user>/hb-work --priority 20
hb registry add personal --github <user>/hb-personal --priority 30 --default
hb registry pull                              # Pull updates across all git-backed registries
hb registry use ~/dotfiles/harnbay-registry   # Or use a single local working directory
```

For machine-specific overrides that should never be committed to Git, place extra tables in `~/.harnbay/catalog.local.toml` — `harnbay` deep-merges them automatically on load.

---

## Client File Mapping

`harnbay` keeps the global baseline minimal and scopes project additions cleanly into each client's native discovery paths:

| Client | Global Base (`hb build`) | Per-Project (`hb up`) |
|---|---|---|
| **Antigravity (`agy`)** | `~/.gemini/config/AGENTS.md`<br>`~/.gemini/config/mcp_config.json`<br>`~/.gemini/config/plugins/` *(base plugins only)*<br>`~/.gemini/config/skills/<skill>` *(managed copies)* | `.agents/harnbay/plugins/<plugin>` + `.agents/plugins.json` *(managed copies, workspace-relative entry)*<br>`.agents/harnbay/skills/<skill>` + `.agents/skills.json` *(managed copies)*<br>`.agents/mcp_config.json`<br>`.agents/rules/harnbay--<rule>.md` *(namespaced rule copies)*<br>`.agents/hooks.json` |
| **OpenAI Codex (`codex`)** | `~/.codex/AGENTS.md`<br>`~/.codex/config.toml` *(preserves user settings, models & trust)*<br>`~/.codex/plugins/cache/` | `.codex/config.toml` *(managed `# >>> harnbay` block)*<br>`.agents/skills/<skill>` *(shared symlinks)* |
| **Claude Code (`claude`)** | `~/.claude/CLAUDE.md`<br>`~/.claude/rules/<rule>.md` *(preserves `paths:` frontmatter)*<br>`~/.claude/settings.json` (`enabledPlugins`)<br>`~/.claude.json` *(global `mcpServers`, history-redacted)* | `.claude/settings.local.json` *(preserves `permissions`)*<br>`~/.claude.json` (`projects.<abs_path>.mcpServers`, history-redacted)<br>`.claude/skills/<skill>`<br>`.claude/rules/harnbay/<rule>.md` *(canonical overlay symlinks)* |

> [!NOTE]
> Antigravity only loads project customizations that physically live inside the project: absolute or `~/` paths in `.agents/plugins.json` / `.agents/skills.json` and symlinks pointing outside the workspace are rejected or silently ignored. harnbay therefore delivers AGY project plugins, skills and rules as **managed copies** (Codex and Claude Code keep symlinks). Rule copies are rendered in AGY's format: `trigger: always_on`, or `trigger: glob` + `globs` derived from Claude `paths:` (a rule without `trigger:` is never loaded by AGY), with `@./...` imports expanded. `hb build` refreshes them after the store changes. A copy edited by hand is never overwritten: `hb up` skips it with a warning, `hb status --json` reports it under `managed_copy_drift`, and it is adopted silently once its source contains the same edit (or replaced with `--force`). `hb doctor` statically checks `.agents/` for paths and symlinks AGY would ignore.

---

## `catalog.toml` Example

`catalog.toml` accepts standard Claude Code / Codex plugin marketplaces (local paths or Git URLs), markdown rule files, parameterized runners (e.g. SSH bridges), multi-variant MCP definitions, dependencies, and tag policies:

```toml
[settings]
personal_env  = "~/.config/ai/personal.env"
project_roots = ["~/projects"]
clients       = ["agy", "codex"] # add "claude" to also generate Claude Code files

[rules.base]
path = "./rules/base.md"
base = true

[rules.code-style]
path = "./rules/code-style.md"

[rules.ruby-style]
path = "./rules/ruby-style.md"

[rules.git.variants.work]
path = "./rules/git-work.md"
tags = ["work"]

[rules.git.variants.personal]
path = "./rules/git-personal.md"
tags = ["personal"]

[sources.marketplaces]
team-plugins = { git = "git@github.com:acme/claude-plugins.git", tags = ["work"] }
revdiff      = { git = "https://github.com/umputun/revdiff.git" }
official     = { git = "https://github.com/anthropics/claude-plugins-official.git", include = ["context7"] }

[runners.devbox]
tags      = ["work", "ssh"]
auto_rule = "remote-bridge"          # auto-enables rules.remote-bridge when any devbox MCP is active
command   = "./adapters/devbox-mcp.sh"
args      = ["{service}"]

[mcp.notebook-lm]
url  = "https://notebook.example.com/mcp"
tags = ["personal", "cloud-ai"]

[mcp.github.variants.work]
runner  = "devbox"
service = "github"

[mcp.github.variants.personal]
command = "github-mcp-server"
args    = ["stdio"]
env_map = { GITHUB_PERSONAL_ACCESS_TOKEN = "GITHUB_PERSONAL_TOKEN" }

[policy]
exclusive_tags = ["work", "personal"]
conflicts      = [["nda", "cloud-ai"]]
warn_over      = { ssh = 10 }

[policy.tag_paths]
work     = ["~/projects/acme/**"]
personal = ["~/projects/oss/**", "~/projects/personal/**"]

[deps."plugins.pr-review"]
recommends = ["mcp.github"]
```

---

## CLI Reference

| Command | Description |
|---|---|
| `hb` / `hb tui` | Launch interactive hierarchical Project TUI (`g` switches to Registry Studio; falls back to `hb status` when piped or with `--json`) |
| `hb status [--all]` | Render ASCII layer inheritance tree, sync status, and MCP routing diagram |
| `hb registry tui [<reg>]` | Launch interactive Registry Studio (`✎` native editable vs `◈` marketplace read-only) |
| `hb registry tree [<reg>] [--all-plugins]` | Print hierarchical registry tree of plugins, skills, MCPs, rules, and configs |
| `hb registry include <mp> <+pl\|~pl\|all>` | Add or remove marketplace plugins in a registry's `catalog.toml` (alias: `pick`) |
| `hb registry new-rule <name>[@var] [--registry R]` | Create a native Markdown rule (or `@variant`) in a registry |
| `hb registry tag <item> <tags> [--registry R]` | Set `#tags` on a native rule/MCP or override `[tags.*]` on a plugin/skill |
| `hb registry targets <item> <drivers\|all> [--registry R]` | Restrict a skill or plugin to specific client drivers (`agy`, `codex`, `claude`) |
| `hb registry mv <item> --to <reg>` | Move a native rule (with its `.md` file) or MCP definition to another registry |
| `hb registry rm <item> [--clean-refs]` | Safely delete a native rule or MCP after checking `.harnbay.toml` references |
| `hb list [mcp\|plugins\|skills\|rules] [--enabled\|--available] [--tag T]` | List catalog items and their effective state in the current folder |
| `hb why <key>` | Explain layer-by-layer provenance and resolved runtime command/URL |
| `hb show <key>` | Print `SKILL.md`, rule markdown, plugin manifest, or MCP definition |
| `hb open <key> [--path]` | Open item's source file in `$VISUAL` / `$EDITOR` |
| `hb set <sec>.<key>=<on\|off\|@variant\|inherit> ...` | Update keys in `./.harnbay.toml` while preserving comments |
| `hb mv <key> --to <dir> [--to <dir2>]` | Move a local key up to a parent layer or push down to child projects |
| `hb diff [--all]` | Show unified diff of pending client config changes without writing |
| `hb up [--all] [--with-deps] [--force]` | Lazily clone any newly enabled Git sources and reconcile client files |
| `hb build [--pull] [--force]` | Rebuild `~/.harnbay/store/`, secret launchers, `catalog.index.json`, and global base |
| `hb init [<path>] [--github <owner>/<repo>] [--profile <name>]` | Bootstrap `harnbay` (defaults to local registry if no remote is given) |
| `hb registry [status\|list\|add\|remove\|use\|pull]` | Inspect, layer multiple prioritized registries, switch source, or pull updates |
| `hb register <name> [--registry R] [--variant V] (--url U \| --command C \| --runner R)` | Append a new MCP server or `@variant` to a registry's `catalog.toml` |
| `hb index` | Refresh `catalog.index.json` metadata from fetched marketplaces |
| `hb history [--all]` / `hb undo` / `hb restore <id>` | Inspect or roll back atomic file write transactions |
| `hb history-prune --keep <N>` | Prune old snapshots from `~/.harnbay/history/` (never pruned automatically) |
| `hb doctor` | Audit sources, `personal.env` permissions & required keys, global gitignore, and clients |

Every non-TUI subcommand supports `-C <dir>` (run for another directory) and `--json` (structured output for scripts and AI agents).

---

## Packaging a Homebrew Tap

Because `harnbay` relies exclusively on the Python 3.11+ standard library, a Homebrew formula in your own tap (`homebrew-tap/Formula/harnbay.rb`) requires no `virtualenv` resource blocks:

```ruby
class Harnbay < Formula
  desc "Per-directory MCP, plugin, skill, and rule manager for AI coding agents"
  homepage "https://github.com/yuri-karpovich/harnbay"
  url "https://github.com/yuri-karpovich/harnbay/archive/refs/tags/v0.5.1.tar.gz"
  sha256 "<TARBALL_SHA256>"
  license "MIT"

  depends_on "python3"

  def install
    libexec.install "bin", "harnbay"
    (bin/"hb").write_env_script libexec/"bin/hb", PATH: "#{Formula["python3"].opt_bin}:$PATH"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/hb --version")
  end
end
```

---

## Development & Tests

```bash
python3 -B -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
