from __future__ import annotations

from pathlib import Path
from typing import Any

from .catalog import Catalog
from .drivers.codex import is_codex_project_trusted
from .models import CLI_NAME, CONFIG_FILENAME, ResolvedProfile


def short_home_path(path: Path, home_dir: Path) -> str:
    p = path.resolve() if path.exists() else (path.parent.resolve() / path.name if path.parent.exists() else path)
    home = home_dir.resolve()
    if p == home:
        return "~"
    if p.is_relative_to(home):
        return "~/" + p.relative_to(home).as_posix()
    return str(p)


def _short_path(path: Path, home_dir: Path, target_dir: Path) -> str:
    p = path.resolve() if path.exists() else (path.parent.resolve() / path.name if path.parent.exists() else path)
    if p.parent == target_dir.resolve() and target_dir.resolve() != home_dir.resolve():
        return f"./{p.name}"
    return short_home_path(p, home_dir)


def _wrap_csv(items: list[str], width: int = 58) -> list[str]:
    if not items:
        return ["(none)"]
    lines: list[str] = []
    cur = ""
    for item in items:
        piece = item if not cur else f", {item}"
        if cur and len(cur) + len(piece) > width:
            lines.append(cur + ",")
            cur = item
        else:
            cur += piece
    if cur:
        lines.append(cur)
    return lines


def render_status_diagram(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
    client_sync_status: dict[str, bool],
    *,
    show_all: bool = False,
) -> str:
    home = catalog.home_dir
    target = profile.target_dir
    is_home = target == home

    base_plugins = sorted(k for k, v in base_profile.plugins.items() if v.enabled)
    base_mcps = sorted(k for k, v in base_profile.mcp.items() if v.enabled)
    base_rules = sorted(k for k, v in base_profile.rules.items() if v.enabled)

    badges: list[str] = []
    for cl in catalog.clients:
        in_sync = client_sync_status.get(cl, True)
        mark = "✓" if in_sync else "⚠ drift"
        extra = ""
        if cl == "codex" and not is_home:
            trusted = is_codex_project_trusted(home, target)
            extra = " (trusted)" if trusted else " (untrusted!)"
        elif cl == "claude":
            extra = " (passive)"
        badges.append(f"{mark} {cl}{extra}")

    out: list[str] = [
        f"PROJECT : {_short_path(target, home, target)}",
        f"BASE    : ~/{CONFIG_FILENAME} ({len(base_plugins)} plugins, {len(base_mcps)} mcp, {len(base_rules)} rules"
        + (" · shown below)" if (show_all or is_home) else f" hidden · `{CLI_NAME} status --all` to expand)"),
        f"SYNC    : {'   '.join(badges)}",
        "",
    ]

    # 1. Cascade section (grouped by layer_files)
    out.append(
        "LAYER CASCADE & BINDINGS"
        + (" (all layers)" if (show_all or is_home) else f" (overrides above ~/{CONFIG_FILENAME})")
    )
    root_toml = home.resolve() / CONFIG_FILENAME
    layers_to_render = list(profile.layer_files)
    if not layers_to_render:
        out.append(f"  (no {CONFIG_FILENAME} files found along path — all items disabled)")
    else:
        for idx, lpath in enumerate(layers_to_render):
            indent = "  " + ("   " * idx)
            branch = "└─ " if idx > 0 else ""
            label = _short_path(lpath, home, target)
            if lpath == root_toml and not show_all and not is_home:
                out.append(f"{indent}{branch}{label}  (base layer hidden)")
                continue
            out.append(f"{indent}{branch}{label}")
            sub_indent = indent + ("   " if idx > 0 else "") + " │ "

            layer_adds: dict[str, list[str]] = {"plugins": [], "mcp": [], "skills": [], "rules": []}
            layer_offs: list[str] = []

            for grp_name, grp_map in (
                ("plugins", profile.plugins),
                ("mcp", profile.mcp),
                ("skills", profile.skills),
                ("rules", profile.rules),
            ):
                for key, item in sorted(grp_map.items()):
                    direct_on_layer = [s for s in item.steps if s.layer_path == lpath and s.via_plugin is None]
                    if not direct_on_layer:
                        continue
                    last_step = direct_on_layer[-1]
                    if last_step.value is False:
                        layer_offs.append(f"{grp_name}.{key}")
                    else:
                        tag = key
                        if isinstance(last_step.value, str):
                            tag = f"{key} ──▶ {last_step.value}"
                        elif grp_name == "plugins" and key in profile.decomposed_plugins:
                            pspec = catalog.plugins_by_id[
                                f"{key}@{item.variant or catalog.plugins_by_name[key][0].marketplace}"
                            ]
                            on_sk = sum(1 for sk in pspec.skills if profile.skills[sk].enabled)
                            tag = f"{key} ({on_sk}/{len(pspec.skills)} skills, decomposed)"
                        layer_adds[grp_name].append(tag)

            any_printed = False
            for grp_name in ("plugins", "mcp", "skills", "rules"):
                entries = layer_adds[grp_name]
                if not entries:
                    continue
                any_printed = True
                wrapped = _wrap_csv(entries, width=64)
                out.append(f"{sub_indent}+ {grp_name:<7}: {wrapped[0]}")
                for cont in wrapped[1:]:
                    out.append(f"{sub_indent}           {cont}")
            if layer_offs:
                any_printed = True
                wrapped = _wrap_csv(layer_offs, width=64)
                out.append(f"{sub_indent}- off    : {wrapped[0]}")
                for cont in wrapped[1:]:
                    out.append(f"{sub_indent}           {cont}")
            if not any_printed:
                out.append(f"{sub_indent}(no direct overrides)")

    # 2. ASCII Routing & Architecture Box Diagram
    active_mcps = [item for item in profile.mcp.values() if item.enabled]
    active_skills = [item for item in profile.skills.values() if item.enabled]
    active_rules = [item for item in profile.rules.values() if item.enabled]
    base_skill_keys = {k for k, v in base_profile.skills.items() if v.enabled}
    non_std_skills = [item for item in active_skills if item.key not in base_skill_keys]
    non_std_rules = [
        item
        for item in active_rules
        if not base_profile.rules[item.key].enabled or base_profile.rules[item.key].variant != item.variant
    ]

    active_hooks: list[str] = []
    for pname in sorted(profile.whole_plugins | profile.decomposed_plugins):
        mp = profile.plugins[pname].variant or catalog.plugins_by_name[pname][0].marketplace
        pspec = catalog.plugins_by_id[f"{pname}@{mp}"]
        if pspec.has_hooks:
            active_hooks.append(pname)

    by_route: dict[str, list[str]] = {}
    for item in sorted(active_mcps, key=lambda x: x.key):
        assert item.variant is not None
        vspec = catalog.mcp[item.key].variants[item.variant]
        label = item.key if item.variant == "default" else f"{item.key}@{item.variant}"
        by_route.setdefault(vspec.via_label, []).append(label)

    out.append("")
    route_summary = " · ".join(f"{len(v)} {k}" for k, v in sorted(by_route.items())) if by_route else "0 active"
    out.append(f"SESSION TOPOLOGY & ROUTES ({len(active_mcps)} MCP: {route_summary})")

    left_lines = [
        "Local Workspace",
        f" • Skills : {len(active_skills)} (+{len(non_std_skills)} project)",
        f" • Rules  : {len(active_rules)} (+{len(non_std_rules)} project"
        + (f", auto:{','.join(sorted(profile.auto_rules))})" if profile.auto_rules else ")"),
        f" • Hooks  : {', '.join(active_hooks) if active_hooks else 'none'}",
    ]
    lw = max(len(s) for s in left_lines) + 2

    if not by_route:
        out.append(f"  ┌{'─' * lw}┐")
        for ln in left_lines:
            out.append(f"  │ {ln:<{lw - 1}}│   (no active MCP servers)")
        out.append(f"  └{'─' * lw}┘")
    else:
        right_boxes: list[tuple[str, list[str]]] = []
        for via, servers in sorted(by_route.items()):
            title = f"Target [{via}] ({len(servers)} MCP)"
            body = [f"• {chunk}" for chunk in _wrap_csv(servers, width=46)]
            right_boxes.append((title, body))

        r_lines: list[str] = []
        rw = 48
        for _, (title, body) in enumerate(right_boxes):
            rw = max(rw, len(title) + 4, *(len(b) + 4 for b in body))
        for _, (title, body) in enumerate(right_boxes):
            r_lines.append(f"┌{'─' * rw}┐")
            r_lines.append(f"│ {title:<{rw - 1}}│")
            for b in body:
                r_lines.append(f"│  {b:<{rw - 2}}│")
            r_lines.append(f"└{'─' * rw}┘")

        l_box = [f"┌{'─' * lw}┐", *(f"│ {ln:<{lw - 1}}│" for ln in left_lines), f"└{'─' * lw}┘"]
        total_rows = max(len(l_box), len(r_lines))
        mid_row = len(l_box) // 2
        for r_i in range(total_rows):
            l_part = l_box[r_i] if r_i < len(l_box) else (" " * (lw + 2))
            arrow = " ══════▶ " if r_i == mid_row else "         "
            r_part = r_lines[r_i] if r_i < len(r_lines) else ""
            out.append(f"  {l_part}{arrow}{r_part}".rstrip())

    # 3. Missing dependencies & warnings
    hard_missing = [d for d in profile.missing_deps if d.hard]
    soft_missing = [d for d in profile.missing_deps if not d.hard]
    if hard_missing or soft_missing or profile.warnings or any(not v for v in client_sync_status.values()):
        out.append("")
        out.append("NOTES & DIAGNOSTICS")
        if any(not v for v in client_sync_status.values()):
            drifted = ", ".join(k for k, v in client_sync_status.items() if not v)
            out.append(f"  ⚠ Client files ({drifted}) differ from plan — run `{CLI_NAME} up`.")
        for d in hard_missing:
            opts = f" (variants: {', '.join('@' + c for c in d.variant_choices)})" if d.variant_choices else ""
            out.append(f"  ✗ Required: {d.target}{opts} for {d.required_by}")
        for d in soft_missing:
            out.append(f"  ℹ Recommended: {d.target} for {d.required_by}")
        for w in profile.warnings:
            out.append(f"  ⚠ {w}")

    return "\n".join(out) + "\n"


def profile_to_json_dict(
    catalog: Catalog,
    profile: ResolvedProfile,
    base_profile: ResolvedProfile,
    client_sync_status: dict[str, bool],
) -> dict[str, Any]:
    def _ser_map(m: dict[str, Any]) -> dict[str, Any]:
        res = {}
        for k, item in sorted(m.items()):
            res[k] = {
                "enabled": item.enabled,
                "variant": item.variant,
                "source_layer": str(item.source_layer) if item.source_layer else None,
                "via_plugin": item.via_plugin,
                "tags": list(item.tags),
                "targets": list(item.targets),
            }
        return res

    return {
        "ok": True,
        "target_dir": str(profile.target_dir),
        "home_dir": str(profile.home_dir),
        "layers": [str(p) for p in profile.layer_files],
        "in_sync": client_sync_status,
        "whole_plugins": sorted(profile.whole_plugins),
        "decomposed_plugins": sorted(profile.decomposed_plugins),
        "auto_rules": sorted(profile.auto_rules),
        "plugins": _ser_map(profile.plugins),
        "mcp": _ser_map(profile.mcp),
        "skills": _ser_map(profile.skills),
        "rules": _ser_map(profile.rules),
        "missing_deps": [
            {
                "required_by": d.required_by,
                "target": d.target,
                "hard": d.hard,
                "variant_choices": list(d.variant_choices),
            }
            for d in profile.missing_deps
        ],
        "warnings": list(profile.warnings),
    }
