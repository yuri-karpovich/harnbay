from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path

from .catalog import Catalog
from .diagram import short_home_path
from .store import Store


def _extract_catalog_mcp_snippet(catalog_path: Path, server_name: str) -> str:
    real_p = catalog_path.resolve() if catalog_path.exists() else catalog_path
    if not real_p.is_file():
        return ""
    raw_lines = real_p.read_text(encoding="utf-8").splitlines()
    hdr_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    prefixes = (f"mcp.{server_name}", f'mcp."{server_name}"')
    collected: list[str] = []
    capturing = False
    for ln in raw_lines:
        m = hdr_re.match(ln)
        if m:
            sec_name = m.group(1).strip()
            if sec_name in prefixes or any(sec_name.startswith(p + ".") for p in prefixes):
                capturing = True
                if collected and collected[-1] != "":
                    collected.append("")
                collected.append(ln)
            else:
                capturing = False
            continue
        if capturing:
            collected.append(ln)
    return "\n".join(collected).strip()


def resolve_item_source(
    catalog: Catalog,
    store: Store,
    section: str,
    key: str,
    variant: str | None = None,
) -> tuple[Path | None, str]:
    home = catalog.home_dir
    if section == "rules" and key in catalog.rules:
        rspec = catalog.rules[key]
        tag_hdr = f"[Tags: {' '.join('#' + t for t in rspec.tags)}]\n\n" if rspec.tags else ""
        if rspec.path.is_file():
            return rspec.path, tag_hdr + rspec.path.read_text(encoding="utf-8")
        if not rspec.fetched:
            return None, tag_hdr + "(Rule repository not fetched yet — will clone on demand when enabled and applied)"
        return rspec.path, tag_hdr + "(Rule file missing)"

    if section == "skills" and key in catalog.skills:
        sk = catalog.skills[key]
        sk_md = sk.directory / "SKILL.md"
        siblings = (
            sorted(p.name + ("/" if p.is_dir() else "") for p in sk.directory.iterdir() if p.name != "SKILL.md")
            if sk.directory.is_dir()
            else []
        )
        meta_lines: list[str] = []
        if sk.tags:
            meta_lines.append(f"[Tags: {' '.join('#' + t for t in sk.tags)}]")
        if siblings:
            meta_lines.append(f"[Folder contents: SKILL.md, {', '.join(siblings)}]")
        header = ("\n".join(meta_lines) + "\n\n") if meta_lines else ""
        if sk_md.is_file():
            return sk_md, header + sk_md.read_text(encoding="utf-8")
        if not sk.fetched:
            return None, header + "(Repository not fetched yet — will clone on demand when enabled and applied)"
        return sk_md, header + "(SKILL.md missing)"

    if section == "plugins" and key in catalog.plugins_by_name:
        provs = catalog.plugins_by_name[key]
        pspec = next((p for p in provs if p.marketplace == variant), provs[0])
        target_file: Path | None = None
        if pspec.directory.is_dir():
            for rel in ("README.md", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "plugin.json"):
                cand = pspec.directory / rel
                if cand.is_file():
                    target_file = cand
                    break
        summary = [
            f"Plugin     : {pspec.full_id} (v{pspec.version})",
            f"Directory  : {short_home_path(pspec.directory, home)}"
            + ("" if pspec.fetched else " (not fetched yet — clones on demand)"),
            f"Tags       : {' '.join('#' + t for t in pspec.tags) if pspec.tags else '(none)'}",
            f"Skills     : {', '.join(pspec.skills) if pspec.skills else '(none)'}",
            f"MCP servers: {', '.join(pspec.mcp_servers) if pspec.mcp_servers else '(none)'}",
            f"Hooks      : {'yes' if pspec.has_hooks else 'no'}",
        ]
        if pspec.description:
            summary.append(f"Description: {pspec.description}")
        if target_file is not None:
            summary.extend(["", f"── {target_file.name} ──", target_file.read_text(encoding="utf-8")])
        elif not pspec.fetched:
            summary.extend(["", "(Repository not fetched yet — will clone on demand when enabled and applied)"])
        return target_file or (pspec.directory if pspec.directory.is_dir() else None), "\n".join(summary)

    if section == "mcp" and key in catalog.mcp:
        entry = catalog.mcp[key]
        lines: list[str] = []
        real_cat = catalog.catalog_path.resolve() if catalog.catalog_path.exists() else catalog.catalog_path
        target_path: Path | None = real_cat
        for vname in sorted(entry.variants):
            vspec = entry.variants[vname]
            rt = store.resolve_mcp_runtime(vspec)
            v_hdr = f"@{vname}" + (" (default)" if entry.default_variant == vname else "")
            lines.append(f"Variant {v_hdr}:")
            lines.append(f"  Transport : {vspec.transport} ({vspec.via_label})")
            if "url" in rt:
                lines.append(f"  URL       : {rt['url']}")
            else:
                cmd_s = " ".join([rt["command"], *rt.get("args", ())])
                lines.append(f"  Command   : {cmd_s}")
            if vspec.env_keys:
                lines.append(f"  Env keys  : {', '.join(vspec.env_keys)}")
            if vspec.env_map:
                pairs = ", ".join(f"{dst}<-{src}" for dst, src in sorted(vspec.env_map.items()))
                lines.append(f"  Env map   : {pairs}")
            if vspec.tags:
                lines.append(f"  Tags      : {' '.join('#' + t for t in vspec.tags)}")
            if vspec.origin_plugin and vspec.origin_plugin in catalog.plugins_by_id:
                p_mcp = catalog.plugins_by_id[vspec.origin_plugin].directory / ".mcp.json"
                if p_mcp.is_file() and not _extract_catalog_mcp_snippet(real_cat, key):
                    target_path = p_mcp
            lines.append("")

        snippet = _extract_catalog_mcp_snippet(real_cat, key)
        if snippet:
            lines.append(f"── {short_home_path(real_cat, home)} ──")
            lines.append(snippet)
        elif target_path and target_path != real_cat and target_path.is_file():
            lines.append(f"── {short_home_path(target_path, home)} ──")
            lines.append(target_path.read_text(encoding="utf-8"))
        return target_path, "\n".join(lines).strip()

    return None, "(No preview available)"


def resolve_editor_command(file_path: Path) -> list[str]:
    raw_ed = (os.environ.get("VISUAL") or os.environ.get("EDITOR") or "").strip()
    if raw_ed:
        parts = shlex.split(raw_ed)
        if parts:
            return [*parts, str(file_path)]
    if shutil.which("less"):
        return ["less", "-R", str(file_path)]
    return ["vi", str(file_path)]
