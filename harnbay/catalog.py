from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import (
    INDEX_FILENAME,
    LOCAL_CATALOG_FILENAME,
    STATE_DIR_NAME,
    VALID_CLIENTS,
    VALID_SECTIONS,
    ConfigError,
    DepRule,
    MarketplaceSource,
    McpEntry,
    McpVariantSpec,
    PluginSpec,
    PolicySpec,
    OwnershipConflictError,
    ResolvedProfile,
    RuleSpec,
    RunnerSpec,
    SkillSpec,
)

NAME_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_:.+-]*$")
TAG_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_+-]*$")
GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

SETTINGS_KEYS = {"personal_env", "repos_cache", "store_dir", "project_roots", "clients", "codex"}
CODEX_SETTINGS_KEYS = {"env_keys", "retired_env_keys", "project_doc_fallback_filenames"}
TOP_CATALOG_KEYS = {"settings", "sources", "runners", "mcp", "tags", "policy", "compat", "install", "deps", "skills"}
MCP_LEAF_KEYS = {"command", "args", "url", "runner", "service", "env", "env_map", "tags", "via"}


def expand_path(raw: str | Path, home_dir: Path, base_dir: Path | None = None) -> Path:
    s = str(raw)
    if s == "~":
        return home_dir.resolve()
    if s.startswith("~/"):
        return (home_dir / s[2:]).resolve()
    if base_dir is not None:
        if s == ".":
            return base_dir.resolve()
        if s.startswith("./"):
            return (base_dir / s[2:]).resolve()
    p = Path(s)
    if not p.is_absolute():
        if base_dir is not None:
            return (base_dir / p).resolve()
        raise ConfigError(f"Expected absolute or ~/ path, got {raw!r}.")
    return p.resolve() if p.exists() else (p.parent.resolve() / p.name if p.parent.exists() else p)


def expand_link_path(raw: str | Path, home_dir: Path) -> Path:
    """Expand `~/` without dereferencing the final symlink leaf itself."""
    s = str(raw)
    if s.startswith("~/"):
        raw_p = home_dir.resolve() / s[2:]
    else:
        raw_p = Path(s)
        if not raw_p.is_absolute():
            raise ConfigError(f"Expected absolute or ~/ path, got {raw!r}.")
    parent = raw_p.parent.resolve() if raw_p.parent.exists() else raw_p.parent
    return parent / raw_p.name


def validate_name(name: str, label: str = "identifier") -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ConfigError(f"Invalid {label}: {name!r}.")
    return name


def validate_tag(tag: str, context: str = "tag") -> str:
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise ConfigError(f"Invalid tag {tag!r} in {context}.")
    return tag


def merge_tags(*groups: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    for grp in groups:
        for t in grp:
            seen.add(validate_tag(t))
    return tuple(sorted(seen))


def expect_table(obj: dict[str, Any], key: str) -> dict[str, Any]:
    val = obj.get(key, {})
    if not isinstance(val, dict):
        raise ConfigError(f"Expected table [{key}].")
    return val


def expect_str_list(obj: dict[str, Any], key: str, default: list[str] | None = None) -> tuple[str, ...]:
    val = obj.get(key, [] if default is None else default)
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfigError(f"Key {key!r} must be a list of strings.")
    return tuple(val)


def expect_tags(obj: dict[str, Any], key: str = "tags", context: str = "catalog") -> tuple[str, ...]:
    raw_list = expect_str_list(obj, key)
    return merge_tags(tuple(validate_tag(t, context) for t in raw_list))


def reject_unknown_keys(data: dict[str, Any], allowed: set[str], section: str) -> None:
    extra = set(data.keys()) - allowed
    if extra:
        raise ConfigError(f"Unknown key {sorted(extra)[0]!r} in [{section}].")


def _deep_merge_tables(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_tables(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def parse_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def strip_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return {}, text.strip()
    norm = text.replace("\r\n", "\n")
    end = norm.find("\n---", 4)
    if end == -1:
        return {}, norm.strip()
    fm_text = norm[4:end]
    body = norm[end + 4 :].lstrip("\n").strip()

    meta: dict[str, Any] = {}
    cur_list_key: str | None = None
    for line in fm_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if cur_list_key and stripped.startswith("- "):
            meta[cur_list_key].append(stripped[2:].strip().strip('"').strip("'"))
            continue
        if not line.startswith((" ", "\t")) and ":" in stripped:
            cur_list_key = None
            k, rest = stripped.split(":", 1)
            k = k.strip()
            rest = rest.strip()
            if not rest:
                meta[k] = []
                cur_list_key = k
            elif rest.startswith("[") and rest.endswith("]"):
                items = [
                    x.strip().strip('"').strip("'")
                    for x in rest[1:-1].split(",")
                    if x.strip().strip('"').strip("'")
                ]
                meta[k] = items
            else:
                meta[k] = rest.strip('"').strip("'")
    return meta, body


def _extract_allowed_mcp_hints(raw_allowed: Any, known_plugin_names: set[str]) -> tuple[str, ...]:
    if isinstance(raw_allowed, str):
        tokens = [t.strip() for t in raw_allowed.split(",") if t.strip()]
    elif isinstance(raw_allowed, list):
        tokens = [str(t).strip() for t in raw_allowed if str(t).strip()]
    else:
        return ()

    hints: list[str] = []
    sorted_plugins = sorted(known_plugin_names, key=len, reverse=True)
    for tok in tokens:
        if not tok.startswith("mcp__"):
            continue
        rest = tok[5:]
        srv: str | None = None
        if rest.startswith("plugin_"):
            after_p = rest[7:]
            for pname in sorted_plugins:
                prefix = pname + "_"
                if after_p.startswith(prefix):
                    tail = after_p[len(prefix) :]
                    srv = tail.split("__", 1)[0]
                    break
            if srv is None and "__" in after_p:
                head = after_p.split("__", 1)[0]
                if "_" in head:
                    srv = head.rsplit("_", 1)[1]
        elif "__" in rest:
            srv = rest.split("__", 1)[0]
        if srv and srv not in hints:
            hints.append(srv)
    return tuple(hints)


def _skill_escapes_dir(skill_md_text: str) -> bool:
    if "../" not in skill_md_text:
        return False
    if "CLAUDE_PLUGIN_ROOT:-" in skill_md_text or "PLUGIN_ROOT:-" in skill_md_text:
        return False
    return True


def read_plugin_meta(plugin_name: str, src_dir: Path) -> dict[str, Any]:
    for rel in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "plugin.json"):
        cand = src_dir / rel
        if cand.is_file():
            data = json.loads(cand.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ConfigError(f"Invalid JSON manifest in {cand}.")
            author = data.get("author")
            if isinstance(author, dict):
                author = author.get("name", "")
            return {
                "name": str(data.get("name") or plugin_name),
                "version": str(data.get("version") or "local"),
                "description": str(data.get("description") or ""),
                "author": str(author or ""),
                "raw": data,
            }
    return {"name": plugin_name, "version": "local", "description": "", "author": "", "raw": {}}


def resolve_skills_dir(src_dir: Path, raw_meta: dict[str, Any]) -> Path | None:
    if (src_dir / "skills").is_dir():
        return (src_dir / "skills").resolve()
    decl = raw_meta.get("skills")
    if isinstance(decl, str):
        p = (src_dir / decl).resolve()
        if p.is_dir():
            return p
    elif isinstance(decl, list):
        for entry in decl:
            if isinstance(entry, str):
                p = (src_dir / entry).resolve()
                if p.is_dir():
                    return p
    if (src_dir / ".claude-plugin" / "skills").is_dir():
        return (src_dir / ".claude-plugin" / "skills").resolve()
    return None


def _validate_https_url(url: str, label: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "\\" in url
        or any(not c.isprintable() or c.isspace() for c in url)
    ):
        raise ConfigError(f"Invalid HTTPS URL for {label}: use clean https:// without credentials/query.")
    return url


def _parse_mcp_variant(
    server_name: str,
    variant_name: str,
    spec: dict[str, Any],
    runners: dict[str, RunnerSpec],
    home_dir: Path,
    registry_dir: Path,
    inherited_tags: tuple[str, ...] = (),
    origin_plugin: str | None = None,
) -> McpVariantSpec:
    reject_unknown_keys(spec, MCP_LEAF_KEYS, f"mcp.{server_name}.{variant_name}")
    has_url = "url" in spec
    has_cmd = "command" in spec
    has_runner = "runner" in spec
    if sum((has_url, has_cmd, has_runner)) != 1:
        raise ConfigError(
            f"MCP {server_name} ({variant_name}) must define exactly one of: 'command', 'url', or 'runner'."
        )

    env_keys = expect_str_list(spec, "env")
    raw_env_map = spec.get("env_map", {})
    if not isinstance(raw_env_map, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_env_map.items()
    ):
        raise ConfigError(f"env_map in mcp.{server_name} must map string -> string.")
    env_map = dict(raw_env_map)
    own_tags = expect_tags(spec, "tags", f"mcp.{server_name}.{variant_name}")

    if has_url:
        if set(spec.keys()) - {"url", "tags", "via"}:
            raise ConfigError(f"HTTP MCP {server_name} cannot specify stdio options.")
        url = _validate_https_url(str(spec["url"]), f"mcp.{server_name}")
        return McpVariantSpec(
            server_name=server_name,
            variant=variant_name,
            transport="http",
            url=url,
            tags=merge_tags(inherited_tags, own_tags),
            via_label=str(spec.get("via") or "https"),
            origin_plugin=origin_plugin,
        )

    if has_runner:
        runner_name = str(spec["runner"])
        if runner_name not in runners:
            raise ConfigError(f"Unknown runner {runner_name!r} in mcp.{server_name}.")
        runner = runners[runner_name]
        service = str(spec.get("service") or server_name)
        cmd_path = (
            str(expand_path(runner.command, home_dir, registry_dir))
            if runner.command.startswith(("~/", "/", "./"))
            else runner.command
        )
        rendered_args = tuple(a.replace("{service}", service) for a in runner.args)
        return McpVariantSpec(
            server_name=server_name,
            variant=variant_name,
            transport="stdio",
            command=cmd_path,
            args=rendered_args,
            runner=runner_name,
            service=service,
            env_keys=env_keys,
            env_map=env_map,
            tags=merge_tags(inherited_tags, runner.tags, own_tags),
            auto_rule=runner.auto_rule,
            via_label=str(spec.get("via") or f"runner:{runner_name}"),
            origin_plugin=origin_plugin,
        )

    raw_cmd = str(spec["command"]).strip()
    if not raw_cmd:
        raise ConfigError(f"Empty command in mcp.{server_name}.")
    cmd_str = (
        str(expand_path(raw_cmd, home_dir, registry_dir))
        if raw_cmd.startswith(("~/", "./"))
        else raw_cmd
    )
    args = tuple(
        str(expand_path(a, home_dir, registry_dir)) if a.startswith(("~/", "./")) else a
        for a in expect_str_list(spec, "args")
    )
    return McpVariantSpec(
        server_name=server_name,
        variant=variant_name,
        transport="stdio",
        command=cmd_str,
        args=args,
        env_keys=env_keys,
        env_map=env_map,
        tags=merge_tags(inherited_tags, own_tags),
        via_label=str(spec.get("via") or "local"),
        origin_plugin=origin_plugin,
    )


def resolve_github_url(spec: str, *, https: bool = False) -> str:
    s = spec.strip()
    if s.startswith("github:"):
        s = s[len("github:") :].strip()
    if s.endswith(".git") and "/" in s and not s.startswith(("git@", "https://", "http://", "ssh://", "file://", "/")):
        s = s[:-4]
    if GITHUB_SLUG_RE.fullmatch(s):
        return f"https://github.com/{s}.git" if https else f"git@github.com:{s}.git"
    if s.startswith(("git@github.com:", "https://github.com/", "ssh://git@github.com/")):
        return s
    raise ConfigError(
        f"Invalid GitHub repository {spec!r}; expected '<owner>/<repo>' (e.g. 'octocat/my-registry') or a github.com URL."
    )


def normalize_git_url(raw_url: str, *, https: bool = False) -> str:
    s = raw_url.strip()
    if s.startswith("github:"):
        return resolve_github_url(s, https=https)
    return s


def is_remote_git_spec(spec: str) -> bool:
    s = spec.strip()
    if s.startswith(("github:", "git@", "https://", "http://", "ssh://", "file://")):
        return True
    p = Path(s).expanduser()
    if s.endswith(".git") and not (p.is_dir() and (p / "catalog.toml").is_file()):
        return True
    return False


def git_remote_origin(repo_dir: Path) -> str | None:
    if not (repo_dir / ".git").exists():
        return None
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def git_is_dirty(repo_dir: Path) -> bool:
    if not (repo_dir / ".git").exists():
        return False
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return bool(res.stdout.strip())


def clone_or_pull_git_repo(git_url: str, dst_dir: Path, *, update: bool = False) -> bool:
    resolved_url = normalize_git_url(git_url)
    if not dst_dir.exists():
        dst_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--depth", "1", resolved_url, str(dst_dir)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return True
    if update and (dst_dir / ".git").exists():
        subprocess.run(
            ["git", "-C", str(dst_dir), "pull", "--ff-only"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return True
    return False


def sync_managed_git_registry(git_url: str, dst_dir: Path, *, force: bool = False) -> bool:
    resolved_url = normalize_git_url(git_url)
    if not dst_dir.exists():
        return clone_or_pull_git_repo(resolved_url, dst_dir, update=False)

    if (dst_dir / ".git").exists():
        cur_origin = git_remote_origin(dst_dir)
        if cur_origin == resolved_url:
            if git_is_dirty(dst_dir):
                if not force:
                    raise OwnershipConflictError(
                        f"Managed registry {dst_dir} has uncommitted local changes; commit/stash them or pass --force."
                    )
                shutil.rmtree(dst_dir)
                return clone_or_pull_git_repo(resolved_url, dst_dir, update=False)
            return clone_or_pull_git_repo(resolved_url, dst_dir, update=True)
        if not force:
            raise OwnershipConflictError(
                f"Managed registry {dst_dir} already tracks {cur_origin or 'another repo'}; pass --force to replace with {resolved_url}."
            )
        shutil.rmtree(dst_dir)
        return clone_or_pull_git_repo(resolved_url, dst_dir, update=False)

    if not force:
        raise OwnershipConflictError(
            f"Local registry directory already exists at {dst_dir}; pass --force to replace with {resolved_url}."
        )
    shutil.rmtree(dst_dir)
    return clone_or_pull_git_repo(resolved_url, dst_dir, update=False)


class Catalog:
    def __init__(
        self,
        *,
        catalog_path: Path,
        registry_dir: Path,
        index_path: Path,
        home_dir: Path,
        personal_env_path: Path,
        repos_cache: Path,
        store_dir: Path,
        project_roots: tuple[Path, ...],
        clients: tuple[str, ...],
        codex_env_keys: tuple[str, ...],
        codex_retired_env_keys: frozenset[str],
        codex_fallback_filenames: tuple[str, ...],
        retired_marketplaces: frozenset[str],
        retired_plugins: frozenset[str],
        base_rule_file: Path | None,
        rules_git_url: str | None,
        rules_cache_dir: Path | None,
        rules_fetched: bool,
        rules: dict[str, RuleSpec],
        marketplaces: dict[str, MarketplaceSource],
        runners: dict[str, RunnerSpec],
        plugins_by_id: dict[str, PluginSpec],
        plugins_by_name: dict[str, tuple[PluginSpec, ...]],
        plugin_mcp_variants: dict[str, dict[str, str]],
        mcp: dict[str, McpEntry],
        skills: dict[str, SkillSpec],
        skills_by_short_name: dict[str, tuple[SkillSpec, ...]],
        deps: dict[str, DepRule],
        policy: PolicySpec,
        install_launchers: dict[str, Path],
        install_symlinks: dict[Path, Path],
    ) -> None:
        self.catalog_path = catalog_path
        self.registry_dir = registry_dir
        self.index_path = index_path
        self.home_dir = home_dir
        self.personal_env_path = personal_env_path
        self.repos_cache = repos_cache
        self.store_dir = store_dir
        self.project_roots = project_roots
        self.clients = clients
        self.codex_env_keys = codex_env_keys
        self.codex_retired_env_keys = codex_retired_env_keys
        self.codex_fallback_filenames = codex_fallback_filenames
        self.retired_marketplaces = retired_marketplaces
        self.retired_plugins = retired_plugins
        self.base_rule_file = base_rule_file
        self.rules_git_url = rules_git_url
        self.rules_cache_dir = rules_cache_dir
        self.rules_fetched = rules_fetched
        self.rules = rules
        self.marketplaces = marketplaces
        self.runners = runners
        self.plugins_by_id = plugins_by_id
        self.plugins_by_name = plugins_by_name
        self.plugin_mcp_variants = plugin_mcp_variants
        self.mcp = mcp
        self.skills = skills
        self.skills_by_short_name = skills_by_short_name
        self.deps = deps
        self.policy = policy
        self.install_launchers = install_launchers
        self.install_symlinks = install_symlinks

    @property
    def unfetched_marketplaces(self) -> tuple[MarketplaceSource, ...]:
        return tuple(mp for mp in self.marketplaces.values() if not mp.fetched)

    def expected_plugin_mcp_variant(self, plugin_name: str, server_name: str) -> str | None:
        mapped = self.plugin_mcp_variants.get(plugin_name, {}).get(server_name)
        if mapped:
            return mapped
        entry = self.mcp.get(server_name)
        return entry.default_variant if entry else None

    def render_rules_markdown(self, active_rules: list[str], *, include_base: bool = True, header_comment: str = "") -> str:
        parts: list[str] = []
        if header_comment:
            parts.extend([header_comment, ""])
        if include_base and self.base_rule_file and self.base_rule_file.is_file():
            base_raw = self.base_rule_file.read_text(encoding="utf-8").strip()
            base_clean = re.sub(r"\n## Rules Directory\b.*?(?=\n## |\Z)", "\n", base_raw, flags=re.DOTALL).strip()
            parts.extend(["# Global Instructions", "", base_clean])

        ordered_specs = sorted(
            (self.rules[name] for name in active_rules if name in self.rules and self.rules[name].path.is_file()),
            key=lambda r: r.order,
        )
        for spec in ordered_specs:
            fm, body = strip_frontmatter(spec.path.read_text(encoding="utf-8"))
            paths = fm.get("paths") if isinstance(fm.get("paths"), list) else []
            scope_suffix = f" (applies to {', '.join(f'`{p}`' for p in paths)})" if paths else ""
            title = spec.name.replace("-", " ").title()
            demoted_lines = [("#" + ln if ln.startswith("#") else ln) for ln in body.splitlines()]
            if body.startswith("# "):
                nl = body.find("\n")
                heading = body[2:].strip() if nl == -1 else body[2:nl].strip()
                rest_lines = (
                    []
                    if nl == -1
                    else [("#" + ln if ln.startswith("#") else ln) for ln in body[nl + 1 :].lstrip("\n").splitlines()]
                )
                parts.extend(["", f"## {heading}{scope_suffix}"])
                if rest_lines:
                    parts.append("\n".join(rest_lines))
            else:
                parts.extend(["", f"## {title}{scope_suffix}", "\n".join(demoted_lines)])

        if not parts:
            return ""
        return "\n".join(parts).strip() + "\n"

    def build_index_dict(self) -> dict[str, Any]:
        prev_mps: dict[str, Any] = {}
        if self.index_path.is_file():
            try:
                prev_doc = json.loads(self.index_path.read_text(encoding="utf-8"))
                if isinstance(prev_doc, dict) and isinstance(prev_doc.get("marketplaces"), dict):
                    prev_mps = prev_doc["marketplaces"]
            except Exception:
                prev_mps = {}

        mp_out: dict[str, Any] = {}
        for mp_name, mp_src in sorted(self.marketplaces.items()):
            if not mp_src.fetched:
                if mp_name in prev_mps:
                    mp_out[mp_name] = prev_mps[mp_name]
                continue
            p_entries: list[dict[str, Any]] = []
            for pspec in sorted(
                (p for p in self.plugins_by_id.values() if p.marketplace == mp_name),
                key=lambda x: x.name,
            ):
                p_entries.append(
                    {
                        "name": pspec.name,
                        "version": pspec.version,
                        "description": pspec.description,
                        "author": pspec.author,
                        "skills": [self.skills[sk].name for sk in pspec.skills],
                        "mcp_servers": list(pspec.mcp_servers),
                        "has_hooks": pspec.has_hooks,
                    }
                )
            mp_out[mp_name] = {"plugins": p_entries}
        return {"version": 1, "marketplaces": mp_out}

    def write_index(self) -> bool:
        if not self.registry_dir.is_dir():
            return False
        rendered = json.dumps(self.build_index_dict(), indent=2, ensure_ascii=False) + "\n"
        if self.index_path.is_file() and self.index_path.read_text(encoding="utf-8") == rendered:
            return False
        self.index_path.write_text(rendered, encoding="utf-8")
        return True


def ensure_sources_for_profiles(
    catalog: Catalog,
    profiles: list[ResolvedProfile],
    *,
    pull_updates: bool = False,
) -> tuple[Catalog, list[str]]:
    """Lazily clone (and optionally git-pull) ONLY sources referenced by active items in `profiles`."""
    fetched_labels: list[str] = []

    need_rules_repo = False
    if catalog.rules_git_url and catalog.rules_cache_dir is not None:
        if catalog.base_rule_file is not None and not catalog.rules_fetched:
            need_rules_repo = True
        for prof in profiles:
            for rname, ritem in prof.rules.items():
                if ritem.enabled and not catalog.rules[rname].fetched:
                    need_rules_repo = True
        if need_rules_repo or (pull_updates and catalog.rules_cache_dir.is_dir()):
            if clone_or_pull_git_repo(catalog.rules_git_url, catalog.rules_cache_dir, update=pull_updates):
                fetched_labels.append("rules")

    needed_mps: set[str] = set()
    for prof in profiles:
        for pname, pitem in prof.plugins.items():
            if pitem.enabled:
                mp = pitem.variant or catalog.plugins_by_name[pname][0].marketplace
                needed_mps.add(mp)
        for sk_key, sitem in prof.skills.items():
            if sitem.enabled:
                sk_mp = catalog.skills[sk_key].marketplace
                if sk_mp:
                    needed_mps.add(sk_mp)
        for srv, mitem in prof.mcp.items():
            if mitem.enabled and mitem.variant:
                vspec = catalog.mcp[srv].variants[mitem.variant]
                if vspec.origin_plugin and vspec.origin_plugin in catalog.plugins_by_id:
                    needed_mps.add(catalog.plugins_by_id[vspec.origin_plugin].marketplace)

    for mp_name in sorted(needed_mps):
        mp_src = catalog.marketplaces.get(mp_name)
        if mp_src is None or not mp_src.git_url:
            continue
        if not mp_src.fetched:
            if clone_or_pull_git_repo(mp_src.git_url, mp_src.root_dir, update=False):
                fetched_labels.append(mp_name)
        elif pull_updates and mp_src.kind == "git":
            if clone_or_pull_git_repo(mp_src.git_url, mp_src.root_dir, update=True):
                fetched_labels.append(mp_name)

    if fetched_labels:
        reloaded = load_catalog(catalog.catalog_path, home_dir=catalog.home_dir)
        return reloaded, fetched_labels
    return catalog, []


def load_catalog(
    catalog_path: Path,
    *,
    home_dir: Path | None = None,
) -> Catalog:
    resolved_home = (home_dir or Path.home()).resolve()
    if not catalog_path.is_file():
        raise ConfigError(f"Catalog file not found: {catalog_path}")
    real_catalog_path = catalog_path.resolve()
    registry_dir = real_catalog_path.parent
    index_path = registry_dir / INDEX_FILENAME

    try:
        raw = tomllib.loads(real_catalog_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {catalog_path}: {exc}") from exc

    local_cat_candidates = [
        catalog_path.parent / LOCAL_CATALOG_FILENAME,
        resolved_home / STATE_DIR_NAME / LOCAL_CATALOG_FILENAME,
    ]
    for lcand in dict.fromkeys(p for p in local_cat_candidates):
        if lcand.is_file() and lcand.resolve() != real_catalog_path:
            try:
                local_raw = tomllib.loads(lcand.read_text(encoding="utf-8"))
            except tomllib.TOMLDecodeError as exc:
                raise ConfigError(f"Invalid TOML in {lcand}: {exc}") from exc
            raw = _deep_merge_tables(raw, local_raw)

    reject_unknown_keys(raw, TOP_CATALOG_KEYS, "root")

    settings = expect_table(raw, "settings")
    reject_unknown_keys(settings, SETTINGS_KEYS, "settings")
    personal_env = expand_path(settings.get("personal_env", "~/.config/ai/personal.env"), resolved_home, registry_dir)
    repos_cache = expand_path(
        settings.get("repos_cache", f"~/{STATE_DIR_NAME}/cache/repos"), resolved_home, registry_dir
    )
    store_dir = expand_path(settings.get("store_dir", f"~/{STATE_DIR_NAME}/store"), resolved_home, registry_dir)
    project_roots = tuple(
        expand_path(p, resolved_home, registry_dir) for p in expect_str_list(settings, "project_roots", ["~/projects"])
    )
    clients = expect_str_list(settings, "clients", ["agy", "codex"])
    if not clients or set(clients) - set(VALID_CLIENTS):
        raise ConfigError(f"settings.clients must be subset of {VALID_CLIENTS}.")

    codex_cfg = expect_table(settings, "codex")
    reject_unknown_keys(codex_cfg, CODEX_SETTINGS_KEYS, "settings.codex")
    codex_env_keys = expect_str_list(codex_cfg, "env_keys")
    codex_retired_env_keys = frozenset(expect_str_list(codex_cfg, "retired_env_keys"))
    codex_fallbacks = expect_str_list(codex_cfg, "project_doc_fallback_filenames", ["CLAUDE.md"])

    # Tag overrides [tags.{plugins,skills,rules,mcp}]
    tags_root = expect_table(raw, "tags")
    reject_unknown_keys(tags_root, {"plugins", "skills", "rules", "mcp"}, "tags")

    def _parse_tag_map(sub_key: str) -> dict[str, tuple[str, ...]]:
        res: dict[str, tuple[str, ...]] = {}
        for item_k, raw_tlist in expect_table(tags_root, sub_key).items():
            validate_name(item_k, f"tags.{sub_key} key")
            if not isinstance(raw_tlist, list) or not all(isinstance(x, str) for x in raw_tlist):
                raise ConfigError(f"[tags.{sub_key}.{item_k}] must be a list of tag strings.")
            res[item_k] = merge_tags(tuple(validate_tag(x, f"tags.{sub_key}.{item_k}") for x in raw_tlist))
        return res

    plugin_tag_overrides = _parse_tag_map("plugins")
    skill_tag_overrides = _parse_tag_map("skills")
    rule_tag_overrides = _parse_tag_map("rules")
    mcp_tag_overrides = _parse_tag_map("mcp")

    # Declarative Tag Policy [policy]
    policy_raw = expect_table(raw, "policy")
    reject_unknown_keys(policy_raw, {"exclusive_tags", "conflicts", "tag_paths", "warn_over"}, "policy")
    exclusive_tags = tuple(
        dict.fromkeys(validate_tag(t, "policy.exclusive_tags") for t in expect_str_list(policy_raw, "exclusive_tags"))
    )

    raw_conflicts = policy_raw.get("conflicts", [])
    if not isinstance(raw_conflicts, list):
        raise ConfigError("policy.conflicts must be a list of [tagA, tagB] pairs.")
    conflict_pairs: list[tuple[str, str]] = []
    for pair in raw_conflicts:
        if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(x, str) for x in pair):
            raise ConfigError("Each entry in policy.conflicts must be a 2-element list of tag names.")
        t1, t2 = validate_tag(pair[0], "policy.conflicts"), validate_tag(pair[1], "policy.conflicts")
        if t1 == t2:
            raise ConfigError(f"Tag {t1!r} cannot conflict with itself in policy.conflicts.")
        conflict_pairs.append((t1, t2))

    tag_paths: dict[str, tuple[str, ...]] = {}
    for tname, raw_pats in expect_table(policy_raw, "tag_paths").items():
        validate_tag(tname, "policy.tag_paths")
        if not isinstance(raw_pats, list) or not raw_pats or not all(isinstance(x, str) for x in raw_pats):
            raise ConfigError(f"policy.tag_paths.{tname} must be a non-empty list of path patterns.")
        for pat in raw_pats:
            clean_p = pat[1:] if pat.startswith("!") else pat
            if not clean_p.startswith(("~", "/")):
                raise ConfigError(f"Pattern {pat!r} in policy.tag_paths.{tname} must start with ~/ or / (or !~/, !/).")
        tag_paths[tname] = tuple(raw_pats)

    warn_over: dict[str, int] = {}
    for tname, limit_val in expect_table(policy_raw, "warn_over").items():
        validate_tag(tname, "policy.warn_over")
        if isinstance(limit_val, bool) or not isinstance(limit_val, int) or limit_val < 1:
            raise ConfigError(f"policy.warn_over.{tname} must be a positive integer.")
        warn_over[tname] = limit_val

    policy_spec = PolicySpec(
        exclusive_tags=exclusive_tags,
        conflicts=tuple(conflict_pairs),
        tag_paths=tag_paths,
        warn_over=warn_over,
    )

    compat = expect_table(raw, "compat")
    reject_unknown_keys(
        compat,
        {
            "plugin_targets",
            "agy_session_start_hooks",
            "plugin_mcp_variants",
            "ignore_plugin_mcps",
            "retired_marketplaces",
            "retired_plugins",
        },
        "compat",
    )
    ignore_plugin_mcps = frozenset(expect_str_list(compat, "ignore_plugin_mcps"))
    retired_marketplaces = frozenset(expect_str_list(compat, "retired_marketplaces"))
    retired_plugins = frozenset(expect_str_list(compat, "retired_plugins"))
    raw_ptargets = expect_table(compat, "plugin_targets")
    plugin_targets: dict[str, tuple[str, ...]] = {}
    for pname, tlist in raw_ptargets.items():
        if not isinstance(tlist, list) or not all(isinstance(c, str) and c in VALID_CLIENTS for c in tlist):
            raise ConfigError(f"Invalid compat.plugin_targets for {pname!r}.")
        plugin_targets[pname] = tuple(tlist)

    agy_hooks: dict[str, Path] = {}
    for pname, hpath in expect_table(compat, "agy_session_start_hooks").items():
        if not isinstance(hpath, str):
            raise ConfigError(f"Invalid hook script path for {pname!r}.")
        p = expand_path(hpath, resolved_home, registry_dir)
        if not p.is_file():
            raise ConfigError(f"Hook adapter file missing for {pname!r}: {p}")
        agy_hooks[pname] = p

    plugin_mcp_variants: dict[str, dict[str, str]] = {}
    for pname, mapping in expect_table(compat, "plugin_mcp_variants").items():
        if not isinstance(mapping, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()):
            raise ConfigError(f"Invalid compat.plugin_mcp_variants for {pname!r}.")
        plugin_mcp_variants[pname] = dict(mapping)

    # Runners
    runners: dict[str, RunnerSpec] = {}
    for rname, rcfg in expect_table(raw, "runners").items():
        validate_name(rname, "runner")
        if not isinstance(rcfg, dict):
            raise ConfigError(f"Runner {rname!r} must be a table.")
        reject_unknown_keys(rcfg, {"command", "args", "tags", "auto_rule"}, f"runners.{rname}")
        cmd = str(rcfg.get("command") or "").strip()
        if not cmd:
            raise ConfigError(f"Runner {rname!r} missing 'command'.")
        r_tags = expect_tags(rcfg, "tags", f"runners.{rname}")
        auto_rule = rcfg.get("auto_rule")
        if auto_rule is not None and not isinstance(auto_rule, str):
            raise ConfigError(f"Invalid auto_rule on runner {rname!r}.")
        runners[rname] = RunnerSpec(
            name=rname,
            command=cmd,
            args=expect_str_list(rcfg, "args"),
            tags=r_tags,
            auto_rule=auto_rule,
        )

    # Explicit MCP entries from catalog.toml
    mcp_entries: dict[str, McpEntry] = {}
    for sname, scfg in expect_table(raw, "mcp").items():
        validate_name(sname, "mcp server")
        if not isinstance(scfg, dict):
            raise ConfigError(f"[mcp.{sname}] must be a table.")
        srv_override_tags = mcp_tag_overrides.get(sname, ())
        if "variants" in scfg:
            reject_unknown_keys(scfg, {"variants", "default", "tags"}, f"mcp.{sname}")
            entry_tags = merge_tags(expect_tags(scfg, "tags", f"mcp.{sname}"), srv_override_tags)
            vtable = scfg["variants"]
            if not isinstance(vtable, dict) or not vtable:
                raise ConfigError(f"[mcp.{sname}.variants] must be a non-empty table.")
            variants: dict[str, McpVariantSpec] = {}
            for vname, vcfg in vtable.items():
                validate_name(vname, f"variant of mcp.{sname}")
                if not isinstance(vcfg, dict):
                    raise ConfigError(f"[mcp.{sname}.variants.{vname}] must be a table.")
                variants[vname] = _parse_mcp_variant(
                    sname, vname, vcfg, runners, resolved_home, registry_dir, inherited_tags=entry_tags
                )
            default_var = scfg.get("default")
            if default_var is not None:
                if not isinstance(default_var, str) or default_var not in variants:
                    raise ConfigError(f"Invalid default variant {default_var!r} in [mcp.{sname}].")
            mcp_entries[sname] = McpEntry(name=sname, variants=variants, default_variant=default_var)
        else:
            vspec = _parse_mcp_variant(
                sname, "default", scfg, runners, resolved_home, registry_dir, inherited_tags=srv_override_tags
            )
            mcp_entries[sname] = McpEntry(name=sname, variants={"default": vspec}, default_variant="default")

    # Sources: Rules & Marketplaces (supports dual `git` + optional local `path` + lazy unfetched index!)
    sources = expect_table(raw, "sources")
    reject_unknown_keys(sources, {"rules", "marketplaces"}, "sources")
    rules_cfg = expect_table(sources, "rules")
    reject_unknown_keys(rules_cfg, {"git", "path", "base_file", "ordered", "extra"}, "sources.rules")

    rules_git_url = str(rules_cfg["git"]) if "git" in rules_cfg else None
    rules_cache_dir = (repos_cache / "_rules_source") if rules_git_url else None
    rules_base_dir = registry_dir
    rules_fetched = True
    if "path" in rules_cfg:
        cand_rdir = expand_path(str(rules_cfg["path"]), resolved_home, registry_dir)
        if cand_rdir.is_dir():
            rules_base_dir = cand_rdir
        elif rules_git_url and rules_cache_dir is not None:
            rules_base_dir = rules_cache_dir
            rules_fetched = rules_cache_dir.is_dir()
        else:
            raise ConfigError(f"Rules directory missing: {cand_rdir}")
    elif rules_git_url and rules_cache_dir is not None:
        rules_base_dir = rules_cache_dir
        rules_fetched = rules_cache_dir.is_dir()

    def _resolve_rule_entry(entry_str: str) -> tuple[Path, bool]:
        if entry_str.startswith(("~/", "/", "./")):
            rp = expand_path(entry_str, resolved_home, registry_dir)
            if not rp.is_file():
                raise ConfigError(f"Rule file missing: {rp}")
            return rp, True
        rp = rules_base_dir / entry_str
        if rp.is_file():
            return rp.resolve(), True
        if not rules_fetched:
            return rp, False
        raise ConfigError(f"Rule file missing: {rp}")

    base_rule_file: Path | None = None
    if "base_file" in rules_cfg:
        base_rule_file, _ = _resolve_rule_entry(str(rules_cfg["base_file"]))

    rules: dict[str, RuleSpec] = {}
    order_idx = 0
    for key in ("ordered", "extra"):
        for rpath_str in expect_str_list(rules_cfg, key):
            rp, rfetched = _resolve_rule_entry(rpath_str)
            rname = validate_name(rp.stem, "rule")
            if rname in rules:
                raise ConfigError(f"Duplicate rule name {rname!r} ({rp}).")
            rules[rname] = RuleSpec(
                name=rname,
                path=rp,
                tags=rule_tag_overrides.get(rname, ()),
                order=order_idx,
                fetched=rfetched,
            )
            order_idx += 1

    # Load optional catalog.index.json for unfetched lazy git marketplaces
    indexed_mps: dict[str, Any] = {}
    if index_path.is_file():
        try:
            idx_doc = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(idx_doc, dict) and isinstance(idx_doc.get("marketplaces"), dict):
                indexed_mps = idx_doc["marketplaces"]
        except Exception:
            indexed_mps = {}

    marketplaces: dict[str, MarketplaceSource] = {}
    for mp_name, mp_cfg in expect_table(sources, "marketplaces").items():
        validate_name(mp_name, "marketplace")
        if not isinstance(mp_cfg, dict):
            raise ConfigError(f"[sources.marketplaces.{mp_name}] must be a table.")
        reject_unknown_keys(mp_cfg, {"path", "git", "pick", "tags", "optional"}, f"sources.marketplaces.{mp_name}")
        has_path = "path" in mp_cfg
        has_git = "git" in mp_cfg
        if not has_path and not has_git:
            raise ConfigError(f"Marketplace {mp_name!r} must specify 'path' and/or 'git'.")
        if "optional" in mp_cfg and not isinstance(mp_cfg["optional"], bool):
            raise ConfigError(f"Key 'optional' in sources.marketplaces.{mp_name} must be a boolean.")
        is_optional = bool(mp_cfg.get("optional", False))
        pick = expect_str_list(mp_cfg, "pick")
        mp_tags = expect_tags(mp_cfg, "tags", f"sources.marketplaces.{mp_name}")
        git_url = str(mp_cfg["git"]) if has_git else None

        if has_path:
            loc_str = str(mp_cfg["path"])
            local_dir = expand_path(loc_str, resolved_home, registry_dir)
            if local_dir.is_dir():
                marketplaces[mp_name] = MarketplaceSource(
                    name=mp_name,
                    kind="path",
                    location=loc_str,
                    root_dir=local_dir,
                    git_url=git_url,
                    pick=pick,
                    tags=mp_tags,
                    fetched=True,
                )
                continue
            if not has_git:
                if is_optional:
                    marketplaces[mp_name] = MarketplaceSource(
                        name=mp_name,
                        kind="path",
                        location=loc_str,
                        root_dir=local_dir,
                        git_url=None,
                        pick=pick,
                        tags=mp_tags,
                        fetched=False,
                    )
                    continue
                raise ConfigError(f"Local marketplace directory missing: {local_dir}")

        assert git_url is not None
        mp_root = (repos_cache / mp_name).resolve() if (repos_cache / mp_name).exists() else (repos_cache / mp_name)
        marketplaces[mp_name] = MarketplaceSource(
            name=mp_name,
            kind="git",
            location=git_url,
            root_dir=mp_root,
            git_url=git_url,
            pick=pick,
            tags=mp_tags,
            fetched=mp_root.is_dir(),
        )

    # First pass: collect plugin entries from fetched marketplaces + index stubs for unfetched marketplaces
    raw_plugin_records: list[tuple[MarketplaceSource, dict[str, Any], Path]] = []
    unfetched_plugin_stubs: list[tuple[MarketplaceSource, dict[str, Any]]] = []
    known_plugin_names: set[str] = set()

    for mp_name, mp_src in marketplaces.items():
        wanted = set(mp_src.pick) if mp_src.pick else None
        if mp_src.fetched and mp_src.root_dir.is_dir():
            mp_json_path = (mp_src.root_dir / ".claude-plugin" / "marketplace.json").resolve()
            if not mp_json_path.is_file():
                raise ConfigError(f"Missing .claude-plugin/marketplace.json in {mp_src.root_dir}.")
            mp_data = json.loads(mp_json_path.read_text(encoding="utf-8"))
            entries = mp_data.get("plugins") if isinstance(mp_data, dict) else None
            if not isinstance(entries, list):
                raise ConfigError(f"Invalid plugins list in {mp_json_path}.")
            found_names: set[str] = set()
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                    continue
                pname = entry["name"]
                if wanted is not None and pname not in wanted:
                    continue
                src_rel = entry.get("source")
                if not isinstance(src_rel, str):
                    if wanted is not None:
                        raise ConfigError(f"Plugin {pname!r} in {mp_name!r} does not have a local relative path.")
                    continue
                pdir = (mp_src.root_dir / src_rel).resolve()
                if not pdir.is_relative_to(mp_src.root_dir) or not pdir.is_dir():
                    raise ConfigError(f"Invalid plugin directory {pdir} for {pname}@{mp_name}.")
                found_names.add(pname)
                known_plugin_names.add(pname)
                raw_plugin_records.append((mp_src, entry, pdir))
            if wanted is not None and wanted - found_names:
                missing = sorted(wanted - found_names)[0]
                raise ConfigError(f"Picked plugin {missing!r} not found in marketplace {mp_name!r}.")
        else:
            # Populate lazy stubs from catalog.index.json (or `pick` fallback)
            idx_plugins = indexed_mps.get(mp_name, {}).get("plugins", [])
            seen_stub_names: set[str] = set()
            if isinstance(idx_plugins, list):
                for stub in idx_plugins:
                    if not isinstance(stub, dict) or not isinstance(stub.get("name"), str):
                        continue
                    pname = stub["name"]
                    if wanted is not None and pname not in wanted:
                        continue
                    seen_stub_names.add(pname)
                    known_plugin_names.add(pname)
                    unfetched_plugin_stubs.append((mp_src, stub))
            if wanted is not None:
                for pname in sorted(wanted - seen_stub_names):
                    known_plugin_names.add(pname)
                    unfetched_plugin_stubs.append((mp_src, {"name": pname}))

    plugins_by_id: dict[str, PluginSpec] = {}
    plugins_grouped: dict[str, list[PluginSpec]] = {}
    skills: dict[str, SkillSpec] = {}
    skills_short: dict[str, list[SkillSpec]] = {}

    # Standalone skills declared directly in [skills] of catalog.toml (optional)
    for sk_name, sk_val in expect_table(raw, "skills").items():
        validate_name(sk_name, "skill")
        if isinstance(sk_val, str):
            sk_path_str = sk_val
            inline_sk_tags: tuple[str, ...] = ()
        elif isinstance(sk_val, dict):
            reject_unknown_keys(sk_val, {"path", "tags"}, f"skills.{sk_name}")
            if not isinstance(sk_val.get("path"), str):
                raise ConfigError(f"[skills.{sk_name}] requires a 'path' string.")
            sk_path_str = sk_val["path"]
            inline_sk_tags = expect_tags(sk_val, "tags", f"skills.{sk_name}")
        else:
            raise ConfigError(f"[skills.{sk_name}] must be a path string or table {{ path = ..., tags = [...] }}.")
        sk_dir = expand_path(sk_path_str, resolved_home, registry_dir)
        sk_md = sk_dir / "SKILL.md"
        if not sk_md.is_file():
            raise ConfigError(f"Missing SKILL.md in {sk_dir}.")
        text = sk_md.read_text(encoding="utf-8")
        fm, _ = strip_frontmatter(text)
        hints = _extract_allowed_mcp_hints(fm.get("allowed-tools"), known_plugin_names)
        final_sk_tags = skill_tag_overrides.get(sk_name, inline_sk_tags)
        spec = SkillSpec(
            key=sk_name,
            name=sk_dir.name,
            directory=sk_dir,
            tags=final_sk_tags,
            targets=VALID_CLIENTS,
            allowed_mcp_hints=hints,
            escapes_skill_dir=_skill_escapes_dir(text),
            fetched=True,
        )
        skills[sk_name] = spec
        skills_short.setdefault(spec.name, []).append(spec)

    # Materialize fetched plugins
    for mp_src, entry, pdir in raw_plugin_records:
        pname = validate_name(entry["name"], "plugin")
        full_id = f"{pname}@{mp_src.name}"
        if full_id in plugins_by_id:
            raise ConfigError(f"Duplicate plugin {full_id}.")
        meta = read_plugin_meta(pname, pdir)
        targets = plugin_targets.get(pname, VALID_CLIENTS)
        p_tags = plugin_tag_overrides[pname] if pname in plugin_tag_overrides else mp_src.tags

        p_skill_keys: list[str] = []
        sdir = resolve_skills_dir(pdir, meta["raw"])
        if sdir is not None:
            if not sdir.is_relative_to(pdir):
                raise ConfigError(f"Skills dir escapes plugin root for {full_id}.")
            for sk_md in sorted(sdir.glob("*/SKILL.md")):
                sk_folder = sk_md.parent.resolve()
                if not sk_folder.is_relative_to(pdir):
                    raise ConfigError(f"Skill {sk_folder} escapes plugin root for {full_id}.")
                sk_key = f"{pname}:{sk_folder.name}"
                text = sk_md.read_text(encoding="utf-8")
                fm, _ = strip_frontmatter(text)
                hints = _extract_allowed_mcp_hints(fm.get("allowed-tools"), known_plugin_names)
                if sk_key in skill_tag_overrides:
                    sk_tags = skill_tag_overrides[sk_key]
                elif sk_folder.name in skill_tag_overrides:
                    sk_tags = skill_tag_overrides[sk_folder.name]
                else:
                    sk_tags = p_tags
                sk_spec = SkillSpec(
                    key=sk_key,
                    name=sk_folder.name,
                    directory=sk_folder,
                    plugin=pname,
                    plugin_id=full_id,
                    marketplace=mp_src.name,
                    tags=sk_tags,
                    targets=targets,
                    allowed_mcp_hints=hints,
                    escapes_skill_dir=_skill_escapes_dir(text),
                    fetched=True,
                )
                skills[sk_key] = sk_spec
                skills_short.setdefault(sk_spec.name, []).append(sk_spec)
                p_skill_keys.append(sk_key)

        raw_mcp_map: dict[str, dict[str, Any]] = {}
        p_mcp_names: list[str] = []
        mcp_json = pdir / ".mcp.json"
        if mcp_json.is_file():
            mdata = json.loads(mcp_json.read_text(encoding="utf-8"))
            srvs = mdata.get("mcpServers", mdata) if isinstance(mdata, dict) else None
            if not isinstance(srvs, dict):
                raise ConfigError(f"Invalid .mcp.json in {pdir}.")
            for srv_name, srv_cfg in srvs.items():
                if not isinstance(srv_cfg, dict):
                    continue
                validate_name(srv_name, f"MCP server in {full_id}")
                if srv_name in ignore_plugin_mcps:
                    continue
                raw_mcp_map[srv_name] = srv_cfg
                if srv_name not in mcp_entries:
                    srv_tags = merge_tags(p_tags, mcp_tag_overrides.get(srv_name, ()))
                    if "command" in srv_cfg and isinstance(srv_cfg["command"], str):
                        args = tuple(str(a) for a in srv_cfg.get("args", []) if isinstance(a, str))
                        vspec = McpVariantSpec(
                            server_name=srv_name,
                            variant="default",
                            transport="stdio",
                            command=srv_cfg["command"],
                            args=args,
                            tags=srv_tags,
                            via_label="plugin",
                            origin_plugin=full_id,
                        )
                        mcp_entries[srv_name] = McpEntry(
                            name=srv_name, variants={"default": vspec}, default_variant="default"
                        )
                    elif isinstance(srv_cfg.get("url"), str) and srv_cfg["url"].startswith("https://"):
                        try:
                            clean_url = _validate_https_url(srv_cfg["url"], f"{full_id}:{srv_name}")
                            vspec = McpVariantSpec(
                                server_name=srv_name,
                                variant="default",
                                transport="http",
                                url=clean_url,
                                tags=srv_tags,
                                via_label="https",
                                origin_plugin=full_id,
                            )
                            mcp_entries[srv_name] = McpEntry(
                                name=srv_name, variants={"default": vspec}, default_variant="default"
                            )
                        except ConfigError:
                            continue
                if srv_name in mcp_entries:
                    p_mcp_names.append(srv_name)

        has_hooks = (
            (pdir / "hooks" / "hooks.json").is_file()
            or (pdir / "hooks" / "codex-hooks.json").is_file()
            or (pdir / "hooks.json").is_file()
            or pname in agy_hooks
        )
        pspec = PluginSpec(
            name=pname,
            marketplace=mp_src.name,
            full_id=full_id,
            version=meta["version"],
            description=entry.get("description") or meta["description"],
            author=meta["author"],
            directory=pdir,
            targets=targets,
            skills=tuple(p_skill_keys),
            mcp_servers=tuple(p_mcp_names),
            raw_mcp=raw_mcp_map,
            has_hooks=has_hooks,
            agy_hook_script=agy_hooks.get(pname),
            tags=p_tags,
            fetched=True,
        )
        plugins_by_id[full_id] = pspec
        plugins_grouped.setdefault(pname, []).append(pspec)

    # Materialize unfetched lazy plugin stubs
    for mp_src, stub in unfetched_plugin_stubs:
        pname = validate_name(str(stub["name"]), "plugin")
        full_id = f"{pname}@{mp_src.name}"
        if full_id in plugins_by_id:
            continue
        targets = plugin_targets.get(pname, VALID_CLIENTS)
        p_tags = plugin_tag_overrides[pname] if pname in plugin_tag_overrides else mp_src.tags
        stub_dir = mp_src.root_dir / "plugins" / pname

        p_skill_keys = []
        for sk_short in stub.get("skills", ()):
            if not isinstance(sk_short, str):
                continue
            validate_name(sk_short, "skill")
            sk_key = f"{pname}:{sk_short}"
            sk_tags = skill_tag_overrides.get(sk_key, skill_tag_overrides.get(sk_short, p_tags))
            sk_spec = SkillSpec(
                key=sk_key,
                name=sk_short,
                directory=stub_dir / "skills" / sk_short,
                plugin=pname,
                plugin_id=full_id,
                marketplace=mp_src.name,
                tags=sk_tags,
                targets=targets,
                fetched=False,
            )
            skills[sk_key] = sk_spec
            skills_short.setdefault(sk_short, []).append(sk_spec)
            p_skill_keys.append(sk_key)

        p_mcp_names = [
            s for s in stub.get("mcp_servers", ()) if isinstance(s, str) and s in mcp_entries and s not in ignore_plugin_mcps
        ]
        pspec = PluginSpec(
            name=pname,
            marketplace=mp_src.name,
            full_id=full_id,
            version=str(stub.get("version") or "unfetched"),
            description=str(stub.get("description") or ""),
            author=str(stub.get("author") or ""),
            directory=stub_dir,
            targets=targets,
            skills=tuple(p_skill_keys),
            mcp_servers=tuple(p_mcp_names),
            has_hooks=bool(stub.get("has_hooks")) or pname in agy_hooks,
            agy_hook_script=agy_hooks.get(pname),
            tags=p_tags,
            fetched=False,
        )
        plugins_by_id[full_id] = pspec
        plugins_grouped.setdefault(pname, []).append(pspec)

    # Dependencies [deps]
    deps: dict[str, DepRule] = {}
    for subj, dcfg in expect_table(raw, "deps").items():
        if not isinstance(dcfg, dict):
            raise ConfigError(f"[deps.{subj!r}] must be a table.")
        reject_unknown_keys(dcfg, {"requires", "recommends"}, f"deps.{subj}")
        if "." not in subj or subj.split(".", 1)[0] not in VALID_SECTIONS:
            raise ConfigError(f"Dependency subject {subj!r} must have form '<section>.<name>'.")
        reqs = expect_str_list(dcfg, "requires")
        recs = expect_str_list(dcfg, "recommends")
        for ref in (*reqs, *recs):
            if "." not in ref or ref.split(".", 1)[0] not in VALID_SECTIONS:
                raise ConfigError(f"Dependency target {ref!r} in [deps.{subj!r}] must have form '<section>.<name>'.")
        deps[subj] = DepRule(subject=subj, requires=reqs, recommends=recs)

    # Install launchers & symlinks
    install_cfg = expect_table(raw, "install")
    reject_unknown_keys(install_cfg, {"launchers", "symlinks"}, "install")
    install_launchers: dict[str, Path] = {}
    for dst_name, src_str in expect_table(install_cfg, "launchers").items():
        if not isinstance(src_str, str) or "/" in dst_name:
            raise ConfigError(f"Invalid install.launchers entry {dst_name!r}.")
        sp = expand_path(src_str, resolved_home, registry_dir)
        if not sp.is_file():
            raise ConfigError(f"Launcher source missing: {sp}")
        install_launchers[dst_name] = sp

    install_symlinks: dict[Path, Path] = {}
    for link_str, target_str in expect_table(install_cfg, "symlinks").items():
        if not isinstance(target_str, str):
            raise ConfigError(f"Invalid install.symlinks target for {link_str!r}.")
        lp = expand_link_path(link_str, resolved_home)
        tp = expand_path(target_str, resolved_home, registry_dir)
        install_symlinks[lp] = tp

    return Catalog(
        catalog_path=catalog_path,
        registry_dir=registry_dir,
        index_path=index_path,
        home_dir=resolved_home,
        personal_env_path=personal_env,
        repos_cache=repos_cache,
        store_dir=store_dir,
        project_roots=project_roots,
        clients=clients,
        codex_env_keys=codex_env_keys,
        codex_retired_env_keys=codex_retired_env_keys,
        codex_fallback_filenames=codex_fallbacks,
        retired_marketplaces=retired_marketplaces,
        retired_plugins=retired_plugins,
        base_rule_file=base_rule_file,
        rules_git_url=rules_git_url,
        rules_cache_dir=rules_cache_dir,
        rules_fetched=rules_fetched,
        rules=rules,
        marketplaces=marketplaces,
        runners=runners,
        plugins_by_id=plugins_by_id,
        plugins_by_name={k: tuple(v) for k, v in plugins_grouped.items()},
        plugin_mcp_variants=plugin_mcp_variants,
        mcp=mcp_entries,
        skills=skills,
        skills_by_short_name={k: tuple(v) for k, v in skills_short.items()},
        deps=deps,
        policy=policy_spec,
        install_launchers=install_launchers,
        install_symlinks=install_symlinks,
    )
