from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

from ..catalog import Catalog, parse_env_file
from ..models import APP_NAME, CLI_NAME, CONFIG_FILENAME, FileOp, ResolvedProfile
from ..store import Store
from .base import (
    Capabilities,
    Diagnostic,
    bundled_servers_for_whole_plugins,
    select_active_rule_pairs,
    select_extra_rules,
    select_global_standalone_skills,
    select_project_mcps,
    split_codex_project_skills,
    toml_quote,
)


_CODEX_TRUST_CACHE: dict[Path, tuple[int, int, tuple[Path, ...]]] = {}


def is_codex_project_trusted(home_dir: Path, project_dir: Path) -> bool:
    cfg_path = home_dir / ".codex" / "config.toml"
    try:
        st = cfg_path.stat()
    except OSError:
        return False
    cached = _CODEX_TRUST_CACHE.get(cfg_path)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        trusted_roots = cached[2]
    else:
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            return False
        projects = data.get("projects")
        if not isinstance(projects, dict):
            trusted_roots = ()
        else:
            roots: list[Path] = []
            for p_str, meta in projects.items():
                if isinstance(meta, dict) and meta.get("trust_level") == "trusted":
                    roots.append(Path(p_str).expanduser().resolve())
            trusted_roots = tuple(roots)
        _CODEX_TRUST_CACHE[cfg_path] = (st.st_mtime_ns, st.st_size, trusted_roots)
    target = project_dir.resolve()
    return any(target == tp or target.is_relative_to(tp) for tp in trusted_roots)


def render_global_codex_toml(
    existing_raw: str,
    catalog: Catalog,
    base_profile: ResolvedProfile,
    store: Store,
) -> str:
    sections: list[tuple[str | None, list[str]]] = []
    cur_hdr: str | None = None
    cur_lines: list[str] = []
    for line in existing_raw.splitlines():
        if re.match(r"^\s*\[.+\]\s*$", line):
            sections.append((cur_hdr, cur_lines))
            cur_hdr = line.strip()
            cur_lines = []
        else:
            cur_lines.append(line)
    sections.append((cur_hdr, cur_lines))

    managed_mps = set(catalog.marketplaces.keys()) | set(catalog.retired_marketplaces)
    managed_mcps = set(catalog.mcp.keys())

    def _is_managed(hdr: str | None) -> bool:
        if not hdr:
            return False
        m = re.match(r"^\[marketplaces\.([^\]]+)\]$", hdr)
        if m and m.group(1).strip('"') in managed_mps:
            return True
        m = re.match(r'^\[plugins\."([^@]+)@([^"]+)"(?:\.mcp_servers\."[^"]+")?\]$', hdr)
        if m and m.group(2) in managed_mps:
            return True
        m = re.match(r"^\[mcp_servers\.([^\.\]]+)\]$", hdr)
        if m and m.group(1).strip('"') in managed_mcps:
            return True
        return False

    personal_env = parse_env_file(catalog.personal_env_path)
    env_keys = list(catalog.codex_env_keys)
    retired_env = catalog.codex_retired_env_keys
    fallbacks = list(catalog.codex_fallback_filenames)

    kept: list[tuple[str | None, list[str]]] = []
    has_desktop = False
    has_env_set = False

    for hdr, lines in sections:
        if _is_managed(hdr):
            continue
        if hdr is None and fallbacks:
            new_lines: list[str] = []
            seen = False
            rendered = "project_doc_fallback_filenames = [" + ", ".join(toml_quote(f) for f in fallbacks) + "]"
            for ln in lines:
                if re.match(r"^\s*project_doc_fallback_filenames\s*=", ln):
                    new_lines.append(rendered)
                    seen = True
                else:
                    new_lines.append(ln)
            if not seen:
                ins = len(new_lines)
                while ins > 0 and new_lines[ins - 1].strip() == "":
                    ins -= 1
                new_lines.insert(ins, rendered)
            kept.append((hdr, new_lines))
        elif hdr == "[desktop]":
            has_desktop = True
            new_lines = []
            seen_sync = False
            for ln in lines:
                if re.match(r"^\s*external-agent-import-sync-enabled\s*=", ln):
                    new_lines.append("external-agent-import-sync-enabled = false")
                    seen_sync = True
                else:
                    new_lines.append(ln)
            if not seen_sync:
                new_lines.insert(0, "external-agent-import-sync-enabled = false")
            kept.append((hdr, new_lines))
        elif hdr == "[shell_environment_policy.set]":
            has_env_set = True
            new_lines = []
            seen_keys: set[str] = set()
            for ln in lines:
                m = re.match(r"^\s*([A-Za-z0-9_]+)\s*=", ln)
                if m:
                    k = m.group(1)
                    if k in retired_env:
                        continue
                    if k in env_keys and k in personal_env:
                        new_lines.append(f"{k} = {toml_quote(personal_env[k])}")
                        seen_keys.add(k)
                        continue
                new_lines.append(ln)
            for k in env_keys:
                if k not in seen_keys and k in personal_env:
                    new_lines.append(f"{k} = {toml_quote(personal_env[k])}")
            kept.append((hdr, new_lines))
        else:
            kept.append((hdr, lines))

    if not has_desktop:
        kept.append(("[desktop]", ["external-agent-import-sync-enabled = false", ""]))
    if not has_env_set and any(k in personal_env for k in env_keys):
        env_lines = [f"{k} = {toml_quote(personal_env[k])}" for k in env_keys if k in personal_env]
        env_lines.append("")
        kept.append(("[shell_environment_policy.set]", env_lines))

    managed_blocks: list[tuple[str, list[str]]] = []
    for mp_name, mp_src in sorted(catalog.marketplaces.items()):
        if not mp_src.fetched:
            continue
        mp_dir = store.codex_mp_dir / mp_name
        managed_blocks.append(
            (
                f"[marketplaces.{mp_name}]",
                ['source_type = "local"', f"source = {toml_quote(str(mp_dir))}", ""],
            )
        )

    for full_id, pspec in sorted(catalog.plugins_by_id.items()):
        if "codex" not in pspec.targets or not pspec.fetched:
            continue
        is_base_on = (
            pspec.name in base_profile.whole_plugins
            and (base_profile.plugins[pspec.name].variant or pspec.marketplace) == pspec.marketplace
        )
        val_str = "true" if is_base_on else "false"
        managed_blocks.append((f"[plugins.{toml_quote(full_id)}]", [f"enabled = {val_str}", ""]))

    bundled = bundled_servers_for_whole_plugins(catalog, base_profile.whole_plugins, base_profile, "codex")
    for srv, item in sorted(base_profile.mcp.items()):
        if not item.enabled or "codex" not in item.targets or srv in bundled:
            continue
        assert item.variant is not None
        rt = store.resolve_mcp_runtime(catalog.mcp[srv].variants[item.variant])
        hdr = f"[mcp_servers.{toml_quote(srv)}]" if not srv.isidentifier() else f"[mcp_servers.{srv}]"
        if "url" in rt:
            body = [f"url = {toml_quote(rt['url'])}", ""]
        else:
            args_s = ", ".join(toml_quote(a) for a in rt["args"])
            body = [f"command = {toml_quote(rt['command'])}", f"args = [{args_s}]", ""]
        managed_blocks.append((hdr, body))

    out: list[str] = []
    for hdr, lines in kept:
        if hdr is not None:
            if out and out[-1] != "":
                out.append("")
            out.append(hdr)
        out.extend(lines)
    for hdr, lines in managed_blocks:
        if out and out[-1] != "":
            out.append("")
        out.append(hdr)
        out.extend(lines)

    rendered_toml = "\n".join(out).rstrip() + "\n"
    tomllib.loads(rendered_toml)
    return rendered_toml


class CodexDriver:
    name = "codex"
    caps = Capabilities(
        can_disable_global_in_project=True,
        shares_dot_agents_skills=True,
        supports_native_plugins=True,
    )

    def plan_global(self, catalog: Catalog, base_profile: ResolvedProfile, store: Store) -> list[FileOp]:
        codex_root = catalog.home_dir / ".codex"
        active_rules = select_active_rule_pairs(base_profile)
        agents_md = catalog.render_rules_markdown(
            active_rules,
            include_base=True,
            header_comment=(
                f"<!-- GENERATED BY {APP_NAME} — DO NOT EDIT DIRECTLY. "
                f"Edit ~/{CONFIG_FILENAME} / catalog.toml and run `{CLI_NAME} build`. -->"
            ),
        )
        cfg_path = codex_root / "config.toml"
        cur_raw = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        new_toml = render_global_codex_toml(cur_raw, catalog, base_profile, store)

        return [
            FileOp(kind="write_text", path=codex_root / "AGENTS.md", client="codex", payload=agents_md),
            FileOp(kind="write_text", path=cfg_path, client="codex", payload=new_toml),
            FileOp(
                kind="symlink_dir",
                path=codex_root / "skills",
                client="codex",
                payload=select_global_standalone_skills(catalog, base_profile, "codex"),
            ),
        ]

    def plan_project(
        self,
        catalog: Catalog,
        project: Path,
        profile: ResolvedProfile,
        base_profile: ResolvedProfile,
        store: Store,
    ) -> list[FileOp]:
        lines: list[str] = []

        # 1. Extra project rules via root-level `developer_instructions`
        extra_rules = select_extra_rules(profile, base_profile)
        if extra_rules:
            rules_md = catalog.render_rules_markdown(extra_rules, include_base=False)
            lines.append(f"developer_instructions = {toml_quote(rules_md)}")
            lines.append("")

        # 2. Whole plugin toggles (enable project whole plugins; disable base whole plugins turned off/decomposed here)
        plugin_toggles: dict[str, bool] = {}
        for pname in sorted(profile.whole_plugins - base_profile.whole_plugins):
            p_item = profile.plugins[pname]
            if "codex" not in p_item.targets:
                continue
            mp = p_item.variant or catalog.plugins_by_name[pname][0].marketplace
            plugin_toggles[f"{pname}@{mp}"] = True

        for pname in sorted(base_profile.whole_plugins - profile.whole_plugins):
            b_item = base_profile.plugins[pname]
            if "codex" not in b_item.targets:
                continue
            mp = b_item.variant or catalog.plugins_by_name[pname][0].marketplace
            plugin_toggles[f"{pname}@{mp}"] = False

        # Handle switching marketplace variant of a base whole plugin
        for pname in sorted(profile.whole_plugins & base_profile.whole_plugins):
            b_mp = base_profile.plugins[pname].variant or catalog.plugins_by_name[pname][0].marketplace
            p_mp = profile.plugins[pname].variant or catalog.plugins_by_name[pname][0].marketplace
            if b_mp != p_mp and "codex" in profile.plugins[pname].targets:
                plugin_toggles[f"{pname}@{b_mp}"] = False
                plugin_toggles[f"{pname}@{p_mp}"] = True

        for full_id, enabled in sorted(plugin_toggles.items()):
            lines.append(f"[plugins.{toml_quote(full_id)}]")
            lines.append(f"enabled = {'true' if enabled else 'false'}")
            lines.append("")

        # 3. Non-bundled MCPs + disabled base MCPs
        direct_specs, disabled_base = select_project_mcps(
            catalog, profile, base_profile, "codex", global_additive_only=False
        )
        for srv in disabled_base:
            lines.append(f"[mcp_servers.{toml_quote(srv)}]")
            lines.append("enabled = false")
            lines.append("")

        for srv, vspec in direct_specs.items():
            rt = store.resolve_mcp_runtime(vspec)
            lines.append(f"[mcp_servers.{toml_quote(srv)}]")
            if "url" in rt:
                lines.append(f"url = {toml_quote(rt['url'])}")
            else:
                args_s = ", ".join(toml_quote(a) for a in rt["args"])
                lines.append(f"command = {toml_quote(rt['command'])}")
                lines.append(f"args = [{args_s}]")
            lines.append("")

        block_body = "\n".join(lines).strip()
        if block_body:
            tomllib.loads(block_body)

        shared_skill_links, codex_only_links = split_codex_project_skills(
            catalog, profile, base_profile
        )

        return [
            FileOp(
                kind="text_block",
                path=project / ".codex" / "config.toml",
                client="codex",
                payload=block_body,
                comment_style="toml",
            ),
            FileOp(
                kind="symlink_dir",
                path=project / ".agents" / "skills",
                client="codex",
                payload=shared_skill_links,
            ),
            FileOp(
                kind="symlink_dir",
                path=project / ".codex" / "skills",
                client="codex",
                payload=codex_only_links,
            ),
        ]

    def probe(self, catalog: Catalog, project: Path | None = None) -> list[Diagnostic]:
        diags: list[Diagnostic] = []
        codex_bin = shutil.which("codex")
        if not codex_bin:
            diags.append(Diagnostic("codex", "warn", "`codex` binary not found in PATH."))
        else:
            res = subprocess.run([codex_bin, "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            ver = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr) else "unknown"
            diags.append(Diagnostic("codex", "ok", f"Detected Codex CLI ({ver})."))

        if project is not None and project.resolve() != catalog.home_dir:
            if not is_codex_project_trusted(catalog.home_dir, project):
                diags.append(
                    Diagnostic(
                        "codex",
                        "warn",
                        f'Project {project} is not marked `trust_level = "trusted"` in ~/.codex/config.toml; '
                        "Codex will ignore .codex/config.toml until you trust the folder in Codex.",
                    )
                )
        return diags
