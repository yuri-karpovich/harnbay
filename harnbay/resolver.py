from __future__ import annotations

import fnmatch
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from .catalog import Catalog, merge_tags
from .models import (
    CONFIG_FILENAME,
    VALID_SECTIONS,
    ConfigError,
    MissingDep,
    PolicyConflictError,
    ProvenanceStep,
    ResolvedItem,
    ResolvedProfile,
)

VARIANT_VAL_RE = re.compile(r"^@([a-zA-Z0-9_][a-zA-Z0-9_:.+-]*)$")
_PARSED_LAYER_CACHE: dict[tuple[Path, bool], tuple[int, int, dict[str, Any]]] = {}


def _parse_layer_text(raw_text: str, path: Path, *, is_root: bool) -> dict[str, Any]:
    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc

    allowed_top = set(VALID_SECTIONS) | (set() if is_root else {"inherit"})
    extra = set(data.keys()) - allowed_top
    if extra:
        bad = sorted(extra)[0]
        raise ConfigError(
            f"Unsupported top-level key {bad!r} in {path}. Only [plugins], [mcp], [skills], [rules]"
            + ("" if is_root else ", and inherit = true/false")
            + " are allowed."
        )
    if "inherit" in data and not isinstance(data["inherit"], bool):
        raise ConfigError(f"'inherit' in {path} must be a boolean.")

    for sec in VALID_SECTIONS:
        if sec not in data:
            continue
        tbl = data[sec]
        if not isinstance(tbl, dict):
            raise ConfigError(f"[{sec}] in {path} must be a table.")
        for k, v in tbl.items():
            if isinstance(v, bool):
                continue
            if isinstance(v, str):
                if VARIANT_VAL_RE.fullmatch(v):
                    continue
                raise ConfigError(
                    f"Invalid value {v!r} for {sec}.{k} in {path}: string bindings must use '@variant' syntax."
                )
            raise ConfigError(
                f"Invalid value {v!r} for {sec}.{k} in {path}: only true, false, or '@variant' are permitted."
            )
    return data


def discover_layer_chain(
    home_dir: Path,
    target_dir: Path,
    *,
    layer_overrides: dict[Path, str | None] | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    home = home_dir.resolve()
    target = target_dir.resolve()
    if target != home and not target.is_relative_to(home):
        raise ConfigError(f"Target directory {target} is outside home root {home}.")

    normalized_overrides: dict[Path, str | None] = {}
    if layer_overrides:
        for k, v in layer_overrides.items():
            rk = (k.parent.resolve() / k.name) if k.parent.exists() else k
            normalized_overrides[rk] = v

    rel_parts = () if target == home else target.relative_to(home).parts
    dirs = [home]
    cur = home
    for part in rel_parts:
        cur = cur / part
        dirs.append(cur)

    layers: list[tuple[Path, dict[str, Any]]] = []
    for idx, d in enumerate(dirs):
        fp = d / CONFIG_FILENAME
        is_root = idx == 0
        if fp in normalized_overrides:
            ov = normalized_overrides[fp]
            if ov is not None and ov.strip():
                parsed = _parse_layer_text(ov, fp, is_root=is_root)
                layers.append((fp, parsed))
            continue
        try:
            st = os.stat(fp)
        except OSError:
            if fp.is_symlink():
                raise ConfigError(f"Broken {CONFIG_FILENAME} symlink: {fp}")
            continue
        cache_k = (fp, is_root)
        cached = _PARSED_LAYER_CACHE.get(cache_k)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            layers.append((fp, cached[2]))
            continue
        parsed = _parse_layer_text(fp.read_text(encoding="utf-8"), fp, is_root=is_root)
        _PARSED_LAYER_CACHE[cache_k] = (st.st_mtime_ns, st.st_size, parsed)
        layers.append((fp, parsed))
    return layers


def _effective_layers(
    raw_layers: list[tuple[Path, dict[str, Any]]], home_dir: Path
) -> list[tuple[Path, dict[str, Any]]]:
    root_toml = home_dir.resolve() / CONFIG_FILENAME
    active: list[tuple[Path, dict[str, Any]]] = []
    for fp, data in raw_layers:
        if data.get("inherit") is False and fp != root_toml:
            active = [item for item in active if item[0] == root_toml]
        active.append((fp, data))
    return active


def _normalize_skill_key(catalog: Catalog, raw_key: str, raw_val: bool | str, path: Path) -> tuple[str, bool]:
    if isinstance(raw_val, str):
        plugin_variant = raw_val[1:]
        cand = f"{plugin_variant}:{raw_key}"
        if cand not in catalog.skills:
            raise ConfigError(f"Unknown skill variant {raw_val!r} for skills.{raw_key} in {path}.")
        return cand, True

    if raw_key in catalog.skills:
        return raw_key, raw_val
    short_matches = catalog.skills_by_short_name.get(raw_key, ())
    if len(short_matches) == 1:
        return short_matches[0].key, raw_val
    if len(short_matches) > 1:
        opts = ", ".join(s.key for s in short_matches)
        raise ConfigError(f"Ambiguous short skill name {raw_key!r} in {path}; choose one of: {opts}.")
    raise ConfigError(f"Unknown skill {raw_key!r} in {path}.")


def _match_single_path_pattern(target: Path, raw_pat: str, home_dir: Path) -> bool:
    if raw_pat == "~":
        exp = home_dir.as_posix()
    elif raw_pat.startswith("~/"):
        exp = (home_dir / raw_pat[2:]).as_posix()
    else:
        exp = raw_pat

    if exp.endswith("/**"):
        base_s = exp[:-3] or "/"
        base = Path(base_s).resolve() if Path(base_s).exists() else Path(base_s)
        return target == base or target.is_relative_to(base)
    if exp.endswith("/*"):
        base_s = exp[:-2] or "/"
        base = Path(base_s).resolve() if Path(base_s).exists() else Path(base_s)
        return target.parent == base
    if "*" in exp or "?" in exp:
        return fnmatch.fnmatchcase(target.as_posix(), exp)
    base = Path(exp).resolve() if Path(exp).exists() else Path(exp)
    return target == base


def path_matches_tag_policy(target_dir: Path, patterns: tuple[str, ...], home_dir: Path) -> bool:
    target = target_dir.resolve()
    home = home_dir.resolve()
    pos_pats = [p for p in patterns if not p.startswith("!")]
    neg_pats = [p[1:] for p in patterns if p.startswith("!")]
    if pos_pats and not any(_match_single_path_pattern(target, p, home) for p in pos_pats):
        return False
    if any(_match_single_path_pattern(target, p, home) for p in neg_pats):
        return False
    return True


def resolve_profile(
    catalog: Catalog,
    target_dir: Path,
    *,
    enforce_policy: bool = True,
    layer_overrides: dict[Path, str | None] | None = None,
    _skip_base_compare: bool = False,
) -> ResolvedProfile:
    home = catalog.home_dir
    target = target_dir.resolve()
    raw_layers = discover_layer_chain(home, target, layer_overrides=layer_overrides)
    layers = _effective_layers(raw_layers, home)
    layer_files = tuple(fp for fp, _ in layers)

    cascade_cache: dict[Any, Any] = getattr(catalog, "_cascade_cache", None)  # type: ignore[assignment]
    if cascade_cache is None:
        cascade_cache = {}
        setattr(catalog, "_cascade_cache", cascade_cache)

    layer_sig: list[tuple[Path, Any]] = []
    can_cache = True
    for fp, _ in layers:
        if layer_overrides and fp in layer_overrides:
            layer_sig.append((fp, ("ov", layer_overrides[fp])))
        else:
            ck = _PARSED_LAYER_CACHE.get((fp, fp == (home / CONFIG_FILENAME)))
            if ck is not None:
                layer_sig.append((fp, ("disk", ck[0], ck[1])))
            else:
                can_cache = False
    cache_key = (tuple(layer_sig), target == home, _skip_base_compare) if can_cache else None
    cached_bundle = cascade_cache.get(cache_key) if cache_key is not None else None
    if cached_bundle is not None:
        (
            resolved_plugins,
            resolved_mcp,
            resolved_skills,
            resolved_rules,
            whole_fs,
            decomp_fs,
            auto_fs,
            missing_tup,
            warn_tup,
            active_by_tag,
        ) = cached_bundle
        if enforce_policy:
            _enforce_tag_policy(catalog.policy, active_by_tag, target, home)
        return ResolvedProfile(
            target_dir=target,
            home_dir=home,
            layer_files=layer_files,
            plugins=resolved_plugins,
            mcp=resolved_mcp,
            skills=resolved_skills,
            rules=resolved_rules,
            whole_plugins=whole_fs,
            decomposed_plugins=decomp_fs,
            auto_rules=auto_fs,
            missing_deps=missing_tup,
            warnings=warn_tup,
        )

    # 1. Resolve plugins across layers
    plugin_state: dict[str, dict[str, Any]] = {
        pname: {"enabled": False, "variant": None, "layer": None, "steps": []}
        for pname in catalog.plugins_by_name
    }

    for fp, data in layers:
        for pname, val in data.get("plugins", {}).items():
            providers = catalog.plugins_by_name.get(pname)
            if not providers:
                raise ConfigError(f"Unknown plugin {pname!r} in {fp}.")
            st = plugin_state[pname]
            st["steps"].append(ProvenanceStep(layer_path=fp, raw_key=f"plugins.{pname}", value=val))
            if val is False:
                st["enabled"] = False
                st["variant"] = None
                st["layer"] = fp
            elif val is True:
                if len(providers) > 1:
                    opts = ", ".join(f'"@{p.marketplace}"' for p in providers)
                    raise ConfigError(
                        f"Plugin {pname!r} exists in multiple marketplaces ({opts}); disambiguate in {fp}."
                    )
                st["enabled"] = True
                st["variant"] = providers[0].marketplace
                st["layer"] = fp
            else:
                mp_want = val[1:]
                matched = [p for p in providers if p.marketplace == mp_want]
                if not matched:
                    opts = ", ".join(f'"@{p.marketplace}"' for p in providers)
                    raise ConfigError(
                        f"Plugin {pname!r} has no marketplace {val!r} in {fp} (available: {opts})."
                    )
                st["enabled"] = True
                st["variant"] = mp_want
                st["layer"] = fp

    resolved_plugins: dict[str, ResolvedItem] = {}
    active_plugin_specs = []
    for pname, st in sorted(plugin_state.items()):
        providers = catalog.plugins_by_name[pname]
        chosen_mp = st["variant"] or providers[0].marketplace
        pspec = catalog.plugins_by_id[f"{pname}@{chosen_mp}"]
        if st["enabled"]:
            active_plugin_specs.append(pspec)
        resolved_plugins[pname] = ResolvedItem(
            group="plugins",
            key=pname,
            enabled=st["enabled"],
            variant=st["variant"],
            source_layer=st["layer"],
            via_plugin=None,
            steps=tuple(st["steps"]),
            tags=pspec.tags,
            targets=tuple(c for c in catalog.clients if c in pspec.targets),
        )

    # 2. Seed skills & MCPs from active plugins, then overlay direct decisions
    skill_state: dict[str, dict[str, Any]] = {
        sk_key: {"enabled": False, "variant": None, "layer": None, "via_plugin": None, "steps": []}
        for sk_key in catalog.skills
    }
    mcp_state: dict[str, dict[str, Any]] = {
        srv: {"enabled": False, "variant": None, "layer": None, "via_plugin": None, "steps": []}
        for srv in catalog.mcp
    }
    pending_multi_variant_plugin_mcp: dict[str, tuple[str, Path]] = {}

    for pspec in active_plugin_specs:
        p_layer = resolved_plugins[pspec.name].source_layer
        for sk_key in pspec.skills:
            sst = skill_state[sk_key]
            sst["enabled"] = True
            sst["layer"] = p_layer
            sst["via_plugin"] = pspec.name
            if p_layer is not None:
                sst["steps"].append(
                    ProvenanceStep(layer_path=p_layer, raw_key=f"plugins.{pspec.name}", value=True, via_plugin=pspec.name)
                )
        for srv in pspec.mcp_servers:
            expected_var = catalog.expected_plugin_mcp_variant(pspec.name, srv)
            mst = mcp_state[srv]
            if p_layer is not None:
                mst["steps"].append(
                    ProvenanceStep(layer_path=p_layer, raw_key=f"plugins.{pspec.name}", value=True, via_plugin=pspec.name)
                )
            if expected_var is None:
                if p_layer is not None:
                    pending_multi_variant_plugin_mcp[srv] = (pspec.name, p_layer)
            else:
                mst["enabled"] = True
                mst["variant"] = expected_var
                mst["layer"] = p_layer
                mst["via_plugin"] = pspec.name

    for fp, data in layers:
        for raw_sk, raw_val in data.get("skills", {}).items():
            sk_key, bool_val = _normalize_skill_key(catalog, raw_sk, raw_val, fp)
            sst = skill_state[sk_key]
            sst["enabled"] = bool_val
            sst["layer"] = fp
            sst["via_plugin"] = None
            sst["steps"].append(ProvenanceStep(layer_path=fp, raw_key=f"skills.{raw_sk}", value=raw_val))

        for srv, val in data.get("mcp", {}).items():
            entry = catalog.mcp.get(srv)
            if entry is None:
                raise ConfigError(f"Unknown MCP server {srv!r} in {fp}.")
            pending_multi_variant_plugin_mcp.pop(srv, None)
            mst = mcp_state[srv]
            mst["steps"].append(ProvenanceStep(layer_path=fp, raw_key=f"mcp.{srv}", value=val))
            mst["layer"] = fp
            mst["via_plugin"] = None
            if val is False:
                mst["enabled"] = False
                mst["variant"] = None
            elif val is True:
                if entry.default_variant is None:
                    opts = ", ".join(f'"@{v}"' for v in sorted(entry.variants))
                    raise ConfigError(
                        f"MCP {srv!r} has multiple variants ({opts}) and no default; specify one explicitly in {fp}."
                    )
                mst["enabled"] = True
                mst["variant"] = entry.default_variant
            else:
                v_want = val[1:]
                if v_want not in entry.variants:
                    opts = ", ".join(f'"@{v}"' for v in sorted(entry.variants))
                    raise ConfigError(
                        f"Unknown variant {val!r} for mcp.{srv} in {fp} (available: {opts})."
                    )
                mst["enabled"] = True
                mst["variant"] = v_want

    if pending_multi_variant_plugin_mcp:
        srv, (pname, p_layer) = next(iter(pending_multi_variant_plugin_mcp.items()))
        opts = ", ".join(f'"@{v}"' for v in sorted(catalog.mcp[srv].variants))
        raise ConfigError(
            f"Plugin {pname!r} (enabled in {p_layer}) provides multi-variant MCP {srv!r}; "
            f"choose a variant ({opts}) in [mcp]."
        )

    # 3. Rules (boolean + @variant) + auto_rules from active runners
    rule_state: dict[str, dict[str, Any]] = {
        rname: {"enabled": False, "variant": None, "layer": None, "explicit": False, "steps": []}
        for rname in catalog.rules
    }
    for fp, data in layers:
        for rname, val in data.get("rules", {}).items():
            entry = catalog.rules.get(rname)
            if entry is None:
                raise ConfigError(f"Unknown rule {rname!r} in {fp}.")
            rst = rule_state[rname]
            rst["steps"].append(ProvenanceStep(layer_path=fp, raw_key=f"rules.{rname}", value=val))
            rst["layer"] = fp
            rst["explicit"] = True
            if val is False:
                rst["enabled"] = False
                rst["variant"] = None
            elif val is True:
                if entry.default_variant is None:
                    opts = ", ".join(f'"@{v}"' for v in sorted(entry.variants))
                    raise ConfigError(
                        f"Rule {rname!r} has multiple variants ({opts}) and no default; specify one explicitly in {fp}."
                    )
                rst["enabled"] = True
                rst["variant"] = entry.default_variant
            else:
                v_want = val[1:]
                if v_want not in entry.variants:
                    opts = ", ".join(f'"@{v}"' for v in sorted(entry.variants))
                    raise ConfigError(
                        f"Unknown variant {val!r} for rules.{rname} in {fp} (available: {opts})."
                    )
                rst["enabled"] = True
                rst["variant"] = v_want

    auto_rules: set[str] = set()
    for srv, mst in mcp_state.items():
        if not mst["enabled"]:
            continue
        vspec = catalog.mcp[srv].variants[mst["variant"]]
        if vspec.auto_rule and vspec.auto_rule in catalog.rules:
            rentry = catalog.rules[vspec.auto_rule]
            rst = rule_state[vspec.auto_rule]
            if not (rst["explicit"] and not rst["enabled"]):
                def_var = rentry.default_variant or (
                    next(iter(rentry.variants)) if len(rentry.variants) == 1 else None
                )
                if def_var is not None or rst["enabled"]:
                    auto_rules.add(vspec.auto_rule)
                    if not rst["enabled"]:
                        rst["enabled"] = True
                        rst["variant"] = def_var
                        rst["layer"] = mst["layer"]

    # Materialize ResolvedItem dicts
    resolved_skills: dict[str, ResolvedItem] = {}
    for sk_key, sst in sorted(skill_state.items()):
        sk_spec = catalog.skills[sk_key]
        resolved_skills[sk_key] = ResolvedItem(
            group="skills",
            key=sk_key,
            enabled=sst["enabled"],
            variant=None,
            source_layer=sst["layer"],
            via_plugin=sst["via_plugin"],
            steps=tuple(sst["steps"]),
            tags=sk_spec.tags,
            targets=tuple(c for c in catalog.clients if c in sk_spec.targets),
        )

    resolved_mcp: dict[str, ResolvedItem] = {}
    for srv, mst in sorted(mcp_state.items()):
        entry = catalog.mcp[srv]
        vspec = entry.variants[mst["variant"]] if mst["enabled"] and mst["variant"] else None
        item_tags = (
            vspec.tags
            if vspec is not None
            else merge_tags(*(v.tags for v in entry.variants.values()))
        )
        mcp_targets = catalog.clients
        if mst["via_plugin"]:
            mcp_targets = resolved_plugins[mst["via_plugin"]].targets
        resolved_mcp[srv] = ResolvedItem(
            group="mcp",
            key=srv,
            enabled=mst["enabled"],
            variant=mst["variant"],
            source_layer=mst["layer"],
            via_plugin=mst["via_plugin"],
            steps=tuple(mst["steps"]),
            tags=item_tags,
            targets=mcp_targets,
        )

    resolved_rules: dict[str, ResolvedItem] = {}
    for rname, rst in sorted(rule_state.items()):
        rentry = catalog.rules[rname]
        rvspec = rentry.variants[rst["variant"]] if rst["enabled"] and rst["variant"] else None
        r_tags = (
            rvspec.tags
            if rvspec is not None
            else merge_tags(*(v.tags for v in rentry.variants.values()))
        )
        resolved_rules[rname] = ResolvedItem(
            group="rules",
            key=rname,
            enabled=rst["enabled"],
            variant=rst["variant"],
            source_layer=rst["layer"],
            via_plugin=None,
            steps=tuple(rst["steps"]),
            tags=r_tags,
            targets=catalog.clients,
        )

    # 4. Classify Whole Plugins vs Decomposed Plugins
    warnings: list[str] = []
    whole_plugins: set[str] = set()
    decomposed_plugins: set[str] = set()
    for pspec in active_plugin_specs:
        pname = pspec.name
        skills_intact = all(resolved_skills[sk].enabled for sk in pspec.skills)
        mcps_intact = all(
            resolved_mcp[srv].enabled
            and resolved_mcp[srv].variant == catalog.expected_plugin_mcp_variant(pname, srv)
            for srv in pspec.mcp_servers
        )
        if skills_intact and mcps_intact:
            whole_plugins.add(pname)
            if (
                "claude" in catalog.clients
                and "claude" in pspec.targets
                and any("claude" not in catalog.skills[sk].targets for sk in pspec.skills)
            ):
                for sk in pspec.skills:
                    if "claude" in catalog.skills[sk].targets and catalog.skills[sk].escapes_skill_dir:
                        raise ConfigError(
                            f"Plugin {pname!r} excludes Claude on a sibling skill, requiring decomposition in Claude Code, "
                            f"but skill {sk!r} uses relative paths outside its folder."
                        )
        else:
            decomposed_plugins.add(pname)
            for sk in pspec.skills:
                if resolved_skills[sk].enabled and catalog.skills[sk].escapes_skill_dir:
                    raise ConfigError(
                        f"Skill {sk!r} uses relative paths outside its folder and cannot be decomposed from plugin {pname!r}."
                    )
            if pspec.has_hooks:
                warnings.append(
                    f"Plugin {pname!r} is partially decomposed; its lifecycle hooks will only load in AGY (.agents/hooks.json), not Codex/Claude."
                )

    for sk_key, item in resolved_skills.items():
        if not item.enabled:
            continue
        sk_spec = catalog.skills[sk_key]
        if sk_spec.plugin and sk_spec.plugin not in whole_plugins and sk_spec.escapes_skill_dir:
            raise ConfigError(
                f"Skill {sk_key!r} uses relative paths outside its folder and requires enabling whole plugin {sk_spec.plugin!r}."
            )

    # 5. Warn if trying to turn off a global base item when AGY is active
    if not _skip_base_compare and target != home and "agy" in catalog.clients:
        base_prof = resolve_profile(
            catalog, home, enforce_policy=False, layer_overrides=layer_overrides, _skip_base_compare=True
        )
        for pname in base_prof.whole_plugins:
            if pname not in whole_plugins and "agy" in base_prof.plugins[pname].targets:
                warnings.append(
                    f"Base plugin {pname!r} is enabled in ~/{CONFIG_FILENAME} and cannot be hidden per-project in Antigravity."
                )
        for srv, b_item in base_prof.mcp.items():
            if b_item.enabled and not resolved_mcp[srv].enabled:
                warnings.append(
                    f"Base MCP {srv!r} is enabled in ~/{CONFIG_FILENAME} and cannot be hidden per-project in Antigravity."
                )

    # 6. Declarative Tag Policy Engine ([policy]: exclusive_tags, conflicts, tag_paths, warn_over)
    active_by_tag: dict[str, list[str]] = {}
    for grp_name, grp_dict in (
        ("plugins", resolved_plugins),
        ("mcp", resolved_mcp),
        ("skills", resolved_skills),
        ("rules", resolved_rules),
    ):
        for k, item in grp_dict.items():
            if not item.enabled:
                continue
            for tg in item.tags:
                active_by_tag.setdefault(tg, []).append(f"{grp_name}.{k}")

    policy = catalog.policy
    for tg, limit in sorted(policy.warn_over.items()):
        cnt = len(active_by_tag.get(tg, ()))
        if cnt > limit:
            warnings.append(
                f"Tag #{tg} has {cnt} active items in this scope (policy warn_over threshold: {limit})."
            )

    # 7. Dependency evaluation [deps]
    missing_deps: list[MissingDep] = []
    group_maps = {
        "plugins": resolved_plugins,
        "mcp": resolved_mcp,
        "skills": resolved_skills,
        "rules": resolved_rules,
    }
    for subj, drule in sorted(catalog.deps.items()):
        s_grp, s_key = subj.split(".", 1)
        subj_item = group_maps.get(s_grp, {}).get(s_key)
        if not subj_item or not subj_item.enabled:
            continue
        for is_hard, refs in ((True, drule.requires), (False, drule.recommends)):
            for ref in refs:
                t_grp, t_key = ref.split(".", 1)
                t_item = group_maps.get(t_grp, {}).get(t_key)
                if t_item and t_item.enabled:
                    continue
                choices: tuple[str, ...] = ()
                if t_grp == "mcp" and t_key in catalog.mcp:
                    entry = catalog.mcp[t_key]
                    if entry.default_variant is None:
                        choices = tuple(sorted(entry.variants))
                elif t_grp == "plugins" and t_key in catalog.plugins_by_name:
                    provs = catalog.plugins_by_name[t_key]
                    if len(provs) > 1:
                        choices = tuple(p.marketplace for p in provs)
                elif t_grp == "rules" and t_key in catalog.rules:
                    rentry = catalog.rules[t_key]
                    if rentry.default_variant is None:
                        choices = tuple(sorted(rentry.variants))
                missing_deps.append(
                    MissingDep(required_by=subj, target=ref, hard=is_hard, variant_choices=choices)
                )

    whole_fs = frozenset(whole_plugins)
    decomp_fs = frozenset(decomposed_plugins)
    auto_fs = frozenset(auto_rules)
    missing_tup = tuple(missing_deps)
    warn_tup = tuple(warnings)
    if cache_key is not None:
        cascade_cache[cache_key] = (
            resolved_plugins,
            resolved_mcp,
            resolved_skills,
            resolved_rules,
            whole_fs,
            decomp_fs,
            auto_fs,
            missing_tup,
            warn_tup,
            active_by_tag,
        )

    if enforce_policy:
        _enforce_tag_policy(policy, active_by_tag, target, home)

    return ResolvedProfile(
        target_dir=target,
        home_dir=home,
        layer_files=layer_files,
        plugins=resolved_plugins,
        mcp=resolved_mcp,
        skills=resolved_skills,
        rules=resolved_rules,
        whole_plugins=whole_fs,
        decomposed_plugins=decomp_fs,
        auto_rules=auto_fs,
        missing_deps=missing_tup,
        warnings=warn_tup,
    )


def _enforce_tag_policy(
    policy: Any,
    active_by_tag: dict[str, list[str]],
    target: Path,
    home: Path,
) -> None:
    present_excl = [tg for tg in policy.exclusive_tags if tg in active_by_tag]
    if len(present_excl) >= 2:
        t_a, t_b = present_excl[0], present_excl[1]
        items_a = ", ".join(active_by_tag[t_a][:4])
        items_b = ", ".join(active_by_tag[t_b][:4])
        raise PolicyConflictError(
            f"Policy conflict in {target}: mutually exclusive tags #{t_a} ({items_a}) "
            f"and #{t_b} ({items_b}) cannot be active together.",
            violations=[
                {
                    "rule": "exclusive_tags",
                    "tags": [t_a, t_b],
                    "items": {t_a: active_by_tag[t_a], t_b: active_by_tag[t_b]},
                }
            ],
        )

    for t1, t2 in policy.conflicts:
        if t1 in active_by_tag and t2 in active_by_tag:
            items_1 = ", ".join(active_by_tag[t1][:4])
            items_2 = ", ".join(active_by_tag[t2][:4])
            raise PolicyConflictError(
                f"Policy conflict in {target}: conflicting tags #{t1} ({items_1}) "
                f"and #{t2} ({items_2}) cannot be active together.",
                violations=[
                    {
                        "rule": "conflicts",
                        "tags": [t1, t2],
                        "items": {t1: active_by_tag[t1], t2: active_by_tag[t2]},
                    }
                ],
            )

    for tg, patterns in sorted(policy.tag_paths.items()):
        if tg in active_by_tag and not path_matches_tag_policy(target, patterns, home):
            offending = ", ".join(active_by_tag[tg][:4])
            pats_s = ", ".join(patterns)
            raise PolicyConflictError(
                f"Policy conflict in {target}: tag #{tg} ({offending}) is not permitted in this directory "
                f"(tag_paths: {pats_s}).",
                violations=[
                    {
                        "rule": "tag_paths",
                        "tag": tg,
                        "items": active_by_tag[tg],
                        "patterns": list(patterns),
                    }
                ],
            )
