from __future__ import annotations

import copy
import datetime
import fcntl
import json
import os
import secrets
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any

from .models import APP_NAME, STATE_DIR_NAME, OwnershipConflictError
from .reconciler import (
    PlannedChange,
    ReconcilePlan,
    canonical_json_hash,
    copy_source_digest,
    copy_state_text,
    file_state_digest,
    materialize_copy,
    remove_path,
    sha256_text,
)


def _fsync_file(path: Path) -> None:
    with path.open("rb") as fh:
        os.fsync(fh.fileno())


def _write_atomic_text(path: Path, text: str, *, default_mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = default_mode
    if path.exists() and not path.is_symlink():
        mode = stat.S_IMODE(path.stat().st_mode)
    fd, tmp_str = tempfile.mkstemp(prefix=f".{APP_NAME}-{path.name}-", dir=str(path.parent))
    tmp = Path(tmp_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _write_atomic_symlink(path: Path, target: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{APP_NAME}-link-{path.name}-{secrets.token_hex(4)}"
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    try:
        tmp.symlink_to(target)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        raise


def _cleanup_empty_managed_dirs(path: Path, stop_at: Path) -> None:
    managed_dir_names = {"skills", "rules", "plugins", APP_NAME, ".agents", ".codex", ".claude"}
    cur = path.parent
    while cur != stop_at and cur.name in managed_dir_names:
        try:
            if cur.is_dir() and not any(cur.iterdir()):
                cur.rmdir()
                cur = cur.parent
            else:
                break
        except OSError:
            break


def _apply_state_to_path(path: Path, kind: str, text: str, stop_at: Path) -> None:
    if kind == "absent":
        if path.is_symlink() or path.exists():
            remove_path(path)
            _cleanup_empty_managed_dirs(path, stop_at)
    elif kind == "symlink":
        if path.is_dir() and not path.is_symlink():
            remove_path(path)
        _write_atomic_symlink(path, text)
    elif kind == "file":
        _write_atomic_text(path, text, default_mode=0o600)
    elif kind == "copy":
        materialize_copy(Path(json.loads(text)["source"]), path)
    else:
        raise ValueError(f"Unexpected state kind {kind!r}")


def _current_kind_text(path: Path, recorded_source: str = "") -> tuple[str, str]:
    if path.is_symlink():
        return "symlink", os.readlink(path)
    if path.is_dir():
        return "copy", copy_state_text(recorded_source, copy_source_digest(path))
    if path.is_file():
        return "file", path.read_text(encoding="utf-8", errors="surrogateescape")
    return "absent", ""


class HistoryManager:
    def __init__(self, home_dir: Path) -> None:
        self.home_dir = home_dir.resolve()
        self.history_root = self.home_dir / STATE_DIR_NAME / "history"

    def _lock_path(self) -> Path:
        self.history_root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.history_root, 0o700)
        return self.history_root / ".lock"

    def commit(
        self,
        plan: ReconcilePlan,
        *,
        action: str = "up",
        restores: str | None = None,
        _inject_fail_after: int | None = None,
    ) -> str | None:
        if not plan.has_changes and plan.prev_state_text == plan.next_state_text:
            return None

        lock_fp = self._lock_path()
        with lock_fp.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                for wpath, expected_digest in plan.watched_inputs.items():
                    actual = file_state_digest(wpath)
                    if actual != expected_digest:
                        raise OwnershipConflictError(
                            f"File {wpath} changed on disk while preparing operation; re-run command."
                        )

                now = datetime.datetime.now(datetime.timezone.utc)
                entry_id = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{secrets.token_hex(4)}"
                entry_dir = self.history_root / entry_id
                before_dir = entry_dir / "before"
                after_dir = entry_dir / "after"
                entry_dir.mkdir(parents=False, mode=0o700)
                before_dir.mkdir(mode=0o700)
                after_dir.mkdir(mode=0o700)

                manifest_items: list[dict[str, Any]] = []
                for idx, chg in enumerate(plan.changes):
                    slot = f"{idx:04d}"
                    rec: dict[str, Any] = {
                        "slot": slot,
                        "path": str(chg.path),
                        "before_kind": chg.before_kind,
                        "after_kind": chg.after_kind,
                        "redacted_history": chg.redacted_history,
                    }
                    if chg.redacted_history:
                        rec["partial_patch"] = chg.partial_patch
                    else:
                        if chg.before_kind == "file":
                            bf = before_dir / slot
                            bf.write_text(chg.before_text, encoding="utf-8")
                            os.chmod(bf, 0o600)
                            _fsync_file(bf)
                            rec["before_sha256"] = sha256_text(chg.before_text)
                        elif chg.before_kind == "symlink":
                            rec["before_target"] = chg.before_text
                        elif chg.before_kind == "copy":
                            rec["before_copy"] = chg.before_text

                        if chg.after_kind == "file":
                            af = after_dir / slot
                            af.write_text(chg.after_text, encoding="utf-8")
                            os.chmod(af, 0o600)
                            _fsync_file(af)
                            rec["after_sha256"] = sha256_text(chg.after_text)
                        elif chg.after_kind == "symlink":
                            rec["after_target"] = chg.after_text
                        elif chg.after_kind == "copy":
                            rec["after_copy"] = chg.after_text
                    manifest_items.append(rec)

                if plan.prev_state_text is not None:
                    sb = entry_dir / "state_before.json"
                    sb.write_text(plan.prev_state_text, encoding="utf-8")
                    os.chmod(sb, 0o600)
                    _fsync_file(sb)
                sa = entry_dir / "state_after.json"
                sa.write_text(plan.next_state_text, encoding="utf-8")
                os.chmod(sa, 0o600)
                _fsync_file(sa)

                manifest: dict[str, Any] = {
                    "version": 1,
                    "id": entry_id,
                    "timestamp": now.isoformat(),
                    "scope": str(plan.scope),
                    "state_path": str(plan.state_path),
                    "had_prev_state": plan.prev_state_text is not None,
                    "action": action,
                    "restores": restores,
                    "status": "prepared",
                    "files": manifest_items,
                }
                manifest_path = entry_dir / "manifest.json"
                _write_atomic_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")

                for rec in manifest_items:
                    if rec["redacted_history"]:
                        continue
                    slot = rec["slot"]
                    if rec["before_kind"] == "file":
                        if sha256_text((before_dir / slot).read_text(encoding="utf-8")) != rec["before_sha256"]:
                            raise RuntimeError(f"History backup verification failed for slot {slot} (before).")
                    if rec["after_kind"] == "file":
                        if sha256_text((after_dir / slot).read_text(encoding="utf-8")) != rec["after_sha256"]:
                            raise RuntimeError(f"History backup verification failed for slot {slot} (after).")

                applied: list[PlannedChange] = []
                try:
                    for idx, chg in enumerate(plan.changes):
                        if _inject_fail_after is not None and idx >= _inject_fail_after:
                            raise RuntimeError("Injected mid-publish failure")
                        _apply_state_to_path(chg.path, chg.after_kind, chg.after_text, plan.scope)
                        applied.append(chg)

                    _write_atomic_text(plan.state_path, plan.next_state_text, default_mode=0o600)
                except Exception:
                    for chg in reversed(applied):
                        try:
                            _apply_state_to_path(chg.path, chg.before_kind, chg.before_text, plan.scope)
                        except Exception:
                            pass
                    if plan.prev_state_text is None:
                        plan.state_path.unlink(missing_ok=True)
                    else:
                        _write_atomic_text(plan.state_path, plan.prev_state_text, default_mode=0o600)
                    manifest["status"] = "rolled_back"
                    _write_atomic_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
                    raise

                manifest["status"] = "committed"
                _write_atomic_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
                return entry_id
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def list_entries(self, *, scope: Path | None = None) -> list[dict[str, Any]]:
        if not self.history_root.is_dir():
            return []
        target_scope = str(scope.resolve()) if scope is not None else None
        out: list[dict[str, Any]] = []
        for child in sorted(self.history_root.iterdir(), reverse=True):
            if not child.is_dir() or child.name.startswith("."):
                continue
            mp = child / "manifest.json"
            if not mp.is_file():
                continue
            try:
                data = json.loads(mp.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if target_scope is not None and data.get("scope") != target_scope:
                continue
            out.append(data)
        return out

    def restore(self, entry_id: str, *, force: bool = False) -> str | None:
        entry_dir = self.history_root / entry_id
        mp = entry_dir / "manifest.json"
        if not mp.is_file():
            raise OwnershipConflictError(f"History entry {entry_id!r} not found.")
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        if manifest.get("status") != "committed":
            raise OwnershipConflictError(
                f"Cannot restore history entry {entry_id!r} with status {manifest.get('status')!r}."
            )

        scope = Path(manifest["scope"])
        state_path = Path(manifest["state_path"])
        before_dir = entry_dir / "before"

        watched: dict[Path, str] = {}
        if state_path.exists():
            watched[state_path] = file_state_digest(state_path)

        inverse_changes: list[PlannedChange] = []
        for rec in manifest["files"]:
            path = Path(rec["path"])
            watched[path] = file_state_digest(path)

            if rec.get("redacted_history"):
                patch = rec["partial_patch"]
                p_scope = patch["scope"]
                p_mode = patch.get("mode", "project")
                expected_after = patch["after"]
                target_before = patch["before"]
                cur_raw = path.read_text(encoding="utf-8") if path.is_file() else "{}"
                doc = json.loads(cur_raw) if cur_raw.strip() else {}
                new_doc = copy.deepcopy(doc)
                if p_mode == "global_mcp":
                    m_keys: list[str] = list(patch.get("managed_keys", []))
                    cur_top_all = doc.get("mcpServers") if isinstance(doc.get("mcpServers"), dict) else {}
                    cur_sub: Any = {k: cur_top_all[k] for k in m_keys if k in cur_top_all}
                    if canonical_json_hash(cur_sub) != canonical_json_hash(expected_after) and not force:
                        raise OwnershipConflictError(
                            f"Global mcpServers entry in {path} changed since {entry_id}; pass --force to restore."
                        )
                    top_tbl = new_doc.setdefault("mcpServers", {})
                    for k in m_keys:
                        if isinstance(target_before, dict) and k in target_before:
                            top_tbl[k] = target_before[k]
                        else:
                            top_tbl.pop(k, None)
                    if not top_tbl:
                        new_doc.pop("mcpServers", None)
                    new_patch = {
                        "mode": "global_mcp",
                        "scope": p_scope,
                        "managed_keys": m_keys,
                        "before": cur_sub,
                        "after": target_before,
                    }
                else:
                    cur_sub = doc.get("projects", {}).get(p_scope, {}).get("mcpServers")
                    if canonical_json_hash(cur_sub) != canonical_json_hash(expected_after) and not force:
                        raise OwnershipConflictError(
                            f"Scoped entry in {path} changed since {entry_id}; pass --force to restore."
                        )
                    proj_tbl = new_doc.setdefault("projects", {}).setdefault(p_scope, {})
                    if target_before is None:
                        proj_tbl.pop("mcpServers", None)
                        if not proj_tbl:
                            new_doc["projects"].pop(p_scope, None)
                        if not new_doc.get("projects"):
                            new_doc.pop("projects", None)
                    else:
                        proj_tbl["mcpServers"] = target_before
                    new_patch = {"mode": "project", "scope": p_scope, "before": cur_sub, "after": target_before}
                new_raw = json.dumps(new_doc, indent=2, ensure_ascii=False) + "\n"
                inverse_changes.append(
                    PlannedChange(
                        path=path,
                        before_kind="file" if path.is_file() else "absent",
                        before_text=cur_raw if path.is_file() else "",
                        after_kind="file",
                        after_text=new_raw,
                        redacted_history=True,
                        partial_patch=new_patch,
                    )
                )
                continue

            slot = rec["slot"]
            a_kind = rec["after_kind"]
            b_kind = rec["before_kind"]

            if a_kind == "absent":
                if (path.exists() or path.is_symlink()) and not force:
                    raise OwnershipConflictError(
                        f"Path {path} was created after {entry_id}; pass --force to remove on restore."
                    )
                cur_kind, cur_text = _current_kind_text(path)
            elif a_kind == "symlink":
                if not path.is_symlink() or os.readlink(path) != rec["after_target"]:
                    if not force:
                        raise OwnershipConflictError(
                            f"Symlink {path} changed since {entry_id}; pass --force to restore."
                        )
                cur_kind, cur_text = _current_kind_text(path)
            elif a_kind == "copy":
                after_copy = json.loads(rec["after_copy"])
                cur_digest = copy_source_digest(path) if not path.is_symlink() else "SYMLINK"
                if cur_digest != after_copy["digest"] and not force:
                    raise OwnershipConflictError(
                        f"Managed copy {path} changed since {entry_id}; pass --force to restore."
                    )
                if path.is_symlink() or not path.exists():
                    cur_kind, cur_text = _current_kind_text(path)
                else:
                    cur_kind, cur_text = "copy", copy_state_text(after_copy["source"], cur_digest)
            elif a_kind == "file":
                if not path.is_file() or sha256_text(path.read_text(encoding="utf-8")) != rec["after_sha256"]:
                    if not force:
                        raise OwnershipConflictError(
                            f"File {path} was modified after {entry_id}; pass --force to overwrite on restore."
                        )
                cur_kind, cur_text = _current_kind_text(path)
            else:
                raise ValueError(f"Unknown after_kind {a_kind!r}")

            if b_kind == "absent":
                target_text = ""
            elif b_kind == "symlink":
                target_text = rec["before_target"]
            elif b_kind == "copy":
                target_text = rec["before_copy"]
            else:
                target_text = (before_dir / slot).read_text(encoding="utf-8")

            inverse_changes.append(
                PlannedChange(
                    path=path,
                    before_kind=cur_kind,
                    before_text=cur_text,
                    after_kind=b_kind,
                    after_text=target_text,
                )
            )

        cur_state_text = state_path.read_text(encoding="utf-8") if state_path.is_file() else None
        if manifest.get("had_prev_state") and (entry_dir / "state_before.json").is_file():
            restored_state_text = (entry_dir / "state_before.json").read_text(encoding="utf-8")
        else:
            restored_state_text = json.dumps({"version": 1, "scope": str(scope), "files": {}}, indent=2) + "\n"

        inv_plan = ReconcilePlan(
            scope=scope,
            state_path=state_path,
            prev_state_text=cur_state_text,
            next_state_text=restored_state_text,
            changes=[c for c in inverse_changes if c.changed],
            watched_inputs=watched,
        )
        return self.commit(inv_plan, action="restore", restores=entry_id)

    def undo(self, scope: Path, *, force: bool = False) -> str | None:
        entries = [e for e in self.list_entries(scope=scope) if e.get("status") == "committed"]
        if not entries:
            raise OwnershipConflictError(f"No committed history entries found for {scope}.")
        return self.restore(entries[0]["id"], force=force)

    def prune(self, *, keep: int) -> list[str]:
        if keep < 0:
            raise ValueError("keep must be >= 0")
        all_dirs = (
            [
                child
                for child in sorted(self.history_root.iterdir(), reverse=True)
                if child.is_dir() and not child.name.startswith(".")
            ]
            if self.history_root.is_dir()
            else []
        )
        removed: list[str] = []
        for old_dir in all_dirs[keep:]:
            removed.append(old_dir.name)
            shutil.rmtree(old_dir)
        return removed
