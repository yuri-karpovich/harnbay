from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .catalog import (
    Catalog,
    LOCAL_CATALOG_FILENAME,
    clone_or_pull_git_repo,
    ensure_sources_for_profiles,
    git_is_dirty,
    git_remote_origin,
    is_remote_git_spec,
    load_catalog,
    load_registries_manifest,
    normalize_git_url,
    parse_env_file,
    registries_manifest_path,
    render_registries_manifest,
    resolve_github_url,
    resolve_registry_specs,
    sync_managed_git_registry,
    validate_name,
)
from .diagram import profile_to_json_dict, render_status_diagram
from .drivers import DRIVERS
from .history import HistoryManager
from .models import (
    APP_NAME,
    CLI_NAME,
    CONFIG_FILENAME,
    STATE_DIR_NAME,
    VALID_CLIENTS,
    VALID_SECTIONS,
    ConfigError,
    DependencyError,
    HarnbayError,
    MissingDep,
    OwnershipConflictError,
    PolicyConflictError,
    ResolvedProfile,
)
from .preview import resolve_editor_command, resolve_item_source
from .reconciler import PlannedChange, ReconcilePlan, build_reconcile_plan, file_state_digest, find_copy_drift
from .registry_ops import (
    create_native_rule,
    delete_native_item_from_registry,
    find_toml_section_line,
    move_native_item_between_registries,
    set_item_tags_in_registry,
    set_item_targets_in_registry,
    update_marketplace_pick_in_registry,
)
from .resolver import resolve_profile
from .store import Store
from .toml_edit import append_catalog_mcp_text, patch_harnbay_toml_text

EXPECTED_GIT_IGNORES = (
    CONFIG_FILENAME,
    ".codex/config.toml",
    ".codex/skills/",
    ".agents/plugins.json",
    ".agents/skills.json",
    ".agents/mcp_config.json",
    ".agents/skills/",
    f".agents/rules/{APP_NAME}.md",
    f".agents/rules/{APP_NAME}--*.md",
    ".agents/rules/references",
    ".agents/hooks.json",
    f".agents/{APP_NAME}/",
    ".claude/settings.local.json",
    ".claude/skills/",
    f".claude/rules/{APP_NAME}/",
)

DEFAULT_LOCAL_CATALOG_TEXT = f"""# Local {APP_NAME} registry catalog (default local mode)
# Register MCP servers via `{CLI_NAME} register <name> ...` or declare marketplaces below.

[settings]
personal_env  = "~/.config/ai/personal.env"
repos_cache   = "~/{STATE_DIR_NAME}/cache/repos"
store_dir     = "~/{STATE_DIR_NAME}/store"
project_roots = ["~/projects"]
clients       = ["agy", "codex"]

[sources.rules]
ordered = []

[sources.marketplaces]
"""

DEFAULT_ROOT_PROFILE_TEXT = f"""# Global base layer (~/{CONFIG_FILENAME})
[plugins]

[mcp]

[rules]
"""


def _active_clients(catalog: Catalog, cli_clients: list[str] | None) -> tuple[str, ...]:
    if cli_clients:
        bad = set(cli_clients) - set(VALID_CLIENTS)
        if bad:
            raise ConfigError(f"Unknown client(s): {', '.join(sorted(bad))}")
        return tuple(dict.fromkeys(cli_clients))
    return catalog.clients


def discover_all_projects(catalog: Catalog, home_dir: Path) -> list[Path]:
    found: set[Path] = set()
    skip_dirs = {".git", "node_modules", "__pycache__", "vendor", "tmp", ".venv", "venv", "tmp_projects"}

    for root in catalog.project_roots:
        if not root.is_dir():
            continue
        for current, dirs, files in os.walk(root):
            cur_p = Path(current).resolve()
            rel_depth = len(cur_p.relative_to(root).parts)
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in skip_dirs and not d.startswith(".") and not (Path(current) / d).is_symlink()
            )
            has_cfg = CONFIG_FILENAME in files
            has_git = (cur_p / ".git").exists()
            if cur_p != home_dir and (has_cfg or has_git):
                found.add(cur_p)
            if has_git or rel_depth >= 3:
                dirs[:] = []

    state_dir = home_dir / STATE_DIR_NAME / "state" / "projects"
    if state_dir.is_dir():
        for sf in state_dir.glob("*.json"):
            try:
                sdata = json.loads(sf.read_text(encoding="utf-8"))
                sp = Path(sdata.get("scope", "")).resolve()
                if sp != home_dir and sp.is_dir():
                    found.add(sp)
            except Exception:
                continue

    return sorted(found)


def discover_existing_toml_dirs(catalog: Catalog, home_dir: Path) -> list[Path]:
    found: set[Path] = set()
    if (home_dir / CONFIG_FILENAME).is_file():
        found.add(home_dir.resolve())
    skip_dirs = {".git", "node_modules", "__pycache__", "vendor", "tmp", ".venv", "venv", "tmp_projects"}
    for root in catalog.project_roots:
        if not root.is_dir():
            continue
        for current, dirs, files in os.walk(root):
            cur_p = Path(current).resolve()
            rel_depth = len(cur_p.relative_to(root).parts)
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in skip_dirs and not d.startswith(".") and not (Path(current) / d).is_symlink()
            )
            if CONFIG_FILENAME in files:
                found.add(cur_p)
            if (cur_p / ".git").exists() or rel_depth >= 3:
                dirs[:] = []
    return sorted(found)


def discover_active_profiles(catalog: Catalog, home_dir: Path) -> list[ResolvedProfile]:
    dirs = discover_existing_toml_dirs(catalog, home_dir)
    if home_dir.resolve() not in dirs:
        dirs = [home_dir.resolve(), *dirs]
    profiles: list[ResolvedProfile] = []
    for d in dirs:
        try:
            profiles.append(resolve_profile(catalog, d, enforce_policy=False))
        except HarnbayError:
            continue
    return profiles


def sync_store_and_global(
    catalog: Catalog,
    clients: tuple[str, ...],
    store: Store,
    history: HistoryManager,
    *,
    force: bool = False,
    action: str = "build",
) -> dict[str, Any]:
    base_prof = resolve_profile(catalog, catalog.home_dir)
    launcher_changes = store.ensure_launchers()
    rule_ref_changes = store.build_rule_references()
    agy_changes = store.build_agy_plugins(base_prof) if "agy" in clients else []
    codex_changes = store.build_codex_plugins() if "codex" in clients else []
    index_updated = catalog.write_index()

    g_ops = []
    for cl in clients:
        g_ops.extend(DRIVERS[cl]().plan_global(catalog, base_prof, store))
    g_plan = build_reconcile_plan(
        home_dir=catalog.home_dir,
        scope=catalog.home_dir,
        ops=g_ops,
        input_files=[*catalog.input_files, *base_prof.layer_files],
        force=force,
    )
    hid = history.commit(g_plan, action=action)
    return {
        "history_id": hid,
        "index_updated": index_updated,
        "launchers_updated": [str(p) for p in launcher_changes],
        "rule_refs_updated": [str(p) for p in rule_ref_changes],
        "agy_store_updated": [str(p) for p in agy_changes],
        "codex_store_updated": [str(p) for p in codex_changes],
        "global_files_updated": [str(c.path) for c in g_plan.changes],
    }


def refresh_managed_copies(
    catalog: Catalog,
    clients: tuple[str, ...],
    store: Store,
    history: HistoryManager,
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Re-sync managed copies (and only them) in every project that has some, after the store was rebuilt."""
    state_dir = catalog.home_dir / STATE_DIR_NAME / "state" / "projects"
    if not state_dir.is_dir():
        return []
    home_res = catalog.home_dir.resolve()
    base_prof = resolve_profile(catalog, catalog.home_dir)
    results: list[dict[str, Any]] = []
    for sp in sorted(state_dir.glob("*.json")):
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, dict) or not any(e.get("kind") == "vendor_dir" for e in files.values()):
            continue
        scope = Path(str(data.get("scope", "")))
        if not scope.is_dir() or scope.resolve() == home_res:
            continue
        try:
            prof = resolve_profile(catalog, scope)
            ops = []
            for cl in clients:
                ops.extend(DRIVERS[cl]().plan_project(catalog, scope, prof, base_prof, store))
            plan = build_reconcile_plan(
                home_dir=catalog.home_dir,
                scope=scope,
                ops=ops,
                input_files=[*catalog.input_files, *base_prof.layer_files, *prof.layer_files],
                force=force,
                only_kinds=frozenset({"vendor_dir"}),
            )
            hid = history.commit(plan, action="build-refresh")
            results.append(
                {
                    "project": str(scope),
                    "changed": plan.has_changes,
                    "history_id": hid,
                    "files": [str(c.path) for c in plan.changes],
                    "warnings": plan.warnings,
                }
            )
        except HarnbayError as exc:
            results.append({"project": str(scope), "changed": False, "history_id": None, "files": [], "warnings": [str(exc)]})
    return results


def _unfetched_sources_for_profile(catalog: Catalog, prof: ResolvedProfile) -> list[str]:
    missing: set[str] = set()
    if catalog.rules_git_sources and not catalog.rules_fetched:
        if catalog.base_rule_file is not None or any(
            it.enabled and not catalog.rules[rn].get_variant(it.variant).fetched
            for rn, it in prof.rules.items()
        ):
            missing.add("rules")
    for pname, pitem in prof.plugins.items():
        if pitem.enabled:
            mp = pitem.variant or catalog.plugins_by_name[pname][0].marketplace
            if not catalog.marketplaces[mp].fetched:
                missing.add(mp)
    for sk_key, sitem in prof.skills.items():
        if sitem.enabled:
            sk_mp = catalog.skills[sk_key].marketplace
            if sk_mp and not catalog.marketplaces[sk_mp].fetched:
                missing.add(sk_mp)
    return sorted(missing)


def _plan_project_for_clients(
    catalog: Catalog,
    project: Path,
    clients: tuple[str, ...],
    store: Store,
    *,
    force: bool = False,
) -> tuple[ResolvedProfile, ResolvedProfile, ReconcilePlan, dict[str, bool]]:
    base_prof = resolve_profile(catalog, catalog.home_dir)
    prof = resolve_profile(catalog, project)
    input_files = [*catalog.input_files, *base_prof.layer_files, *prof.layer_files]

    extra_warnings = list(prof.warnings)
    unfetched = _unfetched_sources_for_profile(catalog, prof)
    if unfetched:
        extra_warnings.append(
            f"Unfetched git source(s) ({', '.join(unfetched)}) will be cloned on `{CLI_NAME} up`."
        )

    all_ops = []
    client_owned_paths: dict[str, set[Path]] = {cl: set() for cl in clients}
    for cl in clients:
        drv = DRIVERS[cl]()
        c_ops = drv.plan_project(catalog, project, prof, base_prof, store)
        all_ops.extend(c_ops)
        for op in c_ops:
            p_res = op.path.resolve() if op.path.parent.exists() else op.path
            client_owned_paths[cl].add(p_res)

    try:
        combined_plan = build_reconcile_plan(
            home_dir=catalog.home_dir,
            scope=project,
            ops=all_ops,
            input_files=input_files,
            warnings=extra_warnings,
            force=force,
        )
        changed_paths = {c.path for c in combined_plan.changes}
        per_client_sync: dict[str, bool] = {}
        for cl in clients:
            owned = client_owned_paths[cl]
            in_sync = not any((cp in owned or cp.parent in owned) for cp in changed_paths)
            per_client_sync[cl] = in_sync
    except OwnershipConflictError:
        if not force:
            raise
        combined_plan = ReconcilePlan(
            scope=project,
            state_path=Path(),
            prev_state_text=None,
            next_state_text="{}",
            warnings=extra_warnings,
        )
        per_client_sync = {cl: False for cl in clients}
    return prof, base_prof, combined_plan, per_client_sync


def validate_subtree_policy(
    catalog: Catalog,
    modified_dirs: list[Path],
    layer_overrides: dict[Path, str | None],
    *,
    existing_toml_dirs: list[Path] | None = None,
) -> None:
    existing_dirs = (
        existing_toml_dirs
        if existing_toml_dirs is not None
        else discover_existing_toml_dirs(catalog, catalog.home_dir)
    )
    override_dirs = [p.parent.resolve() for p in layer_overrides]
    candidates = set(existing_dirs) | set(override_dirs) | {d.resolve() for d in modified_dirs}
    scopes_to_check: set[Path] = set()
    for mod in modified_dirs:
        m_res = mod.resolve()
        scopes_to_check.add(m_res)
        for cand in candidates:
            if cand == m_res or cand.is_relative_to(m_res):
                scopes_to_check.add(cand)
    for sc in sorted(scopes_to_check):
        resolve_profile(catalog, sc, enforce_policy=True, layer_overrides=layer_overrides)


def compute_move_drafts(
    catalog: Catalog,
    source_dir: Path,
    section: str,
    key: str,
    target_dirs: list[Path],
    current_drafts: dict[Path, str] | None = None,
) -> dict[Path, str]:
    src = source_dir.resolve()
    home = catalog.home_dir
    if src != home and not src.is_relative_to(home):
        raise ConfigError(f"Source directory {src} is outside home root {home}.")
    if section not in VALID_SECTIONS:
        raise ConfigError(f"Invalid section {section!r}.")
    if not target_dirs:
        raise ConfigError("At least one destination directory is required.")

    resolved_targets: list[Path] = []
    for td in target_dirs:
        tr = td.expanduser().resolve()
        if tr != home and not tr.is_relative_to(home):
            raise ConfigError(f"Destination directory {tr} is outside home root {home}.")
        if tr == src:
            raise ConfigError(f"Destination {tr} is the same as source directory.")
        if tr not in resolved_targets:
            resolved_targets.append(tr)

    drafts = dict(current_drafts or {})
    src_toml = src / CONFIG_FILENAME
    src_text = (
        drafts[src_toml] if src_toml in drafts else (src_toml.read_text(encoding="utf-8") if src_toml.is_file() else "")
    )
    parsed_src = tomllib.loads(src_text) if src_text.strip() else {}
    sec_tbl = parsed_src.get(section)
    if not isinstance(sec_tbl, dict):
        raise ConfigError(f"{section}.{key} is not set locally in {src_toml}.")

    actual_raw_key = key
    if key not in sec_tbl and section == "skills":
        short_k = key.split(":", 1)[-1]
        if short_k in sec_tbl:
            actual_raw_key = short_k
    if actual_raw_key not in sec_tbl:
        raise ConfigError(f"{section}.{key} is not set locally in {src_toml}.")

    local_val = sec_tbl[actual_raw_key]
    remove_updates: dict[tuple[str, str], bool | str | None] = {(section, key): None}
    if actual_raw_key != key:
        remove_updates[(section, actual_raw_key)] = None
    drafts[src_toml] = patch_harnbay_toml_text(src_text, remove_updates)

    for tr in resolved_targets:
        dst_toml = tr / CONFIG_FILENAME
        dst_text = (
            drafts[dst_toml]
            if dst_toml in drafts
            else (dst_toml.read_text(encoding="utf-8") if dst_toml.is_file() else "")
        )
        drafts[dst_toml] = patch_harnbay_toml_text(dst_text, {(section, key): local_val})

    validate_subtree_policy(catalog, [src, *resolved_targets], drafts)
    return drafts


def commit_toml_edits(
    history: HistoryManager,
    scope: Path,
    new_texts: dict[Path, str],
    action: str,
) -> str | None:
    changes: list[PlannedChange] = []
    watched: dict[Path, str] = {}
    for target_file in sorted(new_texts):
        new_text = new_texts[target_file]
        existed = target_file.is_file()
        before_text = target_file.read_text(encoding="utf-8") if existed else ""
        after_kind = "file" if new_text.strip() else "absent"
        after_body = new_text if after_kind == "file" else ""
        chg = PlannedChange(
            path=target_file,
            before_kind="file" if existed else "absent",
            before_text=before_text,
            after_kind=after_kind,
            after_text=after_body,
        )
        watched[target_file] = file_state_digest(target_file)
        if chg.changed:
            changes.append(chg)
    if not changes:
        return None
    state_path = history.home_dir / STATE_DIR_NAME / "state" / "toml_edits.json"
    prev_state = state_path.read_text(encoding="utf-8") if state_path.is_file() else None
    next_state = json.dumps({"last_edited": [str(c.path) for c in changes]}, indent=2) + "\n"
    if state_path.exists():
        watched[state_path] = file_state_digest(state_path)
    plan = ReconcilePlan(
        scope=scope.resolve(),
        state_path=state_path,
        prev_state_text=prev_state,
        next_state_text=next_state,
        changes=changes,
        watched_inputs=watched,
    )
    return history.commit(plan, action=action)


def _commit_single_file_edit(history: HistoryManager, target_file: Path, new_text: str, action: str) -> str | None:
    return commit_toml_edits(history, target_file.parent.resolve(), {target_file: new_text}, action)


def _discover_registry_profiles(registry_dir: Path) -> dict[str, Path]:
    pdir = registry_dir / "profiles"
    if not pdir.is_dir():
        return {}
    found: dict[str, Path] = {}
    for fp in sorted(pdir.glob("*.toml")):
        name = fp.name
        if name.endswith(".harnbay.toml"):
            key = name[: -len(".harnbay.toml")]
        else:
            key = fp.stem
        if key:
            found[key] = fp
    return found


def _ensure_global_git_ignore(home_dir: Path) -> list[str]:
    git_ign = home_dir / ".config" / "git" / "ignore"
    existing_lines = git_ign.read_text(encoding="utf-8").splitlines() if git_ign.is_file() else []
    existing_set = set(existing_lines)
    added = [pat for pat in EXPECTED_GIT_IGNORES if pat not in existing_set and pat.rstrip("/") not in existing_set]
    if added:
        git_ign.parent.mkdir(parents=True, exist_ok=True)
        out_lines = list(existing_lines)
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        out_lines.append(f"# {APP_NAME} local overrides & generated client configs")
        out_lines.extend(added)
        git_ign.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return added


def _ensure_local_registry_scaffold(reg_dir: Path) -> bool:
    reg_cat = reg_dir / "catalog.toml"
    if reg_cat.is_file():
        return False
    (reg_dir / "rules").mkdir(parents=True, exist_ok=True)
    (reg_dir / "profiles").mkdir(parents=True, exist_ok=True)
    reg_cat.write_text(DEFAULT_LOCAL_CATALOG_TEXT, encoding="utf-8")
    return True


def _point_catalog_link(catalog_link_path: Path, target_catalog: Path, *, force: bool) -> None:
    catalog_link_path.parent.mkdir(parents=True, exist_ok=True)
    target_res = target_catalog.resolve()
    if catalog_link_path.is_symlink():
        catalog_link_path.unlink()
        catalog_link_path.symlink_to(target_res)
    elif catalog_link_path.exists():
        if catalog_link_path.resolve() != target_res:
            if not force:
                raise OwnershipConflictError(
                    f"{catalog_link_path} already exists and is not a symlink; pass --force to replace."
                )
            catalog_link_path.unlink()
            catalog_link_path.symlink_to(target_res)
    else:
        catalog_link_path.symlink_to(target_res)


def _describe_registry(home_dir: Path, catalog_link_path: Path) -> dict[str, Any]:
    mpath = registries_manifest_path(home_dir)
    multi = mpath.is_file()
    local_override = home_dir / STATE_DIR_NAME / LOCAL_CATALOG_FILENAME
    reg_records: list[dict[str, Any]] = []
    if multi or catalog_link_path.is_file():
        for spec in resolve_registry_specs(catalog_link_path, home_dir):
            remote = spec.git_url or (git_remote_origin(spec.root_dir) if spec.root_dir.is_dir() else None)
            reg_records.append(
                {
                    "name": spec.name,
                    "priority": spec.priority,
                    "mode": spec.mode,
                    "registry_dir": str(spec.root_dir),
                    "catalog_file": str(spec.catalog_path),
                    "git_remote": remote,
                    "default_write": spec.is_default_write,
                }
            )

    exists = bool(reg_records) or catalog_link_path.exists()
    is_link = catalog_link_path.is_symlink()
    if reg_records:
        primary = next((r for r in reg_records if r["default_write"]), reg_records[-1])
        real_cat = Path(primary["catalog_file"])
        reg_dir = Path(primary["registry_dir"])
        remote = primary["git_remote"]
        mode = primary["mode"]
    else:
        real_cat = catalog_link_path.resolve() if catalog_link_path.exists() else catalog_link_path
        reg_dir = real_cat.parent
        remote = git_remote_origin(reg_dir) if reg_dir.is_dir() else None
        mode = "local"

    managed_reg_dir = (home_dir / STATE_DIR_NAME / "registry").resolve()
    managed_multi_root = (home_dir / STATE_DIR_NAME / "registries").resolve()
    is_managed_clone = exists and (
        reg_dir == managed_reg_dir or reg_dir.is_relative_to(managed_multi_root)
    ) and remote is not None
    if is_managed_clone and mode == "local":
        mode = "github" if "github.com" in (remote or "").lower() else "git"

    return {
        "exists": exists,
        "multi_registry": multi,
        "registries_manifest": str(mpath),
        "registries": reg_records,
        "mode": mode,
        "is_symlink": is_link,
        "catalog_link": str(catalog_link_path),
        "catalog_file": str(real_cat),
        "registry_dir": str(reg_dir),
        "managed_clone": is_managed_clone,
        "git_remote": remote,
        "local_override_path": str(local_override),
        "local_override_present": local_override.is_file(),
    }


def _activate_registry_source(
    *,
    home_dir: Path,
    catalog_link_path: Path,
    source_spec: str | None,
    github_spec: str | None,
    use_local_flag: bool,
    https: bool,
    force: bool,
) -> tuple[Path, Path, str, bool]:
    """Resolve and activate either a local registry (default) or a Git/GitHub registry."""
    if github_spec and (source_spec or use_local_flag):
        raise ConfigError("Specify only one of --github, --local, or a registry path/URL.")

    managed_reg_dir = home_dir / STATE_DIR_NAME / "registry"

    # 1. Explicit GitHub registry (`--github owner/repo`)
    if github_spec:
        git_url = resolve_github_url(github_spec, https=https)
        cloned = sync_managed_git_registry(git_url, managed_reg_dir, force=force)
        reg_dir = managed_reg_dir.resolve()
        reg_cat = reg_dir / "catalog.toml"
        if not reg_cat.is_file():
            raise ConfigError(f"GitHub registry {git_url} does not contain catalog.toml at repository root.")
        _point_catalog_link(catalog_link_path, reg_cat, force=force)
        return reg_dir, reg_cat, "github", cloned

    # 2. Explicit or positional source (`<local-path>` or `github:owner/repo` or `<git-url>`)
    if source_spec:
        raw = source_spec.strip()
        if is_remote_git_spec(raw):
            git_url = normalize_git_url(raw, https=https)
            cloned = sync_managed_git_registry(git_url, managed_reg_dir, force=force)
            reg_dir = managed_reg_dir.resolve()
            reg_cat = reg_dir / "catalog.toml"
            if not reg_cat.is_file():
                raise ConfigError(f"Cloned registry at {reg_dir} does not contain catalog.toml.")
            _point_catalog_link(catalog_link_path, reg_cat, force=force)
            mode = "github" if "github.com" in git_url.lower() else "git"
            return reg_dir, reg_cat, mode, cloned

        local_dir = Path(raw).expanduser()
        if local_dir.is_file() and local_dir.name == "catalog.toml":
            local_dir = local_dir.parent
        created = _ensure_local_registry_scaffold(local_dir)
        reg_dir = local_dir.resolve()
        reg_cat = reg_dir / "catalog.toml"
        _point_catalog_link(catalog_link_path, reg_cat, force=force)
        return reg_dir, reg_cat, "local", created

    # 3. Default = Local registry!
    # If `~/.harnbay/catalog.toml` already exists and user didn't pass `--local --force`, keep existing local catalog.
    if not use_local_flag and catalog_link_path.is_file():
        real_cat = catalog_link_path.resolve()
        return real_cat.parent, real_cat, "local", False

    if (managed_reg_dir / ".git").exists() and use_local_flag:
        if not force:
            raise OwnershipConflictError(
                f"{managed_reg_dir} is currently a git-cloned registry; pass --force or specify a local directory path."
            )
        import shutil as _shutil

        _shutil.rmtree(managed_reg_dir)

    created = _ensure_local_registry_scaffold(managed_reg_dir)
    reg_dir = managed_reg_dir.resolve()
    reg_cat = reg_dir / "catalog.toml"
    _point_catalog_link(catalog_link_path, reg_cat, force=force)
    return reg_dir, reg_cat, "local", created


def _resolve_missing_deps_interactively(
    catalog: Catalog,
    target_dir: Path,
    missing: tuple[MissingDep, ...],
    history: HistoryManager,
    *,
    auto_unambiguous: bool,
    interactive: bool,
    input_fn: Callable[[str], str],
    out_stream: Any,
) -> bool:
    hard = [d for d in missing if d.hard]
    soft = [d for d in missing if not d.hard]
    if not hard:
        return False

    if auto_unambiguous:
        ambiguous = [d for d in hard if d.variant_choices]
        if ambiguous:
            d0 = ambiguous[0]
            opts = ", ".join(f"@{c}" for c in d0.variant_choices)
            raise DependencyError(
                f"{d0.required_by} requires {d0.target}, which has multiple variants ({opts}); specify one explicitly.",
                missing=missing,
            )
        updates = {tuple(d.target.split(".", 1)): True for d in hard}  # type: ignore[misc]
        cfg_toml = target_dir / CONFIG_FILENAME
        cur = cfg_toml.read_text(encoding="utf-8") if cfg_toml.is_file() else ""
        patched = patch_harnbay_toml_text(cur, updates)  # type: ignore[arg-type]
        _commit_single_file_edit(history, cfg_toml, patched, action="deps")
        return True

    if not interactive:
        bullets = ", ".join(
            f"{d.target}" + (f" ({'/'.join('@' + c for c in d.variant_choices)})" if d.variant_choices else "")
            for d in hard
        )
        raise DependencyError(
            f"Missing required dependencies in {target_dir}: {bullets}. Pass --with-deps or update {CONFIG_FILENAME}.",
            missing=missing,
        )

    print(f"\nMissing dependencies in {target_dir}:", file=out_stream)
    chosen_updates: dict[tuple[str, str], bool | str | None] = {}

    print("  Required (requires):", file=out_stream)
    for d in hard:
        sec, key = d.target.split(".", 1)
        if (sec, key) in chosen_updates:
            continue
        if d.variant_choices:
            opts_disp = "  ".join(f"[{i + 1}] @{c}" for i, c in enumerate(d.variant_choices))
            reply = input_fn(f"    ? {d.target} (for {d.required_by}) — choose variant {opts_disp}: ").strip()
            chosen_var: str | None = None
            if reply.isdigit() and 1 <= int(reply) <= len(d.variant_choices):
                chosen_var = f"@{d.variant_choices[int(reply) - 1]}"
            elif reply.startswith("@") and reply[1:] in d.variant_choices:
                chosen_var = reply
            elif reply in d.variant_choices:
                chosen_var = f"@{reply}"
            if not chosen_var:
                raise DependencyError(f"Aborted: no valid variant selected for {d.target}.", missing=missing)
            chosen_updates[(sec, key)] = chosen_var
        else:
            print(f"    + {d.target} = true  (for {d.required_by})", file=out_stream)
            chosen_updates[(sec, key)] = True

    rec_updates: dict[tuple[str, str], bool | str | None] = {}
    if soft:
        print("  Recommended (recommends):", file=out_stream)
        for d in soft:
            sec, key = d.target.split(".", 1)
            if (sec, key) in chosen_updates or (sec, key) in rec_updates or d.variant_choices:
                continue
            print(f"    + {d.target} = true  (for {d.required_by})", file=out_stream)
            rec_updates[(sec, key)] = True

    prompt_msg = (
        f"Write these to ./{CONFIG_FILENAME} and continue? [Y / n / r (required only)]: "
        if rec_updates
        else f"Write these to ./{CONFIG_FILENAME} and continue? [Y / n]: "
    )
    ans = input_fn(prompt_msg).strip().lower()
    if ans in ("n", "no"):
        raise DependencyError("Dependency installation declined by user.", missing=missing)
    if ans != "r":
        chosen_updates.update(rec_updates)

    cfg_toml = target_dir / CONFIG_FILENAME
    cur = cfg_toml.read_text(encoding="utf-8") if cfg_toml.is_file() else ""
    patched = patch_harnbay_toml_text(cur, chosen_updates)
    resolve_profile(catalog, target_dir, layer_overrides={cfg_toml: patched})
    _commit_single_file_edit(history, cfg_toml, patched, action="deps")
    return True


def _find_item_for_why(catalog: Catalog, prof: Any, query: str) -> tuple[str, str, Any]:
    if "." in query:
        grp, key = query.split(".", 1)
        gmap = getattr(prof, grp, None)
        if isinstance(gmap, dict):
            if key in gmap:
                return grp, key, gmap[key]
            if grp == "skills":
                short_hits = [(grp, sk_k, it) for sk_k, it in gmap.items() if sk_k.endswith(f":{key}")]
                if len(short_hits) == 1:
                    return short_hits[0]
                if len(short_hits) > 1:
                    opts = ", ".join(f"{g}.{k}" for g, k, _ in short_hits)
                    raise ConfigError(f"Ambiguous skill {query!r}; specify one of: {opts}")
    matches: list[tuple[str, str, Any]] = []
    for grp in VALID_SECTIONS:
        gmap = getattr(prof, grp)
        if query in gmap:
            matches.append((grp, query, gmap[query]))
        elif grp == "skills":
            for sk_k, item in gmap.items():
                if sk_k.endswith(f":{query}"):
                    matches.append((grp, sk_k, item))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        opts = ", ".join(f"{g}.{k}" for g, k, _ in matches)
        raise ConfigError(f"Ambiguous key {query!r}; specify one of: {opts}")
    raise ConfigError(f"Unknown key {query!r} in catalog.")


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-C", "--dir", default=argparse.SUPPRESS, help="Target project directory (default: cwd)")
    common.add_argument("--home", default=argparse.SUPPRESS, help="Override home root directory")
    common.add_argument("--catalog", default=argparse.SUPPRESS, help="Override path to catalog.toml")
    common.add_argument("--client", action="append", default=argparse.SUPPRESS, help="Filter target client (agy, codex, claude)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    parser = argparse.ArgumentParser(
        prog=CLI_NAME,
        description=(
            f"{APP_NAME}: declarative cascading per-project AI harness manager. "
            f"Run `{CLI_NAME}` with no arguments to open the interactive TUI (or `{CLI_NAME} status` for the ASCII diagram)."
        ),
        parents=[common],
    )
    parser.add_argument("-V", "--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", parents=[common], help="Show ASCII architecture & inheritance diagram")
    p_status.add_argument("--all", action="store_true", dest="show_all", help=f"Expand global base ~/{CONFIG_FILENAME} layer")

    p_list = sub.add_parser("list", parents=[common], help="List catalog items and status in current folder")
    p_list.add_argument("group", nargs="?", choices=VALID_SECTIONS, help="Optional group filter")
    p_list.add_argument("--enabled", action="store_true", help="Show only enabled items")
    p_list.add_argument("--available", action="store_true", help="Show only disabled items")
    p_list.add_argument("--tag", action="append", default=[], dest="tags", help="Filter items by tag (repeatable)")

    p_why = sub.add_parser("why", parents=[common], help="Explain layer-by-layer provenance of a key")
    p_why.add_argument("key", help="Key name (e.g. github, mcp.github, code-review)")

    p_show = sub.add_parser("show", parents=[common], help="Preview content of a skill, rule, plugin, or MCP definition")
    p_show.add_argument("key", help="Key name (e.g. rules.git, skills.code-review, mcp.github)")

    p_open = sub.add_parser("open", parents=[common], help="Open a skill, rule, plugin, or MCP file in $VISUAL/$EDITOR")
    p_open.add_argument("key", help="Key name (e.g. rules.git, skills.code-review, mcp.github)")
    p_open.add_argument("--path", action="store_true", dest="path_only", help="Print source file path without launching editor")

    p_mv = sub.add_parser("mv", parents=[common], help=f"Move a local {CONFIG_FILENAME} key to parent or child directory layer(s)")
    p_mv.add_argument("item", help="Key to move (<section>.<key> or unambiguous <key>)")
    p_mv.add_argument("--to", action="append", required=True, dest="to_dirs", help="Target directory (repeatable for push-down)")

    p_diff = sub.add_parser("diff", parents=[common], help="Preview file changes without writing")
    p_diff.add_argument("--all", action="store_true", dest="all_projects", help="Diff all discovered projects")
    p_diff.add_argument("--force", action="store_true", help="Preview assuming manual-edit overrides")

    p_set = sub.add_parser("set", parents=[common], help=f"Update keys in local {CONFIG_FILENAME}")
    p_set.add_argument("assignments", nargs="+", help="Assignments: <section>.<key>=<on|off|@variant|inherit>")

    p_up = sub.add_parser("up", parents=[common], help=f"Apply {CONFIG_FILENAME} cascade to project client configs")
    p_up.add_argument("--all", action="store_true", dest="all_projects", help="Apply across all discovered projects")
    p_up.add_argument("--force", action="store_true", help="Overwrite manually modified managed keys")
    p_up.add_argument("--with-deps", action="store_true", help="Automatically add unambiguous required dependencies")

    p_build = sub.add_parser("build", parents=[common], help=f"Build Store, launchers, and apply global ~/{CONFIG_FILENAME} base")
    p_build.add_argument("--pull", action="store_true", help="Pull updates for active git marketplaces and rules")
    p_build.add_argument("--force", action="store_true", help="Overwrite manually modified global files")

    sub.add_parser("index", parents=[common], help="Update catalog.index.json metadata from local/fetched marketplaces")

    p_init = sub.add_parser(
        "init",
        parents=[common],
        help="Initialize harnbay (defaults to a local registry; pass --github or --registry for remote)",
    )
    p_init.add_argument("source", nargs="?", help="Optional local registry folder, github:<owner>/<repo>, or Git URL")
    p_init.add_argument("--registry", help="Local directory path, github:<owner>/<repo>, or Git URL")
    p_init.add_argument("--github", help="GitHub registry repository '<owner>/<repo>' (clones via SSH by default)")
    p_init.add_argument("--local", action="store_true", dest="use_local", help="Initialize default local registry in ~/.harnbay/registry")
    p_init.add_argument("--https", action="store_true", help="Clone GitHub registry over HTTPS instead of SSH")
    p_init.add_argument("--profile", help=f"Starter profile name from <registry>/profiles/<name>{CONFIG_FILENAME}")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing catalog symlink or global client files")

    p_reg_mgmt = sub.add_parser(
        "registry",
        parents=[common],
        help="Inspect, browse/edit (tui/tree), compose (add/remove), or author native rules & MCPs",
    )
    p_reg_mgmt.add_argument(
        "reg_action",
        nargs="?",
        default="status",
        choices=(
            "status",
            "list",
            "tui",
            "tree",
            "add",
            "remove",
            "use",
            "pull",
            "new-rule",
            "tag",
            "targets",
            "include",
            "pick",
            "mv",
            "rm",
        ),
        help="Registry action (default: status)",
    )
    p_reg_mgmt.add_argument("target", nargs="?", help="Registry name, marketplace name, or item key (`rules.foo`, `mcp.bar@var`)")
    p_reg_mgmt.add_argument("source", nargs="?", help="Source folder/URL (for `add`), tags/drivers, or pick spec (`+plugin,~plugin,all`)")
    p_reg_mgmt.add_argument("--all-plugins", action="store_true", dest="all_mp_plugins", help="Include unpicked marketplace plugins (for `tree` / `tui`)")
    p_reg_mgmt.add_argument("--github", help="GitHub registry '<owner>/<repo>' (for `add` or `use`)")
    p_reg_mgmt.add_argument("--local", action="store_true", dest="use_local", help="Use local managed directory (for `add` or `use`)")
    p_reg_mgmt.add_argument("--https", action="store_true", help="Use HTTPS instead of SSH for GitHub URL")
    p_reg_mgmt.add_argument("--priority", type=int, help="Registry merge priority (higher overrides lower; for `add`)")
    p_reg_mgmt.add_argument("--default", action="store_true", dest="set_default", help="Set as default write registry (for `add`)")
    p_reg_mgmt.add_argument("--profile", help=f"Starter profile name from <registry>/profiles/<name>{CONFIG_FILENAME} (for `add`)")
    p_reg_mgmt.add_argument("--registry", dest="target_registry", help="Target registry name (for `new-rule` or `tag`)")
    p_reg_mgmt.add_argument("--to", dest="to_registry", help="Destination registry name (for `mv`)")
    p_reg_mgmt.add_argument("--tag", action="append", default=[], dest="reg_tags", help="Tag name (repeatable; for `new-rule` or `tag`)")
    p_reg_mgmt.add_argument("--clean-refs", action="store_true", help=f"Also remove references from {CONFIG_FILENAME} files (for `rm`)")
    p_reg_mgmt.add_argument("--force", action="store_true", help="Force replacement of existing managed registry or entry")

    p_reg = sub.add_parser("register", parents=[common], help="Register a standalone MCP server in catalog.toml")
    p_reg.add_argument("name", help="Public MCP server name")
    p_reg.add_argument("--registry", dest="target_registry", help="Target registry name (defaults to default_write registry)")
    p_reg.add_argument("--variant", help="Optional variant name under [mcp.<name>.variants.<variant>]")
    p_reg.add_argument("--url", help="HTTPS Streamable MCP URL")
    p_reg.add_argument("--command", dest="mcp_command", help="Stdio executable command")
    p_reg.add_argument("--arg", action="append", default=[], help="Command argument (repeatable)")
    p_reg.add_argument("--env", action="append", default=[], help="Secret env key from personal.env (repeatable)")
    p_reg.add_argument("--runner", help="Runner template name from [runners.*]")
    p_reg.add_argument("--service", help="Service parameter for runner")
    p_reg.add_argument("--tag", action="append", default=[], dest="tags", help="Optional tag name (repeatable)")

    p_hist = sub.add_parser("history", parents=[common], help="List configuration write history")
    p_hist.add_argument("--all", action="store_true", dest="all_scopes", help="Show history across entire account")

    p_undo = sub.add_parser("undo", parents=[common], help="Revert last committed change in current folder")
    p_undo.add_argument("--force", action="store_true", help="Force revert despite subsequent manual edits")

    p_rest = sub.add_parser("restore", parents=[common], help="Restore a specific history entry by ID")
    p_rest.add_argument("entry_id", help="History entry ID")
    p_rest.add_argument("--force", action="store_true", help="Force restore despite subsequent manual edits")

    p_prune = sub.add_parser("history-prune", parents=[common], help="Manually prune old history snapshots")
    p_prune.add_argument("--keep", type=int, required=True, help="Number of most recent snapshots to keep")

    sub.add_parser("doctor", parents=[common], help="Run environment, secret, git-ignore, and client diagnostics")
    sub.add_parser("tui", parents=[common], help=f"Open interactive terminal UI (default when running `{CLI_NAME}` in a TTY)")
    return parser


def run_cli(
    argv: list[str] | None = None,
    *,
    input_fn: Callable[[str], str] = input,
    interactive_override: bool | None = None,
    out_stream: Any = None,
    err_stream: Any = None,
) -> int:
    out = out_stream or sys.stdout
    err = err_stream or sys.stderr
    parser = _build_parser()
    ns = parser.parse_args(argv)

    json_mode = bool(getattr(ns, "json", False))
    home_dir = Path(getattr(ns, "home", Path.home())).expanduser().resolve()
    default_dir = home_dir if hasattr(ns, "home") and not hasattr(ns, "dir") else Path.cwd()
    target_dir = Path(getattr(ns, "dir", default_dir)).expanduser().resolve()
    raw_catalog_arg = getattr(ns, "catalog", None)
    catalog_link_path = (
        Path(raw_catalog_arg).expanduser()
        if raw_catalog_arg is not None
        else (home_dir / STATE_DIR_NAME / "catalog.toml")
    )
    cli_clients: list[str] | None = getattr(ns, "client", None)
    is_tty = (
        interactive_override
        if interactive_override is not None
        else (not json_mode and sys.stdin.isatty() and sys.stdout.isatty())
    )
    cmd = ns.command or ("tui" if is_tty else "status")

    history = HistoryManager(home_dir)

    try:
        # History commands work even before catalog exists
        if cmd == "history":
            scope_filter = None if getattr(ns, "all_scopes", False) else target_dir
            entries = history.list_entries(scope=scope_filter)
            if json_mode:
                print(json.dumps({"ok": True, "action": "history", "entries": entries}, indent=2, ensure_ascii=False), file=out)
            else:
                if not entries:
                    print("History is empty.", file=out)
                for e in entries:
                    rest = f" (restores {e['restores']})" if e.get("restores") else ""
                    print(
                        f"{e['id']}  [{e['status']}]  {e['action']:<10}  {e['scope']}{rest}  ({len(e.get('files', []))} file(s))",
                        file=out,
                    )
            return 0

        if cmd == "undo":
            hid = history.undo(target_dir, force=bool(getattr(ns, "force", False)))
            if json_mode:
                print(json.dumps({"ok": True, "action": "undo", "history_id": hid}, indent=2), file=out)
            else:
                print(f"✓ Reverted last change (history_id={hid}).", file=out)
            return 0

        if cmd == "restore":
            hid = history.restore(ns.entry_id, force=bool(getattr(ns, "force", False)))
            if json_mode:
                print(json.dumps({"ok": True, "action": "restore", "history_id": hid}, indent=2), file=out)
            else:
                print(f"✓ Restored entry {ns.entry_id} (new history_id={hid}).", file=out)
            return 0

        if cmd == "history-prune":
            removed = history.prune(keep=ns.keep)
            if json_mode:
                print(json.dumps({"ok": True, "action": "history-prune", "removed": removed}, indent=2), file=out)
            else:
                print(f"✓ Pruned old snapshots: {len(removed)}.", file=out)
            return 0

        if cmd == "init":
            force = bool(getattr(ns, "force", False))
            https = bool(getattr(ns, "https", False))
            if getattr(ns, "source", None) and getattr(ns, "registry", None):
                raise ConfigError("Pass registry path/URL either positionally or via --registry, not both.")
            src_spec = getattr(ns, "registry", None) or getattr(ns, "source", None)
            registry_dir, _, reg_mode, changed_reg = _activate_registry_source(
                home_dir=home_dir,
                catalog_link_path=catalog_link_path,
                source_spec=src_spec,
                github_spec=getattr(ns, "github", None),
                use_local_flag=bool(getattr(ns, "use_local", False)),
                https=https,
                force=force,
            )

            avail_profiles = _discover_registry_profiles(registry_dir)
            root_toml = home_dir / CONFIG_FILENAME
            chosen_profile: str | None = None
            req_profile = getattr(ns, "profile", None)
            if req_profile:
                if req_profile not in avail_profiles:
                    opts = ", ".join(sorted(avail_profiles)) or "(none)"
                    raise ConfigError(f"Unknown profile {req_profile!r} in {registry_dir / 'profiles'} (available: {opts}).")
                if not root_toml.exists() or force:
                    _commit_single_file_edit(
                        history,
                        root_toml,
                        avail_profiles[req_profile].read_text(encoding="utf-8"),
                        action="init-profile",
                    )
                    chosen_profile = req_profile
            elif not root_toml.exists() and avail_profiles:
                if len(avail_profiles) == 1:
                    only_k = next(iter(avail_profiles))
                    _commit_single_file_edit(
                        history,
                        root_toml,
                        avail_profiles[only_k].read_text(encoding="utf-8"),
                        action="init-profile",
                    )
                    chosen_profile = only_k
                elif is_tty:
                    keys = sorted(avail_profiles)
                    opts_s = "  ".join(f"[{i + 1}] {k}" for i, k in enumerate(keys))
                    ans = input_fn(f"Choose starter ~/{CONFIG_FILENAME} profile ({opts_s}, Enter=skip): ").strip()
                    if ans.isdigit() and 1 <= int(ans) <= len(keys):
                        chosen_profile = keys[int(ans) - 1]
                    elif ans in avail_profiles:
                        chosen_profile = ans
                    if chosen_profile:
                        _commit_single_file_edit(
                            history,
                            root_toml,
                            avail_profiles[chosen_profile].read_text(encoding="utf-8"),
                            action="init-profile",
                        )
                elif "default" in avail_profiles:
                    _commit_single_file_edit(
                        history,
                        root_toml,
                        avail_profiles["default"].read_text(encoding="utf-8"),
                        action="init-profile",
                    )
                    chosen_profile = "default"
            elif not root_toml.exists() and reg_mode == "local":
                _commit_single_file_edit(history, root_toml, DEFAULT_ROOT_PROFILE_TEXT, action="init-profile")

            catalog = load_catalog(catalog_link_path, home_dir=home_dir)
            if not catalog.personal_env_path.exists():
                catalog.personal_env_path.parent.mkdir(parents=True, exist_ok=True)
                catalog.personal_env_path.write_text("# Secrets loaded by isolated harnbay MCP launchers (mode 0600)\n", encoding="utf-8")
                os.chmod(catalog.personal_env_path, 0o600)

            added_ignores = _ensure_global_git_ignore(home_dir)

            clients = _active_clients(catalog, cli_clients)
            active_profs = discover_active_profiles(catalog, home_dir)
            catalog, fetched_sources = ensure_sources_for_profiles(catalog, active_profs, pull_updates=False)
            store = Store(catalog)
            build_summary = sync_store_and_global(catalog, clients, store, history, force=force, action="init-build")

            projects = discover_all_projects(catalog, home_dir)
            reconciled_projects = 0
            for proj in projects:
                _, _, plan, _ = _plan_project_for_clients(catalog, proj, clients, store, force=force)
                if plan.has_changes:
                    history.commit(plan, action="init-up")
                    reconciled_projects += 1

            if json_mode:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "action": "init",
                            "mode": reg_mode,
                            "registry_dir": str(registry_dir),
                            "cloned_registry": bool(changed_reg and reg_mode != "local"),
                            "created_local_registry": bool(changed_reg and reg_mode == "local"),
                            "profile": chosen_profile,
                            "fetched_sources": fetched_sources,
                            "added_git_ignores": added_ignores,
                            "build": build_summary,
                            "projects_updated": reconciled_projects,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                    file=out,
                )
            else:
                prof_msg = f", profile={chosen_profile}" if chosen_profile else ""
                fetch_msg = f", cloned sources: {', '.join(fetched_sources)}" if fetched_sources else ", 0 extra repos cloned"
                print(
                    f"✓ Initialized {APP_NAME} [{reg_mode}] -> {registry_dir}{prof_msg}{fetch_msg} ({reconciled_projects} project(s) updated).",
                    file=out,
                )
            return 0

        if cmd == "registry":
            reg_act = getattr(ns, "reg_action", "status")
            force = bool(getattr(ns, "force", False))
            https = bool(getattr(ns, "https", False))
            mpath = registries_manifest_path(home_dir)

            if reg_act in ("status", "list"):
                info = _describe_registry(home_dir, catalog_link_path)
                if json_mode:
                    print(json.dumps({"ok": True, "action": f"registry-{reg_act}", **info}, indent=2, ensure_ascii=False), file=out)
                elif info["multi_registry"] or reg_act == "list":
                    regs = info["registries"]
                    if not regs:
                        print("No registries initialized yet.", file=out)
                    else:
                        print("PRI  WRITE  NAME          MODE     DIRECTORY", file=out)
                        for r in regs:
                            w_mark = "  *  " if r["default_write"] else "     "
                            rem = f"  ({r['git_remote']})" if r["git_remote"] else ""
                            print(
                                f"{r['priority']:>3}  {w_mark}  {r['name']:<12}  {r['mode']:<7}  {r['registry_dir']}{rem}",
                                file=out,
                            )
                    ov_state = "present" if info["local_override_present"] else "absent"
                    print(f"\nLOCAL OVERRIDE : {info['local_override_path']} ({ov_state})", file=out)
                else:
                    print(f"MODE           : {info['mode']}" + (" (managed git clone)" if info["managed_clone"] else " (local filesystem)"), file=out)
                    print(f"CATALOG LINK   : {info['catalog_link']}" + (" (symlink)" if info["is_symlink"] else ""), file=out)
                    print(f"CATALOG FILE   : {info['catalog_file']}", file=out)
                    print(f"REGISTRY DIR   : {info['registry_dir']}", file=out)
                    print(f"GIT REMOTE     : {info['git_remote'] or '(none — local only)'}", file=out)
                    ov_state = "present" if info["local_override_present"] else "absent"
                    print(f"LOCAL OVERRIDE : {info['local_override_path']} ({ov_state})", file=out)
                return 0

            if reg_act == "add":
                raw_name = getattr(ns, "target", None)
                if not raw_name:
                    raise ConfigError(
                        f"Specify a registry name for `{CLI_NAME} registry add <name> [<source>] [--github <owner>/<repo>]`."
                    )
                reg_name = validate_name(raw_name, "registry name")
                src_spec = getattr(ns, "source", None)
                gh_spec = getattr(ns, "github", None)
                use_loc = bool(getattr(ns, "use_local", False))
                if gh_spec and (src_spec or use_loc):
                    raise ConfigError("Specify only one of --github, --local, or a registry path/URL.")

                default_write, entries = load_registries_manifest(home_dir)
                if not entries and catalog_link_path.is_file():
                    real_first = catalog_link_path.resolve()
                    first_dir = real_first.parent
                    first_name = "primary" if reg_name == "base" else "base"
                    managed_single = (home_dir / STATE_DIR_NAME / "registry").resolve()
                    first_remote = git_remote_origin(first_dir)
                    first_rec: dict[str, Any] = {"name": first_name, "priority": 10, "path": str(first_dir)}
                    if first_dir == managed_single and first_remote:
                        first_rec = {"name": first_name, "priority": 10, "git": first_remote, "path": str(first_dir)}
                    elif first_remote:
                        first_rec["git"] = first_remote
                    entries.append(first_rec)
                    default_write = first_name

                existing_idx = next((i for i, e in enumerate(entries) if e["name"] == reg_name), None)
                if existing_idx is not None and not force:
                    raise OwnershipConflictError(
                        f"Registry {reg_name!r} already exists in {mpath}; pass --force to update it."
                    )
                req_prio = getattr(ns, "priority", None)
                if req_prio is not None:
                    prio = int(req_prio)
                elif existing_idx is not None:
                    prio = int(entries[existing_idx]["priority"])
                else:
                    prio = (max(int(e["priority"]) for e in entries) + 10) if entries else 10

                managed_slot = home_dir / STATE_DIR_NAME / "registries" / reg_name
                if gh_spec or (src_spec and is_remote_git_spec(src_spec.strip())):
                    git_url = (
                        resolve_github_url(gh_spec, https=https)
                        if gh_spec
                        else normalize_git_url(src_spec.strip(), https=https)
                    )
                    sync_managed_git_registry(git_url, managed_slot, force=force)
                    reg_dir = managed_slot.resolve()
                    if not (reg_dir / "catalog.toml").is_file():
                        raise ConfigError(f"Cloned registry {git_url} does not contain catalog.toml at repository root.")
                    new_entry: dict[str, Any] = {"name": reg_name, "git": git_url, "priority": prio}
                    reg_mode = "github" if "github.com" in git_url.lower() else "git"
                else:
                    local_dir = Path(src_spec).expanduser() if src_spec else managed_slot
                    if local_dir.is_file() and local_dir.name == "catalog.toml":
                        local_dir = local_dir.parent
                    _ensure_local_registry_scaffold(local_dir)
                    reg_dir = local_dir.resolve()
                    loc_remote = git_remote_origin(reg_dir)
                    new_entry = {"name": reg_name, "path": str(reg_dir), "priority": prio}
                    if loc_remote:
                        new_entry["git"] = loc_remote
                    reg_mode = "local"

                if existing_idx is not None:
                    entries[existing_idx] = new_entry
                else:
                    entries.append(new_entry)

                if bool(getattr(ns, "set_default", False)) or not default_write:
                    default_write = reg_name

                mpath.parent.mkdir(parents=True, exist_ok=True)
                _commit_single_file_edit(
                    history,
                    mpath,
                    render_registries_manifest(default_write, entries),
                    action="registry-add",
                )

                req_prof = getattr(ns, "profile", None)
                chosen_prof: str | None = None
                if req_prof:
                    avail_p = _discover_registry_profiles(reg_dir)
                    if req_prof not in avail_p:
                        opts = ", ".join(sorted(avail_p)) or "(none)"
                        raise ConfigError(f"Unknown profile {req_prof!r} in {reg_dir / 'profiles'} (available: {opts}).")
                    root_toml = home_dir / CONFIG_FILENAME
                    if not root_toml.exists() or force:
                        _commit_single_file_edit(
                            history,
                            root_toml,
                            avail_p[req_prof].read_text(encoding="utf-8"),
                            action="registry-profile",
                        )
                        chosen_prof = req_prof

                catalog = load_catalog(catalog_link_path, home_dir=home_dir)
                clients = _active_clients(catalog, cli_clients)
                active_profs = discover_active_profiles(catalog, home_dir)
                catalog, fetched_sources = ensure_sources_for_profiles(catalog, active_profs, pull_updates=False)
                store = Store(catalog)
                summary = sync_store_and_global(catalog, clients, store, history, force=force, action="registry-add-build")
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-add",
                                "name": reg_name,
                                "priority": prio,
                                "mode": reg_mode,
                                "registry_dir": str(reg_dir),
                                "default_write": default_write == reg_name,
                                "profile": chosen_prof,
                                "fetched_sources": fetched_sources,
                                "build": summary,
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        file=out,
                    )
                else:
                    print(f"✓ Added registry {reg_name!r} (priority={prio}, mode={reg_mode}) -> {reg_dir}", file=out)
                return 0

            if reg_act == "remove":
                rm_name = getattr(ns, "target", None)
                if not rm_name:
                    raise ConfigError(f"Specify a registry name for `{CLI_NAME} registry remove <name>`.")
                default_write, entries = load_registries_manifest(home_dir)
                if not entries:
                    raise ConfigError(f"Multi-registry manifest {mpath} does not exist.")
                remaining = [e for e in entries if e["name"] != rm_name]
                if len(remaining) == len(entries):
                    avail = ", ".join(e["name"] for e in entries)
                    raise ConfigError(f"Unknown registry {rm_name!r} (configured: {avail}).")
                if not remaining:
                    raise ConfigError("Cannot remove the last remaining registry.")
                if default_write == rm_name:
                    default_write = sorted(remaining, key=lambda x: int(x["priority"]))[-1]["name"]
                _commit_single_file_edit(
                    history,
                    mpath,
                    render_registries_manifest(default_write, remaining),
                    action="registry-remove",
                )
                catalog = load_catalog(catalog_link_path, home_dir=home_dir)
                clients = _active_clients(catalog, cli_clients)
                store = Store(catalog)
                summary = sync_store_and_global(catalog, clients, store, history, force=force, action="registry-remove-build")
                if json_mode:
                    print(
                        json.dumps({"ok": True, "action": "registry-remove", "removed": rm_name, "build": summary}, indent=2),
                        file=out,
                    )
                else:
                    print(f"✓ Removed registry {rm_name!r} from {mpath}.", file=out)
                return 0

            if reg_act == "use":
                src_spec = getattr(ns, "target", None) or getattr(ns, "source", None)
                gh_spec = getattr(ns, "github", None)
                use_loc = bool(getattr(ns, "use_local", False))
                if not src_spec and not gh_spec and not use_loc:
                    raise ConfigError(
                        f"Specify a target for `{CLI_NAME} registry use`: `<local-dir>`, `--local`, or `--github <owner>/<repo>`."
                    )
                if mpath.is_file():
                    if not force:
                        raise OwnershipConflictError(
                            f"Multi-registry manifest {mpath} is active; use `{CLI_NAME} registry add/remove` or pass --force to switch back to a single registry."
                        )
                    _commit_single_file_edit(history, mpath, "", action="registry-use-single")
                registry_dir, _, reg_mode, _ = _activate_registry_source(
                    home_dir=home_dir,
                    catalog_link_path=catalog_link_path,
                    source_spec=src_spec,
                    github_spec=gh_spec,
                    use_local_flag=use_loc,
                    https=https,
                    force=force,
                )
                catalog = load_catalog(catalog_link_path, home_dir=home_dir)
                clients = _active_clients(catalog, cli_clients)
                active_profs = discover_active_profiles(catalog, home_dir)
                catalog, fetched_sources = ensure_sources_for_profiles(catalog, active_profs, pull_updates=False)
                store = Store(catalog)
                summary = sync_store_and_global(catalog, clients, store, history, force=force, action="registry-use")
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-use",
                                "mode": reg_mode,
                                "registry_dir": str(registry_dir),
                                "fetched_sources": fetched_sources,
                                "build": summary,
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        file=out,
                    )
                else:
                    print(f"✓ Switched active registry [{reg_mode}] -> {registry_dir}", file=out)
                return 0

            if reg_act == "pull":
                only_name = getattr(ns, "target", None)
                info = _describe_registry(home_dir, catalog_link_path)
                if not info["exists"]:
                    raise ConfigError(f"Catalog not initialized yet; run `{CLI_NAME} init`.")
                pulled_regs: list[str] = []
                if info["multi_registry"]:
                    specs = resolve_registry_specs(catalog_link_path, home_dir)
                    if only_name and not any(s.name == only_name for s in specs):
                        avail = ", ".join(s.name for s in specs)
                        raise ConfigError(f"Unknown registry {only_name!r} (configured: {avail}).")
                    for sp in specs:
                        if only_name and sp.name != only_name:
                            continue
                        rem = git_remote_origin(sp.root_dir) if sp.root_dir.is_dir() else sp.git_url
                        if not rem:
                            if only_name:
                                raise ConfigError(f"Registry {sp.name!r} at {sp.root_dir} is local-only (no git remote).")
                            continue
                        if sp.root_dir.is_dir() and git_is_dirty(sp.root_dir) and not force:
                            raise OwnershipConflictError(
                                f"Registry {sp.name!r} at {sp.root_dir} has uncommitted local changes; commit or stash them before pulling."
                            )
                        clone_or_pull_git_repo(rem, sp.root_dir, update=True)
                        pulled_regs.append(sp.name)
                else:
                    reg_dir = Path(info["registry_dir"])
                    remote = info["git_remote"]
                    if not remote:
                        raise ConfigError(f"Active registry at {reg_dir} is local-only (no git remote configured).")
                    if git_is_dirty(reg_dir) and not force:
                        raise OwnershipConflictError(
                            f"Registry at {reg_dir} has uncommitted local changes; commit or stash them before pulling."
                        )
                    clone_or_pull_git_repo(remote, reg_dir, update=True)
                    pulled_regs.append("default")

                catalog = load_catalog(catalog_link_path, home_dir=home_dir)
                clients = _active_clients(catalog, cli_clients)
                active_profs = discover_active_profiles(catalog, home_dir)
                catalog, fetched_sources = ensure_sources_for_profiles(catalog, active_profs, pull_updates=True)
                store = Store(catalog)
                summary = sync_store_and_global(catalog, clients, store, history, force=force, action="registry-pull")
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-pull",
                                "registry_dir": info["registry_dir"],
                                "git_remote": info["git_remote"],
                                "pulled_registries": pulled_regs,
                                "fetched_sources": fetched_sources,
                                "build": summary,
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        file=out,
                    )
                else:
                    print(f"✓ Pulled registry updates ({', '.join(pulled_regs) or 'none'}) and synchronized Store.", file=out)
                return 0

            # Remaining `hb registry` actions require loaded catalog (`tui`, `tree`, `new-rule`, `tag`, `mv`, `rm`)
            catalog = load_catalog(catalog_link_path, home_dir=home_dir)
            clients = _active_clients(catalog, cli_clients)
            store = Store(catalog)

            def _parse_registry_item_spec(raw_item: str | None) -> tuple[str, str, str | None]:
                if not raw_item:
                    raise ConfigError("Specify an item key (e.g. `rules.git@personal`, `mcp.drawio`, `plugins.code-review`).")
                var_part: str | None = None
                base_part = raw_item
                if "@" in raw_item:
                    base_part, var_part = raw_item.split("@", 1)
                prof_tmp = resolve_profile(catalog, home_dir, enforce_policy=False)
                grp_found, key_found, _ = _find_item_for_why(catalog, prof_tmp, base_part)
                return grp_found, key_found, var_part

            if reg_act == "tui":
                if json_mode or not is_tty:
                    raise ConfigError(f"`{CLI_NAME} registry tui` requires an interactive terminal TTY.")
                from .tui import TuiModel, run_curses_tui

                init_reg = getattr(ns, "target", None) or getattr(ns, "target_registry", None)
                if init_reg:
                    catalog.default_write_registry(init_reg)
                model = TuiModel(
                    catalog=catalog,
                    target_dir=target_dir,
                    clients=clients,
                    store=store,
                    history=history,
                    initial_mode="studio",
                    initial_registry=init_reg,
                )
                if bool(getattr(ns, "all_mp_plugins", False)):
                    model.show_unpicked_plugins = True
                return run_curses_tui(model)

            if reg_act == "tree":
                from .tree import build_hierarchy_tree

                flt_reg = getattr(ns, "target", None) or getattr(ns, "target_registry", None)
                if flt_reg:
                    catalog.default_write_registry(flt_reg)
                show_unpicked_flag = bool(getattr(ns, "all_mp_plugins", False)) or catalog.show_unpicked_plugins
                all_exp: set[str] = set()
                nodes, all_exp = build_hierarchy_tree(
                    catalog,
                    store,
                    mode="studio",
                    expanded_ids=all_exp,
                    default_expanded_Ready=False,
                    registry_filter=flt_reg,
                    show_unpicked=show_unpicked_flag,
                )
                for _ in range(2):
                    for n in nodes:
                        if n.has_children:
                            all_exp.add(n.node_id)
                    nodes, all_exp = build_hierarchy_tree(
                        catalog,
                        store,
                        mode="studio",
                        expanded_ids=all_exp,
                        default_expanded_Ready=True,
                        registry_filter=flt_reg,
                        show_unpicked=show_unpicked_flag,
                    )
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-tree",
                                "registry_filter": flt_reg,
                                "nodes": [
                                    {
                                        "id": n.node_id,
                                        "depth": n.depth,
                                        "kind": n.kind,
                                        "title": n.title,
                                        "subtitle": n.subtitle,
                                        "native": n.is_native,
                                        "registry": n.origin_registry,
                                        "tags": list(n.tags),
                                        "edit_path": str(n.edit_path) if n.edit_path else None,
                                        "edit_line": n.edit_line,
                                    }
                                    for n in nodes
                                ],
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        file=out,
                    )
                else:
                    for n in nodes:
                        if n.kind == "root":
                            print(f"\n{n.title} {n.subtitle}".rstrip(), file=out)
                            continue
                        ind = "  " * n.depth
                        own = "✎" if n.is_native else "🔒"
                        sub = f" {n.subtitle}" if n.subtitle else ""
                        t_s = ("  [" + " ".join(f"#{t}" for t in n.tags) + "]") if n.tags else ""
                        r_s = f"  {{{n.origin_registry}}}" if n.origin_registry else ""
                        print(f"{ind}{own} {n.title}{sub}{t_s}{r_s}", file=out)
                return 0

            if reg_act == "new-rule":
                raw_r = getattr(ns, "target", None)
                if not raw_r:
                    raise ConfigError(f"Specify rule name: `{CLI_NAME} registry new-rule <name>[@<variant>] [--registry <reg>]`.")
                r_nm, r_var = (raw_r.split("@", 1)[0], raw_r.split("@", 1)[1]) if "@" in raw_r else (raw_r, None)
                md_fp, reg_used = create_native_rule(
                    catalog,
                    reg_name=getattr(ns, "target_registry", None),
                    rule_name=r_nm,
                    variant=r_var,
                    tags=list(getattr(ns, "reg_tags", ())),
                )
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-new-rule",
                                "rule": r_nm,
                                "variant": r_var,
                                "registry": reg_used.name,
                                "path": str(md_fp),
                                "catalog": str(reg_used.catalog_path),
                            },
                            indent=2,
                        ),
                        file=out,
                    )
                else:
                    v_s = f"@{r_var}" if r_var else ""
                    print(f"✓ Created native rule rules.{r_nm}{v_s} -> {md_fp} (registry={reg_used.name}).", file=out)
                return 0

            if reg_act == "tag":
                grp_t, key_t, var_t = _parse_registry_item_spec(getattr(ns, "target", None))
                raw_tags: list[str] = list(getattr(ns, "reg_tags", ()))
                pos_tags = getattr(ns, "source", None)
                if pos_tags is not None:
                    raw_tags.extend(x.strip() for x in pos_tags.replace(",", " ").split() if x.strip())
                reg_used = set_item_tags_in_registry(
                    catalog,
                    reg_name=getattr(ns, "target_registry", None),
                    section=grp_t,
                    key=key_t,
                    tags=raw_tags,
                    variant=var_t,
                )
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-tag",
                                "item": f"{grp_t}.{key_t}" + (f"@{var_t}" if var_t else ""),
                                "tags": [t.lstrip("#") for t in raw_tags if t.lstrip("#")],
                                "registry": reg_used.name,
                            },
                            indent=2,
                        ),
                        file=out,
                    )
                else:
                    print(f"✓ Updated #tags for {grp_t}.{key_t} in registry {reg_used.name!r}.", file=out)
                return 0

            if reg_act == "targets":
                grp_drv, key_drv, _ = _parse_registry_item_spec(getattr(ns, "target", None))
                pos_drvs = getattr(ns, "source", None) or "all"
                drv_list = [x.strip() for x in pos_drvs.replace(",", " ").split() if x.strip()]
                reg_used, clean_drvs = set_item_targets_in_registry(
                    catalog,
                    reg_name=getattr(ns, "target_registry", None),
                    section=grp_drv,
                    key=key_drv,
                    targets=drv_list,
                )
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-targets",
                                "item": f"{grp_drv}.{key_drv}",
                                "targets": list(clean_drvs),
                                "registry": reg_used.name,
                            },
                            indent=2,
                        ),
                        file=out,
                    )
                else:
                    print(
                        f"✓ Updated target drivers for {grp_drv}.{key_drv} -> {', '.join(clean_drvs)} (registry={reg_used.name}).",
                        file=out,
                    )
                return 0

            if reg_act in ("pick", "include"):
                mp_target = getattr(ns, "target", None)
                if not mp_target:
                    raise ConfigError(
                        f"Specify marketplace name: `{CLI_NAME} registry pick <marketplace> <+plugin|~plugin|all|p1,p2>`."
                    )
                raw_pick = getattr(ns, "source", None) or "all"
                pick_tokens = [x.strip() for x in raw_pick.replace(",", " ").split() if x.strip()]
                reg_used, updated_pick = update_marketplace_pick_in_registry(
                    catalog,
                    mp_name=mp_target,
                    pick_specs=pick_tokens,
                    reg_name=getattr(ns, "target_registry", None),
                    toml_dirs=discover_existing_toml_dirs(catalog, home_dir),
                )
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-pick",
                                "marketplace": mp_target,
                                "pick": list(updated_pick) if updated_pick else None,
                                "registry": reg_used.name,
                            },
                            indent=2,
                        ),
                        file=out,
                    )
                else:
                    disp_p = ", ".join(updated_pick) if updated_pick else "ALL local plugins"
                    print(
                        f"✓ Updated pick for marketplace {mp_target!r} -> {disp_p} (registry={reg_used.name}).",
                        file=out,
                    )
                return 0

            if reg_act == "mv":
                dst_r = getattr(ns, "to_registry", None)
                if not dst_r:
                    raise ConfigError(f"Pass `--to <registry>` for `{CLI_NAME} registry mv <item> --to <registry>`.")
                grp_m, key_m, var_m = _parse_registry_item_spec(getattr(ns, "target", None))
                res_m = move_native_item_between_registries(
                    catalog, section=grp_m, key=key_m, dst_reg_name=dst_r, variant=var_m
                )
                if json_mode:
                    print(json.dumps({"ok": True, "action": "registry-mv", **res_m}, indent=2), file=out)
                else:
                    print(f"✓ Moved {res_m['item']} from {res_m['from_registry']} -> {res_m['to_registry']}.", file=out)
                    for w_msg in res_m["warnings"]:
                        print(f"  ⚠ {w_msg}", file=out)
                return 0

            if reg_act == "rm":
                grp_d, key_d, var_d = _parse_registry_item_spec(getattr(ns, "target", None))
                toml_dirs = discover_existing_toml_dirs(catalog, home_dir)
                res_d = delete_native_item_from_registry(
                    catalog,
                    toml_dirs=toml_dirs,
                    section=grp_d,
                    key=key_d,
                    variant=var_d,
                    clean_project_refs=bool(getattr(ns, "clean_refs", False)),
                )
                ref_hid: str | None = None
                if res_d["project_patches"]:
                    ref_hid = commit_toml_edits(history, home_dir, res_d["project_patches"], action="registry-rm-refs")
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "registry-rm",
                                "registry": res_d["registry"],
                                "removed_files": res_d["removed_files"],
                                "cleaned_project_files": [str(p) for p in res_d["project_patches"]],
                                "history_id": ref_hid,
                            },
                            indent=2,
                        ),
                        file=out,
                    )
                else:
                    print(f"✓ Removed {grp_d}.{key_d} from registry {res_d['registry']!r}.", file=out)
                return 0

        if cmd == "register":
            spec: dict[str, Any] = {}
            if ns.url:
                spec["url"] = ns.url
            elif ns.runner:
                spec["runner"] = ns.runner
                if ns.service:
                    spec["service"] = ns.service
            elif ns.mcp_command:
                spec["command"] = ns.mcp_command
                if ns.arg:
                    spec["args"] = list(ns.arg)
            else:
                raise ConfigError(f"Specify one of --url, --command, or --runner for `{CLI_NAME} register`.")
            if ns.env:
                spec["env"] = list(ns.env)
            if ns.tags:
                spec["tags"] = [t.lstrip("#") for t in ns.tags if t.lstrip("#")]

            target_reg_arg = getattr(ns, "target_registry", None)
            mpath = registries_manifest_path(home_dir)
            if mpath.is_file() or catalog_link_path.is_file():
                existing_cat = load_catalog(catalog_link_path, home_dir=home_dir)
                chosen_reg = existing_cat.default_write_registry(target_reg_arg)
                real_cat_file = chosen_reg.catalog_path.resolve()
                cur_cat = real_cat_file.read_text(encoding="utf-8") if real_cat_file.is_file() else ""
                new_cat = append_catalog_mcp_text(cur_cat, name=ns.name, spec=spec, variant=ns.variant)
                load_catalog(catalog_link_path, home_dir=home_dir, file_overrides={real_cat_file: new_cat})
                reg_label = chosen_reg.name
            else:
                if target_reg_arg:
                    raise ConfigError(f"Registry {target_reg_arg!r} not found (catalog not initialized yet).")
                real_cat_file = catalog_link_path.resolve() if catalog_link_path.exists() else catalog_link_path
                cur_cat = real_cat_file.read_text(encoding="utf-8") if real_cat_file.is_file() else ""
                new_cat = append_catalog_mcp_text(cur_cat, name=ns.name, spec=spec, variant=ns.variant)
                tmp_check = real_cat_file.parent / f".check-{real_cat_file.name}"
                real_cat_file.parent.mkdir(parents=True, exist_ok=True)
                try:
                    tmp_check.write_text(new_cat, encoding="utf-8")
                    load_catalog(tmp_check, home_dir=home_dir)
                finally:
                    tmp_check.unlink(missing_ok=True)
                reg_label = "default"

            hid = _commit_single_file_edit(history, real_cat_file, new_cat, action="register")
            if json_mode:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "action": "register",
                            "name": ns.name,
                            "registry": reg_label,
                            "catalog": str(real_cat_file),
                            "history_id": hid,
                        },
                        indent=2,
                    ),
                    file=out,
                )
            else:
                v_disp = f" (@{ns.variant})" if ns.variant else ""
                print(f"✓ Registered MCP {ns.name}{v_disp} in {real_cat_file}.", file=out)
            return 0

        catalog = load_catalog(catalog_link_path, home_dir=home_dir)
        clients = _active_clients(catalog, cli_clients)
        store = Store(catalog)

        if cmd == "index":
            updated = catalog.write_index()
            if json_mode:
                print(
                    json.dumps({"ok": True, "action": "index", "path": str(catalog.index_path), "updated": updated}, indent=2),
                    file=out,
                )
            else:
                status_w = "Updated" if updated else "Already up to date"
                print(f"✓ {status_w}: {catalog.index_path}", file=out)
            return 0

        if cmd == "build":
            pull = bool(getattr(ns, "pull", False))
            force = bool(getattr(ns, "force", False))
            pulled_reg_names: list[str] = []
            managed_single = (home_dir / STATE_DIR_NAME / "registry").resolve()
            managed_multi = (home_dir / STATE_DIR_NAME / "registries").resolve()
            if pull:
                for rspec in catalog.registries:
                    is_managed_clone = rspec.root_dir == managed_single or rspec.root_dir.is_relative_to(managed_multi)
                    if not is_managed_clone:
                        continue
                    reg_remote = git_remote_origin(rspec.root_dir)
                    if reg_remote and not git_is_dirty(rspec.root_dir):
                        if clone_or_pull_git_repo(reg_remote, rspec.root_dir, update=True):
                            pulled_reg_names.append("registry" if rspec.name == "default" else f"registry:{rspec.name}")
                if pulled_reg_names:
                    catalog = load_catalog(catalog_link_path, home_dir=home_dir)
                    clients = _active_clients(catalog, cli_clients)
            active_profs = discover_active_profiles(catalog, home_dir)
            catalog, fetched_sources = ensure_sources_for_profiles(catalog, active_profs, pull_updates=pull)
            if pulled_reg_names:
                fetched_sources = [*pulled_reg_names, *fetched_sources]
            store = Store(catalog)
            summary = sync_store_and_global(catalog, clients, store, history, force=force, action="build")
            copy_refresh = refresh_managed_copies(catalog, clients, store, history, force=force)
            if json_mode:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "action": "build",
                            "fetched_sources": fetched_sources,
                            **summary,
                            "managed_copies_refreshed": copy_refresh,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                    file=out,
                )
            else:
                total_u = (
                    len(summary["launchers_updated"])
                    + len(summary["agy_store_updated"])
                    + len(summary["codex_store_updated"])
                    + len(summary["global_files_updated"])
                )
                fetch_note = f", fetched: {', '.join(fetched_sources)}" if fetched_sources else ""
                print(
                    f"✓ Store and global base synchronized (updated objects: {total_u}{fetch_note}, history_id={summary['history_id']}).",
                    file=out,
                )
                for rec in copy_refresh:
                    if rec["changed"]:
                        print(f"✓ {rec['project']}: refreshed {len(rec['files'])} managed copy(ies)", file=out)
                    for w_msg in rec["warnings"]:
                        print(f"  ⚠ {rec['project']}: {w_msg}", file=out)
            return 0

        if cmd == "set":
            updates: dict[tuple[str, str], bool | str | None] = {}
            for raw_assign in ns.assignments:
                if "=" not in raw_assign or "." not in raw_assign.split("=", 1)[0]:
                    raise ConfigError(f"Expected <section>.<key>=<on|off|@variant|inherit>, got {raw_assign!r}.")
                lhs, rhs = raw_assign.split("=", 1)
                sec, key = lhs.split(".", 1)
                if sec not in VALID_SECTIONS:
                    raise ConfigError(f"Invalid section {sec!r} in {raw_assign!r}.")
                low = rhs.lower()
                if low in ("on", "true"):
                    val: bool | str | None = True
                elif low in ("off", "false"):
                    val = False
                elif low == "inherit":
                    val = None
                elif rhs.startswith("@"):
                    val = rhs
                else:
                    raise ConfigError(f"Invalid value {rhs!r}; expected on, off, inherit, or @variant.")
                updates[(sec, key)] = val

            cfg_toml = target_dir / CONFIG_FILENAME
            cur = cfg_toml.read_text(encoding="utf-8") if cfg_toml.is_file() else ""
            patched = patch_harnbay_toml_text(cur, updates)
            validate_subtree_policy(catalog, [target_dir], {cfg_toml: patched})
            hid = _commit_single_file_edit(history, cfg_toml, patched, action="set")

            if json_mode:
                print(json.dumps({"ok": True, "action": "set", "target": str(cfg_toml), "history_id": hid}, indent=2), file=out)
            else:
                print(f"✓ Updated {cfg_toml} (history_id={hid}). Run `{CLI_NAME} up` to apply to clients.", file=out)
            return 0

        if cmd == "mv":
            prof = resolve_profile(catalog, target_dir)
            grp, key, _ = _find_item_for_why(catalog, prof, ns.item)
            to_paths = [Path(p) if Path(p).is_absolute() or p.startswith("~") else (target_dir / p) for p in ns.to_dirs]
            new_drafts = compute_move_drafts(catalog, target_dir, grp, key, to_paths)
            hid = commit_toml_edits(history, target_dir, new_drafts, action="mv")
            if json_mode:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "action": "mv",
                            "item": f"{grp}.{key}",
                            "from": str(target_dir),
                            "to": [str(p.expanduser().resolve()) for p in to_paths],
                            "history_id": hid,
                        },
                        indent=2,
                    ),
                    file=out,
                )
            else:
                dest_s = ", ".join(str(p.expanduser().resolve()) for p in to_paths)
                print(
                    f"✓ Moved {grp}.{key} from {target_dir} -> {dest_s} (history_id={hid}). Run `{CLI_NAME} up --all` to apply.",
                    file=out,
                )
            return 0

        if cmd in ("show", "open"):
            prof = resolve_profile(catalog, target_dir)
            grp, key, item = _find_item_for_why(catalog, prof, ns.key)
            src_path, preview_body = resolve_item_source(catalog, store, grp, key, item.variant)
            if cmd == "show":
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "show",
                                "group": grp,
                                "key": key,
                                "path": str(src_path) if src_path else None,
                                "content": preview_body,
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        file=out,
                    )
                else:
                    if src_path:
                        print(f"# Source: {src_path}\n", file=out)
                    print(preview_body, file=out)
                return 0

            # cmd == "open"
            if src_path is None:
                raise ConfigError(
                    f"Source file for {grp}.{key} is not fetched locally yet (enable and run `{CLI_NAME} up` to clone on demand)."
                )
            if json_mode or bool(getattr(ns, "path_only", False)):
                if json_mode:
                    print(json.dumps({"ok": True, "action": "open", "group": grp, "key": key, "path": str(src_path)}, indent=2), file=out)
                else:
                    print(str(src_path), file=out)
                return 0
            if not is_tty:
                raise ConfigError(f"`{CLI_NAME} open` requires a TTY (or pass `--path` to print the file path).")
            if grp in ("plugins", "skills") and (grp == "plugins" or catalog.skills[key].plugin is not None):
                raise OwnershipConflictError(
                    f"🔒 {grp}.{key} belongs to an external plugin marketplace (read-only in {APP_NAME}). "
                    f"Use `{CLI_NAME} show {grp}.{key}` to read it, or `{CLI_NAME} open --path {grp}.{key}` to inspect its location."
                )
            line_no = 1
            if grp == "mcp" and key in catalog.mcp and src_path.name == "catalog.toml":
                v_k = item.variant or catalog.mcp[key].default_variant or "default"
                cands = (f"mcp.{key}.variants.{v_k}", f"mcp.{key}") if v_k != "default" else (f"mcp.{key}",)
                line_no = find_toml_section_line(src_path, cands)
            ed_cmd = resolve_editor_command(src_path, line_no)
            return subprocess.call(ed_cmd)

        if cmd == "status":
            if target_dir == home_dir:
                base_prof = resolve_profile(catalog, home_dir)
                g_sync: dict[str, bool] = {}
                for cl in clients:
                    g_ops = DRIVERS[cl]().plan_global(catalog, base_prof, store)
                    gp = build_reconcile_plan(
                        home_dir=home_dir,
                        scope=home_dir,
                        ops=g_ops,
                        input_files=[*catalog.input_files, *base_prof.layer_files],
                        force=True,
                    )
                    g_sync[cl] = not gp.has_changes
                if json_mode:
                    print(json.dumps(profile_to_json_dict(catalog, base_prof, base_prof, g_sync), indent=2, ensure_ascii=False), file=out)
                else:
                    print(render_status_diagram(catalog, base_prof, base_prof, g_sync, show_all=True), end="", file=out)
                return 0

            prof, base_prof, _, per_sync = _plan_project_for_clients(catalog, target_dir, clients, store, force=True)
            if json_mode:
                status_doc = profile_to_json_dict(catalog, prof, base_prof, per_sync)
                status_doc["managed_copy_drift"] = find_copy_drift(home_dir, target_dir)
                print(json.dumps(status_doc, indent=2, ensure_ascii=False), file=out)
            else:
                print(
                    render_status_diagram(
                        catalog, prof, base_prof, per_sync, show_all=bool(getattr(ns, "show_all", False))
                    ),
                    end="",
                    file=out,
                )
            return 0

        if cmd == "list":
            prof = resolve_profile(catalog, target_dir)
            want_tags = {t.lstrip("#") for t in getattr(ns, "tags", ()) if t.lstrip("#")}
            rows: list[dict[str, Any]] = []
            groups = (ns.group,) if ns.group else VALID_SECTIONS
            for grp in groups:
                for k, item in sorted(getattr(prof, grp).items()):
                    if ns.enabled and not item.enabled:
                        continue
                    if ns.available and item.enabled:
                        continue
                    if want_tags and not want_tags.issubset(set(item.tags)):
                        continue
                    rows.append(
                        {
                            "group": grp,
                            "key": k,
                            "enabled": item.enabled,
                            "variant": item.variant,
                            "source_layer": str(item.source_layer) if item.source_layer else None,
                            "via_plugin": item.via_plugin,
                            "tags": list(item.tags),
                        }
                    )
            if json_mode:
                print(json.dumps({"ok": True, "action": "list", "items": rows}, indent=2, ensure_ascii=False), file=out)
            else:
                for r in rows:
                    state_s = "ON " if r["enabled"] else "off"
                    var_s = f" (@{r['variant']})" if r["variant"] and r["variant"] != "default" else ""
                    tag_s = ("  [" + " ".join(f"#{t}" for t in r["tags"]) + "]") if r["tags"] else ""
                    src_s = f" <- {r['source_layer']}" if r["source_layer"] else ""
                    print(f"[{state_s}] {r['group']}.{r['key']}{var_s}{tag_s}{src_s}", file=out)
            return 0

        if cmd == "why":
            prof = resolve_profile(catalog, target_dir)
            grp, key, item = _find_item_for_why(catalog, prof, ns.key)
            runtime_info = None
            origin_reg = "default"
            overridden_regs: tuple[str, ...] = ()
            if grp == "mcp" and key in catalog.mcp:
                m_entry = catalog.mcp[key]
                v_pick = (
                    m_entry.variants[item.variant]
                    if (item.variant and item.variant in m_entry.variants)
                    else m_entry.variants[m_entry.default_variant or next(iter(m_entry.variants))]
                )
                origin_reg = v_pick.origin_registry
                overridden_regs = v_pick.overridden_registries
                if item.enabled and item.variant:
                    runtime_info = store.resolve_mcp_runtime(v_pick)
            elif grp == "rules" and key in catalog.rules:
                r_pick = catalog.rules[key].get_variant(item.variant)
                origin_reg = r_pick.origin_registry
                overridden_regs = r_pick.overridden_registries
            elif grp == "plugins" and key in catalog.plugins_by_name:
                provs = catalog.plugins_by_name[key]
                pspec = next((p for p in provs if p.marketplace == item.variant), provs[0])
                origin_reg = pspec.origin_registry
            elif grp == "skills" and key in catalog.skills:
                origin_reg = catalog.skills[key].origin_registry

            payload = {
                "ok": True,
                "action": "why",
                "group": grp,
                "key": key,
                "enabled": item.enabled,
                "variant": item.variant,
                "via_plugin": item.via_plugin,
                "registry": origin_reg,
                "overridden_registries": list(overridden_regs),
                "tags": list(item.tags),
                "targets": list(item.targets),
                "runtime": runtime_info,
                "steps": [
                    {
                        "layer": str(s.layer_path),
                        "raw_key": s.raw_key,
                        "value": s.value,
                        "via_plugin": s.via_plugin,
                    }
                    for s in item.steps
                ],
            }
            if json_mode:
                print(json.dumps(payload, indent=2, ensure_ascii=False), file=out)
            else:
                st_label = "ENABLED" if item.enabled else "DISABLED"
                v_label = f" (variant: @{item.variant})" if item.variant and item.variant != "default" else ""
                r_label = ""
                if len(catalog.registries) > 1 or origin_reg != "default":
                    ov_s = f", overrides: {', '.join(overridden_regs)}" if overridden_regs else ""
                    r_label = f"  {{registry: {origin_reg}{ov_s}}}"
                t_label = ("  [" + " ".join(f"#{t}" for t in item.tags) + "]") if item.tags else ""
                print(f"{grp}.{key}: {st_label}{v_label}{r_label}{t_label}", file=out)
                if not item.steps:
                    print(f"  • not mentioned in any {CONFIG_FILENAME} layer (disabled by default)", file=out)
                for s in item.steps:
                    via_p = f" (via plugin {s.via_plugin})" if s.via_plugin else ""
                    print(f"  • {s.layer_path}: {s.raw_key} = {s.value!r}{via_p}", file=out)
                if runtime_info:
                    print(f"  → runtime: {json.dumps(runtime_info, ensure_ascii=False)}", file=out)
            return 0

        if cmd in ("diff", "up"):
            all_projs = bool(getattr(ns, "all_projects", False))
            force = bool(getattr(ns, "force", False))
            if not all_projs and target_dir == home_dir:
                raise ConfigError(
                    f"Target is home root `~`; use `{CLI_NAME} build` for global base or `-C <project>` / `--all` for projects."
                )
            targets = discover_all_projects(catalog, home_dir) if all_projs else [target_dir]

            if cmd == "diff":
                results = []
                for proj in targets:
                    prof, _, plan, _ = _plan_project_for_clients(catalog, proj, clients, store, force=force)
                    results.append((proj, prof, plan))
                if json_mode:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "diff",
                                "projects": [
                                    {
                                        "project": str(proj),
                                        "changed": plan.has_changes,
                                        "files": [str(c.path) for c in plan.changes],
                                        "diff": "".join(c.unified_diff() for c in plan.changes),
                                        "warnings": plan.warnings,
                                    }
                                    for proj, _, plan in results
                                ],
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        file=out,
                    )
                else:
                    any_diff = False
                    for proj, _, plan in results:
                        if not plan.has_changes:
                            continue
                        any_diff = True
                        print(f"── {proj} ({len(plan.changes)} file(s)) ──", file=out)
                        for c in plan.changes:
                            print(c.unified_diff(), end="", file=out)
                    if not any_diff:
                        print("No changes (all client files are in sync).", file=out)
                return 0

            # cmd == "up"
            profs_for_fetch: list[ResolvedProfile] = [resolve_profile(catalog, home_dir)]
            for proj in targets:
                prof = resolve_profile(catalog, proj)
                if any(d.hard for d in prof.missing_deps):
                    _resolve_missing_deps_interactively(
                        catalog,
                        proj,
                        prof.missing_deps,
                        history,
                        auto_unambiguous=bool(getattr(ns, "with_deps", False)),
                        interactive=(is_tty and not all_projs),
                        input_fn=input_fn,
                        out_stream=out,
                    )
                    prof = resolve_profile(catalog, proj)
                profs_for_fetch.append(prof)

            catalog, fetched_sources = ensure_sources_for_profiles(catalog, profs_for_fetch, pull_updates=False)
            store = Store(catalog)
            if fetched_sources:
                sync_store_and_global(catalog, clients, store, history, force=force, action="auto-build")
            else:
                store.ensure_launchers()

            applied_records = []
            for proj in targets:
                _, _, plan, _ = _plan_project_for_clients(catalog, proj, clients, store, force=force)
                hid = history.commit(plan, action="up")
                applied_records.append(
                    {
                        "project": str(proj),
                        "changed": plan.has_changes,
                        "history_id": hid,
                        "files": [str(c.path) for c in plan.changes],
                        "warnings": plan.warnings,
                    }
                )

            if json_mode:
                print(
                    json.dumps(
                        {"ok": True, "action": "up", "fetched_sources": fetched_sources, "results": applied_records},
                        indent=2,
                        ensure_ascii=False,
                    ),
                    file=out,
                )
            else:
                if fetched_sources:
                    print(f"✓ Lazily cloned on-demand source(s): {', '.join(fetched_sources)}", file=out)
                for rec in applied_records:
                    if rec["changed"]:
                        print(
                            f"✓ {rec['project']}: updated {len(rec['files'])} file(s) (history_id={rec['history_id']})",
                            file=out,
                        )
                    else:
                        print(f"• {rec['project']}: already in sync", file=out)
                    for w_msg in rec["warnings"]:
                        print(f"  ⚠ {w_msg}", file=out)
            return 0

        if cmd == "doctor":
            checks: list[dict[str, str]] = []
            prof = resolve_profile(catalog, target_dir)
            needed_unfetched = _unfetched_sources_for_profile(catalog, prof)
            total_mps = len(catalog.marketplaces)
            unfetched_mps = len(catalog.unfetched_marketplaces)
            if needed_unfetched:
                for s_name in needed_unfetched:
                    checks.append(
                        {
                            "level": "warn",
                            "area": "sources",
                            "message": f"Active git source {s_name!r} is not cloned yet (run `{CLI_NAME} up` or `{CLI_NAME} build`).",
                        }
                    )
            else:
                lazy_note = f" ({unfetched_mps} unused on-demand)" if unfetched_mps else ""
                checks.append(
                    {
                        "level": "ok",
                        "area": "sources",
                        "message": f"All active sources available ({total_mps - unfetched_mps}/{total_mps} marketplaces local{lazy_note}).",
                    }
                )

            # Check personal.env permissions & required secret keys
            env_p = catalog.personal_env_path
            env_vals = parse_env_file(env_p)
            if env_p.is_file():
                mode = stat.S_IMODE(env_p.stat().st_mode)
                if mode & 0o077:
                    checks.append(
                        {
                            "level": "warn",
                            "area": "secrets",
                            "message": f"{env_p} has open permissions ({oct(mode)}); expected 0600.",
                        }
                    )
                else:
                    checks.append({"level": "ok", "area": "secrets", "message": f"{env_p} present (mode 0600)."})
            else:
                checks.append({"level": "warn", "area": "secrets", "message": f"{env_p} does not exist yet."})

            for srv, item in prof.mcp.items():
                if not item.enabled or not item.variant:
                    continue
                vspec = catalog.mcp[srv].variants[item.variant]
                needed_keys = set(vspec.env_keys) | set(vspec.env_map.values())
                missing_k = sorted(k for k in needed_keys if k not in env_vals)
                if missing_k:
                    checks.append(
                        {
                            "level": "warn",
                            "area": "secrets",
                            "message": f"Active mcp.{srv} expects {', '.join(missing_k)} in {env_p}.",
                        }
                    )

            # Check unmodeled allowed-tools MCP hints on fetched skills
            for sk_key, sk_spec in sorted(catalog.skills.items()):
                if not sk_spec.allowed_mcp_hints:
                    continue
                subj_candidates = [f"skills.{sk_key}"] + ([f"plugins.{sk_spec.plugin}"] if sk_spec.plugin else [])
                declared_targets: set[str] = set()
                for sc in subj_candidates:
                    if sc in catalog.deps:
                        declared_targets.update(catalog.deps[sc].requires)
                        declared_targets.update(catalog.deps[sc].recommends)
                for hint_srv in sk_spec.allowed_mcp_hints:
                    if hint_srv not in catalog.mcp:
                        continue
                    same_plugin = (
                        sk_spec.plugin_id is not None
                        and hint_srv in catalog.plugins_by_id[sk_spec.plugin_id].mcp_servers
                    )
                    covered = same_plugin or (f"mcp.{hint_srv}" in declared_targets) or any(
                        t.startswith("plugins.")
                        and any(
                            hint_srv in ps.mcp_servers
                            for ps in catalog.plugins_by_name.get(t.split(".", 1)[1], ())
                        )
                        for t in declared_targets
                    )
                    if not covered:
                        checks.append(
                            {
                                "level": "info",
                                "area": "deps",
                                "message": f"Skill {sk_key} mentions MCP {hint_srv!r} in allowed-tools but has no [deps] entry.",
                            }
                        )

            # Check broken `@./...` imports or relative Markdown links in rules
            rule_ref_warns = catalog.validate_rule_references()
            if rule_ref_warns:
                for rw in rule_ref_warns:
                    checks.append({"level": "warn", "area": "rules", "message": rw})
            else:
                checks.append({"level": "ok", "area": "rules", "message": "All rule file references and @imports are valid."})

            # Check global ~/.config/git/ignore
            git_ign = home_dir / ".config" / "git" / "ignore"
            ign_lines = set(git_ign.read_text(encoding="utf-8").splitlines()) if git_ign.is_file() else set()
            missing_ign = [pat for pat in EXPECTED_GIT_IGNORES if pat not in ign_lines and pat.rstrip("/") not in ign_lines]
            if missing_ign:
                checks.append(
                    {
                        "level": "warn",
                        "area": "git",
                        "message": f"{git_ign} is missing patterns: {', '.join(missing_ign)}",
                    }
                )
            else:
                checks.append({"level": "ok", "area": "git", "message": f"Global {git_ign} covers all generated paths."})

            for cl in clients:
                for d in DRIVERS[cl]().probe(catalog, target_dir):
                    checks.append({"level": d.level, "area": d.client, "message": d.message})

            for drift_rec in find_copy_drift(home_dir, target_dir):
                checks.append(
                    {
                        "level": "warn",
                        "area": "copies",
                        "message": f"Managed copy {drift_rec['path']} was edited (source: {drift_rec['source']}); "
                        "harvest the edit into its source or re-run with --force.",
                    }
                )

            has_err = any(c["level"] == "error" for c in checks)
            if json_mode:
                print(json.dumps({"ok": not has_err, "action": "doctor", "checks": checks}, indent=2, ensure_ascii=False), file=out)
            else:
                icons = {"ok": "✓", "warn": "⚠", "error": "✗", "info": "ℹ"}
                for c in checks:
                    print(f"  {icons.get(c['level'], '•')} [{c['area']}] {c['message']}", file=out)
            return 1 if has_err else 0

        if cmd == "tui":
            if json_mode or not is_tty:
                raise ConfigError(
                    f"`{CLI_NAME} tui` requires an interactive terminal TTY (cannot run with --json or piped stdio)."
                )
            from .tui import TuiModel, run_curses_tui

            model = TuiModel(catalog=catalog, target_dir=target_dir, clients=clients, store=store, history=history)
            return run_curses_tui(model)

        raise ConfigError(f"Unhandled command {cmd!r}")

    except PolicyConflictError as exc:
        if json_mode:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(exc),
                        "kind": "policy_conflict",
                        "violations": exc.violations,
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file=out,
            )
        else:
            print(f"✗ {exc}", file=err)
        return 1
    except DependencyError as exc:
        if json_mode:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(exc),
                        "kind": "missing_dependencies",
                        "missing": [
                            {
                                "required_by": d.required_by,
                                "target": d.target,
                                "hard": d.hard,
                                "variant_choices": list(d.variant_choices),
                            }
                            for d in exc.missing
                        ],
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file=out,
            )
        else:
            print(f"✗ {exc}", file=err)
        return 1
    except OwnershipConflictError as exc:
        if json_mode:
            print(json.dumps({"ok": False, "error": str(exc), "kind": "ownership_conflict"}, indent=2, ensure_ascii=False), file=out)
        else:
            print(f"✗ File conflict: {exc}", file=err)
        return 1
    except HarnbayError as exc:
        if json_mode:
            print(json.dumps({"ok": False, "error": str(exc), "kind": "config_error"}, indent=2, ensure_ascii=False), file=out)
        else:
            print(f"✗ Configuration error: {exc}", file=err)
        return 2


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    sys.exit(main())
