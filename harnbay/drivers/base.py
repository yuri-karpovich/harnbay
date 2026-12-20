from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..catalog import Catalog
from ..models import ConfigError, FileOp, McpVariantSpec, ResolvedProfile
from ..store import Store


@dataclass(frozen=True)
class Capabilities:
    can_disable_global_in_project: bool
    shares_dot_agents_skills: bool
    supports_native_plugins: bool


@dataclass(frozen=True)
class Diagnostic:
    client: str
    level: str  # "ok" | "warn" | "error"
    message: str


class ClientDriver(Protocol):
    name: str
    caps: Capabilities

    def plan_global(self, catalog: Catalog, base_profile: ResolvedProfile, store: Store) -> list[FileOp]: ...

    def plan_project(
        self,
        catalog: Catalog,
        project: Path,
        profile: ResolvedProfile,
        base_profile: ResolvedProfile,
        store: Store,
    ) -> list[FileOp]: ...

    def probe(self, catalog: Catalog, project: Path | None = None) -> list[Diagnostic]: ...


def toml_quote(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def bundled_servers_for_whole_plugins(
    catalog: Catalog, whole_plugins: frozenset[str], profile: ResolvedProfile, client: str
) -> set[str]:
    bundled: set[str] = set()
    for pname in whole_plugins:
        p_item = profile.plugins.get(pname)
        if not p_item or not p_item.enabled or client not in p_item.targets:
            continue
        mp = p_item.variant or catalog.plugins_by_name[pname][0].marketplace
        pspec = catalog.plugins_by_id[f"{pname}@{mp}"]
        for srv in pspec.mcp_servers:
            bundled.add(srv)
    return bundled


def claude_intact_whole_plugins(
    catalog: Catalog,
    whole_plugins: frozenset[str],
    profile: ResolvedProfile,
) -> frozenset[str]:
    """Return whole plugins that do not exclude `claude` on any of their skills."""
    intact: set[str] = set()
    for pname in whole_plugins:
        p_item = profile.plugins.get(pname)
        if not p_item or not p_item.enabled or "claude" not in p_item.targets:
            continue
        mp = p_item.variant or catalog.plugins_by_name[pname][0].marketplace
        pspec = catalog.plugins_by_id[f"{pname}@{mp}"]
        if all("claude" in catalog.skills[sk].targets for sk in pspec.skills):
            intact.add(pname)
    return frozenset(intact)


def select_project_mcps(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
    client: str,
    *,
    global_additive_only: bool,
    whole_plugins_override: frozenset[str] | None = None,
    base_whole_plugins_override: frozenset[str] | None = None,
) -> tuple[dict[str, McpVariantSpec], list[str]]:
    prof_whole = whole_plugins_override if whole_plugins_override is not None else profile.whole_plugins
    base_whole = base_whole_plugins_override if base_whole_plugins_override is not None else base_profile.whole_plugins
    active_whole = set(prof_whole)
    if global_additive_only:
        active_whole |= set(base_whole)
    bundled = bundled_servers_for_whole_plugins(catalog, frozenset(active_whole), profile, client)
    if global_additive_only:
        bundled |= bundled_servers_for_whole_plugins(catalog, base_whole, base_profile, client)

    base_bundled = bundled_servers_for_whole_plugins(catalog, base_whole, base_profile, client)
    base_direct = {
        srv
        for srv, b_item in base_profile.mcp.items()
        if b_item.enabled and client in b_item.targets and srv not in base_bundled
    }

    direct_specs: dict[str, McpVariantSpec] = {}
    disabled_base: list[str] = []

    for srv, item in sorted(profile.mcp.items()):
        if client not in item.targets:
            continue
        if not item.enabled:
            if srv in base_direct and not global_additive_only:
                disabled_base.append(srv)
            continue
        if srv in bundled:
            continue
        assert item.variant is not None
        vspec = catalog.mcp[srv].variants[item.variant]
        # Skip re-emitting in project if identical variant is already active in global base direct MCPs
        if srv in base_direct and base_profile.mcp[srv].variant == item.variant:
            continue
        direct_specs[srv] = vspec

    return direct_specs, sorted(disabled_base)


def select_global_standalone_skills(
    catalog: Catalog,
    base_profile: ResolvedProfile,
    client: str,
    *,
    covered_plugins: frozenset[str] | None = None,
) -> dict[str, Path]:
    covered = set(covered_plugins if covered_plugins is not None else base_profile.whole_plugins)
    links: dict[str, Path] = {}
    for sk_key, item in sorted(base_profile.skills.items()):
        if not item.enabled or client not in item.targets:
            continue
        sk_spec = catalog.skills[sk_key]
        if sk_spec.plugin and sk_spec.plugin in covered:
            continue
        if not sk_spec.fetched or not sk_spec.directory.is_dir():
            continue
        if sk_spec.name in links and links[sk_spec.name] != sk_spec.directory:
            raise ConfigError(
                f"Skill directory collision on {sk_spec.name!r}: {links[sk_spec.name]} vs {sk_spec.directory}."
            )
        links[sk_spec.name] = sk_spec.directory
    return links


def select_standalone_skills(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
    client: str,
    *,
    global_additive_only: bool,
    covered_plugins_override: frozenset[str] | None = None,
    base_covered_plugins_override: frozenset[str] | None = None,
) -> dict[str, Path]:
    prof_cov = covered_plugins_override if covered_plugins_override is not None else profile.whole_plugins
    base_cov = base_covered_plugins_override if base_covered_plugins_override is not None else base_profile.whole_plugins
    covered_plugins = set(prof_cov)
    if global_additive_only:
        covered_plugins |= set(base_cov)

    global_direct_links = select_global_standalone_skills(
        catalog, base_profile, client, covered_plugins=base_cov
    )

    links: dict[str, Path] = {}
    for sk_key, item in sorted(profile.skills.items()):
        if not item.enabled or client not in item.targets:
            continue
        sk_spec = catalog.skills[sk_key]
        if sk_spec.plugin and sk_spec.plugin in covered_plugins:
            continue
        if sk_spec.name in global_direct_links and global_direct_links[sk_spec.name] == sk_spec.directory:
            continue
        if sk_spec.name in links and links[sk_spec.name] != sk_spec.directory:
            raise ConfigError(
                f"Skill directory collision on {sk_spec.name!r}: {links[sk_spec.name]} vs {sk_spec.directory}."
            )
        links[sk_spec.name] = sk_spec.directory
    return links


def split_agy_project_skills(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
) -> tuple[dict[str, Path], list[str]]:
    """Split project skills for AGY into shared `.agents/skills` (agy+codex) and `.agents/skills.json` (agy-only)."""
    all_agy = select_standalone_skills(catalog, profile, base_profile, "agy", global_additive_only=True)
    shared_links: dict[str, Path] = {}
    agy_only_names: list[str] = []
    by_dir = {sk.directory: sk for sk in catalog.skills.values()}
    for name, sdir in sorted(all_agy.items()):
        sk_spec = by_dir.get(sdir)
        if sk_spec is not None and "codex" not in sk_spec.targets:
            agy_only_names.append(name)
        else:
            shared_links[name] = sdir
    return shared_links, sorted(agy_only_names)


def split_codex_project_skills(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
) -> tuple[dict[str, Path], dict[str, Path]]:
    """Split project skills for Codex into shared `.agents/skills` (agy+codex) and `.codex/skills` (codex-only)."""
    all_codex = select_standalone_skills(catalog, profile, base_profile, "codex", global_additive_only=False)
    shared_links: dict[str, Path] = {}
    codex_only_links: dict[str, Path] = {}
    by_dir = {sk.directory: sk for sk in catalog.skills.values()}
    for name, sdir in sorted(all_codex.items()):
        sk_spec = by_dir.get(sdir)
        if sk_spec is not None and "agy" not in sk_spec.targets:
            codex_only_links[name] = sdir
        else:
            shared_links[name] = sdir
    return shared_links, codex_only_links


def select_active_rule_pairs(profile: ResolvedProfile) -> list[tuple[str, str]]:
    return [
        (r, item.variant)
        for r, item in sorted(profile.rules.items())
        if item.enabled and item.variant
    ]


def select_extra_rules(profile: ResolvedProfile, base_profile: ResolvedProfile) -> list[tuple[str, str]]:
    return [
        (r, item.variant)
        for r, item in sorted(profile.rules.items())
        if item.enabled
        and item.variant
        and (not base_profile.rules[r].enabled or base_profile.rules[r].variant != item.variant)
    ]


def select_rule_symlinks(
    catalog: Catalog,
    rule_pairs: list[tuple[str, str]],
    store: Store,
    *,
    prefix: str = "",
    target_dir: Path | None = None,
) -> dict[str, Path]:
    links: dict[str, Path] = {}
    for rname, vname in rule_pairs:
        rentry = catalog.rules.get(rname)
        if rentry is None or vname not in rentry.variants:
            continue
        vspec = rentry.variants[vname]
        if vspec.fetched and vspec.path.is_file():
            links[f"{prefix}{rname}.md"] = vspec.path
    if links and store.rule_refs_dir.is_dir():
        existing_ref = (target_dir / "references") if target_dir is not None else None
        if existing_ref is None or existing_ref.is_symlink() or not existing_ref.exists():
            links["references"] = store.rule_refs_dir
    return links
