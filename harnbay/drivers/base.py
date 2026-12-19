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


def select_project_mcps(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
    client: str,
    *,
    global_additive_only: bool,
) -> tuple[dict[str, McpVariantSpec], list[str]]:
    active_whole = set(profile.whole_plugins)
    if global_additive_only:
        active_whole |= set(base_profile.whole_plugins)
    bundled = bundled_servers_for_whole_plugins(catalog, frozenset(active_whole), profile, client)
    if global_additive_only:
        bundled |= bundled_servers_for_whole_plugins(catalog, base_profile.whole_plugins, base_profile, client)

    base_bundled = bundled_servers_for_whole_plugins(catalog, base_profile.whole_plugins, base_profile, client)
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


def select_standalone_skills(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
    client: str,
    *,
    global_additive_only: bool,
) -> dict[str, Path]:
    covered_plugins = set(profile.whole_plugins)
    if global_additive_only:
        covered_plugins |= set(base_profile.whole_plugins)

    links: dict[str, Path] = {}
    for sk_key, item in sorted(profile.skills.items()):
        if not item.enabled or client not in item.targets:
            continue
        sk_spec = catalog.skills[sk_key]
        if sk_spec.plugin and sk_spec.plugin in covered_plugins:
            continue
        if sk_spec.name in links and links[sk_spec.name] != sk_spec.directory:
            raise ConfigError(
                f"Skill directory collision on {sk_spec.name!r}: {links[sk_spec.name]} vs {sk_spec.directory}."
            )
        links[sk_spec.name] = sk_spec.directory
    return links


def select_extra_rules(profile: ResolvedProfile, base_profile: ResolvedProfile) -> list[str]:
    base_on = {r for r, item in base_profile.rules.items() if item.enabled}
    return [r for r, item in profile.rules.items() if item.enabled and r not in base_on]
