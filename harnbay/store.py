from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .catalog import Catalog, expand_at_imports, strip_frontmatter
from .models import APP_NAME, McpVariantSpec, PluginSpec, ResolvedProfile

CONTENT_DIRS = (
    "references",
    "schemas",
    "scripts",
    "templates",
    "knowledge-base",
    "resources",
    "examples",
    "rules",
)
IGNORED_NAMES = {"__pycache__", ".DS_Store", ".git", "node_modules"}
MANAGED_MARKER = f".managed-by-{APP_NAME}"


def _expand_braces(pattern: str) -> list[str]:
    start = pattern.find("{")
    end = pattern.find("}", start + 1)
    if start == -1 or end == -1:
        return [pattern]
    head, tail = pattern[:start], pattern[end + 1 :]
    out: list[str] = []
    for alt in pattern[start + 1 : end].split(","):
        out.extend(_expand_braces(f"{head}{alt.strip()}{tail}"))
    return out


def agy_globs(paths: list[str]) -> str:
    """Convert Claude `paths:` patterns to AGY's comma-separated `globs` (matched against absolute paths)."""
    globs: list[str] = []
    for raw in paths:
        for pat in _expand_braces(raw.strip()):
            if not pat:
                continue
            if not pat.startswith(("/", "**/")):
                pat = f"**/{pat.removeprefix('./')}"
            if pat not in globs:
                globs.append(pat)
    return ", ".join(globs)


def render_agy_rule(path: Path, reference_dirs: tuple[Path, ...]) -> str:
    fm, body = strip_frontmatter(path.read_text(encoding="utf-8"))
    body = expand_at_imports(body, path, {}, reference_dirs)
    paths = fm.get("paths") if isinstance(fm.get("paths"), list) else []
    globs = agy_globs([str(p) for p in paths])
    header = f"---\ntrigger: glob\nglobs: {globs}\n---\n" if globs else "---\ntrigger: always_on\n---\n"
    return f"{header}\n{body.strip()}\n"


def dir_digest(path: Path, ignore_extra: set[str] | None = None) -> str:
    if not path.exists():
        return "MISSING"
    skip = IGNORED_NAMES | (ignore_extra or set())
    h = hashlib.sha256()
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for fn in sorted(files):
            if fn in skip or fn.endswith(".pyc"):
                continue
            fp = Path(root) / fn
            rel = fp.relative_to(path).as_posix()
            h.update(rel.encode("utf-8") + b"\0")
            if fp.is_symlink():
                h.update(b"L:" + os.readlink(fp).encode("utf-8"))
            else:
                mode = stat.S_IMODE(fp.stat().st_mode)
                h.update(f"F:{mode & 0o111}:".encode("utf-8") + fp.read_bytes())
            h.update(b"\n")
    return h.hexdigest()


def copy_tree_clean(src: Path, dst: Path) -> None:
    def _ignore(_dir: str, names: list[str]) -> set[str]:
        return {n for n in names if n in IGNORED_NAMES or n.endswith(".pyc")}

    shutil.copytree(src, dst, ignore=_ignore, dirs_exist_ok=True)


def _virtual_tree_digest(
    entries: dict[str, bytes | tuple[int, bytes] | Path],
    ignore_extra: set[str] | None = None,
) -> str:
    """Compute the exact `dir_digest` of a staged directory directly in memory without copying files to `/tmp`."""
    skip = IGNORED_NAMES | (ignore_extra or set())
    virtual_files: dict[str, tuple[str, bytes]] = {}

    for rel_prefix, item in entries.items():
        clean_prefix = rel_prefix.strip("/")
        if isinstance(item, bytes):
            virtual_files[clean_prefix] = ("F:0:", item)
            continue
        if isinstance(item, tuple):
            fmode, fbytes = item
            virtual_files[clean_prefix] = (f"F:{fmode & 0o111}:", fbytes)
            continue
        if item.is_file() or item.is_symlink():
            if item.is_symlink():
                virtual_files[clean_prefix] = ("L:", os.readlink(item).encode("utf-8"))
            else:
                mode = stat.S_IMODE(item.stat().st_mode)
                virtual_files[clean_prefix] = (f"F:{mode & 0o111}:", item.read_bytes())
            continue
        if not item.is_dir():
            continue
        for root, dirs, files in os.walk(item):
            dirs[:] = sorted(d for d in dirs if d not in skip)
            for fn in sorted(files):
                if fn in skip or fn.endswith(".pyc"):
                    continue
                fp = Path(root) / fn
                sub_rel = fp.relative_to(item).as_posix()
                full_rel = f"{clean_prefix}/{sub_rel}" if clean_prefix else sub_rel
                if fp.is_symlink():
                    virtual_files[full_rel] = ("L:", os.readlink(fp).encode("utf-8"))
                else:
                    mode = stat.S_IMODE(fp.stat().st_mode)
                    virtual_files[full_rel] = (f"F:{mode & 0o111}:", fp.read_bytes())

    h = hashlib.sha256()
    for rel_path in sorted(virtual_files):
        tag, payload = virtual_files[rel_path]
        h.update(rel_path.encode("utf-8") + b"\0")
        h.update(tag.encode("utf-8") + payload)
        h.update(b"\n")
    return h.hexdigest()


_GIT_SHORT_SHA_CACHE: dict[Path, tuple[int, str | None]] = {}


def _git_short_sha(repo_dir: Path) -> str | None:
    head_p = repo_dir / ".git" / "HEAD"
    try:
        hst = head_p.stat()
    except OSError:
        if not (repo_dir / ".git").exists():
            return None
        hst = None

    if hst is not None:
        raw_head = head_p.read_text(encoding="utf-8", errors="replace").strip()
        if raw_head.startswith("ref: "):
            ref_p = repo_dir / ".git" / raw_head[5:].strip()
            if ref_p.is_file():
                sha_full = ref_p.read_text(encoding="utf-8", errors="replace").strip()
                if len(sha_full) >= 7:
                    return sha_full[:7]
        elif len(raw_head) >= 7 and all(c in "0123456789abcdefABCDEF" for c in raw_head):
            return raw_head[:7]

        cached = _GIT_SHORT_SHA_CACHE.get(repo_dir)
        if cached is not None and cached[0] == hst.st_mtime_ns:
            return cached[1]

    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    val = res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None
    if hst is not None:
        _GIT_SHORT_SHA_CACHE[repo_dir] = (hst.st_mtime_ns, val)
    return val


class Store:
    """Manages isolated launchers and staged plugin artifacts in ~/.harnbay/store/."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self.root = catalog.store_dir
        self.launchers_dir = self.root / "launchers"
        self.agy_catalog_dir = self.root / "agy-plugins"
        self.agy_skills_dir = self.root / "agy-skills"
        self.agy_rules_dir = self.root / "agy-rules"
        self.codex_mp_dir = self.root / "codex-marketplaces"
        self.hooks_dir = self.root / "hooks"
        self.rule_refs_dir = self.root / "rule-references"

    def launcher_path(self, vspec: McpVariantSpec) -> Path:
        safe_srv = vspec.server_name.replace(":", "_")
        safe_var = vspec.variant.replace(":", "_")
        return self.launchers_dir / f"{safe_srv}--{safe_var}.sh"

    def render_isolated_launcher(self, vspec: McpVariantSpec) -> str:
        assert vspec.command is not None
        env_file = str(self.catalog.personal_env_path)
        cmd_tokens = " ".join(shlex.quote(t) for t in (vspec.command, *vspec.args))

        # Group mappings by source key in personal.env -> one or more exported destination env var names
        src_to_dsts: dict[str, list[str]] = {}
        for k in vspec.env_keys:
            src_to_dsts.setdefault(k, []).append(k)
        for dst_k, src_k in sorted(vspec.env_map.items()):
            if dst_k not in src_to_dsts.get(src_k, ()):
                src_to_dsts.setdefault(src_k, []).append(dst_k)

        case_arms: list[str] = []
        for src_k, dst_list in sorted(src_to_dsts.items()):
            exports = "; ".join(f'export {dst_k}="$v"' for dst_k in dst_list)
            case_arms.append(f"      {shlex.quote(src_k)}) {exports} ;;")
        case_body = "\n".join(case_arms)

        return (
            "#!/bin/bash\n"
            f"# Generated by {APP_NAME} — exports ONLY declared env keys from personal.env\n"
            "set -euo pipefail\n"
            'export PATH="${HOME:+$HOME/.local/bin:}/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"\n'
            f"ENV_FILE={shlex.quote(env_file)}\n"
            'if [ -f "$ENV_FILE" ]; then\n'
            '  while IFS= read -r raw || [ -n "$raw" ]; do\n'
            '    s="${raw#"${raw%%[![:space:]]*}"}"\n'
            '    s="${s%"${s##*[![:space:]]}"}"\n'
            '    case "$s" in ""|\\#* ) continue ;; esac\n'
            '    case "$s" in *"="* ) ;; * ) continue ;; esac\n'
            '    case "$s" in "export "* ) s="${s#export }"; s="${s#"${s%%[![:space:]]*}"}" ;; esac\n'
            '    k="${s%%=*}"\n'
            '    k="${k%"${k##*[![:space:]]}"}"\n'
            '    v="${s#*=}"\n'
            '    v="${v#"${v%%[![:space:]]*}"}"\n'
            '    v="${v%"${v##*[![:space:]]}"}"\n'
            '    if [[ ${#v} -ge 2 ]]; then\n'
            '      if [[ "${v:0:1}" == \'"\' && "${v:${#v}-1:1}" == \'"\' ]]; then\n'
            '        v="${v:1:${#v}-2}"\n'
            '      elif [[ "${v:0:1}" == "\'" && "${v:${#v}-1:1}" == "\'" ]]; then\n'
            '        v="${v:1:${#v}-2}"\n'
            "      fi\n"
            "    fi\n"
            '    case "$k" in\n'
            f"{case_body}\n"
            "    esac\n"
            '  done < "$ENV_FILE"\n'
            "fi\n"
            f'exec {cmd_tokens} "$@"\n'
        )

    def resolve_mcp_runtime(self, vspec: McpVariantSpec) -> dict[str, Any]:
        if vspec.transport == "http":
            return {"url": vspec.url}
        if vspec.env_keys or vspec.env_map:
            return {"command": str(self.launcher_path(vspec)), "args": []}
        return {"command": str(vspec.command), "args": list(vspec.args)}

    def ensure_launchers(self, *, dry_run: bool = False) -> list[Path]:
        changed: list[Path] = []
        mcp_bin = self.catalog.home_dir / ".config" / "mcp"
        for dst_name, src_path in sorted(self.catalog.install_launchers.items()):
            dst = mcp_bin / dst_name
            content = src_path.read_bytes()
            if not dst.is_file() or dst.read_bytes() != content or not os.access(dst, os.X_OK):
                changed.append(dst)
                if not dry_run:
                    mcp_bin.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(content)
                    dst.chmod(0o755)

        for link_path, target_path in sorted(self.catalog.install_symlinks.items()):
            if not target_path.exists():
                continue
            ok = link_path.is_symlink() and (link_path.parent / os.readlink(link_path)).resolve() == target_path.resolve()
            if not ok:
                if link_path.exists() and not link_path.is_symlink():
                    raise RuntimeError(f"Refusing to overwrite non-symlink path with install symlink: {link_path}")
                changed.append(link_path)
                if not dry_run:
                    link_path.parent.mkdir(parents=True, exist_ok=True)
                    if link_path.is_symlink():
                        link_path.unlink()
                    link_path.symlink_to(target_path)

        for entry in self.catalog.mcp.values():
            for vspec in entry.variants.values():
                if vspec.transport == "stdio" and (vspec.env_keys or vspec.env_map):
                    lp = self.launcher_path(vspec)
                    text = self.render_isolated_launcher(vspec).encode("utf-8")
                    mode_ok = lp.is_file() and (stat.S_IMODE(lp.stat().st_mode) == 0o700)
                    if not lp.is_file() or lp.read_bytes() != text or not mode_ok:
                        changed.append(lp)
                        if not dry_run:
                            self.launchers_dir.mkdir(parents=True, exist_ok=True)
                            lp.write_bytes(text)
                            lp.chmod(0o700)

        for pspec in self.catalog.plugins_by_id.values():
            if pspec.agy_hook_script is not None and pspec.agy_hook_script.is_file():
                hp = self.hooks_dir / f"{pspec.name}-session-start.sh"
                raw = pspec.agy_hook_script.read_bytes()
                if not hp.is_file() or hp.read_bytes() != raw or not os.access(hp, os.X_OK):
                    changed.append(hp)
                    if not dry_run:
                        self.hooks_dir.mkdir(parents=True, exist_ok=True)
                        hp.write_bytes(raw)
                        hp.chmod(0o755)
        changed.extend(self.remove_legacy_agy_skills(dry_run=dry_run))
        changed.extend(self.build_agy_rules(dry_run=dry_run))
        return changed

    def remove_legacy_agy_skills(self, *, dry_run: bool = False) -> list[Path]:
        """Drop the obsolete `agy-skills/` staging dir: AGY skills are now copied into each project."""
        if not self.agy_skills_dir.exists():
            return []
        if not dry_run:
            shutil.rmtree(self.agy_skills_dir)
        return [self.agy_skills_dir]

    def agy_rule_path(self, rule_name: str, variant: str) -> Path:
        return self.agy_rules_dir / f"{rule_name}--{variant}.md"

    def build_agy_rules(self, *, dry_run: bool = False) -> list[Path]:
        """Stage every fetched rule variant in AGY's rule format (managed copies are made from these files).

        AGY treats a `.agents/rules/*.md` file without `trigger:` frontmatter as manual (never loaded), and it does
        not understand Claude's `paths:`; `@./...` imports are expanded the same way as for Codex.
        """
        if "agy" not in self.catalog.clients:
            return []
        changed: list[Path] = []
        expected: set[str] = set()
        for rentry in self.catalog.rules.values():
            for vname, vspec in rentry.variants.items():
                if not vspec.fetched or not vspec.path.is_file():
                    continue
                dst = self.agy_rule_path(rentry.name, vname)
                expected.add(dst.name)
                text = render_agy_rule(vspec.path, self.catalog.rule_reference_dirs)
                if dst.is_file() and dst.read_text(encoding="utf-8") == text:
                    continue
                changed.append(dst)
                if not dry_run:
                    self.agy_rules_dir.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(f".tmp-{dst.name}")
                    tmp.write_text(text, encoding="utf-8")
                    os.replace(tmp, dst)
        if self.agy_rules_dir.is_dir():
            for child in sorted(self.agy_rules_dir.iterdir()):
                if child.name not in expected:
                    changed.append(child)
                    if not dry_run:
                        child.unlink() if not child.is_dir() else shutil.rmtree(child)
        return changed

    def build_rule_references(self, *, dry_run: bool = False) -> list[Path]:
        """Stage merged `rules/references/` files across registries (higher priority wins on filename collisions)."""
        active_dirs = [d for d in self.catalog.rule_reference_dirs if d.is_dir()]
        if not active_dirs:
            if self.rule_refs_dir.exists():
                if not dry_run:
                    shutil.rmtree(self.rule_refs_dir)
                return [self.rule_refs_dir]
            return []

        with tempfile.TemporaryDirectory(prefix=f"{APP_NAME}-rulerefs-") as tmp:
            stage_dir = Path(tmp) / "refs"
            stage_dir.mkdir(parents=True, exist_ok=True)
            for rdir in active_dirs:
                copy_tree_clean(rdir, stage_dir)
            has_any = any(stage_dir.iterdir())
            if not has_any:
                if self.rule_refs_dir.exists():
                    if not dry_run:
                        shutil.rmtree(self.rule_refs_dir)
                    return [self.rule_refs_dir]
                return []
            if self._sync_staged_dir(stage_dir, self.rule_refs_dir, dry_run=dry_run):
                return [self.rule_refs_dir]
        return []

    def _build_plugin_mcp_dict(self, pspec: PluginSpec) -> dict[str, Any]:
        servers: dict[str, Any] = {}
        for srv in pspec.mcp_servers:
            var_name = self.catalog.expected_plugin_mcp_variant(pspec.name, srv)
            if var_name is None:
                continue
            vspec = self.catalog.mcp[srv].variants[var_name]
            rt = self.resolve_mcp_runtime(vspec)
            if "url" in rt:
                servers[srv] = {"serverUrl": rt["url"]}
            else:
                servers[srv] = {"command": rt["command"], "args": rt["args"]}
        return servers

    def _agy_plugin_virtual_entries(self, pspec: PluginSpec) -> dict[str, bytes | tuple[int, bytes] | Path]:
        mp_src = self.catalog.marketplaces[pspec.marketplace]
        version = pspec.version
        if not version or version == "local":
            sha = _git_short_sha(mp_src.root_dir)
            version = f"0.0.0-{sha}" if sha else "0.0.0-local"
        manifest: dict[str, Any] = {"name": pspec.name, "version": version}
        if pspec.description:
            manifest["description"] = pspec.description
        if pspec.author:
            manifest["author"] = pspec.author

        entries: dict[str, bytes | tuple[int, bytes] | Path] = {
            "plugin.json": (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            MANAGED_MARKER: f"{APP_NAME}\n".encode("utf-8"),
        }
        for sk_key in pspec.skills:
            sk_spec = self.catalog.skills[sk_key]
            if "agy" in sk_spec.targets and sk_spec.directory.is_dir():
                entries[f"skills/{sk_spec.name}"] = sk_spec.directory
        for sub in CONTENT_DIRS:
            sub_src = pspec.directory / sub
            if sub_src.is_dir():
                entries[sub] = sub_src
        servers = self._build_plugin_mcp_dict(pspec)
        if servers:
            entries["mcp_config.json"] = (
                json.dumps({"mcpServers": servers}, indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
        if pspec.agy_hook_script is not None and pspec.agy_hook_script.is_file():
            entries["hooks/session-start.sh"] = (0o755, pspec.agy_hook_script.read_bytes())
            hooks_json = {
                pspec.name: {
                    "SessionStart": [
                        {"type": "command", "command": "./hooks/session-start.sh", "timeout": 60}
                    ]
                }
            }
            entries["hooks.json"] = (
                json.dumps(hooks_json, indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
        return entries

    def _materialize_virtual_entries(
        self,
        entries: dict[str, bytes | tuple[int, bytes] | Path],
        dst_dir: Path,
    ) -> None:
        dst_dir.mkdir(parents=True, exist_ok=True)
        for rel_prefix, item in entries.items():
            target = dst_dir / rel_prefix.strip("/")
            if isinstance(item, bytes):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(item)
            elif isinstance(item, tuple):
                fmode, fbytes = item
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(fbytes)
                target.chmod(fmode)
            elif item.is_dir():
                copy_tree_clean(item, target)
            elif item.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)

    def _stage_one_agy_plugin(self, pspec: PluginSpec, dst_dir: Path) -> None:
        self._materialize_virtual_entries(self._agy_plugin_virtual_entries(pspec), dst_dir)

    def _sync_staged_dir(self, staged: Path, dst: Path, *, dry_run: bool, ignore_extra: set[str] | None = None) -> bool:
        if dir_digest(staged, ignore_extra) == dir_digest(dst, ignore_extra):
            return False
        if not dry_run:
            had_in_use = (dst / ".in_use").exists()
            dst.parent.mkdir(parents=True, exist_ok=True)
            swap = dst.parent / f".tmp-{dst.name}"
            if swap.exists():
                shutil.rmtree(swap)
            copy_tree_clean(staged, swap)
            if had_in_use:
                (swap / ".in_use").touch()
            if dst.exists():
                shutil.rmtree(dst)
            swap.rename(dst)
        return True

    def build_agy_plugins(self, base_profile: ResolvedProfile, *, dry_run: bool = False) -> list[Path]:
        if "agy" not in self.catalog.clients:
            return []
        changed: list[Path] = []
        global_plugins_root = self.catalog.home_dir / ".gemini" / "config" / "plugins"
        base_whole = {
            pname
            for pname in base_profile.whole_plugins
            if "agy" in base_profile.plugins[pname].targets
        }

        expected_global: set[str] = set()
        expected_catalog: set[str] = set()
        tmp_ctx: tempfile.TemporaryDirectory[str] | None = None

        try:
            for pname, providers in sorted(self.catalog.plugins_by_name.items()):
                chosen_mp = base_profile.plugins[pname].variant or providers[0].marketplace
                pspec = self.catalog.plugins_by_id[f"{pname}@{chosen_mp}"]
                if "agy" not in pspec.targets or not pspec.fetched or not pspec.directory.is_dir():
                    continue
                if pname in base_whole:
                    expected_global.add(pname)
                    dst = global_plugins_root / pname
                else:
                    expected_catalog.add(pname)
                    dst = self.agy_catalog_dir / pname

                v_entries = self._agy_plugin_virtual_entries(pspec)
                if _virtual_tree_digest(v_entries, {".in_use"}) == dir_digest(dst, {".in_use"}):
                    continue
                changed.append(dst)
                if not dry_run:
                    if tmp_ctx is None:
                        tmp_ctx = tempfile.TemporaryDirectory(prefix=f"{APP_NAME}-agy-")
                    staged = Path(tmp_ctx.name) / pname
                    self._materialize_virtual_entries(v_entries, staged)
                    self._sync_staged_dir(staged, dst, dry_run=False, ignore_extra={".in_use"})

            if global_plugins_root.is_dir():
                for child in sorted(global_plugins_root.iterdir()):
                    if not child.is_dir() or child.name.startswith("."):
                        continue
                    is_ours = (
                        (child / MANAGED_MARKER).exists()
                        or (child.name in self.catalog.plugins_by_name)
                        or (child.name in self.catalog.retired_plugins)
                    )
                    if is_ours and child.name not in expected_global:
                        changed.append(child)
                        if not dry_run:
                            shutil.rmtree(child)

            if self.agy_catalog_dir.is_dir():
                for child in sorted(self.agy_catalog_dir.iterdir()):
                    if child.is_dir() and not child.name.startswith(".") and child.name not in expected_catalog:
                        changed.append(child)
                        if not dry_run:
                            shutil.rmtree(child)
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()
        return changed

    def build_codex_plugins(self, *, dry_run: bool = False) -> list[Path]:
        if "codex" not in self.catalog.clients:
            return []
        changed: list[Path] = []
        cache_root = self.catalog.home_dir / ".codex" / "plugins" / "cache"
        tmp_ctx: tempfile.TemporaryDirectory[str] | None = None

        try:
            for mp_name, mp_src in sorted(self.catalog.marketplaces.items()):
                if not mp_src.fetched or not mp_src.root_dir.is_dir():
                    continue
                mp_entries: list[dict[str, str]] = []
                mp_virtual: dict[str, bytes | tuple[int, bytes] | Path] = {}

                mp_plugins = [
                    p
                    for p in self.catalog.plugins_by_id.values()
                    if p.marketplace == mp_name and "codex" in p.targets and p.fetched and p.directory.is_dir()
                ]
                for pspec in sorted(mp_plugins, key=lambda x: x.name):
                    pl_virtual: dict[str, bytes | tuple[int, bytes] | Path] = {}
                    for meta_dir in (".claude-plugin", ".codex-plugin", "hooks"):
                        src_m = pspec.directory / meta_dir
                        if src_m.is_dir():
                            pl_virtual[meta_dir] = src_m
                    for sk_key in pspec.skills:
                        sk_spec = self.catalog.skills[sk_key]
                        if "codex" in sk_spec.targets and sk_spec.directory.is_dir():
                            pl_virtual[f"skills/{sk_spec.name}"] = sk_spec.directory
                    for sub in CONTENT_DIRS:
                        sub_src = pspec.directory / sub
                        if sub_src.is_dir():
                            pl_virtual[sub] = sub_src
                    for doc in ("README.md", "LICENSE"):
                        fp = pspec.directory / doc
                        if fp.is_file():
                            pl_virtual[doc] = fp

                    servers: dict[str, Any] = {}
                    for srv in pspec.mcp_servers:
                        var_name = self.catalog.expected_plugin_mcp_variant(pspec.name, srv)
                        if var_name is None:
                            continue
                        vspec = self.catalog.mcp[srv].variants[var_name]
                        rt = self.resolve_mcp_runtime(vspec)
                        servers[srv] = {"url": rt["url"]} if "url" in rt else {"command": rt["command"], "args": rt["args"]}
                    if servers:
                        pl_virtual[".mcp.json"] = (
                            json.dumps({"mcpServers": servers}, indent=2, ensure_ascii=False) + "\n"
                        ).encode("utf-8")

                    for rel_k, val_k in pl_virtual.items():
                        mp_virtual[f"plugins/{pspec.name}/{rel_k}"] = val_k

                    mp_entries.append(
                        {"name": pspec.name, "source": f"./plugins/{pspec.name}", "description": pspec.description}
                    )

                    version_str = pspec.version or "local"
                    cache_parent = cache_root / mp_name / pspec.name
                    target_cache = cache_parent / version_str
                    stale = (
                        [p for p in cache_parent.iterdir() if p.name != version_str]
                        if cache_parent.is_dir()
                        else []
                    )
                    if stale or _virtual_tree_digest(pl_virtual) != dir_digest(target_cache):
                        changed.append(target_cache)
                        if not dry_run:
                            if tmp_ctx is None:
                                tmp_ctx = tempfile.TemporaryDirectory(prefix=f"{APP_NAME}-codex-")
                            pl_stage = Path(tmp_ctx.name) / f"pl-{mp_name}-{pspec.name}"
                            self._materialize_virtual_entries(pl_virtual, pl_stage)
                            cache_parent.mkdir(parents=True, exist_ok=True)
                            for s in stale:
                                shutil.rmtree(s) if s.is_dir() else s.unlink()
                            self._sync_staged_dir(pl_stage, target_cache, dry_run=False)

                mp_virtual[".claude-plugin/marketplace.json"] = (
                    json.dumps(
                        {"name": mp_name, "owner": {"name": APP_NAME}, "plugins": mp_entries},
                        indent=2,
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
                mp_dst = self.codex_mp_dir / mp_name
                if _virtual_tree_digest(mp_virtual) != dir_digest(mp_dst):
                    changed.append(mp_dst)
                    if not dry_run:
                        if tmp_ctx is None:
                            tmp_ctx = tempfile.TemporaryDirectory(prefix=f"{APP_NAME}-codex-")
                        mp_stage = Path(tmp_ctx.name) / f"mp-{mp_name}"
                        self._materialize_virtual_entries(mp_virtual, mp_stage)
                        self._sync_staged_dir(mp_stage, mp_dst, dry_run=False)

            for ret_mp in sorted(self.catalog.retired_marketplaces):
                for parent_dir in (cache_root, self.codex_mp_dir):
                    stale_mp = parent_dir / ret_mp
                    if stale_mp.exists():
                        changed.append(stale_mp)
                        if not dry_run:
                            shutil.rmtree(stale_mp) if stale_mp.is_dir() else stale_mp.unlink()
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()
        return changed
