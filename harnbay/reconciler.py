from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import APP_NAME, STATE_DIR_NAME, ConfigError, FileOp, OwnershipConflictError

TOML_BEGIN = f"# >>> {APP_NAME} (managed block — do not edit inside)"
TOML_END = f"# <<< {APP_NAME}"
MD_BEGIN = f"<!-- >>> {APP_NAME} (managed block — do not edit inside) -->"
MD_END = f"<!-- <<< {APP_NAME} -->"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json_hash(value: Any) -> str:
    return sha256_text(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def file_state_digest(path: Path) -> str:
    if path.is_symlink():
        return "L:" + sha256_text(os.readlink(path))
    if not path.exists():
        return "ABSENT"
    if path.is_dir():
        entries = sorted(p.name for p in path.iterdir())
        return "D:" + sha256_text("\0".join(entries))
    return "F:" + hashlib.sha256(path.read_bytes()).hexdigest()


def find_git_worktree_root(path: Path) -> Path | None:
    cur = path.parent
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def is_git_tracked(path: Path) -> bool:
    git_root = find_git_worktree_root(path)
    if git_root is None:
        return False
    try:
        rel = path.relative_to(git_root)
    except ValueError:
        return False
    res = subprocess.run(
        ["git", "-C", str(git_root), "ls-files", "--error-unmatch", "--", str(rel)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.returncode == 0


@dataclass(frozen=True)
class PlannedChange:
    path: Path
    before_kind: str  # "absent" | "file" | "symlink"
    before_text: str
    after_kind: str   # "absent" | "file" | "symlink"
    after_text: str
    redacted_history: bool = False
    partial_patch: dict[str, Any] | None = None

    @property
    def changed(self) -> bool:
        return self.before_kind != self.after_kind or self.before_text != self.after_text

    def unified_diff(self) -> str:
        if not self.changed:
            return ""
        b_lines = (
            [f"<symlink -> {self.before_text}>\n"]
            if self.before_kind == "symlink"
            else (self.before_text.splitlines(keepends=True) if self.before_kind == "file" else [])
        )
        a_lines = (
            [f"<symlink -> {self.after_text}>\n"]
            if self.after_kind == "symlink"
            else (self.after_text.splitlines(keepends=True) if self.after_kind == "file" else [])
        )
        if self.redacted_history and self.partial_patch is not None:
            b_lines = json.dumps(self.partial_patch.get("before"), indent=2, ensure_ascii=False).splitlines(keepends=True)
            a_lines = json.dumps(self.partial_patch.get("after"), indent=2, ensure_ascii=False).splitlines(keepends=True)
            label = f"{self.path} (scoped project entry)"
        else:
            label = str(self.path)
        return "".join(difflib.unified_diff(b_lines, a_lines, fromfile=f"a:{label}", tofile=f"b:{label}"))


@dataclass
class ReconcilePlan:
    scope: Path
    state_path: Path
    prev_state_text: str | None
    next_state_text: str
    changes: list[PlannedChange] = field(default_factory=list)
    watched_inputs: dict[Path, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return any(c.changed for c in self.changes)


def state_file_for_scope(home_dir: Path, scope: Path) -> Path:
    digest = sha256_text(str(scope.resolve()))[:24]
    return home_dir.resolve() / STATE_DIR_NAME / "state" / "projects" / f"{digest}.json"


def _load_scope_state(state_path: Path, scope: Path) -> tuple[str | None, dict[str, Any]]:
    if not state_path.is_file():
        return None, {"version": 1, "scope": str(scope), "files": {}}
    raw = state_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return raw, {"version": 1, "scope": str(scope), "files": {}}
    return raw, data


def coalesce_ops(ops: list[FileOp]) -> list[FileOp]:
    merged_symlinks: dict[Path, dict[str, Path]] = {}
    symlink_order: list[Path] = []
    other_ops: list[FileOp] = []

    for op in ops:
        if op.kind == "symlink_dir":
            rpath = op.path.resolve() if op.path.parent.exists() else op.path
            bucket = merged_symlinks.setdefault(rpath, {})
            if rpath not in symlink_order:
                symlink_order.append(rpath)
            for name, target in (op.payload or {}).items():
                t_res = Path(target).resolve()
                if name in bucket and bucket[name] != t_res:
                    raise ConfigError(f"Conflicting symlink target for {rpath / name}: {bucket[name]} vs {t_res}")
                bucket[name] = t_res
        else:
            other_ops.append(op)

    for rpath in symlink_order:
        other_ops.append(FileOp(kind="symlink_dir", path=rpath, client="shared", payload=merged_symlinks[rpath]))
    return other_ops


def _extract_containers(payload: dict[str, Any], scope: Path) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    if not payload:
        return []
    if set(payload.keys()) == {"projects"} and isinstance(payload["projects"], dict):
        out: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        for proj_key, pval in payload["projects"].items():
            if isinstance(pval, dict) and "mcpServers" in pval and isinstance(pval["mcpServers"], dict):
                out.append((("projects", proj_key, "mcpServers"), pval["mcpServers"]))
        return out
    out = []
    for k, v in payload.items():
        if k in ("mcpServers", "enabledPlugins") and isinstance(v, dict):
            out.append(((k,), v))
        else:
            return [((), payload)]
    return out


def _get_nested_dict(root: dict[str, Any], path_keys: tuple[str, ...], *, create: bool) -> dict[str, Any] | None:
    cur: Any = root
    for k in path_keys:
        if not isinstance(cur, dict):
            return None
        if k not in cur:
            if not create:
                return None
            cur[k] = {}
        cur = cur[k]
    return cur if isinstance(cur, dict) else None


def _prune_empty_containers(root: dict[str, Any], path_keys: tuple[str, ...]) -> None:
    if not path_keys:
        return
    parent = _get_nested_dict(root, path_keys[:-1], create=False)
    leaf_key = path_keys[-1]
    if isinstance(parent, dict) and isinstance(parent.get(leaf_key), dict) and not parent[leaf_key]:
        del parent[leaf_key]
        _prune_empty_containers(root, path_keys[:-1])


def _plan_json_merge(
    op: FileOp,
    scope: Path,
    home_dir: Path,
    prev_entry: dict[str, Any] | None,
    *,
    force: bool,
) -> tuple[PlannedChange, dict[str, Any] | None]:
    path = op.path
    is_claude_account_json = path == (home_dir / ".claude.json")
    if not is_claude_account_json and is_git_tracked(path):
        raise OwnershipConflictError(f"Refusing to modify git-tracked file: {path}")
    if path.is_symlink():
        raise OwnershipConflictError(f"Refusing to write through symlinked JSON config: {path} (remove symlink first).")

    existed = path.is_file()
    before_text = path.read_text(encoding="utf-8") if existed else ""
    if existed and before_text.strip():
        try:
            doc = json.loads(before_text)
        except json.JSONDecodeError as exc:
            raise OwnershipConflictError(f"Invalid existing JSON in {path}: {exc}") from exc
        if not isinstance(doc, dict):
            raise OwnershipConflictError(f"Expected top-level JSON object in {path}.")
    else:
        doc = {}

    working = copy.deepcopy(doc)
    prev_keys: dict[str, str] = dict((prev_entry or {}).get("keys", {}))
    prev_lists: dict[str, dict[str, str]] = dict((prev_entry or {}).get("lists", {}))
    created_by_us = bool((prev_entry or {}).get("created_by_us", not existed))

    next_keys: dict[str, str] = {}
    next_lists: dict[str, dict[str, str]] = {}

    scope_key = str(scope)
    is_claude_global_mcp = is_claude_account_json and "projects" not in (op.payload or {})
    claude_before_sub = (
        copy.deepcopy((_get_nested_dict(doc, ("projects", scope_key), create=False) or {}).get("mcpServers"))
        if (is_claude_account_json and not is_claude_global_mcp)
        else None
    )

    containers = _extract_containers(op.payload or {}, scope)
    wanted_flat: dict[tuple[tuple[str, ...], str], Any] = {}
    for cpath, cmap in containers:
        for item_k, item_v in cmap.items():
            wanted_flat[(cpath, item_k)] = item_v

    for state_k, old_hash in prev_keys.items():
        parts = tuple(state_k.split("/"))
        cpath, item_k = parts[:-1], parts[-1]
        container = _get_nested_dict(working, cpath, create=False)
        if container is None or item_k not in container:
            continue
        cur_hash = canonical_json_hash(container[item_k])
        if cur_hash != old_hash and not force:
            raise OwnershipConflictError(
                f"Manual edit detected on {state_k!r} in {path}; pass --force to overwrite."
            )
        if (cpath, item_k) not in wanted_flat:
            del container[item_k]
            _prune_empty_containers(working, cpath)

    for (cpath, item_k), item_v in sorted(wanted_flat.items()):
        state_k = "/".join((*cpath, item_k))
        want_hash = canonical_json_hash(item_v)
        container = _get_nested_dict(working, cpath, create=True)
        assert container is not None
        if item_k in container:
            cur_hash = canonical_json_hash(container[item_k])
            if state_k not in prev_keys and cur_hash != want_hash and not force:
                raise OwnershipConflictError(
                    f"Key {state_k!r} in {path} already exists with unmanaged value; pass --force to overwrite."
                )
            if state_k in prev_keys and cur_hash != prev_keys[state_k] and cur_hash != want_hash and not force:
                raise OwnershipConflictError(
                    f"Manual edit detected on {state_k!r} in {path}; pass --force to overwrite."
                )
        container[item_k] = item_v
        next_keys[state_k] = want_hash

    for list_key, wanted_items in sorted(op.list_merges.items()):
        cur_list = working.get(list_key, [])
        if not isinstance(cur_list, list):
            raise OwnershipConflictError(f"Expected JSON array at {list_key!r} in {path}.")
        old_owned_hashes = set(prev_lists.get(list_key, {}).values())
        kept_unmanaged = [x for x in cur_list if canonical_json_hash(x) not in old_owned_hashes]
        new_owned_map: dict[str, str] = {}
        final_list = list(kept_unmanaged)
        for idx, w_item in enumerate(wanted_items):
            wh = canonical_json_hash(w_item)
            new_owned_map[str(idx)] = wh
            if not any(canonical_json_hash(x) == wh for x in final_list):
                final_list.append(w_item)
        if final_list:
            working[list_key] = final_list
        elif list_key in working:
            del working[list_key]
        if new_owned_map:
            next_lists[list_key] = new_owned_map

    is_global_root_file = path.parent in (
        home_dir / ".gemini" / "config",
        home_dir / ".claude",
        home_dir,
    )
    if not is_global_root_file:
        for cpath, _ in containers:
            _prune_empty_containers(working, cpath)

    claude_after_sub = (
        copy.deepcopy((_get_nested_dict(working, ("projects", scope_key), create=False) or {}).get("mcpServers"))
        if (is_claude_account_json and not is_claude_global_mcp)
        else None
    )
    partial_patch: dict[str, Any] | None = None
    if is_claude_account_json:
        if is_claude_global_mcp:
            managed_top_keys = sorted(
                k.split("/", 1)[1]
                for k in (set(prev_keys) | set(next_keys))
                if k.startswith("mcpServers/") and "/" in k
            )
            doc_top = doc.get("mcpServers") if isinstance(doc.get("mcpServers"), dict) else {}
            work_top = working.get("mcpServers") if isinstance(working.get("mcpServers"), dict) else {}
            partial_patch = {
                "mode": "global_mcp",
                "scope": scope_key,
                "managed_keys": managed_top_keys,
                "before": {k: copy.deepcopy(doc_top[k]) for k in managed_top_keys if k in doc_top},
                "after": {k: copy.deepcopy(work_top[k]) for k in managed_top_keys if k in work_top},
            }
        else:
            partial_patch = {"mode": "project", "scope": scope_key, "before": claude_before_sub, "after": claude_after_sub}

    has_our_entries = bool(next_keys or next_lists)
    if not working and not is_global_root_file and created_by_us:
        change = PlannedChange(
            path=path,
            before_kind="file" if existed else "absent",
            before_text=before_text,
            after_kind="absent",
            after_text="",
        )
        return change, None

    if not existed and not has_our_entries and not is_global_root_file:
        return PlannedChange(path, "absent", "", "absent", ""), None

    after_text = before_text if working == doc and existed else (json.dumps(working, indent=2, ensure_ascii=False) + "\n")
    next_state = (
        {
            "kind": "json_merge",
            "created_by_us": created_by_us,
            "keys": next_keys,
            "lists": next_lists,
        }
        if (has_our_entries or (created_by_us and existed))
        else None
    )
    change = PlannedChange(
        path=path,
        before_kind="file" if existed else "absent",
        before_text=before_text,
        after_kind="file",
        after_text=after_text,
        redacted_history=is_claude_account_json,
        partial_patch=partial_patch,
    )
    return change, next_state


def _plan_text_block(
    op: FileOp,
    prev_entry: dict[str, Any] | None,
    *,
    force: bool,
) -> tuple[PlannedChange, dict[str, Any] | None]:
    path = op.path
    if is_git_tracked(path):
        raise OwnershipConflictError(f"Refusing to modify git-tracked file: {path}")
    if path.is_symlink():
        raise OwnershipConflictError(f"Refusing to modify symlinked file: {path}")

    begin_m = TOML_BEGIN if op.comment_style == "toml" else MD_BEGIN
    end_m = TOML_END if op.comment_style == "toml" else MD_END

    existed = path.is_file()
    before_text = path.read_text(encoding="utf-8") if existed else ""
    created_by_us = bool((prev_entry or {}).get("created_by_us", not existed))
    prev_hash = (prev_entry or {}).get("block_sha256")

    pattern = re.compile(
        r"(?m)^" + re.escape(begin_m) + r"\r?\n(.*?)^" + re.escape(end_m) + r"[ \t]*\r?\n?",
        flags=re.DOTALL,
    )
    matches = list(pattern.finditer(before_text))
    if len(matches) > 1:
        raise OwnershipConflictError(f"Multiple managed blocks found in {path}.")

    outside_text = before_text
    if matches:
        m = matches[0]
        cur_inner = m.group(1).rstrip("\r\n")
        cur_hash = sha256_text(cur_inner)
        if prev_hash is None and not force:
            raise OwnershipConflictError(f"Found untracked managed block in {path}; pass --force to adopt.")
        if prev_hash is not None and cur_hash != prev_hash and not force:
            raise OwnershipConflictError(
                f"Managed block in {path} was edited manually; pass --force to overwrite."
            )
        outside_text = before_text[: m.start()] + before_text[m.end() :]

    body = (op.payload or "").strip()
    if op.comment_style == "toml" and body:
        if outside_text.strip():
            try:
                parsed_out = tomllib.loads(outside_text)
            except tomllib.TOMLDecodeError as exc:
                raise OwnershipConflictError(f"Invalid existing TOML outside managed block in {path}: {exc}") from exc
            if "developer_instructions" in parsed_out and "developer_instructions" in body and not force:
                raise OwnershipConflictError(
                    f"{path} already defines developer_instructions outside {APP_NAME} block."
                )

    if not body:
        rem = outside_text.strip()
        if not rem and created_by_us:
            return (
                PlannedChange(path, "file" if existed else "absent", before_text, "absent", ""),
                None,
            )
        if not existed:
            return PlannedChange(path, "absent", "", "absent", ""), None
        cleaned = outside_text.lstrip("\n")
        return PlannedChange(path, "file", before_text, "file", cleaned), None

    rendered_block = f"{begin_m}\n{body}\n{end_m}\n"
    if outside_text.strip():
        after_text = rendered_block + "\n" + outside_text.lstrip("\r\n")
    else:
        after_text = rendered_block

    if op.comment_style == "toml":
        try:
            tomllib.loads(after_text)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Generated invalid TOML for {path}: {exc}") from exc

    next_state = {
        "kind": "text_block",
        "created_by_us": created_by_us,
        "block_sha256": sha256_text(body),
    }
    return (
        PlannedChange(path, "file" if existed else "absent", before_text, "file", after_text),
        next_state,
    )


def _plan_write_text(
    op: FileOp,
    prev_entry: dict[str, Any] | None,
    *,
    force: bool,
) -> tuple[PlannedChange, dict[str, Any]]:
    path = op.path
    if is_git_tracked(path):
        raise OwnershipConflictError(f"Refusing to overwrite git-tracked file: {path}")
    if path.is_symlink():
        if not force:
            raise OwnershipConflictError(
                f"Refusing to replace symlink {path} -> {os.readlink(path)}; pass --force to replace with managed file."
            )
        before_kind = "symlink"
        before_text = os.readlink(path)
    elif path.is_file():
        before_kind = "file"
        before_text = path.read_text(encoding="utf-8")
    else:
        before_kind = "absent"
        before_text = ""
    after_text = str(op.payload or "")
    prev_hash = (prev_entry or {}).get("text_sha256")
    if before_kind == "file" and prev_hash and path.name in ("AGENTS.md", "CLAUDE.md"):
        if sha256_text(before_text) != prev_hash and before_text != after_text and not force:
            raise OwnershipConflictError(
                f"{path} was modified manually since last sync; pass --force to overwrite."
            )
    next_state = {
        "kind": "write_text",
        "created_by_us": bool((prev_entry or {}).get("created_by_us", before_kind == "absent")),
        "text_sha256": sha256_text(after_text),
    }
    return (
        PlannedChange(path, before_kind, before_text, "file", after_text),
        next_state,
    )


def _plan_symlink_dir(
    op: FileOp,
    prev_entry: dict[str, Any] | None,
    *,
    force: bool,
) -> tuple[list[PlannedChange], dict[str, Any] | None]:
    dir_path = op.path
    wanted: dict[str, Path] = dict(op.payload or {})
    prev_links: dict[str, str] = dict((prev_entry or {}).get("symlinks", {}))
    changes: list[PlannedChange] = []

    for name, old_target in sorted(prev_links.items()):
        if name in wanted:
            continue
        lp = dir_path / name
        if not lp.exists() and not lp.is_symlink():
            continue
        if is_git_tracked(lp):
            raise OwnershipConflictError(f"Refusing to remove git-tracked skill path: {lp}")
        if not lp.is_symlink():
            if not force:
                raise OwnershipConflictError(f"Managed symlink {lp} was replaced by a real file/folder.")
            continue
        cur_target = str(Path(os.readlink(lp)).resolve()) if Path(os.readlink(lp)).is_absolute() else os.readlink(lp)
        if cur_target != old_target and not force:
            raise OwnershipConflictError(f"Managed symlink {lp} was retargeted manually ({cur_target} != {old_target}).")
        changes.append(PlannedChange(lp, "symlink", os.readlink(lp), "absent", ""))

    next_links: dict[str, str] = {}
    for name, target_path in sorted(wanted.items()):
        lp = dir_path / name
        target_str = str(target_path.resolve())
        next_links[name] = target_str
        if is_git_tracked(lp):
            raise OwnershipConflictError(f"Refusing to overwrite git-tracked path: {lp}")
        if lp.is_symlink():
            cur_raw = os.readlink(lp)
            cur_abs = str(Path(cur_raw).resolve()) if Path(cur_raw).is_absolute() else cur_raw
            if cur_abs != target_str:
                if name not in prev_links and not force:
                    raise OwnershipConflictError(f"Unmanaged symlink already exists at {lp} -> {cur_raw}.")
                changes.append(PlannedChange(lp, "symlink", cur_raw, "symlink", target_str))
        elif lp.exists():
            raise OwnershipConflictError(f"Cannot place skill symlink at {lp}: non-symlink path already exists.")
        else:
            changes.append(PlannedChange(lp, "absent", "", "symlink", target_str))

    next_state = {"kind": "symlink_dir", "symlinks": next_links} if next_links else None
    return changes, next_state


def build_reconcile_plan(
    *,
    home_dir: Path,
    scope: Path,
    ops: list[FileOp],
    input_files: list[Path],
    warnings: list[str] | None = None,
    force: bool = False,
) -> ReconcilePlan:
    resolved_home = home_dir.resolve()
    resolved_scope = scope.resolve()
    state_path = state_file_for_scope(resolved_home, resolved_scope)
    prev_state_raw, prev_state = _load_scope_state(state_path, resolved_scope)
    prev_files_map: dict[str, Any] = dict(prev_state.get("files", {}))

    coalesced = coalesce_ops(ops)
    op_paths = {str(op.path) for op in coalesced}

    for prev_path_str, p_entry in sorted(prev_files_map.items()):
        if prev_path_str in op_paths:
            continue
        p = Path(prev_path_str)
        kind = p_entry.get("kind")
        if kind == "json_merge":
            coalesced.append(FileOp(kind="json_merge", path=p, client="cleanup", payload={}))
        elif kind == "text_block":
            style = "markdown" if p.suffix == ".md" else "toml"
            coalesced.append(FileOp(kind="text_block", path=p, client="cleanup", payload="", comment_style=style))
        elif kind == "symlink_dir":
            coalesced.append(FileOp(kind="symlink_dir", path=p, client="cleanup", payload={}))

    watched: dict[Path, str] = {}
    for inf in input_files:
        watched[inf] = file_state_digest(inf)
    if state_path.exists():
        watched[state_path] = file_state_digest(state_path)

    all_changes: list[PlannedChange] = []
    next_files_map: dict[str, Any] = {}

    for op in coalesced:
        p_str = str(op.path)
        prev_entry = prev_files_map.get(p_str)
        watched[op.path] = file_state_digest(op.path)

        if op.kind == "json_merge":
            chg, n_state = _plan_json_merge(op, resolved_scope, resolved_home, prev_entry, force=force)
            all_changes.append(chg)
            if n_state is not None:
                next_files_map[p_str] = n_state
        elif op.kind == "text_block":
            chg, n_state = _plan_text_block(op, prev_entry, force=force)
            all_changes.append(chg)
            if n_state is not None:
                next_files_map[p_str] = n_state
        elif op.kind == "write_text":
            chg, n_state = _plan_write_text(op, prev_entry, force=force)
            all_changes.append(chg)
            next_files_map[p_str] = n_state
        elif op.kind == "symlink_dir":
            s_changes, n_state = _plan_symlink_dir(op, prev_entry, force=force)
            for sc in s_changes:
                watched[sc.path] = file_state_digest(sc.path)
            all_changes.extend(s_changes)
            if n_state is not None:
                next_files_map[p_str] = n_state
        else:
            raise ConfigError(f"Unknown FileOp kind: {op.kind!r}")

    next_state_obj = {"version": 1, "scope": str(resolved_scope), "files": next_files_map}
    next_state_text = json.dumps(next_state_obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    return ReconcilePlan(
        scope=resolved_scope,
        state_path=state_path,
        prev_state_text=prev_state_raw,
        next_state_text=next_state_text,
        changes=[c for c in all_changes if c.changed],
        watched_inputs=watched,
        warnings=list(warnings or []),
    )
