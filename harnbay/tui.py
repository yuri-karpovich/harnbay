from __future__ import annotations

import curses
import subprocess
import textwrap
import tomllib
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .catalog import Catalog, ensure_sources_for_profiles, load_catalog
from .cli import (
    commit_toml_edits,
    compute_move_drafts,
    discover_all_projects,
    sync_store_and_global,
    validate_subtree_policy,
)
from .diagram import render_status_diagram, short_home_path
from .drivers import DRIVERS
from .history import HistoryManager
from .models import (
    APP_NAME,
    CLI_NAME,
    CONFIG_FILENAME,
    ConfigError,
    DependencyError,
    HarnbayError,
    PolicyConflictError,
    ResolvedItem,
    ResolvedProfile,
)
from .preview import resolve_editor_command, resolve_item_source
from .reconciler import PlannedChange, ReconcilePlan, build_reconcile_plan
from .resolver import resolve_profile
from .store import Store
from .toml_edit import patch_harnbay_toml_text

SECTIONS: tuple[str, ...] = ("mcp", "plugins", "skills", "rules")
SECTION_LABELS = {"mcp": "MCP", "plugins": "Plugins", "skills": "Skills", "rules": "Rules"}
FILTERS: tuple[str, ...] = ("All", "Enabled", "Available", "Local")

HELP_LINES = [
    "↑ / ↓ (j / k)    Select item",
    "Tab / ← → / 1-4  Switch section (MCP / Plugins / Skills / Rules)",
    f"[ / ]            Switch active {CONFIG_FILENAME} layer along folder hierarchy",
    "Space            Toggle on/off (or cycle @variant)",
    "m                Move local key up to a parent layer or push down to child projects",
    "r                Remove local key in active layer and inherit",
    "+ / -            Explicitly pin true / false in active layer",
    "/                Search items by name, @variant, or #tag (Esc clears)",
    "f                Cycle filter: All / Enabled / Available / Local",
    "d                Auto-add unambiguous required dependencies [deps]",
    "",
    "J / K (PgDn/Up)  Scroll right-panel file preview down / up",
    "o                Open item source file (SKILL.md / rule / catalog.toml) in $VISUAL/$EDITOR",
    "e / Enter        Open full-screen metadata & content preview",
    f"S                Show live ASCII architecture & routing diagram ({CLI_NAME} status)",
    f"v                Preview pending {CONFIG_FILENAME} & client file diffs ({CLI_NAME} diff)",
    "H                Browse write history (Enter details, R restore)",
    f"u                Undo last committed history operation ({CLI_NAME} undo)",
    f"P                Save modified {CONFIG_FILENAME} file(s) and apply to clients ({CLI_NAME} up)",
    "Q                Quit (prompts Save / Save & Apply / Don't Save if modified)",
    "?                Show this help",
]


@dataclass(frozen=True)
class TuiRow:
    section: str
    key: str
    enabled: bool
    variant: str | None
    variants_available: tuple[str, ...]
    local_value: bool | str | None
    source_label: str
    via_plugin: str | None
    tags: tuple[str, ...]


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    clean = "".join(ch if ch.isprintable() else " " for ch in text)
    if len(clean) <= width:
        return clean
    return "…" if width == 1 else clean[: width - 1] + "…"


def wrap_lines_to_width(lines: list[str], width: int) -> list[str]:
    """Word-wrap lines to panel width without truncating content, preserving indentation."""
    w = max(12, width)
    wrapped: list[str] = []
    for raw in lines:
        expanded = raw.expandtabs(2)
        clean = "".join(ch if ch.isprintable() else " " for ch in expanded).rstrip()
        if not clean:
            wrapped.append("")
            continue
        if len(clean) <= w:
            wrapped.append(clean)
            continue
        lead_spaces = len(clean) - len(clean.lstrip(" "))
        base_indent = min(lead_spaces, w // 3)
        stripped = clean[lead_spaces:]
        bullet_extra = 2 if stripped.startswith(("- ", "* ", "• ")) else 0
        sub_indent = " " * min(base_indent + bullet_extra, w // 2)
        chunks = textwrap.wrap(
            clean,
            width=w,
            initial_indent="",
            subsequent_indent=sub_indent,
            break_long_words=True,
            break_on_hyphens=False,
        )
        wrapped.extend(chunks if chunks else [""])
    return wrapped


class TuiModel:
    """Headless multi-layer state controller for `hb tui`."""

    def __init__(
        self,
        catalog: Catalog,
        target_dir: Path,
        clients: tuple[str, ...],
        store: Store,
        history: HistoryManager,
    ) -> None:
        self.catalog = catalog
        self.launch_dir = target_dir.resolve()
        self.active_dir = self.launch_dir
        self.clients = clients
        self.store = store
        self.history = history

        self.section_idx = 0
        self.filter_idx = 0
        self.search_query = ""
        self.cursors: dict[str, int] = {sec: 0 for sec in SECTIONS}
        self.preview_scroll = 0
        self.status_message = ""

        self.disk_texts: dict[Path, str] = {}
        self.drafts: dict[Path, str] = {}
        self._all_projects_cache: list[Path] | None = None

        self.profile: ResolvedProfile
        self.policy_error: str | None = None
        self._ensure_draft_loaded(self.active_toml_path)
        self._refresh_profile()

    @property
    def target_dir(self) -> Path:
        return self.active_dir

    @property
    def active_toml_path(self) -> Path:
        return self.active_dir / CONFIG_FILENAME

    def _ensure_draft_loaded(self, toml_path: Path) -> str:
        p = toml_path.parent.resolve() / toml_path.name
        if p not in self.disk_texts:
            disk = p.read_text(encoding="utf-8") if p.is_file() else ""
            self.disk_texts[p] = disk
            self.drafts[p] = disk
        return self.drafts[p]

    def dirty_files(self) -> list[Path]:
        return sorted(
            (p for p, txt in self.drafts.items() if txt != self.disk_texts.get(p, "")),
            key=lambda p: (len(p.parts), str(p)),
        )

    @property
    def dirty(self) -> bool:
        return bool(self.dirty_files())

    @property
    def draft_toml_text(self) -> str:
        return self._ensure_draft_loaded(self.active_toml_path)

    @property
    def current_section(self) -> str:
        return SECTIONS[self.section_idx]

    @property
    def current_filter(self) -> str:
        return FILTERS[self.filter_idx]

    def all_projects(self) -> list[Path]:
        if self._all_projects_cache is None:
            self._all_projects_cache = discover_all_projects(self.catalog, self.catalog.home_dir)
        return self._all_projects_cache

    def scope_chain(self) -> list[Path]:
        home = self.catalog.home_dir
        rel_parts = () if self.launch_dir == home else self.launch_dir.relative_to(home).parts
        dirs = [home]
        cur = home
        for part in rel_parts:
            cur = cur / part
            dirs.append(cur)

        chain: list[Path] = []
        for d in dirs:
            tp = d / CONFIG_FILENAME
            has_draft = tp in self.drafts and bool(self.drafts[tp].strip())
            if d in (home, self.launch_dir, self.active_dir) or tp.is_file() or has_draft:
                chain.append(d)
        return chain

    def layer_role_and_name(self, layer_dir: Path | None = None) -> tuple[str, str]:
        d = (layer_dir or self.active_dir).resolve()
        home = self.catalog.home_dir
        if d == home:
            return ("GLOBAL", "~")

        projects_root = home / "projects"
        has_children = any(p != d and p.is_relative_to(d) for p in self.all_projects())
        is_group = (d != self.launch_dir) or (has_children and not (d / ".git").exists())
        role = "GROUP" if is_group else "PROJECT"

        if is_group and d.is_relative_to(projects_root) and d != projects_root:
            name = d.relative_to(projects_root).as_posix()
        elif d == projects_root:
            name = "projects"
        else:
            name = d.name
        return (role, name)

    def layer_display_title(self, layer_dir: Path | None = None) -> str:
        role, name = self.layer_role_and_name(layer_dir)
        return f"{role} ({name})"

    def switch_layer(self, delta: int) -> None:
        chain = self.scope_chain()
        if not chain:
            return
        idx = chain.index(self.active_dir) if self.active_dir in chain else len(chain) - 1
        new_idx = max(0, min(idx + delta, len(chain) - 1))
        if chain[new_idx] != self.active_dir:
            self.active_dir = chain[new_idx]
            self._ensure_draft_loaded(self.active_toml_path)
            self.preview_scroll = 0
            self._refresh_profile()
            self.status_message = (
                f"Active layer -> {self.layer_display_title(self.active_dir)} "
                f"({short_home_path(self.active_toml_path, self.catalog.home_dir)})"
            )

    def affected_project_count(self, layer_dir: Path | None = None) -> int:
        ld = (layer_dir or self.active_dir).resolve()
        if ld == self.catalog.home_dir:
            return len(self.all_projects())
        return sum(1 for p in self.all_projects() if p == ld or p.is_relative_to(ld))

    def ancestor_targets(self) -> list[Path]:
        home = self.catalog.home_dir
        if self.active_dir == home:
            return []
        out: list[Path] = []
        cur = self.active_dir.parent
        while True:
            out.append(cur)
            if cur == home or not cur.is_relative_to(home):
                break
            cur = cur.parent
        return out

    def child_project_targets(self) -> list[Path]:
        ad = self.active_dir
        return [p for p in self.all_projects() if p != ad and p.is_relative_to(ad)]

    def _local_section_dict(self, section: str) -> dict[str, Any]:
        raw = self.draft_toml_text
        if not raw.strip():
            return {}
        try:
            parsed = tomllib.loads(raw)
        except tomllib.TOMLDecodeError:
            return {}
        tbl = parsed.get(section)
        return tbl if isinstance(tbl, dict) else {}

    def _overrides(self) -> dict[Path, str | None]:
        return dict(self.drafts)

    def _refresh_profile(self) -> None:
        ov = self._overrides()
        self.profile = resolve_profile(self.catalog, self.active_dir, enforce_policy=False, layer_overrides=ov)
        self.policy_error = None
        check_dirs = [self.active_dir, self.launch_dir, *(p.parent for p in self.dirty_files())]
        try:
            validate_subtree_policy(self.catalog, check_dirs, ov)
        except PolicyConflictError as exc:
            self.policy_error = str(exc)

    def reload_from_disk(self, *, reload_catalog: bool = False) -> None:
        if reload_catalog:
            self.catalog = load_catalog(self.catalog.catalog_path, home_dir=self.catalog.home_dir)
            self.store = Store(self.catalog)
        self._all_projects_cache = None
        self.disk_texts.clear()
        self.drafts.clear()
        self._ensure_draft_loaded(self.active_toml_path)
        self._refresh_profile()

    def variant_options(self, section: str, key: str) -> tuple[str, ...]:
        if section == "mcp" and key in self.catalog.mcp:
            entry = self.catalog.mcp[key]
            if len(entry.variants) > 1 or entry.default_variant is None:
                return tuple(sorted(entry.variants))
        elif section == "rules" and key in self.catalog.rules:
            rentry = self.catalog.rules[key]
            if len(rentry.variants) > 1 or rentry.default_variant is None:
                return tuple(sorted(rentry.variants))
        elif section == "plugins" and key in self.catalog.plugins_by_name:
            provs = self.catalog.plugins_by_name[key]
            if len(provs) > 1:
                return tuple(p.marketplace for p in provs)
        return ()

    def _source_label(self, item: ResolvedItem, local_val: bool | str | None) -> str:
        if local_val is not None:
            return "● Here"
        if not item.source_layer:
            return "Off"
        sp = item.source_layer.resolve()
        if sp == self.active_toml_path:
            base = "● Here"
        else:
            role, name = self.layer_role_and_name(sp.parent)
            base = f"{role.title()} ({name})"
        return f"{base} · plugin" if item.via_plugin else base

    def rows_for_section(self, section: str | None = None) -> list[TuiRow]:
        sec = section or self.current_section
        local_tbl = self._local_section_dict(sec)
        gmap: dict[str, ResolvedItem] = getattr(self.profile, sec)
        flt = self.current_filter
        q = self.search_query.strip().lower()

        rows: list[TuiRow] = []
        for key in sorted(gmap):
            item = gmap[key]
            local_val = local_tbl.get(key)
            if sec == "skills" and local_val is None:
                short_name = key.split(":", 1)[-1]
                if short_name in local_tbl and len(self.catalog.skills_by_short_name.get(short_name, ())) == 1:
                    local_val = local_tbl[short_name]

            if flt == "Enabled" and not item.enabled:
                continue
            if flt == "Available" and item.enabled:
                continue
            if flt == "Local" and local_val is None:
                continue
            if q:
                if q.startswith("#"):
                    tag_q = q[1:]
                    if not any(tag_q in tg.lower() for tg in item.tags):
                        continue
                else:
                    in_key = q in key.lower()
                    in_var = bool(item.variant and q in item.variant.lower())
                    in_tags = any(q in tg.lower() for tg in item.tags)
                    if not (in_key or in_var or in_tags):
                        continue

            rows.append(
                TuiRow(
                    section=sec,
                    key=key,
                    enabled=item.enabled,
                    variant=item.variant,
                    variants_available=self.variant_options(sec, key),
                    local_value=local_val,
                    source_label=self._source_label(item, local_val),
                    via_plugin=item.via_plugin,
                    tags=item.tags,
                )
            )
        return rows

    def selected_row(self) -> TuiRow | None:
        rows = self.rows_for_section()
        if not rows:
            return None
        idx = max(0, min(self.cursors[self.current_section], len(rows) - 1))
        self.cursors[self.current_section] = idx
        return rows[idx]

    def move_cursor(self, delta: int) -> None:
        rows = self.rows_for_section()
        if not rows:
            self.cursors[self.current_section] = 0
            return
        cur = self.cursors[self.current_section]
        new_idx = max(0, min(cur + delta, len(rows) - 1))
        if new_idx != cur:
            self.cursors[self.current_section] = new_idx
            self.preview_scroll = 0

    def switch_section(self, delta_or_index: int, *, absolute: bool = False) -> None:
        if absolute:
            self.section_idx = max(0, min(delta_or_index, len(SECTIONS) - 1))
        else:
            self.section_idx = (self.section_idx + delta_or_index) % len(SECTIONS)
        self.preview_scroll = 0

    def cycle_filter(self) -> None:
        self.filter_idx = (self.filter_idx + 1) % len(FILTERS)
        self.cursors[self.current_section] = 0
        self.preview_scroll = 0

    def _apply_draft_patch(self, updates: dict[tuple[str, str], bool | str | None]) -> None:
        cur_txt = self._ensure_draft_loaded(self.active_toml_path)
        candidate = patch_harnbay_toml_text(cur_txt, updates)
        test_ov = dict(self.drafts)
        test_ov[self.active_toml_path] = candidate
        resolve_profile(self.catalog, self.active_dir, enforce_policy=False, layer_overrides=test_ov)
        self.drafts[self.active_toml_path] = candidate
        self._refresh_profile()

    def toggle_current(self) -> None:
        row = self.selected_row()
        if row is None:
            return
        v_opts = row.variants_available
        new_val: bool | str
        if v_opts:
            if not row.enabled or row.variant not in v_opts:
                new_val = f"@{v_opts[0]}"
            else:
                pos = v_opts.index(row.variant)
                new_val = False if pos + 1 >= len(v_opts) else f"@{v_opts[pos + 1]}"
        else:
            new_val = not row.enabled

        self._apply_draft_patch({(row.section, row.key): new_val})
        disp = new_val if isinstance(new_val, str) else ("on" if new_val else "off")
        self.status_message = (
            f"{row.section}.{row.key} -> {disp} ({short_home_path(self.active_toml_path, self.catalog.home_dir)})"
        )

    def reset_inherit_current(self) -> None:
        row = self.selected_row()
        if row is None:
            return
        updates: dict[tuple[str, str], bool | str | None] = {(row.section, row.key): None}
        if row.section == "skills" and ":" in row.key:
            short_name = row.key.split(":", 1)[1]
            if short_name in self._local_section_dict("skills"):
                updates[("skills", short_name)] = None
        self._apply_draft_patch(updates)
        self.status_message = f"{row.section}.{row.key} -> inherit"

    def pin_current(self, enable: bool) -> None:
        row = self.selected_row()
        if row is None:
            return
        if not enable:
            self._apply_draft_patch({(row.section, row.key): False})
            self.status_message = f"Pinned {row.section}.{row.key} = false"
            return
        v_opts = row.variants_available
        if v_opts:
            chosen = row.variant if (row.variant in v_opts) else v_opts[0]
            val: bool | str = f"@{chosen}"
        else:
            val = True
        self._apply_draft_patch({(row.section, row.key): val})
        self.status_message = f"Pinned {row.section}.{row.key} = {val if isinstance(val, str) else 'true'}"

    def move_current_to(self, target_dirs: list[Path]) -> None:
        row = self.selected_row()
        if row is None:
            return
        if row.local_value is None:
            raise ConfigError(
                f"{row.section}.{row.key} is not set locally in {short_home_path(self.active_toml_path, self.catalog.home_dir)} "
                "(switch layer with '[' or toggle locally with Space first)."
            )
        for td in target_dirs:
            self._ensure_draft_loaded(td.resolve() / CONFIG_FILENAME)
        new_drafts = compute_move_drafts(
            self.catalog,
            self.active_dir,
            row.section,
            row.key,
            target_dirs,
            current_drafts=self.drafts,
        )
        for tp, txt in new_drafts.items():
            self._ensure_draft_loaded(tp)
            self.drafts[tp] = txt
        self._refresh_profile()
        dest_labels = ", ".join(short_home_path(d.resolve(), self.catalog.home_dir) for d in target_dirs[:3])
        if len(target_dirs) > 3:
            dest_labels += f" (+{len(target_dirs) - 3} more)"
        self.status_message = f"Moved {row.section}.{row.key} -> {dest_labels} (draft)"

    def add_missing_deps_to_draft(self) -> int:
        hard = [d for d in self.profile.missing_deps if d.hard]
        updates: dict[tuple[str, str], bool | str | None] = {}
        for d in hard:
            if d.variant_choices:
                continue
            sec, key = d.target.split(".", 1)
            updates[(sec, key)] = True
        if updates:
            self._apply_draft_patch(updates)
            self.status_message = f"Added {len(updates)} required dependency(ies) to draft"
        return len(updates)

    def current_source_and_preview(self, row: TuiRow | None = None) -> tuple[Path | None, list[str]]:
        target_row = row or self.selected_row()
        if target_row is None:
            return None, []
        src_path, body = resolve_item_source(
            self.catalog, self.store, target_row.section, target_row.key, target_row.variant
        )
        return src_path, body.splitlines()

    def explain_header_lines(self, row: TuiRow | None = None) -> list[str]:
        target_row = row or self.selected_row()
        if target_row is None:
            return ["No items match the current filter."]
        item: ResolvedItem = getattr(self.profile, target_row.section)[target_row.key]
        eff = ("ON" if item.enabled else "OFF") + (
            f" (@{item.variant})" if item.variant and item.variant != "default" else ""
        )
        loc = "inherit" if target_row.local_value is None else repr(target_row.local_value)
        layer_lbl = self.layer_display_title(self.active_dir)
        lines = [
            f"{target_row.section}.{target_row.key}  [{eff}]",
            f"In {layer_lbl}: {loc}",
        ]
        meta_bits: list[str] = []
        if target_row.variants_available:
            meta_bits.append("variants: " + "/".join(f"@{v}" for v in target_row.variants_available))
        if item.tags:
            meta_bits.append("tags: " + " ".join(f"#{t}" for t in item.tags))
        if item.via_plugin:
            meta_bits.append(f"via: {item.via_plugin}")
        if meta_bits:
            lines.append(" · ".join(meta_bits))

        if target_row.section == "mcp" and item.variant and target_row.key in self.catalog.mcp:
            vspec = self.catalog.mcp[target_row.key].variants[item.variant]
            rt = self.store.resolve_mcp_runtime(vspec)
            if rt.get("url"):
                lines.append(f"URL: {rt['url']}")
            elif rt.get("command"):
                lines.append("Cmd: " + " ".join([rt["command"], *rt.get("args", ())]))

        if not item.steps:
            lines.append("Origin: disabled by default")
        else:
            trail = " -> ".join(
                f"{short_home_path(st.layer_path, self.catalog.home_dir)}={st.value!r}" for st in item.steps
            )
            lines.append(f"Origin: {trail}")

        src_path, _ = self.current_source_and_preview(target_row)
        if src_path is not None:
            lines.append(f"Source: {short_home_path(src_path, self.catalog.home_dir)}")
        return lines

    def explain_lines(self, row: TuiRow | None = None) -> list[str]:
        target_row = row or self.selected_row()
        if target_row is None:
            return ["No items match the current filter."]
        hdr = self.explain_header_lines(target_row)
        _, body_lines = self.current_source_and_preview(target_row)
        return [*hdr, "", "── Content Preview ──", *body_lines]

    def _plan_project_with_overrides(
        self,
        project: Path,
        *,
        force: bool = False,
    ) -> tuple[ResolvedProfile, ResolvedProfile, ReconcilePlan, dict[str, bool]]:
        ov = self._overrides()
        base_prof = resolve_profile(self.catalog, self.catalog.home_dir, layer_overrides=ov)
        prof = resolve_profile(self.catalog, project, layer_overrides=ov)
        input_files = [*self.catalog.input_files, *base_prof.layer_files, *prof.layer_files]

        all_ops = []
        client_owned: dict[str, set[Path]] = {cl: set() for cl in self.clients}
        for cl in self.clients:
            c_ops = DRIVERS[cl]().plan_project(self.catalog, project, prof, base_prof, self.store)
            all_ops.extend(c_ops)
            for op in c_ops:
                p_res = op.path.resolve() if op.path.parent.exists() else op.path
                client_owned[cl].add(p_res)

        plan = build_reconcile_plan(
            home_dir=self.catalog.home_dir,
            scope=project,
            ops=all_ops,
            input_files=input_files,
            warnings=list(prof.warnings),
            force=force,
        )
        changed_paths = {c.path for c in plan.changes}
        per_sync = {
            cl: not any((cp in client_owned[cl] or cp.parent in client_owned[cl]) for cp in changed_paths)
            for cl in self.clients
        }
        return prof, base_prof, plan, per_sync

    def render_overview_lines(self) -> list[str]:
        ov = self._overrides()
        base_prof = resolve_profile(self.catalog, self.catalog.home_dir, enforce_policy=False, layer_overrides=ov)
        if self.active_dir == self.catalog.home_dir:
            lines = render_status_diagram(self.catalog, self.profile, base_prof, {}, show_all=True).splitlines()
        else:
            try:
                _, _, _, per_sync = self._plan_project_with_overrides(self.active_dir, force=True)
            except HarnbayError:
                per_sync = {cl: False for cl in self.clients}
            lines = render_status_diagram(self.catalog, self.profile, base_prof, per_sync, show_all=False).splitlines()
        if self.dirty:
            dirty_names = ", ".join(short_home_path(p, self.catalog.home_dir) for p in self.dirty_files())
            lines.insert(0, f"★ DRAFT PREVIEW (unsaved edits in: {dirty_names})")
            lines.insert(1, "")
        return lines

    def _affected_projects_for_apply(self, modified_toml_paths: list[Path]) -> list[Path]:
        mod_dirs = {p.parent.resolve() for p in modified_toml_paths}
        if not mod_dirs and self.active_dir != self.catalog.home_dir:
            return [self.active_dir]
        if self.catalog.home_dir in mod_dirs:
            return self.all_projects()
        all_p = self.all_projects()
        matched: set[Path] = set()
        for md in mod_dirs:
            if md != self.catalog.home_dir:
                matched.add(md)
            for p in all_p:
                if p == md or p.is_relative_to(md):
                    matched.add(p)
        if self.active_dir != self.catalog.home_dir and not matched:
            matched.add(self.active_dir)
        return sorted(matched)

    def render_diff_lines(self) -> list[str]:
        lines: list[str] = []
        d_files = self.dirty_files()
        for tp in d_files:
            before_txt = self.disk_texts.get(tp, "")
            after_txt = self.drafts[tp]
            chg = PlannedChange(
                path=tp,
                before_kind="file" if before_txt else "absent",
                before_text=before_txt,
                after_kind="file" if after_txt.strip() else "absent",
                after_text=after_txt if after_txt.strip() else "",
            )
            lines.append(f"── Draft {short_home_path(tp, self.catalog.home_dir)} ──")
            lines.extend(chg.unified_diff().splitlines())
            lines.append("")

        if self.active_dir == self.catalog.home_dir and not d_files:
            lines.append("Current layer is global root `~`. Press [P] to rebuild Store & global client configs.")
            return lines

        preview_targets = self._affected_projects_for_apply(d_files)
        shown = 0
        total_changed_projs = 0
        for proj in preview_targets:
            if proj == self.catalog.home_dir:
                continue
            _, _, plan, _ = self._plan_project_with_overrides(proj, force=True)
            if not plan.has_changes:
                continue
            total_changed_projs += 1
            if shown < 10:
                shown += 1
                lines.append(
                    f"── Client files in {short_home_path(proj, self.catalog.home_dir)} ({len(plan.changes)} changed) ──"
                )
                for c in plan.changes:
                    lines.extend(c.unified_diff().splitlines())
                lines.append("")
        if total_changed_projs > shown:
            lines.append(f"... and {total_changed_projs - shown} more affected project(s).")
        elif total_changed_projs == 0:
            lines.append("Client files are in sync (0 changes).")
        return lines

    def save_toml(self) -> str | None:
        d_files = self.dirty_files()
        check_dirs = [self.active_dir, self.launch_dir, *(p.parent for p in d_files)]
        validate_subtree_policy(self.catalog, check_dirs, self._overrides())
        if not d_files:
            self.status_message = f"No unsaved {CONFIG_FILENAME} changes."
            return None

        payload = {p: self.drafts[p] for p in d_files}
        hid = commit_toml_edits(self.history, self.launch_dir, payload, action="tui-save")
        self.reload_from_disk()
        self.status_message = f"✓ Saved {len(d_files)} {CONFIG_FILENAME} file(s) (history={hid})"
        return hid

    def save_and_apply(self, *, force: bool = False) -> str | None:
        d_files = self.dirty_files()
        check_dirs = [self.active_dir, self.launch_dir, *(p.parent for p in d_files)]
        validate_subtree_policy(self.catalog, check_dirs, self._overrides())

        hard_missing = [d for d in self.profile.missing_deps if d.hard]
        if hard_missing:
            names = ", ".join(d.target for d in hard_missing)
            raise DependencyError(
                f"Missing required dependencies: {names} (press [d] to auto-add or select a @variant).",
                missing=tuple(hard_missing),
            )

        need_global_build = (self.active_dir == self.catalog.home_dir) or (
            (self.catalog.home_dir / CONFIG_FILENAME) in d_files
        )
        targets = self._affected_projects_for_apply(d_files)

        if d_files:
            self.save_toml()

        profs_needed: list[ResolvedProfile] = [resolve_profile(self.catalog, self.catalog.home_dir)]
        for proj in targets:
            if proj != self.catalog.home_dir:
                profs_needed.append(resolve_profile(self.catalog, proj))

        self.catalog, fetched_sources = ensure_sources_for_profiles(self.catalog, profs_needed, pull_updates=False)
        if fetched_sources:
            self.store = Store(self.catalog)
            need_global_build = True

        last_hid: str | None = None
        updated_files = 0
        updated_projects = 0

        if need_global_build:
            g_res = sync_store_and_global(
                self.catalog, self.clients, self.store, self.history, force=force, action="tui-build"
            )
            last_hid = g_res["history_id"]
            updated_files += len(g_res["global_files_updated"])
        else:
            self.store.ensure_launchers()

        for proj in targets:
            if proj == self.catalog.home_dir:
                continue
            _, _, plan, _ = self._plan_project_with_overrides(proj, force=force)
            if plan.has_changes:
                last_hid = self.history.commit(plan, action="tui-up")
                updated_files += len(plan.changes)
                updated_projects += 1

        self.reload_from_disk()
        fetch_note = f" [cloned: {', '.join(fetched_sources)}]" if fetched_sources else ""
        if updated_files or fetched_sources:
            self.status_message = (
                f"✓ Applied to clients ({updated_files} file(s) across {max(1, updated_projects)} scope(s)"
                f"{fetch_note}, history={last_hid})"
            )
        else:
            self.status_message = "✓ All client files are already in sync"
        return last_hid

    def undo_last(self) -> str | None:
        hid = self.history.undo(self.active_dir)
        self.reload_from_disk()
        self.status_message = (
            f"✓ Reverted last change in {short_home_path(self.active_dir, self.catalog.home_dir)} (history={hid})"
        )
        return hid

    def restore_entry(self, entry_id: str) -> str | None:
        hid = self.history.restore(entry_id)
        self.reload_from_disk()
        self.status_message = f"✓ Restored entry {entry_id} (history={hid})"
        return hid


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x < 0 or x >= w:
        return
    clipped = _fit(text, w - x - (1 if y == h - 1 else 0))
    if not clipped:
        return
    with suppress(curses.error):
        win.addstr(y, x, clipped, attr)


@dataclass
class _MoveCandidate:
    kind: str  # "up" | "down"
    path: Path
    label: str


def _build_move_candidates(model: TuiModel, query: str) -> list[_MoveCandidate]:
    q = query.strip().lower()
    home = model.catalog.home_dir
    out: list[_MoveCandidate] = []
    for anc in model.ancestor_targets():
        tp = anc / CONFIG_FILENAME
        exists = tp.is_file() or bool(model.drafts.get(tp, "").strip())
        cnt = model.affected_project_count(anc)
        tag = "global base" if anc == home else ("exists" if exists else "new layer")
        lbl = f"{short_home_path(tp, home)}  ({tag} · {cnt} project(s))"
        if not q or q in lbl.lower():
            out.append(_MoveCandidate(kind="up", path=anc, label=lbl))

    for child in model.child_project_targets():
        rel = "./" + child.relative_to(model.active_dir).as_posix()
        has_own = (child / CONFIG_FILENAME).is_file() or bool(model.drafts.get(child / CONFIG_FILENAME, "").strip())
        lbl = f"{rel}" + (f"  ({CONFIG_FILENAME})" if has_own else "")
        if not q or q in lbl.lower():
            out.append(_MoveCandidate(kind="down", path=child, label=lbl))
    return out


def run_curses_tui(model: TuiModel) -> int:
    def _loop(stdscr: Any) -> int:
        with suppress(curses.error):
            curses.curs_set(0)
        curses.use_default_colors()
        has_colors = curses.has_colors()
        c_title = curses.A_BOLD
        c_active_tab = curses.A_REVERSE | curses.A_BOLD
        c_on = curses.A_BOLD
        c_warn = curses.A_BOLD
        c_dim = curses.A_DIM
        if has_colors:
            curses.init_pair(1, curses.COLOR_GREEN, -1)
            curses.init_pair(2, curses.COLOR_CYAN, -1)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            curses.init_pair(4, curses.COLOR_RED, -1)
            c_on = curses.color_pair(1) | curses.A_BOLD
            c_title = curses.color_pair(2) | curses.A_BOLD
            c_warn = curses.color_pair(3) | curses.A_BOLD
            c_err = curses.color_pair(4) | curses.A_BOLD
        else:
            c_err = curses.A_STANDOUT

        modal_title: str | None = None
        modal_lines: list[str] = []
        modal_wrap: bool = False
        modal_scroll = 0

        history_mode = False
        history_entries: list[dict[str, Any]] = []
        history_cursor = 0

        move_mode = False
        move_cursor = 0
        move_checked: set[Path] = set()
        move_query = ""
        move_filtering = False

        quit_prompt = False
        search_editing = False

        while True:
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            if h < 14 or w < 56:
                _safe_addstr(stdscr, 0, 0, "Resize terminal window (min 56x14). Press Q to quit.")
                stdscr.refresh()
                ch = stdscr.get_wch()
                if ch in ("q", "Q"):
                    return 0
                continue

            home = model.catalog.home_dir
            dirty_set = set(model.dirty_files())
            chain = model.scope_chain()
            is_parent_edit = model.active_dir != model.launch_dir

            # Row 0: Visual Layer Cascade Pills (`[` / `]`) with high-contrast active pill
            _safe_addstr(stdscr, 0, 1, "LAYERS ", c_dim | curses.A_BOLD)
            layer_hint = "[[ / ]] switch layer"
            pill_specs: list[tuple[str, str, bool, bool]] = []
            for idx, d in enumerate(chain, start=1):
                role, name = model.layer_role_and_name(d)
                is_act = d == model.active_dir
                is_drt = (d / CONFIG_FILENAME) in dirty_set
                star = " *" if is_drt else ""
                full_lbl = f" ● {idx}: {role} ({name}){star} " if is_act else f"[ {idx}: {role} ({name}){star} ]"
                short_lbl = f" ● {role}: {name}{star} " if is_act else f"[{name}{star}]"
                pill_specs.append((full_lbl, short_lbl, is_act, is_drt))

            full_total_w = 8 + sum(len(p[0]) for p in pill_specs) + 5 * max(0, len(pill_specs) - 1)
            use_compact = full_total_w > (w - len(layer_hint) - 4)

            px = 8
            for p_i, (full_lbl, short_lbl, is_act, is_drt) in enumerate(pill_specs):
                if p_i > 0:
                    _safe_addstr(stdscr, 0, px, " ──▶ ", c_dim)
                    px += 5
                lbl = short_lbl if use_compact else full_lbl
                if is_act:
                    p_attr = (c_warn if is_parent_edit else c_on) | curses.A_REVERSE
                elif is_drt:
                    p_attr = c_warn
                else:
                    p_attr = c_dim
                _safe_addstr(stdscr, 0, px, lbl, p_attr)
                px += len(lbl)
            if w > px + len(layer_hint) + 3:
                _safe_addstr(stdscr, 0, w - len(layer_hint) - 2, layer_hint, c_dim)

            # Row 1: Explicit Active Layer File & Blast-Radius Bar
            act_role, act_name = model.layer_role_and_name(model.active_dir)
            act_toml_disp = short_home_path(model.active_toml_path, home)
            if is_parent_edit:
                cnt = model.affected_project_count(model.active_dir)
                _, launch_name = model.layer_role_and_name(model.launch_dir)
                banner = (
                    f" ⚠ EDITING {act_role} LAYER: {act_name}  ·  File: {act_toml_disp} "
                    f"(affects {cnt} project(s) · press ']' for {launch_name}) "
                )
                _safe_addstr(stdscr, 1, 0, banner.ljust(max(1, w - 1)), c_warn | curses.A_REVERSE)
            else:
                scope_note = (
                    "global machine base"
                    if model.active_dir == home
                    else (
                        f"group scope · {model.affected_project_count(model.active_dir)} project(s)"
                        if act_role == "GROUP"
                        else "local project scope — changes apply only here"
                    )
                )
                target_bar = f"ACTIVE: {act_role} ({act_name})  ·  File: {act_toml_disp}  ({scope_note})"
                _safe_addstr(stdscr, 1, 1, target_bar, c_title)

            _safe_addstr(stdscr, 2, 0, "─" * max(1, w - 1), c_dim)

            # Row 3: Section tabs + filter/search badge
            x = 1
            is_main_focus = not (modal_title or history_mode or move_mode)
            for idx, sec in enumerate(SECTIONS):
                cnt_on = sum(1 for it in getattr(model.profile, sec).values() if it.enabled)
                cnt_all = len(getattr(model.profile, sec))
                label = f" {idx + 1}:{SECTION_LABELS[sec]} ({cnt_on}/{cnt_all}) "
                attr = c_active_tab if idx == model.section_idx and is_main_focus else 0
                _safe_addstr(stdscr, 3, x, label, attr)
                x += len(label) + 1
            flt_info = f"Filter:{model.current_filter}" + (
                f"  /{model.search_query}" if model.search_query or search_editing else ""
            )
            _safe_addstr(stdscr, 3, max(x + 1, w - len(flt_info) - 2), flt_info, c_warn if model.search_query else c_dim)
            _safe_addstr(stdscr, 4, 0, "─" * max(1, w - 1), c_dim)

            body_top = 5
            body_bottom = h - 3
            body_h = max(1, body_bottom - body_top)

            if move_mode:
                row = model.selected_row()
                r_name = f"{row.section}.{row.key} = {row.local_value!r}" if row else ""
                m_hdr = f"Move {r_name} from {short_home_path(model.active_toml_path, home)}"
                _safe_addstr(stdscr, body_top, 2, m_hdr, c_title)
                sub_h = (
                    f"Filter: /{move_query}█"
                    if move_filtering
                    else (
                        f"Filter: /{move_query}  ([/] filter, [Space] check children, [a] toggle all, [Enter] move, [Esc] cancel)"
                        if move_query
                        else "[↑/↓] select  [Enter] move to parent/checked  [Space] check child  [a] select all children  [/] filter  [Esc] cancel"
                    )
                )
                _safe_addstr(stdscr, body_top + 1, 2, sub_h, c_warn if move_filtering else c_dim)

                cands = _build_move_candidates(model, move_query)
                if not cands:
                    _safe_addstr(stdscr, body_top + 3, 4, "No matching parent or child targets.", c_dim)
                else:
                    move_cursor = max(0, min(move_cursor, len(cands) - 1))
                    vis_rows = max(1, body_h - 3)
                    start = max(0, move_cursor - vis_rows + 2)
                    for vi, cand in enumerate(cands[start : start + vis_rows]):
                        idx = start + vi
                        sel = curses.A_REVERSE if idx == move_cursor else 0
                        if cand.kind == "up":
                            prefix = "  [↑ Promote ] "
                        else:
                            mark = "x" if cand.path in move_checked else " "
                            prefix = f"  [{mark} PushDown] "
                        line = (prefix + cand.label).ljust(max(1, w - 4))
                        _safe_addstr(stdscr, body_top + 3 + vi, 2, line, sel | (c_on if cand.path in move_checked else 0))

            elif history_mode:
                _safe_addstr(
                    stdscr,
                    body_top,
                    2,
                    "Write History ([↑/↓] select, [Enter] inspect files, [R] restore, [Esc] back)",
                    c_title,
                )
                if not history_entries:
                    _safe_addstr(stdscr, body_top + 2, 4, "No history entries for this scope yet.", c_dim)
                else:
                    history_cursor = max(0, min(history_cursor, len(history_entries) - 1))
                    start = max(0, history_cursor - body_h + 3)
                    for r_idx, entry in enumerate(history_entries[start : start + body_h - 2]):
                        actual_idx = start + r_idx
                        sel = curses.A_REVERSE if actual_idx == history_cursor else 0
                        files_cnt = len(entry.get("files", []))
                        rest = f" <- {entry['restores']}" if entry.get("restores") else ""
                        line = f" {entry['id']}  [{entry['status']}]  {entry['action']:<10}  {files_cnt} file(s){rest} "
                        _safe_addstr(stdscr, body_top + 2 + r_idx, 2, line.ljust(max(1, w - 4)), sel)

            elif modal_title is not None:
                _safe_addstr(
                    stdscr, body_top, 2, f"{modal_title}  ([↑/↓/PgUp/PgDn] scroll, [o] editor, [Esc/q] close)", c_title
                )
                disp_modal = wrap_lines_to_width(modal_lines, max(20, w - 5)) if modal_wrap else modal_lines
                max_scroll = max(0, len(disp_modal) - (body_h - 2))
                modal_scroll = max(0, min(modal_scroll, max_scroll))
                for idx, ln in enumerate(disp_modal[modal_scroll : modal_scroll + body_h - 2]):
                    _safe_addstr(stdscr, body_top + 2 + idx, 2, ln)

            else:
                split_x = min(60, max(44, int(w * 0.43))) if w >= 96 else w
                rows = model.rows_for_section()
                cur_idx = model.cursors[model.current_section]
                if rows:
                    cur_idx = max(0, min(cur_idx, len(rows) - 1))
                    model.cursors[model.current_section] = cur_idx
                start = max(0, cur_idx - body_h + 2) if rows else 0

                if not rows:
                    _safe_addstr(stdscr, body_top + 1, 3, "No items match the current filter.", c_dim)
                for vis_i, row in enumerate(rows[start : start + body_h]):
                    idx = start + vis_i
                    is_sel = idx == cur_idx
                    badge = "[ON ]" if row.enabled else "[off]"
                    var_s = (
                        f" @{row.variant}"
                        if row.variant and (row.variant != "default" or row.variants_available)
                        else ""
                    )
                    pin_s = "*" if row.local_value is not None else " "
                    left_txt = f"{pin_s}{badge} {row.key}{var_s}"
                    src_txt = row.source_label
                    avail_w = max(10, split_x - 3)
                    src_col = max(12, avail_w - len(src_txt) - 1)
                    composed = _fit(left_txt, src_col - 1).ljust(src_col) + _fit(src_txt, avail_w - src_col)
                    row_attr = curses.A_REVERSE if is_sel else (c_on if row.enabled else 0)
                    _safe_addstr(stdscr, body_top + vis_i, 1, composed.ljust(avail_w), row_attr)

                # Right Panel: Wrapped Metadata header + Wrapped Live Content Preview
                if w >= 96:
                    for ry in range(body_top, body_bottom):
                        _safe_addstr(stdscr, ry, split_x, "│", c_dim)
                    rx = split_x + 2
                    pane_w = max(20, w - rx - 2)

                    raw_hdr = model.explain_header_lines()
                    title_wrapped = wrap_lines_to_width(raw_hdr[:1], pane_w)
                    rest_hdr_wrapped = wrap_lines_to_width(raw_hdr[1:], pane_w)
                    _, raw_prev_lines = model.current_source_and_preview()
                    wrapped_prev = wrap_lines_to_width(raw_prev_lines, pane_w)

                    y_cur = body_top
                    max_hdr_rows = max(2, min(len(title_wrapped) + len(rest_hdr_wrapped), body_h // 2))
                    combined_hdr = [*title_wrapped, *rest_hdr_wrapped][:max_hdr_rows]
                    for idx, ln in enumerate(combined_hdr):
                        _safe_addstr(stdscr, y_cur, rx, ln, c_title if idx < len(title_wrapped) else 0)
                        y_cur += 1

                    if y_cur < body_bottom - 1:
                        avail_prev_h = max(1, body_bottom - (y_cur + 1))
                        total_p = len(wrapped_prev)
                        max_ps = max(0, total_p - avail_prev_h)
                        model.preview_scroll = max(0, min(model.preview_scroll, max_ps))
                        end_line = min(total_p, model.preview_scroll + avail_prev_h)
                        pos_tag = (
                            f"lines {model.preview_scroll + 1}-{end_line}/{total_p}"
                            if total_p > avail_prev_h
                            else f"{total_p} lines"
                        )
                        div_core = f"── Preview ({pos_tag}) · [J/K] scroll · [o] edit "
                        div = div_core + ("─" * max(0, pane_w - len(div_core)))
                        _safe_addstr(stdscr, y_cur, rx, div, c_dim)
                        y_cur += 1
                        for idx, ln in enumerate(wrapped_prev[model.preview_scroll : end_line]):
                            _safe_addstr(stdscr, y_cur + idx, rx, ln)

            # Footer warnings + help/prompt bar
            _safe_addstr(stdscr, h - 3, 0, "─" * max(1, w - 1), c_dim)
            if quit_prompt:
                d_names = ", ".join(short_home_path(p, home) for p in model.dirty_files())
                _safe_addstr(
                    stdscr,
                    h - 2,
                    1,
                    f"Unsaved edits ({d_names}): [s] Save TOML  [p] Save & Apply  [d] Don't Save  [Esc] Cancel",
                    c_warn,
                )
            elif search_editing:
                _safe_addstr(stdscr, h - 2, 1, f"Search: /{model.search_query}█  (Enter done, Esc clear)", c_title)
            elif model.policy_error:
                _safe_addstr(stdscr, h - 2, 1, f"✗ {model.policy_error}", c_err)
            elif any(d.hard for d in model.profile.missing_deps):
                miss = ", ".join(d.target for d in model.profile.missing_deps if d.hard)
                _safe_addstr(stdscr, h - 2, 1, f"⚠ Missing required dependencies: {miss}  ([d] auto-add)", c_warn)
            elif model.status_message:
                _safe_addstr(stdscr, h - 2, 1, model.status_message, c_title)

            _safe_addstr(
                stdscr,
                h - 1,
                1,
                "[Space] Toggle  [m] Move  [[/]] Layer  [o] Edit  [J/K] Scroll  [S] Diagram  [v] Diff  [P] Apply  [H] Hist  [?] Help  [Q] Quit",
                c_dim,
            )
            stdscr.refresh()

            try:
                key = stdscr.get_wch()
            except curses.error:
                continue

            def _launch_external_editor() -> None:
                src_path, _ = model.current_source_and_preview()
                if src_path is None:
                    model.status_message = f"Source file not fetched locally yet (enable and press [P] to clone on demand)."
                    return
                ed_cmd = resolve_editor_command(src_path)
                with suppress(curses.error):
                    curses.def_prog_mode()
                    curses.endwin()
                try:
                    subprocess.call(ed_cmd)
                finally:
                    with suppress(curses.error):
                        curses.reset_prog_mode()
                        curses.curs_set(0)
                    stdscr.clear()
                    stdscr.refresh()
                saved_drafts = dict(model.drafts)
                saved_disks = dict(model.disk_texts)
                model.reload_from_disk(reload_catalog=True)
                model.disk_texts.update(saved_disks)
                model.drafts.update(saved_drafts)
                model._refresh_profile()
                model.status_message = f"Closed editor for {short_home_path(src_path, home)}"

            # 1. Quit confirmation prompt mode
            if quit_prompt:
                if key in ("s", "S"):
                    try:
                        model.save_toml()
                        return 0
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        quit_prompt = False
                elif key in ("p", "P"):
                    try:
                        model.save_and_apply()
                        return 0
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        quit_prompt = False
                elif key in ("d", "D"):
                    return 0
                elif key in ("\x1b", "c", "C"):
                    quit_prompt = False
                continue

            # 2. Search input mode
            if search_editing:
                if key in ("\n", "\r") or key == curses.KEY_ENTER:
                    search_editing = False
                elif key == "\x1b":
                    model.search_query = ""
                    search_editing = False
                elif key in ("\x7f", "\b") or key == curses.KEY_BACKSPACE:
                    model.search_query = model.search_query[:-1]
                elif isinstance(key, str) and key.isprintable():
                    model.search_query += key
                    model.cursors[model.current_section] = 0
                    model.preview_scroll = 0
                continue

            # 3. Move modal mode (`m`)
            if move_mode:
                cands = _build_move_candidates(model, move_query)
                if move_filtering:
                    if key in ("\n", "\r") or key == curses.KEY_ENTER:
                        move_filtering = False
                    elif key == "\x1b":
                        move_query = ""
                        move_filtering = False
                    elif key in ("\x7f", "\b") or key == curses.KEY_BACKSPACE:
                        move_query = move_query[:-1]
                    elif isinstance(key, str) and key.isprintable():
                        move_query += key
                        move_cursor = 0
                    continue

                if key in ("\x1b", "q", "Q", "m"):
                    move_mode = False
                elif key == "/":
                    move_filtering = True
                elif key in (curses.KEY_UP, "k"):
                    move_cursor = max(0, move_cursor - 1)
                elif key in (curses.KEY_DOWN, "j"):
                    move_cursor = min(max(0, len(cands) - 1), move_cursor + 1)
                elif key == " " and cands:
                    cand = cands[move_cursor]
                    if cand.kind == "down":
                        if cand.path in move_checked:
                            move_checked.remove(cand.path)
                        else:
                            move_checked.add(cand.path)
                elif key == "a" and cands:
                    down_paths = [c.path for c in cands if c.kind == "down"]
                    if down_paths:
                        if all(p in move_checked for p in down_paths):
                            move_checked.difference_update(down_paths)
                        else:
                            move_checked.update(down_paths)
                elif (key in ("\n", "\r") or key == curses.KEY_ENTER) and cands:
                    chosen = sorted(move_checked) if move_checked else [cands[move_cursor].path]
                    try:
                        model.move_current_to(chosen)
                        move_mode = False
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        move_mode = False
                continue

            # 4. History browser mode
            if history_mode:
                if key in ("\x1b", "q", "Q", "h", "H"):
                    history_mode = False
                elif key in (curses.KEY_UP, "k"):
                    history_cursor = max(0, history_cursor - 1)
                elif key in (curses.KEY_DOWN, "j"):
                    history_cursor = min(max(0, len(history_entries) - 1), history_cursor + 1)
                elif (key in ("\n", "\r") or key == curses.KEY_ENTER) and history_entries:
                    ent = history_entries[history_cursor]
                    modal_title = f"History Entry {ent['id']} ({ent['action']})"
                    modal_lines = [
                        f"ID:      {ent['id']}",
                        f"Status:  {ent['status']}",
                        f"Action:  {ent['action']}",
                        f"Scope:   {ent['scope']}",
                        "",
                        "Affected files:",
                        *[f"  • {fp}" for fp in ent.get("files", [])],
                    ]
                    modal_wrap = True
                    modal_scroll = 0
                    history_mode = False
                elif key in ("r", "R") and history_entries:
                    ent = history_entries[history_cursor]
                    try:
                        model.restore_entry(ent["id"])
                        history_mode = False
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        history_mode = False
                continue

            # 5. Modal viewer mode
            if modal_title is not None:
                if key in ("\x1b", "q", "Q", "s", "S", "v", "?"):
                    modal_title = None
                elif key == "o":
                    _launch_external_editor()
                elif key in (curses.KEY_UP, "k"):
                    modal_scroll = max(0, modal_scroll - 1)
                elif key in (curses.KEY_DOWN, "j"):
                    modal_scroll += 1
                elif key == curses.KEY_PPAGE:
                    modal_scroll = max(0, modal_scroll - max(1, body_h - 4))
                elif key == curses.KEY_NPAGE:
                    modal_scroll += max(1, body_h - 4)
                continue

            # 6. Main table navigation & actions
            try:
                if key in ("q", "Q"):
                    if model.dirty:
                        quit_prompt = True
                    else:
                        return 0
                elif key == "\x1b":
                    if model.search_query:
                        model.search_query = ""
                        model.preview_scroll = 0
                        model.status_message = "Cleared search filter."
                elif key in (curses.KEY_UP, "k"):
                    model.move_cursor(-1)
                elif key in (curses.KEY_DOWN, "j"):
                    model.move_cursor(1)
                elif key == "J" or key == curses.KEY_NPAGE:
                    model.preview_scroll += 5
                elif key == "K" or key == curses.KEY_PPAGE:
                    model.preview_scroll = max(0, model.preview_scroll - 5)
                elif key == "[":
                    model.switch_layer(-1)
                elif key == "]":
                    model.switch_layer(1)
                elif key in ("\t", curses.KEY_RIGHT, "l"):
                    model.switch_section(1)
                elif key in (curses.KEY_BTAB, curses.KEY_LEFT, "h"):
                    model.switch_section(-1)
                elif key in ("1", "2", "3", "4"):
                    model.switch_section(int(key) - 1, absolute=True)
                elif key == " ":
                    model.toggle_current()
                elif key == "r":
                    model.reset_inherit_current()
                elif key == "+":
                    model.pin_current(True)
                elif key == "-":
                    model.pin_current(False)
                elif key == "m":
                    sel_row = model.selected_row()
                    if sel_row is None:
                        continue
                    if sel_row.local_value is None:
                        raise ConfigError(
                            f"{sel_row.section}.{sel_row.key} is not defined in {short_home_path(model.active_toml_path, home)} "
                            "(press '[' to jump to its parent layer, or Space to set locally first)."
                        )
                    cands = _build_move_candidates(model, "")
                    if not cands:
                        raise ConfigError("No parent or child directories available to move this key into.")
                    move_cursor = 0
                    move_checked = set()
                    move_query = ""
                    move_filtering = False
                    move_mode = True
                elif key == "o":
                    _launch_external_editor()
                elif key == "f":
                    model.cycle_filter()
                elif key == "/":
                    search_editing = True
                elif key == "d":
                    added = model.add_missing_deps_to_draft()
                    if not added:
                        model.status_message = "No unambiguous missing required dependencies."
                elif key in ("S", "s"):
                    modal_title = f"Project Architecture & Routing ({CLI_NAME} status)"
                    modal_lines = model.render_overview_lines()
                    modal_wrap = False
                    modal_scroll = 0
                elif key == "v":
                    modal_title = f"Pending File Changes ({CLI_NAME} diff)"
                    modal_lines = model.render_diff_lines()
                    modal_wrap = True
                    modal_scroll = 0
                elif key in ("e", "\n", "\r") or key == curses.KEY_ENTER:
                    modal_title = f"Item Provenance & Source Preview ({CLI_NAME} why / {CLI_NAME} show)"
                    modal_lines = model.explain_lines()
                    modal_wrap = True
                    modal_scroll = 0
                elif key == "?":
                    modal_title = f"{APP_NAME} TUI Keyboard Shortcuts"
                    modal_lines = list(HELP_LINES)
                    modal_wrap = True
                    modal_scroll = 0
                elif key == "H":
                    history_entries = model.history.list_entries(scope=model.active_dir)
                    history_cursor = 0
                    history_mode = True
                elif key == "u":
                    model.undo_last()
                elif key in ("P", "p"):
                    model.save_and_apply()
            except HarnbayError as exc:
                model.status_message = f"✗ {exc}"

    return curses.wrapper(_loop)
