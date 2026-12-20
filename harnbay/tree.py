from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .catalog import Catalog, read_plugin_meta, resolve_skills_dir
from .diagram import short_home_path
from .models import CONFIG_FILENAME, VALID_CLIENTS, MarketplaceSource, ResolvedItem, ResolvedProfile
from .preview import resolve_item_source
from .registry_ops import find_toml_section_line
from .store import Store


@dataclass(frozen=True)
class TreeNode:
    node_id: str
    parent_id: str | None
    depth: int
    kind: str
    # kinds: "root" | "marketplace" | "plugin" | "plugin_skill" | "plugin_mcp"
    #        | "mcp" | "mcp_variant" | "rule_base" | "rule" | "rule_variant"
    #        | "standalone_skill" | "config_group" | "config_item"
    title: str
    subtitle: str = ""
    has_children: bool = False
    expanded: bool = False
    is_native: bool = False
    origin_registry: str | None = None
    overridden_registries: tuple[str, ...] = ()
    section: str | None = None
    key: str | None = None
    variant: str | None = None
    variants_available: tuple[str, ...] = ()
    enabled: bool = False
    partial_summary: str = ""
    local_value: bool | str | None = None
    source_label: str = ""
    tags: tuple[str, ...] = ()
    targets: tuple[str, ...] = VALID_CLIENTS
    edit_path: Path | None = None
    edit_line: int | None = None
    toml_headers: tuple[str, ...] = ()
    preview_title: str = ""
    preview_body: str = ""


@dataclass
class _RawNode:
    node: TreeNode
    children: list[_RawNode]


def _discover_profiles_by_registry(catalog: Catalog, reg_filter: str | None) -> list[tuple[str, str, Path]]:
    out: list[tuple[str, str, Path]] = []
    for rspec in catalog.registries:
        if reg_filter and rspec.name != reg_filter:
            continue
        pdir = rspec.root_dir / "profiles"
        if not pdir.is_dir():
            continue
        for fp in sorted(pdir.glob("*.toml")):
            pname = fp.name[: -len(".harnbay.toml")] if fp.name.endswith(".harnbay.toml") else fp.stem
            out.append((rspec.name, pname, fp.resolve()))
    return out


def _reg_catalog_map(catalog: Catalog) -> dict[str, Path]:
    return {r.name: r.catalog_path.resolve() for r in catalog.registries}


def _node_matches_query_and_filter(
    n: TreeNode,
    *,
    mode: str,
    filter_name: str,
    query: str,
) -> bool:
    if n.kind == "root":
        return False
    if mode == "project":
        if filter_name == "Enabled":
            if n.section is None or not (n.enabled or bool(n.partial_summary)):
                return False
            if n.kind in ("mcp_variant", "rule_variant") and not n.enabled:
                return False
        elif filter_name == "Available":
            if n.kind not in ("unpicked_plugin", "unpicked_skill", "unpicked_mcp", "external_plugin"):
                if n.section is None or n.enabled:
                    return False
        elif filter_name == "Local":
            if n.local_value is None:
                return False

    q = query.strip().lower()
    if not q:
        return True
    if q.startswith("#"):
        tq = q[1:]
        return any(tq in tg.lower() for tg in n.tags)
    hay = " ".join(
        part
        for part in (
            n.title,
            n.subtitle,
            n.key or "",
            n.variant or "",
            n.origin_registry or "",
            *n.tags,
        )
        if part
    ).lower()
    return q in hay


_UNPICKED_MP_CACHE: dict[tuple[Path, tuple[str, ...], float], list[_RawNode]] = {}


def _scan_unpicked_marketplace_nodes(mp_src: MarketplaceSource) -> list[_RawNode]:
    """Scan plugins in `mp_src` that are currently excluded by `pick = [...]` (cached by mtime)."""
    if not mp_src.fetched or not mp_src.root_dir.is_dir():
        return []
    mp_json_path = (mp_src.root_dir / ".claude-plugin" / "marketplace.json").resolve()
    if not mp_json_path.is_file():
        return []
    mtime = mp_json_path.stat().st_mtime
    cache_key = (mp_json_path, mp_src.pick, mtime)
    cached = _UNPICKED_MP_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        mp_data = json.loads(mp_json_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    entries = mp_data.get("plugins") if isinstance(mp_data, dict) else None
    if not isinstance(entries, list):
        return []

    wanted = set(mp_src.pick) if mp_src.pick else None
    local_unpicked: list[_RawNode] = []
    external_entries: list[_RawNode] = []

    for entry in sorted(
        (e for e in entries if isinstance(e, dict) and isinstance(e.get("name"), str)),
        key=lambda x: x["name"],
    ):
        pname = entry["name"]
        src_rel = entry.get("source")
        if isinstance(src_rel, str):
            if wanted is None or pname in wanted:
                continue
            pdir = (mp_src.root_dir / src_rel).resolve()
            if not pdir.is_relative_to(mp_src.root_dir) or not pdir.is_dir():
                continue
            meta = read_plugin_meta(pname, pdir)
            desc = meta["description"] or str(entry.get("description") or "")
            author = meta["author"]
            if not author:
                raw_a = entry.get("author")
                author = raw_a.get("name", "") if isinstance(raw_a, dict) else str(raw_a or "")

            children: list[_RawNode] = []
            sdir = resolve_skills_dir(pdir, meta["raw"])
            sk_names: list[str] = []
            if sdir is not None and sdir.is_relative_to(pdir):
                for sk_md in sorted(sdir.glob("*/SKILL.md")):
                    sk_folder = sk_md.parent.resolve()
                    if not sk_folder.is_relative_to(pdir):
                        continue
                    sk_names.append(sk_folder.name)
                    children.append(
                        _RawNode(
                            TreeNode(
                                node_id=f"unpicked_skill:{pname}@{mp_src.name}:{sk_folder.name}",
                                parent_id=f"unpicked_plugin:{pname}@{mp_src.name}",
                                depth=3,
                                kind="unpicked_skill",
                                title=sk_folder.name,
                                is_native=False,
                                origin_registry=mp_src.origin_registry,
                                key=f"{pname}:{sk_folder.name}",
                                variant=mp_src.name,
                                source_label="not in pick",
                                preview_title=f"Skill `{sk_folder.name}` (in unpicked plugin `{pname}@{mp_src.name}`)",
                                preview_body=sk_md.read_text(encoding="utf-8"),
                            ),
                            [],
                        )
                    )

            mcp_names: list[str] = []
            mcp_fp = pdir / ".mcp.json"
            if mcp_fp.is_file():
                try:
                    mdata = json.loads(mcp_fp.read_text(encoding="utf-8"))
                    srvs = mdata.get("mcpServers", mdata) if isinstance(mdata, dict) else {}
                    if isinstance(srvs, dict):
                        for srv_nm, srv_cfg in sorted(srvs.items()):
                            mcp_names.append(srv_nm)
                            children.append(
                                _RawNode(
                                    TreeNode(
                                        node_id=f"unpicked_mcp:{pname}@{mp_src.name}:{srv_nm}",
                                        parent_id=f"unpicked_plugin:{pname}@{mp_src.name}",
                                        depth=3,
                                        kind="unpicked_mcp",
                                        title=f"mcp: {srv_nm}",
                                        is_native=False,
                                        origin_registry=mp_src.origin_registry,
                                        key=srv_nm,
                                        variant=mp_src.name,
                                        source_label="not in pick",
                                        preview_title=f"Bundled MCP `{srv_nm}` (in unpicked `{pname}@{mp_src.name}`)",
                                        preview_body=json.dumps({srv_nm: srv_cfg}, indent=2, ensure_ascii=False),
                                    ),
                                    [],
                                )
                            )
                except json.JSONDecodeError:
                    pass

            bits: list[str] = []
            if sk_names:
                bits.append(f"{len(sk_names)} sk")
            if mcp_names:
                bits.append(f"{len(mcp_names)} mcp")
            bits.append("not in pick")
            prev_lines = [
                f"Plugin      : {pname}@{mp_src.name} (excluded by `pick`)",
                f"Registry    : {mp_src.origin_registry}",
                f"Version     : {meta['version']}",
            ]
            if author:
                prev_lines.append(f"Author      : {author}")
            if desc:
                prev_lines.append(f"Description : {desc}")
            prev_lines.extend(
                [
                    f"Skills      : {', '.join(sk_names) if sk_names else '(none)'}",
                    f"Bundled MCP : {', '.join(mcp_names) if mcp_names else '(none)'}",
                    "",
                    f"Status: Hidden by `pick = [...]` on `{mp_src.name}` in {mp_src.origin_registry}/catalog.toml.",
                    "To add to your catalog: switch to Registry Studio [g] and press [i] on this plugin,",
                    f"or run:  hb registry pick {mp_src.name} +{pname}",
                ]
            )
            local_unpicked.append(
                _RawNode(
                    TreeNode(
                        node_id=f"unpicked_plugin:{pname}@{mp_src.name}",
                        parent_id=f"mp:{mp_src.name}",
                        depth=2,
                        kind="unpicked_plugin",
                        title=pname,
                        subtitle=f"({', '.join(bits)})",
                        has_children=bool(children),
                        is_native=False,
                        origin_registry=mp_src.origin_registry,
                        key=pname,
                        variant=mp_src.name,
                        source_label="not in pick",
                        preview_title=f"Unpicked Plugin `{pname}@{mp_src.name}`",
                        preview_body="\n".join(prev_lines),
                    ),
                    children,
                )
            )
        elif isinstance(src_rel, dict):
            ext_url = str(src_rel.get("url") or "")
            ext_sub = str(src_rel.get("path") or "")
            ext_ref = str(src_rel.get("ref") or "")
            raw_a = entry.get("author")
            author_s = raw_a.get("name", "") if isinstance(raw_a, dict) else str(raw_a or "")
            ext_lines = [
                f"External Entry : {pname} (listed in `{mp_src.name}` directory)",
                f"Category       : {entry.get('category') or '(unspecified)'}",
            ]
            if author_s:
                ext_lines.append(f"Author         : {author_s}")
            if entry.get("homepage"):
                ext_lines.append(f"Homepage       : {entry['homepage']}")
            if ext_url:
                ext_lines.append(f"Git Repository : {ext_url}")
            if ext_sub:
                ext_lines.append(f"Subdirectory   : {ext_sub}")
            if ext_ref:
                ext_lines.append(f"Git Ref        : {ext_ref}")
            if entry.get("description"):
                ext_lines.extend(["", str(entry["description"])])
            ext_lines.extend(
                [
                    "",
                    "Note: This plugin lives in an external third-party Git repository (not bundled inside this marketplace clone).",
                    "Add its Git repository under [sources.marketplaces] in catalog.toml if you want harnbay to manage it.",
                ]
            )
            external_entries.append(
                _RawNode(
                    TreeNode(
                        node_id=f"external_plugin:{pname}@{mp_src.name}",
                        parent_id=f"mp:{mp_src.name}",
                        depth=2,
                        kind="external_plugin",
                        title=pname,
                        subtitle="(external git)",
                        has_children=False,
                        is_native=False,
                        origin_registry=mp_src.origin_registry,
                        key=pname,
                        variant=mp_src.name,
                        source_label="external",
                        preview_title=f"External Directory Entry `{pname}`",
                        preview_body="\n".join(ext_lines),
                    ),
                    [],
                )
            )

    result = [*local_unpicked, *external_entries]
    _UNPICKED_MP_CACHE[cache_key] = result
    return result


def build_hierarchy_tree(
    catalog: Catalog,
    store: Store,
    *,
    mode: str,  # "project" | "studio"
    expanded_ids: set[str],
    default_expanded_Ready: bool,
    profile: ResolvedProfile | None = None,
    local_sections: dict[str, dict[str, Any]] | None = None,
    source_label_fn: Any = None,
    registry_filter: str | None = None,
    filter_name: str = "All",
    search_query: str = "",
    show_unpicked: bool = False,
) -> tuple[list[TreeNode], set[str]]:
    """Build flattened visible tree rows for either Project TUI or Registry Studio."""
    reg_cats = _reg_catalog_map(catalog)
    default_cat = catalog.default_write_registry().catalog_path.resolve()
    loc_secs = local_sections or {}
    has_query_or_filter = bool(search_query.strip()) or (mode == "project" and filter_name != "All")

    if not default_expanded_Ready:
        expanded_ids = set(expanded_ids) | {"root:plugins", "root:mcp", "root:rules", "root:skills", "root:config"}
        for mp_name in catalog.marketplaces:
            expanded_ids.add(f"mp:{mp_name}")
        if profile is not None:
            for d_plug in profile.decomposed_plugins:
                for pspec in catalog.plugins_by_name.get(d_plug, ()):
                    expanded_ids.add(f"plugin:{pspec.full_id}")

    def _loc_val(sec: str, key: str) -> Any:
        tbl = loc_secs.get(sec, {})
        if key in tbl:
            return tbl[key]
        if sec == "skills" and ":" in key:
            short_k = key.split(":", 1)[1]
            if short_k in tbl and len(catalog.skills_by_short_name.get(short_k, ())) == 1:
                return tbl[short_k]
        return None

    def _src_lbl(item: ResolvedItem | None, loc_v: Any) -> str:
        if item is None or source_label_fn is None:
            return ""
        return str(source_label_fn(item, loc_v))

    roots: list[_RawNode] = []

    # ── 1. Marketplaces & Plugins (strictly read-only content, registry-owned declaration) ──
    mp_children: list[_RawNode] = []
    for mp_name, mp_src in sorted(catalog.marketplaces.items()):
        if registry_filter and mp_src.origin_registry != registry_filter:
            continue
        mp_cat = reg_cats.get(mp_src.origin_registry, default_cat)
        mp_line = find_toml_section_line(mp_cat, (f"sources.marketplaces.{mp_name}", "sources.marketplaces"))
        mp_plugins = sorted(
            (p for p in catalog.plugins_by_id.values() if p.marketplace == mp_name),
            key=lambda x: x.name,
        )

        p_nodes: list[_RawNode] = []
        for pspec in mp_plugins:
            p_item = profile.plugins.get(pspec.name) if profile else None
            p_loc = _loc_val("plugins", pspec.name)
            is_selected_mp = (
                p_item is not None
                and p_item.enabled
                and (p_item.variant or catalog.plugins_by_name[pspec.name][0].marketplace) == mp_name
            )
            partial_str = ""
            if profile and is_selected_mp and pspec.name in profile.decomposed_plugins:
                on_sk = sum(1 for sk in pspec.skills if profile.skills[sk].enabled)
                partial_str = f"{on_sk}/{len(pspec.skills)}"

            pl_children: list[_RawNode] = []
            for sk_key in pspec.skills:
                sk_spec = catalog.skills[sk_key]
                sk_item = profile.skills.get(sk_key) if profile else None
                sk_loc = _loc_val("skills", sk_key)
                sk_drv_sub = (
                    f"[drivers:{','.join(sk_spec.targets)}]"
                    if set(sk_spec.targets) != set(VALID_CLIENTS)
                    else ""
                )
                sk_node = TreeNode(
                    node_id=f"plugin_skill:{pspec.full_id}:{sk_key}",
                    parent_id=f"plugin:{pspec.full_id}",
                    depth=3,
                    kind="plugin_skill",
                    title=sk_spec.name,
                    subtitle=sk_drv_sub,
                    is_native=False,
                    origin_registry=pspec.origin_registry,
                    section="skills",
                    key=sk_key,
                    enabled=bool(sk_item and sk_item.enabled),
                    local_value=sk_loc,
                    source_label=_src_lbl(sk_item, sk_loc),
                    tags=sk_spec.tags,
                    targets=sk_spec.targets,
                )
                pl_children.append(_RawNode(sk_node, []))

            for srv_name in pspec.mcp_servers:
                m_item = profile.mcp.get(srv_name) if profile else None
                m_loc = _loc_val("mcp", srv_name)
                expected_v = catalog.expected_plugin_mcp_variant(pspec.name, srv_name)
                m_on = bool(
                    m_item
                    and m_item.enabled
                    and (expected_v is None or m_item.variant == expected_v)
                )
                raw_cfg = pspec.raw_mcp.get(srv_name)
                mcp_json_fp = pspec.directory / ".mcp.json"
                pm_preview = (
                    json.dumps({srv_name: raw_cfg}, indent=2, ensure_ascii=False)
                    if raw_cfg
                    else (mcp_json_fp.read_text(encoding="utf-8") if mcp_json_fp.is_file() else "(bundled plugin MCP)")
                )
                pm_node = TreeNode(
                    node_id=f"plugin_mcp:{pspec.full_id}:{srv_name}",
                    parent_id=f"plugin:{pspec.full_id}",
                    depth=3,
                    kind="plugin_mcp",
                    title=f"mcp: {srv_name}",
                    subtitle=f"@{expected_v}" if expected_v and expected_v != "default" else "",
                    is_native=False,
                    origin_registry=pspec.origin_registry,
                    section="mcp",
                    key=srv_name,
                    variant=expected_v,
                    variants_available=tuple(sorted(catalog.mcp[srv_name].variants))
                    if srv_name in catalog.mcp and len(catalog.mcp[srv_name].variants) > 1
                    else (),
                    enabled=m_on,
                    local_value=m_loc,
                    source_label=_src_lbl(m_item, m_loc),
                    tags=m_item.tags if m_item else pspec.tags,
                    preview_title=f"Bundled MCP `{srv_name}` in {pspec.full_id}",
                    preview_body=pm_preview,
                )
                pl_children.append(_RawNode(pm_node, []))

            provs = catalog.plugins_by_name.get(pspec.name, ())
            p_var_opts = tuple(p.marketplace for p in provs) if len(provs) > 1 else ()
            cnt_bits: list[str] = []
            if pspec.skills:
                cnt_bits.append(f"{len(pspec.skills)} sk")
            if pspec.mcp_servers:
                cnt_bits.append(f"{len(pspec.mcp_servers)} mcp")
            if pspec.has_hooks:
                cnt_bits.append("hook")
            if set(pspec.targets) != set(VALID_CLIENTS):
                cnt_bits.append("drivers:" + ",".join(pspec.targets))
            p_sub = f"({', '.join(cnt_bits)})" if cnt_bits else ""

            p_node = TreeNode(
                node_id=f"plugin:{pspec.full_id}",
                parent_id=f"mp:{mp_name}",
                depth=2,
                kind="plugin",
                title=pspec.name,
                subtitle=p_sub,
                has_children=bool(pl_children),
                is_native=False,
                origin_registry=pspec.origin_registry,
                section="plugins",
                key=pspec.name,
                variant=mp_name,
                variants_available=p_var_opts,
                enabled=bool(is_selected_mp),
                partial_summary=partial_str,
                local_value=p_loc,
                source_label=_src_lbl(p_item, p_loc),
                tags=pspec.tags,
                targets=pspec.targets,
            )
            p_nodes.append(_RawNode(p_node, pl_children))

        picked_titles = [n.node.title for n in p_nodes]
        picked_count = len(p_nodes)
        extra_unpicked = _scan_unpicked_marketplace_nodes(mp_src) if show_unpicked else []
        if extra_unpicked:
            p_nodes.extend(extra_unpicked)

        if mp_src.pick:
            if mp_src.total_local_plugins and mp_src.total_local_plugins > picked_count:
                pick_note = f"{picked_count}/{mp_src.total_local_plugins} picked"
            else:
                pick_note = f"pick={len(mp_src.pick)}"
            if extra_unpicked:
                pick_note += " · all shown"
        else:
            pick_note = f"{picked_count} plugins"
            if extra_unpicked:
                pick_note += f" +{len(extra_unpicked)} ext"
        if not mp_src.fetched:
            pick_note += ", lazy"
        mp_preview = [
            f"Marketplace : {mp_name}",
            f"Registry    : {mp_src.origin_registry}",
            f"Source kind : {mp_src.kind} ({mp_src.location})",
            f"Fetched     : {'yes' if mp_src.fetched else 'no (clones on demand)'}",
            f"Pick filter : {', '.join(mp_src.pick) if mp_src.pick else '(all local plugins)'}",
            f"Tags        : {' '.join('#' + t for t in mp_src.tags) if mp_src.tags else '(none)'}",
            f"Active list : {', '.join(picked_titles) or '(none)'}",
        ]
        if mp_src.unpicked_plugins:
            shown_unpicked = list(mp_src.unpicked_plugins[:20])
            more_note = (
                f" (+{len(mp_src.unpicked_plugins) - 20} more)"
                if len(mp_src.unpicked_plugins) > 20
                else ""
            )
            mp_preview.append(
                f"Not picked  : {', '.join(shown_unpicked)}{more_note} ({len(mp_src.unpicked_plugins)} hidden by pick)"
            )
        mp_preview.extend(
            [
                "",
                "Note: Plugin & skill files belong to their marketplace repository (read-only in harnbay).",
                "Press [a] in TUI to show/hide unpicked plugins, or [i] in Registry Studio to edit `pick = [...]`.",
            ]
        )
        mp_node = TreeNode(
            node_id=f"mp:{mp_name}",
            parent_id="root:plugins",
            depth=1,
            kind="marketplace",
            title=mp_name,
            subtitle=f"[{pick_note}]",
            has_children=bool(p_nodes),
            is_native=False,
            origin_registry=mp_src.origin_registry,
            overridden_registries=mp_src.overridden_registries,
            key=mp_name,
            tags=mp_src.tags,
            edit_path=mp_cat if mode == "studio" else None,
            edit_line=mp_line if mode == "studio" else None,
            preview_title=f"Marketplace `{mp_name}`",
            preview_body="\n".join(mp_preview),
        )
        mp_children.append(_RawNode(mp_node, p_nodes))

    total_pl = sum(
        sum(1 for ch in mp_n.children if ch.node.kind == "plugin")
        for mp_n in mp_children
    )
    extra_pl = sum(
        sum(1 for ch in mp_n.children if ch.node.kind != "plugin")
        for mp_n in mp_children
    )
    on_pl = (
        sum(1 for it in profile.plugins.values() if it.enabled)
        if profile
        else total_pl
    )
    extra_note = f" +{extra_pl} unpicked" if extra_pl else ""
    pl_root_sub = (
        f"({on_pl}/{total_pl}{extra_note})"
        if mode == "project"
        else f"({total_pl} plugins{extra_note} in {len(mp_children)} marketplaces)"
    )
    roots.append(
        _RawNode(
            TreeNode(
                node_id="root:plugins",
                parent_id=None,
                depth=0,
                kind="root",
                title="1: Plugins & Marketplaces",
                subtitle=pl_root_sub,
                has_children=bool(mp_children),
                preview_title="Plugins & Marketplaces (Read-Only Content)",
                preview_body=(
                    "Plugins, skills, and hooks are authored inside their own marketplace repositories.\n"
                    "In Project TUI: expand any plugin to inspect its skills/MCPs or disable individual skills.\n"
                    "In Registry Studio: inspect full contents, edit #tag overrides [t], or edit [sources.marketplaces] [o]."
                ),
            ),
            mp_children,
        )
    )

    # ── 2. Registry-Native MCP Servers (`catalog.toml` `[mcp.*]`) ──
    mcp_children: list[_RawNode] = []
    for srv_name, entry in sorted(catalog.mcp.items()):
        if not entry.declared_in_catalog:
            continue
        matching_vars = [
            (vn, vs)
            for vn, vs in sorted(entry.variants.items())
            if not registry_filter or vs.origin_registry == registry_filter
        ]
        if not matching_vars:
            continue

        m_item = profile.mcp.get(srv_name) if profile else None
        m_loc = _loc_val("mcp", srv_name)
        all_var_names = tuple(sorted(entry.variants))
        is_multi = len(entry.variants) > 1 or entry.default_variant is None or ("default" not in entry.variants)

        if not is_multi:
            _, vs = matching_vars[0]
            v_cat = reg_cats.get(vs.origin_registry, default_cat)
            v_line = find_toml_section_line(v_cat, (f"mcp.{srv_name}",))
            mcp_children.append(
                _RawNode(
                    TreeNode(
                        node_id=f"mcp:{srv_name}",
                        parent_id="root:mcp",
                        depth=1,
                        kind="mcp",
                        title=srv_name,
                        subtitle=f"({vs.via_label})",
                        is_native=True,
                        origin_registry=vs.origin_registry,
                        overridden_registries=vs.overridden_registries,
                        section="mcp",
                        key=srv_name,
                        variant="default",
                        enabled=bool(m_item and m_item.enabled),
                        local_value=m_loc,
                        source_label=_src_lbl(m_item, m_loc),
                        tags=vs.tags,
                        edit_path=v_cat,
                        edit_line=v_line,
                        toml_headers=(f"mcp.{srv_name}",),
                    ),
                    [],
                )
            )
        else:
            var_nodes: list[_RawNode] = []
            for vn, vs in matching_vars:
                v_cat = reg_cats.get(vs.origin_registry, default_cat)
                v_line = find_toml_section_line(v_cat, (f"mcp.{srv_name}.variants.{vn}", f"mcp.{srv_name}"))
                is_active_v = bool(m_item and m_item.enabled and m_item.variant == vn)
                v_loc = m_loc if m_loc == f"@{vn}" else None
                var_nodes.append(
                    _RawNode(
                        TreeNode(
                            node_id=f"mcp_var:{srv_name}@{vn}",
                            parent_id=f"mcp:{srv_name}",
                            depth=2,
                            kind="mcp_variant",
                            title=f"@{vn}",
                            subtitle=f"({vs.via_label})",
                            is_native=True,
                            origin_registry=vs.origin_registry,
                            overridden_registries=vs.overridden_registries,
                            section="mcp",
                            key=srv_name,
                            variant=vn,
                            variants_available=all_var_names,
                            enabled=is_active_v,
                            local_value=v_loc,
                            source_label=_src_lbl(m_item, v_loc) if is_active_v else ("● Here" if v_loc is not None else "Off"),
                            tags=vs.tags,
                            edit_path=v_cat,
                            edit_line=v_line,
                            toml_headers=(f"mcp.{srv_name}.variants.{vn}",),
                            preview_title=f"mcp.{srv_name}@{vn}",
                        ),
                        [],
                    )
                )
            first_vs = matching_vars[0][1]
            p_cat = reg_cats.get(first_vs.origin_registry, default_cat)
            p_line = find_toml_section_line(p_cat, (f"mcp.{srv_name}",))
            regs_str = "/".join(dict.fromkeys(vs.origin_registry for _, vs in matching_vars))
            mcp_children.append(
                _RawNode(
                    TreeNode(
                        node_id=f"mcp:{srv_name}",
                        parent_id="root:mcp",
                        depth=1,
                        kind="mcp",
                        title=srv_name,
                        subtitle=f"(@{m_item.variant})" if (m_item and m_item.enabled and m_item.variant) else f"({len(matching_vars)} variants)",
                        has_children=True,
                        is_native=True,
                        origin_registry=regs_str,
                        section="mcp",
                        key=srv_name,
                        variant=m_item.variant if m_item else None,
                        variants_available=all_var_names,
                        enabled=bool(m_item and m_item.enabled),
                        local_value=m_loc,
                        source_label=_src_lbl(m_item, m_loc),
                        tags=m_item.tags if m_item else (),
                        edit_path=p_cat,
                        edit_line=p_line,
                        toml_headers=tuple(f"mcp.{srv_name}.variants.{vn}" for vn, _ in matching_vars),
                    ),
                    var_nodes,
                )
            )

    on_decl_mcp = (
        sum(1 for srv, it in profile.mcp.items() if it.enabled and catalog.mcp[srv].declared_in_catalog)
        if profile
        else len(mcp_children)
    )
    mcp_root_sub = f"({on_decl_mcp}/{len(mcp_children)})" if mode == "project" else f"({len(mcp_children)} servers)"
    roots.append(
        _RawNode(
            TreeNode(
                node_id="root:mcp",
                parent_id=None,
                depth=0,
                kind="root",
                title="2: MCP Servers",
                subtitle=mcp_root_sub,
                has_children=bool(mcp_children),
                preview_title="Registry-Native MCP Servers",
                preview_body=(
                    "Standalone and multi-variant (@work / @personal / @local) MCP servers declared in catalog.toml.\n"
                    "Secrets are isolated per server via generated 0700 launchers in ~/.harnbay/store/launchers/."
                ),
            ),
            mcp_children,
        )
    )

    # ── 3. Rules (Registry-Native Markdown + `@variants`) ──
    rule_children: list[_RawNode] = []
    if mode == "studio" and catalog.base_rule_file and catalog.base_rule_file.is_file():
        b_reg = catalog.base_rule_registry or "default"
        if not registry_filter or b_reg == registry_filter:
            rule_children.append(
                _RawNode(
                    TreeNode(
                        node_id="rule_base:base",
                        parent_id="root:rules",
                        depth=1,
                        kind="rule_base",
                        title="base",
                        subtitle="(always-on global instructions)",
                        is_native=True,
                        origin_registry=b_reg,
                        edit_path=catalog.base_rule_file,
                        edit_line=1,
                        preview_title=f"Base Rule ({short_home_path(catalog.base_rule_file, catalog.home_dir)})",
                        preview_body=catalog.base_rule_file.read_text(encoding="utf-8"),
                    ),
                    [],
                )
            )

    for rname, rentry in sorted(catalog.rules.items()):
        matching_rvars = [
            (vn, vs)
            for vn, vs in sorted(rentry.variants.items())
            if not registry_filter or vs.origin_registry == registry_filter
        ]
        if not matching_rvars:
            continue
        r_item = profile.rules.get(rname) if profile else None
        r_loc = _loc_val("rules", rname)
        all_r_vars = tuple(sorted(rentry.variants))
        is_r_multi = len(rentry.variants) > 1 or rentry.default_variant is None or ("default" not in rentry.variants)

        if not is_r_multi:
            _, vs = matching_rvars[0]
            rule_children.append(
                _RawNode(
                    TreeNode(
                        node_id=f"rule:{rname}",
                        parent_id="root:rules",
                        depth=1,
                        kind="rule",
                        title=rname,
                        is_native=vs.is_native,
                        origin_registry=vs.origin_registry,
                        overridden_registries=vs.overridden_registries,
                        section="rules",
                        key=rname,
                        variant="default",
                        enabled=bool(r_item and r_item.enabled),
                        local_value=r_loc,
                        source_label=_src_lbl(r_item, r_loc),
                        tags=vs.tags,
                        edit_path=vs.path if vs.is_native else None,
                        edit_line=1 if vs.is_native else None,
                        toml_headers=(f"rules.{rname}",),
                    ),
                    [],
                )
            )
        else:
            rvar_nodes: list[_RawNode] = []
            for vn, vs in matching_rvars:
                is_act_rv = bool(r_item and r_item.enabled and r_item.variant == vn)
                rv_loc = r_loc if r_loc == f"@{vn}" else None
                rvar_nodes.append(
                    _RawNode(
                        TreeNode(
                            node_id=f"rule_var:{rname}@{vn}",
                            parent_id=f"rule:{rname}",
                            depth=2,
                            kind="rule_variant",
                            title=f"@{vn}",
                            subtitle=f"({vs.path.name})",
                            is_native=vs.is_native,
                            origin_registry=vs.origin_registry,
                            overridden_registries=vs.overridden_registries,
                            section="rules",
                            key=rname,
                            variant=vn,
                            variants_available=all_r_vars,
                            enabled=is_act_rv,
                            local_value=rv_loc,
                            source_label=_src_lbl(r_item, rv_loc) if is_act_rv else ("● Here" if rv_loc is not None else "Off"),
                            tags=vs.tags,
                            edit_path=vs.path if vs.is_native else None,
                            edit_line=1 if vs.is_native else None,
                            toml_headers=(f"rules.{rname}.variants.{vn}",),
                            preview_title=f"rules.{rname}@{vn}",
                        ),
                        [],
                    )
                )
            regs_r_str = "/".join(dict.fromkeys(vs.origin_registry for _, vs in matching_rvars))
            active_vs = (
                rentry.variants[r_item.variant]
                if (r_item and r_item.enabled and r_item.variant and r_item.variant in rentry.variants)
                else matching_rvars[0][1]
            )
            rule_children.append(
                _RawNode(
                    TreeNode(
                        node_id=f"rule:{rname}",
                        parent_id="root:rules",
                        depth=1,
                        kind="rule",
                        title=rname,
                        subtitle=f"(@{r_item.variant})" if (r_item and r_item.enabled and r_item.variant) else f"({len(matching_rvars)} variants)",
                        has_children=True,
                        is_native=all(vs.is_native for _, vs in matching_rvars),
                        origin_registry=regs_r_str,
                        section="rules",
                        key=rname,
                        variant=r_item.variant if r_item else None,
                        variants_available=all_r_vars,
                        enabled=bool(r_item and r_item.enabled),
                        local_value=r_loc,
                        source_label=_src_lbl(r_item, r_loc),
                        tags=r_item.tags if r_item else (),
                        edit_path=active_vs.path if active_vs.is_native else None,
                        edit_line=1 if active_vs.is_native else None,
                        toml_headers=tuple(f"rules.{rname}.variants.{vn}" for vn, _ in matching_rvars),
                    ),
                    rvar_nodes,
                )
            )

    on_rules = sum(1 for it in profile.rules.values() if it.enabled) if profile else len(rule_children)
    rules_root_sub = f"({on_rules}/{len(catalog.rules)})" if mode == "project" else f"({len(rule_children)} entries)"
    roots.append(
        _RawNode(
            TreeNode(
                node_id="root:rules",
                parent_id=None,
                depth=0,
                kind="root",
                title="3: Rules",
                subtitle=rules_root_sub,
                has_children=bool(rule_children),
                preview_title="Registry-Native Rules",
                preview_body=(
                    "Cross-client Markdown rules stored natively inside harnbay registries.\n"
                    "Delivered as canonical symlinks in Claude Code (.claude/rules/harnbay/) and Antigravity (.agents/rules/),\n"
                    "and rendered with @./... import expansion for OpenAI Codex."
                ),
            ),
            rule_children,
        )
    )

    # ── 4. Standalone Skills (only if any standalone non-plugin `[skills]` exist) ──
    standalone_skills = [
        sk
        for sk in sorted(catalog.skills.values(), key=lambda s: s.key)
        if sk.plugin is None and (not registry_filter or sk.origin_registry == registry_filter)
    ]
    if standalone_skills:
        sk_nodes: list[_RawNode] = []
        for sk in standalone_skills:
            sk_item = profile.skills.get(sk.key) if profile else None
            sk_loc = _loc_val("skills", sk.key)
            sk_md = sk.directory / "SKILL.md"
            st_sub = f"[drivers:{','.join(sk.targets)}]" if set(sk.targets) != set(VALID_CLIENTS) else ""
            sk_nodes.append(
                _RawNode(
                    TreeNode(
                        node_id=f"standalone_skill:{sk.key}",
                        parent_id="root:skills",
                        depth=1,
                        kind="standalone_skill",
                        title=sk.key,
                        subtitle=st_sub,
                        is_native=sk.is_native,
                        origin_registry=sk.origin_registry,
                        section="skills",
                        key=sk.key,
                        enabled=bool(sk_item and sk_item.enabled),
                        local_value=sk_loc,
                        source_label=_src_lbl(sk_item, sk_loc),
                        tags=sk.tags,
                        targets=sk.targets,
                        edit_path=sk_md if sk.is_native else None,
                        edit_line=1 if sk.is_native else None,
                    ),
                    [],
                )
            )
        roots.append(
            _RawNode(
                TreeNode(
                    node_id="root:skills",
                    parent_id=None,
                    depth=0,
                    kind="root",
                    title="4: Standalone Skills",
                    subtitle=f"({len(sk_nodes)})",
                    has_children=True,
                    preview_title="Standalone Skills",
                    preview_body="Standalone SKILL.md directories outside plugin marketplaces.",
                ),
                sk_nodes,
            )
        )

    # ── 5. Compact Registry Config (`runners`, `policy`, `deps`, `profiles`) — Studio mode only ──
    if mode == "studio":
        cfg_children: list[_RawNode] = []

        # Runners & install launchers
        runner_leaves: list[_RawNode] = []
        for rname, rspec in sorted(catalog.runners.items()):
            if registry_filter and rspec.origin_registry != registry_filter:
                continue
            r_cat = reg_cats.get(rspec.origin_registry, default_cat)
            r_line = find_toml_section_line(r_cat, (f"runners.{rname}",))
            r_prev = [
                f"Runner    : {rname}",
                f"Registry  : {rspec.origin_registry}",
                f"Command   : {rspec.command} {' '.join(rspec.args)}".strip(),
                f"Tags      : {' '.join('#' + t for t in rspec.tags) if rspec.tags else '(none)'}",
                f"Auto rule : {rspec.auto_rule or '(none)'}",
            ]
            runner_leaves.append(
                _RawNode(
                    TreeNode(
                        node_id=f"cfg_runner:{rname}",
                        parent_id="cfg:runners",
                        depth=2,
                        kind="config_item",
                        title=f"runner: {rname}",
                        subtitle=rspec.command,
                        is_native=True,
                        origin_registry=rspec.origin_registry,
                        tags=rspec.tags,
                        edit_path=r_cat,
                        edit_line=r_line,
                        preview_title=f"Runner `{rname}`",
                        preview_body="\n".join(r_prev),
                    ),
                    [],
                )
            )
        for dst_name, src_fp in sorted(catalog.install_launchers.items()):
            owner_reg = next(
                (r.name for r in catalog.registries if src_fp.resolve().is_relative_to(r.root_dir)),
                catalog.default_write_registry().name,
            )
            if registry_filter and owner_reg != registry_filter:
                continue
            runner_leaves.append(
                _RawNode(
                    TreeNode(
                        node_id=f"cfg_adapter:{dst_name}",
                        parent_id="cfg:runners",
                        depth=2,
                        kind="config_item",
                        title=f"adapter: {dst_name}",
                        subtitle=short_home_path(src_fp, catalog.home_dir),
                        is_native=True,
                        origin_registry=owner_reg,
                        edit_path=src_fp,
                        edit_line=1,
                        preview_title=f"Adapter `{dst_name}`",
                        preview_body=src_fp.read_text(encoding="utf-8") if src_fp.is_file() else "(missing)",
                    ),
                    [],
                )
            )
        if runner_leaves:
            cfg_children.append(
                _RawNode(
                    TreeNode(
                        node_id="cfg:runners",
                        parent_id="root:config",
                        depth=1,
                        kind="config_group",
                        title="Runners & Adapters",
                        subtitle=f"({len(runner_leaves)})",
                        has_children=True,
                        is_native=True,
                        preview_title="Runners & Adapter Scripts",
                        preview_body="Parameterized MCP transport runners (e.g. SSH bridges) and helper scripts installed into ~/.config/mcp/.",
                    ),
                    runner_leaves,
                )
            )

        # Policy
        pol = catalog.policy
        pol_reg = catalog.default_write_registry(registry_filter) if registry_filter else catalog.default_write_registry()
        pol_cat = pol_reg.catalog_path.resolve()
        pol_line = find_toml_section_line(pol_cat, ("policy", "policy.tag_paths", "policy.warn_over"))
        pol_lines = [
            f"Exclusive tags : {', '.join('#' + t for t in pol.exclusive_tags) if pol.exclusive_tags else '(none)'}",
            f"Conflict pairs : {', '.join(f'#{a}<->#{b}' for a, b in pol.conflicts) if pol.conflicts else '(none)'}",
            f"Warn thresholds: {json.dumps(pol.warn_over) if pol.warn_over else '(none)'}",
            "Tag path rules :",
        ]
        if pol.tag_paths:
            for tg, pats in sorted(pol.tag_paths.items()):
                pol_lines.append(f"  #{tg}: {', '.join(pats)}")
        else:
            pol_lines.append("  (none)")
        cfg_children.append(
            _RawNode(
                TreeNode(
                    node_id="cfg:policy",
                    parent_id="root:config",
                    depth=1,
                    kind="config_item",
                    title="Policy Guardrails ([policy])",
                    is_native=True,
                    origin_registry=pol_reg.name,
                    edit_path=pol_cat,
                    edit_line=pol_line,
                    preview_title="Tag Policy Guardrails ([policy])",
                    preview_body="\n".join(pol_lines),
                ),
                [],
            )
        )

        # Dependencies
        if catalog.deps:
            dep_lines = []
            for subj, dr in sorted(catalog.deps.items()):
                dep_lines.append(f"[deps.{json.dumps(subj)}]")
                if dr.requires:
                    dep_lines.append(f"  requires   = {json.dumps(list(dr.requires))}")
                if dr.recommends:
                    dep_lines.append(f"  recommends = {json.dumps(list(dr.recommends))}")
            dep_cat = pol_cat
            dep_line = find_toml_section_line(dep_cat, tuple(f"deps.{s}" for s in catalog.deps))
            cfg_children.append(
                _RawNode(
                    TreeNode(
                        node_id="cfg:deps",
                        parent_id="root:config",
                        depth=1,
                        kind="config_item",
                        title=f"Dependencies ([deps] · {len(catalog.deps)})",
                        is_native=True,
                        origin_registry=pol_reg.name,
                        edit_path=dep_cat,
                        edit_line=dep_line,
                        preview_title="Declared Item Dependencies ([deps])",
                        preview_body="\n".join(dep_lines),
                    ),
                    [],
                )
            )

        # Starter profiles
        prof_tuples = _discover_profiles_by_registry(catalog, registry_filter)
        if prof_tuples:
            prof_leaves = [
                _RawNode(
                    TreeNode(
                        node_id=f"cfg_profile:{r_nm}:{p_nm}",
                        parent_id="cfg:profiles",
                        depth=2,
                        kind="config_item",
                        title=f"{p_nm}{CONFIG_FILENAME}",
                        is_native=True,
                        origin_registry=r_nm,
                        edit_path=p_fp,
                        edit_line=1,
                        preview_title=f"Starter Profile `{p_nm}` ({r_nm})",
                        preview_body=p_fp.read_text(encoding="utf-8"),
                    ),
                    [],
                )
                for r_nm, p_nm, p_fp in prof_tuples
            ]
            cfg_children.append(
                _RawNode(
                    TreeNode(
                        node_id="cfg:profiles",
                        parent_id="root:config",
                        depth=1,
                        kind="config_group",
                        title="Starter Profiles",
                        subtitle=f"({len(prof_leaves)})",
                        has_children=True,
                        is_native=True,
                        preview_title="Starter Profiles (profiles/*.harnbay.toml)",
                        preview_body=f"Starter ~/{CONFIG_FILENAME} templates applied by `hb init --profile <name>` or `hb registry add --profile <name>`.",
                    ),
                    prof_leaves,
                )
            )

        roots.append(
            _RawNode(
                TreeNode(
                    node_id="root:config",
                    parent_id=None,
                    depth=0,
                    kind="root",
                    title="4: Registry Config",
                    subtitle=f"({len(cfg_children)} groups)",
                    has_children=bool(cfg_children),
                    preview_title="Registry Configuration (Runners, Policy, Deps, Profiles)",
                    preview_body="System-level registry tables in catalog.toml. Select any child and press [o] to open at its exact line in $EDITOR.",
                ),
                cfg_children,
            )
        )

    # Filter & flatten into visible list
    visible: list[TreeNode] = []

    def _subtree_has_match(rn: _RawNode) -> bool:
        if _node_matches_query_and_filter(rn.node, mode=mode, filter_name=filter_name, query=search_query):
            return True
        return any(_subtree_has_match(ch) for ch in rn.children)

    def _emit(rn: _RawNode, ancestor_matched: bool = False) -> None:
        n = rn.node
        self_match = _node_matches_query_and_filter(n, mode=mode, filter_name=filter_name, query=search_query)
        child_match = any(_subtree_has_match(ch) for ch in rn.children)

        if has_query_or_filter and not (self_match or child_match or ancestor_matched):
            return
        if n.kind == "root" and has_query_or_filter and not child_match:
            return

        is_exp = (n.node_id in expanded_ids) or (has_query_or_filter and child_match)
        emitted_node = TreeNode(**{**n.__dict__, "expanded": is_exp if n.has_children else False})
        visible.append(emitted_node)
        if n.has_children and is_exp:
            for ch in rn.children:
                _emit(ch, ancestor_matched=(ancestor_matched or self_match))

    for r_node in roots:
        _emit(r_node)

    return visible, expanded_ids


def resolve_tree_node_preview(
    catalog: Catalog,
    store: Store,
    node: TreeNode,
) -> tuple[Path | None, list[str]]:
    if node.preview_body:
        return node.edit_path, node.preview_body.splitlines()
    if node.section and node.key:
        var_arg = None if (node.kind in ("mcp", "rule") and node.has_children) else node.variant
        src_p, body = resolve_item_source(catalog, store, node.section, node.key, var_arg)
        return (node.edit_path or src_p), body.splitlines()
    return node.edit_path, ["(Select an item to preview its content)"]
