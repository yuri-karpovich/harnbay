from __future__ import annotations

import curses
import locale
import re
import shlex
import subprocess
import tempfile
import tomllib
import unicodedata
import zlib
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .catalog import Catalog, ensure_sources_for_profiles, git_is_dirty, load_catalog
from .cli import (
    commit_toml_edits,
    compute_move_drafts,
    discover_all_projects,
    discover_existing_toml_dirs,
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
    VALID_CLIENTS,
    ConfigError,
    DependencyError,
    HarnbayError,
    OwnershipConflictError,
    PolicyConflictError,
    RegistrySpec,
    ResolvedItem,
    ResolvedProfile,
)
from .preview import resolve_editor_command, resolve_item_source
from .reconciler import PlannedChange, ReconcilePlan, build_reconcile_plan
from .registry_ops import (
    create_native_rule,
    delete_native_item_from_registry,
    extract_and_remove_toml_sections,
    find_project_toml_references,
    move_native_item_between_registries,
    replace_toml_sections,
    set_item_tags_in_registry,
    set_item_targets_in_registry,
    update_marketplace_pick_in_registry,
)
from .resolver import resolve_profile
from .store import Store
from .toml_edit import append_catalog_mcp_text, patch_harnbay_toml_text
from .tree import TreeNode, build_hierarchy_tree, resolve_tree_node_preview

SECTIONS: tuple[str, ...] = ("mcp", "plugins", "skills", "rules")
SECTION_LABELS = {"mcp": "MCP", "plugins": "Plugins", "skills": "Skills", "rules": "Rules"}
FILTERS: tuple[str, ...] = ("All", "Enabled", "Available", "Local")

PROJECT_HELP_LINES = [
    "── PROJECT TUI (per-directory .harnbay.toml layers) ──",
    "(All letter shortcuts are case-insensitive and work in any keyboard layout)",
    "",
    "↑ / ↓ (j / k)    Move cursor in hierarchy tree",
    "→ / ← (l / h)    Expand node / collapse node (or jump to parent)",
    "z                Toggle folding / expanding all plugin & variant subtrees",
    "1 / 2 / 3 / 4    Jump to Plugins / Standalone MCP / Rules / Standalone Skills",
    f"[ / ]            Switch active {CONFIG_FILENAME} layer along folder hierarchy",
    "Space            Toggle on/off (on `not in registry` plugin: adds to registry & enables here!)",
    "m                Move local key up to a parent layer or push down to child projects",
    "r                Remove local key in active layer and inherit",
    "= / - (+ / -)    Explicitly pin true / false in active layer",
    "/                Search tree by name, @variant, or #tag (auto-expands matches)",
    "f                Cycle filter: All / Enabled / Available / Local",
    "a                Toggle showing marketplace plugins that are not in your registry yet",
    "#                Toggle showing colored #tags in the tree",
    "i                Add / remove selected marketplace plugin in your registry",
    "c                Configure supported client drivers (agy, codex, claude) for a plugin or skill",
    "d                Auto-add unambiguous required dependencies [deps]",
    "",
    "g                Switch to REGISTRY STUDIO (browse & edit native registry items)",
    "Tab / , / .      Cycle layout (Auto / Split / Stacked / Full Tree) or resize split divider",
    "Ctrl+D / Ctrl+U  Scroll file preview down / up (also PgDn / PgUp)",
    "o                Open native registry file (✎) in $VISUAL/$EDITOR (marketplace items are read-only)",
    "Enter            Expand/collapse group, or open full-screen content preview on leaf",
    f"s                Show live ASCII architecture & routing diagram ({CLI_NAME} status)",
    f"v                Preview pending {CONFIG_FILENAME} & client file diffs ({CLI_NAME} diff)",
    "b / u            Browse write history (backups) / Undo last committed operation",
    f"p                Save modified {CONFIG_FILENAME} file(s) and apply to clients ({CLI_NAME} up)",
    "q                Quit (prompts Save / Save & Apply / Don't Save if modified)",
]

STUDIO_HELP_LINES = [
    "── REGISTRY STUDIO (native rules, MCP bindings & registry catalogs) ──",
    "✎ = Native registry item (editable)   ◈ = External marketplace item (read-only content)",
    "(All letter shortcuts are case-insensitive and work in any keyboard layout)",
    "",
    "↑ / ↓ (j / k)    Move cursor in hierarchy tree",
    "→ / ← (l / h)    Expand node / collapse node (or jump to parent)",
    "Space / Enter    Expand or collapse tree branch (full-screen preview on leaf)",
    "z                Toggle folding / expanding entire tree",
    "1 / 2 / 3 / 4    Jump to Plugins / MCP Servers / Rules / Registry Config",
    "[ / ]            Filter by registry: ALL (merged) / core / work / personal ...",
    "a                Toggle showing marketplace plugins that are not in your registry yet",
    "#                Toggle showing colored #tags in the tree",
    "i                Add / remove plugin in registry (or edit included plugins on marketplace)",
    "/                Search across all registries by name, @variant, or #tag",
    "",
    "o                Open native file or catalog.toml +line in $VISUAL/$EDITOR (validated on exit)",
    "e                Edit isolated TOML block for selected native MCP or rule in $EDITOR",
    "n                Create new native Rule (or @variant) or MCP in registry",
    "t                Edit #tags (native item tags or [tags.*] override for plugins/skills)",
    "c                Configure supported client drivers (agy, codex, claude) for a skill or plugin",
    "m                Move native Rule or MCP (with files) to another registry",
    "x                Delete native Rule or MCP (checks active project .harnbay.toml files first)",
    "b / u            Browse write history (backups) / Undo last committed operation",
    f"p                Rebuild Store, refresh catalog.index.json & sync projects ({CLI_NAME} build + up --all)",
    "Tab / , / .      Cycle layout (Auto / Split / Stacked / Full Tree) or resize split divider",
    "Ctrl+D / Ctrl+U  Scroll file preview down / up (also PgDn / PgUp)",
    "g                Switch back to PROJECT TUI",
    "q                Quit",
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


LAYOUT_MODES: tuple[str, ...] = ("auto", "split", "stacked", "tree")
LAYOUT_LABELS: dict[str, str] = {
    "auto": "Auto (Split >=118c, Stacked <118c)",
    "split": "Side-by-Side (Left Tree / Right Preview)",
    "stacked": "Stacked (Top Tree / Bottom Preview)",
    "tree": "Full-Width Tree ([Enter] for Preview)",
}

# Physical QWERTY hotkey map for non-Latin Cyrillic keyboard layouts (Russian Mac/PC, Ukrainian, Belarusian).
# Encoded with \uXXXX escapes so source files remain 100% pure ASCII.
_QWERTY_CHARS = (
    "qwertyuiop[]asdfghjklzxcvbnm,."
    "QWERTYUIOP{}ASDFGHJKLZXCVBNM<>"
    "sS]}oO#"
)
_CYRILLIC_LAYOUT_CHARS = (
    "\u0439\u0446\u0443\u043a\u0435\u043d\u0433\u0448\u0449\u0437\u0445\u044a"
    "\u0444\u044b\u0432\u0430\u043f\u0440\u043e\u043b\u0434"
    "\u044f\u0447\u0441\u043c\u0438\u0442\u044c\u0431\u044e"
    "\u0419\u0426\u0423\u041a\u0415\u041d\u0413\u0428\u0429\u0417\u0425\u042a"
    "\u0424\u042b\u0412\u0410\u041f\u0420\u041e\u041b\u0414"
    "\u042f\u0427\u0421\u041c\u0418\u0422\u042c\u0411\u042e"
    "\u0456\u0406\u0457\u0407\u045e\u040e\u2116"
)
_HOTKEY_LAYOUT_MAP: dict[int, int] = str.maketrans(_CYRILLIC_LAYOUT_CHARS, _QWERTY_CHARS)
_HOTKEY_SHIFT_NORM: dict[int, int] = str.maketrans({"{": "[", "}": "]"})


def normalize_hotkey(key: Any) -> Any:
    """Normalize single-key shortcuts across non-Latin keyboard layouts and Shift/Caps Lock."""
    if isinstance(key, str) and key:
        mapped = key.translate(_HOTKEY_LAYOUT_MAP) if not key.isascii() else key
        mapped = mapped.translate(_HOTKEY_SHIFT_NORM)
        return mapped.lower() if (len(mapped) == 1 and mapped.isalpha()) else mapped
    return key


def char_cols(ch: str) -> int:
    """Return terminal cell width of a single Unicode character (0, 1, or 2)."""
    if not ch.isprintable():
        return 0
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _sanitize_printable(text: str) -> str:
    return "".join(ch if (ch.isprintable() or unicodedata.category(ch) in ("Mn", "Me")) else " " for ch in text)


def disp_cols(text: str) -> int:
    """Return visual terminal column width of `text` (accounting for 2-col emoji/wide chars)."""
    return sum(char_cols(ch) for ch in _sanitize_printable(text))


def _fit(text: str, width: int) -> str:
    """Clip `text` to at most `width` terminal columns, adding `…` when truncated."""
    if width <= 0:
        return ""
    clean = _sanitize_printable(text)
    if disp_cols(clean) <= width:
        return clean
    if width == 1:
        return "…"
    limit = width - 1
    out: list[str] = []
    used = 0
    for ch in clean:
        cw = char_cols(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def _tail_fit(text: str, width: int) -> str:
    """Keep the trailing `width` terminal columns of `text` so active input cursors stay visible."""
    if width <= 0:
        return ""
    clean = _sanitize_printable(text)
    if disp_cols(clean) <= width:
        return clean
    if width == 1:
        return "…"
    limit = width - 1
    rev: list[str] = []
    used = 0
    for ch in reversed(clean):
        cw = char_cols(ch)
        if used + cw > limit:
            break
        rev.append(ch)
        used += cw
    return "…" + "".join(reversed(rev))


def _pad_cols(text: str, width: int) -> str:
    """Clip and right-pad `text` with spaces to occupy exactly `width` terminal columns."""
    if width <= 0:
        return ""
    clipped = _fit(text, width)
    return clipped + (" " * max(0, width - disp_cols(clipped)))


def _slice_cols(text: str, start_col: int, width: int) -> str:
    """Extract a horizontal slice starting at visual column `start_col` for panning diagrams."""
    if width <= 0:
        return ""
    clean = _sanitize_printable(text)
    if start_col <= 0:
        return _fit(clean, width)
    col = 0
    idx = 0
    n = len(clean)
    while idx < n and col < start_col:
        cw = char_cols(clean[idx])
        col += cw
        idx += 1
    prefix = " " if col > start_col else ""
    rem = prefix + clean[idx:]
    if start_col > 0 and rem:
        return "‹" + _fit(rem[1:] if prefix else rem, max(0, width - 1))
    return _fit(rem, width)


def _pick_fitting(width: int, *candidates: str) -> str:
    """Return the first candidate string whose visual width fits `width` columns."""
    for cand in candidates:
        if disp_cols(cand) <= width:
            return cand
    return _fit(candidates[-1], width) if candidates else ""


def _split_long_token_by_cols(token: str, max_cols: int) -> list[str]:
    w = max(1, max_cols)
    chunks: list[str] = []
    buf: list[str] = []
    used = 0
    for ch in token:
        cw = char_cols(ch)
        if used + cw > w and buf:
            chunks.append("".join(buf))
            buf = [ch]
            used = cw
        else:
            buf.append(ch)
            used += cw
    if buf:
        chunks.append("".join(buf))
    return chunks or [""]


def wrap_lines_to_width(lines: list[str], width: int) -> list[str]:
    """Word-wrap lines to panel terminal-column width without truncating content, preserving indentation."""
    w = max(12, width)
    wrapped: list[str] = []
    for raw in lines:
        expanded = raw.expandtabs(2)
        clean = _sanitize_printable(expanded).rstrip()
        if not clean:
            wrapped.append("")
            continue
        if disp_cols(clean) <= w:
            wrapped.append(clean)
            continue
        lead_spaces = len(clean) - len(clean.lstrip(" "))
        base_indent = min(lead_spaces, w // 3)
        stripped = clean[lead_spaces:]
        bullet_extra = 2 if stripped.startswith(("- ", "* ", "• ")) else 0
        init_prefix = " " * base_indent
        sub_prefix = " " * min(base_indent + bullet_extra, w // 2)

        cur_prefix = init_prefix
        cur_words: list[str] = []
        cur_cols = len(cur_prefix)

        for word in stripped.split(" "):
            if word == "":
                if cur_words and cur_cols + 1 <= w:
                    cur_words[-1] += " "
                    cur_cols += 1
                continue
            w_cols = disp_cols(word)
            sep = 1 if cur_words else 0
            if cur_cols + sep + w_cols <= w:
                cur_words.append(word)
                cur_cols += sep + w_cols
                continue

            if cur_words:
                wrapped.append((cur_prefix + " ".join(cur_words)).rstrip())
                cur_prefix = sub_prefix
                cur_words = []
                cur_cols = len(cur_prefix)

            avail_for_word = max(4, w - len(cur_prefix))
            if w_cols <= avail_for_word:
                cur_words = [word]
                cur_cols = len(cur_prefix) + w_cols
            else:
                pieces = _split_long_token_by_cols(word, avail_for_word)
                for piece in pieces[:-1]:
                    wrapped.append((cur_prefix + piece).rstrip())
                    cur_prefix = sub_prefix
                cur_words = [pieces[-1]]
                cur_cols = len(cur_prefix) + disp_cols(pieces[-1])

        if cur_words:
            wrapped.append((cur_prefix + " ".join(cur_words)).rstrip())
    return wrapped


class TuiModel:
    """Headless state controller for Unified Hierarchy Project TUI & Registry Studio."""

    def __init__(
        self,
        catalog: Catalog,
        target_dir: Path,
        clients: tuple[str, ...],
        store: Store,
        history: HistoryManager,
        *,
        initial_mode: str = "project",
        initial_registry: str | None = None,
    ) -> None:
        if initial_mode not in ("project", "studio"):
            raise ConfigError(f"Unknown TUI mode {initial_mode!r}.")
        self.catalog = catalog
        self.launch_dir = target_dir.resolve()
        self.active_dir = self.launch_dir
        self.clients = clients
        self.store = store
        self.history = history

        self.mode: str = initial_mode
        self.layout_mode: str = "auto"
        self.split_ratio: float = 0.48
        self.show_unpicked_plugins: bool = bool(catalog.show_unpicked_plugins)
        self.show_tags: bool = bool(getattr(catalog, "show_tags", True))
        self.studio_reg_idx: int = 0
        if initial_registry:
            opts = self.studio_registry_options()
            if initial_registry in opts:
                self.studio_reg_idx = opts.index(initial_registry)

        self.section_idx = 0
        self.filter_idx = 0
        self.search_query = ""
        self.cursors: dict[str, int] = {sec: 0 for sec in SECTIONS}
        self.tree_cursor: int = 0
        self.expanded_ids: set[str] = set()
        self._tree_initialized: bool = False
        self.preview_scroll = 0
        self.status_message = ""
        self.studio_needs_rebuild = False

        self.disk_texts: dict[Path, str] = {}
        self.drafts: dict[Path, str] = {}
        self._all_projects_cache: list[Path] | None = None
        self._existing_toml_dirs_cache: list[Path] | None = None
        self._layer_role_cache: dict[Path, tuple[str, str]] = {}
        self._git_dirty_cache: dict[Path, bool] = {}
        self._local_sections_cache: tuple[str, dict[str, dict[str, Any]]] | None = None
        self._dirty_key_map_cache: tuple[tuple[tuple[Path, str], ...], set[tuple[str, str]]] | None = None
        self._tree_cache_key: Any = None
        self._tree_cache_nodes: list[TreeNode] = []
        self._frozen_order: dict[str, tuple[int, int, str, str]] = {}

        self.disk_profile: ResolvedProfile = resolve_profile(self.catalog, self.active_dir, enforce_policy=False)
        self.profile: ResolvedProfile
        self.policy_error: str | None = None
        self._ensure_draft_loaded(self.active_toml_path)
        self._refresh_profile()
        self._snapshot_frozen_order()

    def effective_layout(self, width: int, height: int) -> str:
        """Resolve active layout (`split` | `stacked` | `tree`) for terminal size `width x height`."""
        if self.layout_mode == "tree":
            return "tree"
        if self.layout_mode == "split":
            return "split" if width >= 88 else ("stacked" if height >= 18 else "tree")
        if self.layout_mode == "stacked":
            return "stacked" if height >= 18 else "tree"
        # "auto": wide terminals get Side-by-Side; narrower terminals get full-width Stacked Top/Bottom
        if width >= 118:
            return "split"
        if height >= 18:
            return "stacked"
        return "tree"

    def cycle_layout_mode(self) -> str:
        idx = LAYOUT_MODES.index(self.layout_mode) if self.layout_mode in LAYOUT_MODES else 0
        self.layout_mode = LAYOUT_MODES[(idx + 1) % len(LAYOUT_MODES)]
        self.status_message = f"Layout -> {LAYOUT_LABELS[self.layout_mode]}"
        return self.layout_mode

    def adjust_split_ratio(self, delta: float) -> float:
        self.split_ratio = round(max(0.32, min(0.68, self.split_ratio + delta)), 2)
        if self.layout_mode in ("stacked", "tree"):
            self.layout_mode = "split"
        pct = int(self.split_ratio * 100)
        self.status_message = f"Split divider -> {pct}% tree / {100 - pct}% preview"
        return self.split_ratio

    def toggle_show_unpicked_plugins(self) -> bool:
        self.show_unpicked_plugins = not self.show_unpicked_plugins
        if self.show_unpicked_plugins:
            self.status_message = (
                "Showing all marketplace plugins (including `not in registry`). Press [i] to add to registry, [Space] to add & enable."
            )
        else:
            self.status_message = "Hiding plugins not in registry. Press [a] to show all marketplace plugins."
        return self.show_unpicked_plugins

    def toggle_show_tags(self) -> bool:
        self.show_tags = not self.show_tags
        if self.show_tags:
            self.status_message = "Showing colored #tags in tree. Press [#] to hide."
        else:
            self.status_message = "Hiding #tags in tree. Press [#] to show."
        return self.show_tags

    @property
    def target_dir(self) -> Path:
        return self.active_dir

    @property
    def active_toml_path(self) -> Path:
        return self.active_dir / CONFIG_FILENAME

    def studio_registry_options(self) -> list[str | None]:
        return [None, *(r.name for r in self.catalog.registries)]

    @property
    def active_studio_registry(self) -> str | None:
        opts = self.studio_registry_options()
        idx = max(0, min(self.studio_reg_idx, len(opts) - 1))
        self.studio_reg_idx = idx
        return opts[idx]

    def switch_mode(self, target_mode: str | None = None) -> None:
        next_m = target_mode or ("studio" if self.mode == "project" else "project")
        if next_m == self.mode:
            return
        self.mode = next_m
        self._git_dirty_cache.clear()
        self.preview_scroll = 0
        self.tree_cursor = 0
        if self.mode == "studio":
            for mp_name in self.catalog.marketplaces:
                self.expanded_ids.add(f"mp:{mp_name}")
            self.status_message = "Switched to REGISTRY STUDIO (✎ native editable · 🔒 marketplace read-only)"
        else:
            self.status_message = f"Switched to PROJECT TUI ({self.layer_display_title(self.active_dir)})"

    def switch_studio_registry(self, delta: int) -> None:
        opts = self.studio_registry_options()
        new_idx = (self.studio_reg_idx + delta) % len(opts)
        self.studio_reg_idx = new_idx
        self.tree_cursor = 0
        self.preview_scroll = 0
        picked = opts[new_idx]
        self.status_message = f"Registry filter -> {picked or 'ALL (merged)'}"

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

    def existing_toml_dirs(self) -> list[Path]:
        if self._existing_toml_dirs_cache is None:
            self._existing_toml_dirs_cache = discover_existing_toml_dirs(self.catalog, self.catalog.home_dir)
        return self._existing_toml_dirs_cache

    def registry_is_git_dirty(self, root_dir: Path) -> bool:
        if root_dir not in self._git_dirty_cache:
            self._git_dirty_cache[root_dir] = git_is_dirty(root_dir)
        return self._git_dirty_cache[root_dir]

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
        cached = self._layer_role_cache.get(d)
        if cached is not None:
            return cached
        home = self.catalog.home_dir
        if d == home:
            res = ("GLOBAL", "~")
            self._layer_role_cache[d] = res
            return res

        projects_root = home / "projects"
        if d != self.launch_dir:
            is_group = True
        elif (d / ".git").exists():
            is_group = False
        else:
            # Fast shallow check (1 level) instead of walking all ~200 repos on TUI startup!
            has_children = False
            if d.is_dir():
                with suppress(OSError):
                    for ch in d.iterdir():
                        if not ch.name.startswith(".") and ch.is_dir() and not ch.is_symlink():
                            if (ch / ".git").exists() or (ch / CONFIG_FILENAME).is_file():
                                has_children = True
                                break
            is_group = has_children
        role = "GROUP" if is_group else "PROJECT"

        if is_group and d.is_relative_to(projects_root) and d != projects_root:
            name = d.relative_to(projects_root).as_posix()
        elif d == projects_root:
            name = "projects"
        else:
            name = d.name
        res = (role, name)
        self._layer_role_cache[d] = res
        return res

    def layer_display_title(self, layer_dir: Path | None = None) -> str:
        role, name = self.layer_role_and_name(layer_dir)
        return f"{role} ({name})"

    def switch_layer(self, delta: int) -> None:
        if self.mode == "studio":
            self.switch_studio_registry(delta)
            return
        chain = self.scope_chain()
        if not chain:
            return
        idx = chain.index(self.active_dir) if self.active_dir in chain else len(chain) - 1
        new_idx = max(0, min(idx + delta, len(chain) - 1))
        if chain[new_idx] != self.active_dir:
            self.active_dir = chain[new_idx]
            self._ensure_draft_loaded(self.active_toml_path)
            self.preview_scroll = 0
            self.disk_profile = resolve_profile(self.catalog, self.active_dir, enforce_policy=False)
            self._tree_initialized = False
            self._refresh_profile()
            self._snapshot_frozen_order()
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
        return self._all_local_sections().get(section, {})

    def _all_local_sections(self) -> dict[str, dict[str, Any]]:
        raw = self.draft_toml_text
        if self._local_sections_cache is not None and self._local_sections_cache[0] == raw:
            return self._local_sections_cache[1]
        if not raw.strip():
            res: dict[str, dict[str, Any]] = {sec: {} for sec in SECTIONS}
        else:
            try:
                parsed = tomllib.loads(raw)
            except tomllib.TOMLDecodeError:
                res = {sec: {} for sec in SECTIONS}
            else:
                res = {sec: (parsed[sec] if isinstance(parsed.get(sec), dict) else {}) for sec in SECTIONS}
        self._local_sections_cache = (raw, res)
        return res

    def _overrides(self) -> dict[Path, str | None]:
        return dict(self.drafts)

    def _refresh_profile(self) -> None:
        ov = self._overrides()
        self.profile = resolve_profile(self.catalog, self.active_dir, enforce_policy=False, layer_overrides=ov)
        self.policy_error = None
        check_dirs = [self.active_dir, self.launch_dir, *(p.parent for p in self.dirty_files())]
        try:
            validate_subtree_policy(
                self.catalog, check_dirs, ov, existing_toml_dirs=self.existing_toml_dirs()
            )
        except PolicyConflictError as exc:
            self.policy_error = str(exc)

    def reload_from_disk(self, *, reload_catalog: bool = False, keep_drafts: bool = False) -> None:
        saved_drafts = dict(self.drafts) if keep_drafts else {}
        saved_disks = dict(self.disk_texts) if keep_drafts else {}
        if reload_catalog:
            self.catalog = load_catalog(self.catalog.catalog_path, home_dir=self.catalog.home_dir)
            self.store = Store(self.catalog)
        self._all_projects_cache = None
        self._existing_toml_dirs_cache = None
        self._layer_role_cache.clear()
        self._git_dirty_cache.clear()
        self._local_sections_cache = None
        self._dirty_key_map_cache = None
        self._tree_cache_key = None
        self.disk_texts.clear()
        self.drafts.clear()
        if keep_drafts:
            self.disk_texts.update(saved_disks)
            self.drafts.update(saved_drafts)
        self._ensure_draft_loaded(self.active_toml_path)
        self.disk_profile = resolve_profile(self.catalog, self.active_dir, enforce_policy=False)
        self._refresh_profile()
        if not keep_drafts:
            self._snapshot_frozen_order()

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

    def _item_sort_tier(self, item: ResolvedItem, *, is_partial: bool = False) -> int:
        if not item.enabled and not is_partial:
            return 4 if item.source_layer != self.active_toml_path else 2
        if item.source_layer is not None:
            sp = item.source_layer.resolve()
            if sp == self.active_toml_path:
                return 0
            if sp.parent != self.catalog.home_dir:
                return 1
        return 2 if is_partial else 3

    def _snapshot_frozen_order(self) -> None:
        prof = self.profile
        reg_ranks = {r.name: idx for idx, r in enumerate(self.catalog.registries)}
        order: dict[str, tuple[int, int, str, str]] = {}
        for pspec in self.catalog.plugins_by_id.values():
            p_it = prof.plugins.get(pspec.name)
            def_mp = self.catalog.plugins_by_name[pspec.name][0].marketplace
            is_primary = (p_it.variant or def_mp) == pspec.marketplace if p_it else (def_mp == pspec.marketplace)
            is_sel = bool(p_it and p_it.enabled and is_primary)
            active_child_sks = [prof.skills[sk] for sk in pspec.skills if is_primary and prof.skills[sk].enabled]
            is_part = (is_sel and (pspec.name in prof.decomposed_plugins)) or (not is_sel and bool(active_child_sks))
            if p_it and is_sel:
                tier = self._item_sort_tier(p_it, is_partial=is_part)
            elif active_child_sks:
                tier = min(self._item_sort_tier(sk_it) for sk_it in active_child_sks)
            else:
                tier = 4
            r_rank = reg_ranks.get(pspec.origin_registry, 99)
            order[f"plugin:{pspec.full_id}"] = (tier, r_rank, pspec.marketplace.lower(), pspec.name.lower())
        for srv_name, m_entry in self.catalog.mcp.items():
            m_it = prof.mcp.get(srv_name)
            first_reg = next(iter(m_entry.variants.values())).origin_registry if m_entry.variants else ""
            act_reg = (
                m_entry.variants[m_it.variant].origin_registry
                if (m_it and m_it.enabled and m_it.variant and m_it.variant in m_entry.variants)
                else first_reg
            )
            order[f"mcp:{srv_name}"] = (
                self._item_sort_tier(m_it) if m_it else 4,
                reg_ranks.get(act_reg, 99),
                act_reg.lower(),
                srv_name.lower(),
            )
        for rname, r_entry in self.catalog.rules.items():
            r_it = prof.rules.get(rname)
            first_r_reg = next(iter(r_entry.variants.values())).origin_registry if r_entry.variants else ""
            act_r_reg = (
                r_entry.variants[r_it.variant].origin_registry
                if (r_it and r_it.enabled and r_it.variant and r_it.variant in r_entry.variants)
                else first_r_reg
            )
            order[f"rule:{rname}"] = (
                self._item_sort_tier(r_it) if r_it else 4,
                reg_ranks.get(act_r_reg, 99),
                act_r_reg.lower(),
                rname.lower(),
            )
        for sk_key, sk_spec in self.catalog.skills.items():
            if sk_spec.plugin is None:
                s_it = prof.skills.get(sk_key)
                order[f"standalone_skill:{sk_key}"] = (
                    self._item_sort_tier(s_it) if s_it else 4,
                    reg_ranks.get(sk_spec.origin_registry, 99),
                    (sk_spec.origin_registry or "").lower(),
                    sk_key.lower(),
                )
        self._frozen_order = order
        self._tree_cache_key = None

    def _dirty_draft_keys(self) -> set[tuple[str, str]]:
        d_files = self.dirty_files()
        if not d_files:
            return set()
        sig = tuple((p, self.drafts[p]) for p in d_files)
        if self._dirty_key_map_cache is not None and self._dirty_key_map_cache[0] == sig:
            return self._dirty_key_map_cache[1]
        changed_keys: set[tuple[str, str]] = set()
        for fp in d_files:
            try:
                b_doc = tomllib.loads(self.disk_texts.get(fp, "")) if self.disk_texts.get(fp, "").strip() else {}
            except tomllib.TOMLDecodeError:
                b_doc = {}
            try:
                a_doc = tomllib.loads(self.drafts[fp]) if self.drafts[fp].strip() else {}
            except tomllib.TOMLDecodeError:
                a_doc = {}
            for sec in SECTIONS:
                b_sec = b_doc.get(sec) if isinstance(b_doc.get(sec), dict) else {}
                a_sec = a_doc.get(sec) if isinstance(a_doc.get(sec), dict) else {}
                for k in set(b_sec) | set(a_sec):
                    if b_sec.get(k) != a_sec.get(k):
                        norm_k = k
                        if sec == "skills" and k not in self.catalog.skills:
                            sh = self.catalog.skills_by_short_name.get(k, ())
                            if len(sh) == 1:
                                norm_k = sh[0].key
                        changed_keys.add((sec, norm_k))
        self._dirty_key_map_cache = (sig, changed_keys)
        return changed_keys

    def _check_item_pending(
        self,
        section: str,
        key: str,
        variant: str | None,
        kind: str,
    ) -> tuple[bool, str]:
        if not self.dirty:
            return (False, "")
        cur_map: dict[str, ResolvedItem] = getattr(self.profile, section, {})
        disk_map: dict[str, ResolvedItem] = getattr(self.disk_profile, section, {})
        cur_it = cur_map.get(key)
        disk_it = disk_map.get(key)
        if cur_it is None or disk_it is None:
            return (False, "")

        if kind in ("mcp_variant", "rule_variant") and variant:
            was_on = bool(disk_it.enabled and disk_it.variant == variant)
            now_on = bool(cur_it.enabled and cur_it.variant == variant)
            if was_on != now_on:
                return (True, "● pending" if now_on else "-> off")
            return (False, "")

        if kind == "plugin" and variant:
            def_mp = self.catalog.plugins_by_name[key][0].marketplace
            was_on = bool(disk_it.enabled and (disk_it.variant or def_mp) == variant)
            now_on = bool(cur_it.enabled and (cur_it.variant or def_mp) == variant)
            if was_on != now_on:
                return (True, "● pending" if now_on else "-> off")
            was_part = was_on and (key in self.disk_profile.decomposed_plugins)
            now_part = now_on and (key in self.profile.decomposed_plugins)
            if was_part != now_part:
                return (True, "modified")
            if now_on and (section, key) in self._dirty_draft_keys():
                return (True, "● pending")
            return (False, "")

        if (cur_it.enabled, cur_it.variant) != (disk_it.enabled, disk_it.variant):
            if not cur_it.enabled and disk_it.enabled:
                return (True, "-> off")
            if (
                cur_it.enabled
                and disk_it.enabled
                and cur_it.variant != disk_it.variant
                and disk_it.variant
                and cur_it.variant
            ):
                return (True, f"@{disk_it.variant} -> @{cur_it.variant}")
            return (True, "● pending")

        if (section, key) in self._dirty_draft_keys():
            return (True, "● pending" if cur_it.enabled else "-> off")
        return (False, "")

    def pending_change_count(self) -> int:
        if not self.dirty or self.mode != "project":
            return 0
        vis_top = sum(1 for n in self.tree_nodes() if n.depth == 1 and n.is_pending)
        return max(len(self._dirty_draft_keys()), vis_top)

    def _disk_local_value(self, section: str, key: str) -> Any:
        raw = self.disk_texts.get(self.active_toml_path, "")
        if not raw.strip():
            return None
        try:
            doc = tomllib.loads(raw)
        except tomllib.TOMLDecodeError:
            return None
        tbl = doc.get(section)
        if not isinstance(tbl, dict):
            return None
        if key in tbl:
            return tbl[key]
        if section == "skills" and ":" in key:
            short_k = key.split(":", 1)[1]
            if short_k in tbl and len(self.catalog.skills_by_short_name.get(short_k, ())) == 1:
                return tbl[short_k]
        return None

    def _normalize_toggle_value(self, section: str, key: str, new_val: bool | str) -> bool | str | None:
        disk_val = self._disk_local_value(section, key)
        if disk_val == new_val:
            return new_val
        cur_txt = self._ensure_draft_loaded(self.active_toml_path)
        rem_updates: dict[tuple[str, str], bool | str | None] = {(section, key): None}
        if section == "skills" and ":" in key:
            short_k = key.split(":", 1)[1]
            if short_k in self._local_section_dict("skills"):
                rem_updates[("skills", short_k)] = None
        cand_none = patch_harnbay_toml_text(cur_txt, rem_updates)
        cand_val = patch_harnbay_toml_text(cur_txt, {(section, key): new_val})
        ov_none = dict(self.drafts)
        ov_none[self.active_toml_path] = cand_none
        ov_val = dict(self.drafts)
        ov_val[self.active_toml_path] = cand_val
        prof_none = resolve_profile(self.catalog, self.active_dir, enforce_policy=False, layer_overrides=ov_none)
        prof_val = resolve_profile(self.catalog, self.active_dir, enforce_policy=False, layer_overrides=ov_val)
        it_none: ResolvedItem = getattr(prof_none, section)[key]
        it_val: ResolvedItem = getattr(prof_val, section)[key]
        if (it_none.enabled, it_none.variant) == (it_val.enabled, it_val.variant):
            if section == "plugins" and (key in prof_none.decomposed_plugins) != (key in prof_val.decomposed_plugins):
                return new_val
            return None
        return new_val

    def _source_label(self, item: ResolvedItem, local_val: bool | str | None) -> str:
        if local_val is not None:
            return "● Here" if item.enabled else "off here"
        if not item.source_layer:
            return ""
        sp = item.source_layer.resolve()
        if sp == self.active_toml_path:
            if not item.enabled:
                return "off here"
            return "● Here · via plugin" if item.via_plugin else "● Here"
        if sp.parent == self.catalog.home_dir:
            base = "~"
        else:
            _, grp_name = self.layer_role_and_name(sp.parent)
            base = grp_name
        if not item.enabled:
            return f"off in {base}"
        return f"{base} · via plugin" if item.via_plugin else base

    # ── Unified Hierarchy Tree API ──
    def tree_nodes(self) -> list[TreeNode]:
        dirty_sig = tuple((p, self.drafts[p]) for p in self.dirty_files()) if self.mode == "project" else ()
        cache_k = (
            id(self.catalog),
            self.mode,
            self.active_dir,
            self.active_studio_registry if self.mode == "studio" else None,
            self.filter_idx,
            self.search_query,
            self.show_unpicked_plugins,
            self._tree_initialized,
            frozenset(self.expanded_ids),
            dirty_sig,
            id(self.profile) if self.mode == "project" else 0,
        )
        if self._tree_cache_key == cache_k:
            return self._tree_cache_nodes
        nodes, updated_exp = build_hierarchy_tree(
            self.catalog,
            self.store,
            mode=self.mode,
            expanded_ids=self.expanded_ids,
            default_expanded_Ready=self._tree_initialized,
            profile=self.profile if self.mode == "project" else None,
            local_sections=self._all_local_sections() if self.mode == "project" else None,
            source_label_fn=self._source_label if self.mode == "project" else None,
            pending_fn=self._check_item_pending if self.mode == "project" else None,
            frozen_order=self._frozen_order if self.mode == "project" else None,
            registry_filter=self.active_studio_registry if self.mode == "studio" else None,
            filter_name=self.current_filter,
            search_query=self.search_query,
            show_unpicked=self.show_unpicked_plugins,
            include_unpicked_groups=(self.mode == "studio"),
        )
        self.expanded_ids = updated_exp
        self._tree_initialized = True
        final_k = (
            id(self.catalog),
            self.mode,
            self.active_dir,
            self.active_studio_registry if self.mode == "studio" else None,
            self.filter_idx,
            self.search_query,
            self.show_unpicked_plugins,
            self._tree_initialized,
            frozenset(self.expanded_ids),
            dirty_sig,
            id(self.profile) if self.mode == "project" else 0,
        )
        self._tree_cache_key = final_k
        self._tree_cache_nodes = nodes
        return nodes

    def selected_tree_node(self) -> TreeNode | None:
        nodes = self.tree_nodes()
        if not nodes:
            return None
        self.tree_cursor = max(0, min(self.tree_cursor, len(nodes) - 1))
        return nodes[self.tree_cursor]

    def move_tree_cursor(self, delta: int) -> None:
        nodes = self.tree_nodes()
        if not nodes:
            self.tree_cursor = 0
            return
        new_idx = max(0, min(self.tree_cursor + delta, len(nodes) - 1))
        if new_idx != self.tree_cursor:
            self.tree_cursor = new_idx
            self.preview_scroll = 0

    def expand_collapse_tree_node(self, expand: bool | None) -> None:
        nodes = self.tree_nodes()
        if not nodes:
            return
        self.tree_cursor = max(0, min(self.tree_cursor, len(nodes) - 1))
        cur = nodes[self.tree_cursor]
        if expand is None:
            if cur.has_children:
                if cur.node_id in self.expanded_ids:
                    self.expanded_ids.remove(cur.node_id)
                else:
                    self.expanded_ids.add(cur.node_id)
            return
        if expand:
            if cur.has_children and not cur.expanded:
                self.expanded_ids.add(cur.node_id)
            elif cur.has_children and cur.expanded and self.tree_cursor + 1 < len(nodes):
                self.tree_cursor += 1
                self.preview_scroll = 0
        else:
            if cur.has_children and cur.expanded:
                self.expanded_ids.discard(cur.node_id)
            elif cur.parent_id:
                for idx, cand in enumerate(nodes):
                    if cand.node_id == cur.parent_id:
                        self.tree_cursor = idx
                        self.preview_scroll = 0
                        break

    def set_all_tree_expanded(self, expand_all: bool) -> None:
        if not expand_all:
            self.expanded_ids = {nid for nid in self.expanded_ids if nid.startswith(("root:", "mp:"))}
            self.status_message = "Collapsed plugin and variant subtrees."
            return
        # Walk twice to expand nested levels (roots -> marketplaces -> plugins/variants)
        for _ in range(3):
            for n in self.tree_nodes():
                if n.has_children:
                    self.expanded_ids.add(n.node_id)
        self.status_message = "Expanded entire hierarchy tree."

    def toggle_all_tree_expanded(self) -> bool:
        has_sub_expanded = any(not nid.startswith(("root:", "mp:")) for nid in self.expanded_ids)
        if has_sub_expanded:
            self.set_all_tree_expanded(False)
            return False
        self.set_all_tree_expanded(True)
        return True

    def jump_to_tree_root(self, idx_1based: int) -> None:
        target_ids = ("root:plugins", "root:mcp", "root:rules", "root:config" if self.mode == "studio" else "root:skills")
        if not (1 <= idx_1based <= len(target_ids)):
            return
        want = target_ids[idx_1based - 1]
        self.expanded_ids.add(want)
        nodes = self.tree_nodes()
        for idx, n in enumerate(nodes):
            if n.node_id == want:
                self.tree_cursor = idx
                self.preview_scroll = 0
                return

    def toggle_tree_node(self) -> None:
        node = self.selected_tree_node()
        if node is None:
            return
        if self.mode == "project" and node.kind in ("unpicked_plugin", "unpicked_skill", "unpicked_mcp"):
            if not node.variant or not node.key:
                return
            pl_name = node.key.split(":", 1)[0]
            mp_name = node.variant
            want_skill_key = node.key if node.kind == "unpicked_skill" else None
            reg, _ = self.studio_toggle_plugin_in_pick(node)
            if want_skill_key and want_skill_key in self.catalog.skills:
                self._apply_draft_patch({("skills", want_skill_key): True})
                target_nid = f"plugin_skill:{pl_name}@{mp_name}:{want_skill_key}"
                self.expanded_ids.add(f"plugin:{pl_name}@{mp_name}")
            else:
                provs = self.catalog.plugins_by_name.get(pl_name, ())
                pl_val: bool | str = f"@{mp_name}" if len(provs) > 1 else True
                self._apply_draft_patch({("plugins", pl_name): pl_val})
                target_nid = f"plugin:{pl_name}@{mp_name}"
            for idx, cand in enumerate(self.tree_nodes()):
                if cand.node_id == target_nid:
                    self.tree_cursor = idx
                    break
            self.status_message = (
                f"✓ Added {pl_name!r} to registry {reg.name!r} & enabled in draft (press [p] Apply)"
            )
            return
        if self.mode == "project" and node.kind == "external_plugin":
            self.status_message = (
                f"{node.title!r} lives in an external Git repository — inspect its Git URL in Preview to add as a marketplace."
            )
            return
        if self.mode == "studio" or node.section is None or node.key is None:
            self.expand_collapse_tree_node(None)
            return

        if node.kind in ("mcp_variant", "rule_variant") and node.variant:
            new_val: bool | str = False if node.enabled else f"@{node.variant}"
        elif node.kind == "plugin" and len(node.variants_available) > 1 and node.variant:
            new_val = False if node.enabled else f"@{node.variant}"
        else:
            v_opts = node.variants_available
            if v_opts:
                cur_item: ResolvedItem = getattr(self.profile, node.section)[node.key]
                if not cur_item.enabled or cur_item.variant not in v_opts:
                    new_val = f"@{v_opts[0]}"
                else:
                    pos = v_opts.index(cur_item.variant)
                    new_val = False if pos + 1 >= len(v_opts) else f"@{v_opts[pos + 1]}"
            else:
                cur_item = getattr(self.profile, node.section)[node.key]
                new_val = not cur_item.enabled

        eff_val = self._normalize_toggle_value(node.section, node.key, new_val)
        updates: dict[tuple[str, str], bool | str | None] = {(node.section, node.key): eff_val}
        if eff_val is None and node.section == "skills" and ":" in node.key:
            short_k = node.key.split(":", 1)[1]
            if short_k in self._local_section_dict("skills"):
                updates[("skills", short_k)] = None
        self._apply_draft_patch(updates)
        if eff_val is None:
            res_it: ResolvedItem = getattr(self.profile, node.section)[node.key]
            disp = f"@{res_it.variant} (inherited)" if (res_it.enabled and res_it.variant and res_it.variant != "default") else ("on (inherited)" if res_it.enabled else "off")
        else:
            disp = eff_val if isinstance(eff_val, str) else ("on" if eff_val else "off")
        self.status_message = (
            f"{node.section}.{node.key} -> {disp} ({short_home_path(self.active_toml_path, self.catalog.home_dir)})"
        )

    def reset_inherit_tree_node(self) -> None:
        node = self.selected_tree_node()
        if node is None or node.section is None or node.key is None:
            return
        updates: dict[tuple[str, str], bool | str | None] = {(node.section, node.key): None}
        if node.section == "skills" and ":" in node.key:
            short_name = node.key.split(":", 1)[1]
            if short_name in self._local_section_dict("skills"):
                updates[("skills", short_name)] = None
        self._apply_draft_patch(updates)
        self.status_message = f"{node.section}.{node.key} -> inherit"

    def pin_tree_node(self, enable: bool) -> None:
        node = self.selected_tree_node()
        if node is None or node.section is None or node.key is None:
            return
        if not enable:
            self._apply_draft_patch({(node.section, node.key): False})
            self.status_message = f"Pinned {node.section}.{node.key} = false"
            return
        if node.kind in ("mcp_variant", "rule_variant", "plugin") and node.variant and node.variants_available:
            val: bool | str = f"@{node.variant}"
        elif node.variants_available:
            val = f"@{node.variants_available[0]}"
        else:
            val = True
        self._apply_draft_patch({(node.section, node.key): val})
        self.status_message = f"Pinned {node.section}.{node.key} = {val if isinstance(val, str) else 'true'}"

    def move_tree_node_to(self, target_dirs: list[Path]) -> None:
        node = self.selected_tree_node()
        if node is None or node.section is None or node.key is None:
            raise ConfigError("Select a plugin, MCP, skill, or rule node to move between layers.")
        local_tbl = self._local_section_dict(node.section)
        has_loc = node.key in local_tbl or (
            node.section == "skills" and ":" in node.key and node.key.split(":", 1)[1] in local_tbl
        )
        if not has_loc:
            raise ConfigError(
                f"{node.section}.{node.key} is not set locally in {short_home_path(self.active_toml_path, self.catalog.home_dir)} "
                "(switch layer with '[' or toggle locally with Space first)."
            )
        for td in target_dirs:
            self._ensure_draft_loaded(td.resolve() / CONFIG_FILENAME)
        new_drafts = compute_move_drafts(
            self.catalog,
            self.active_dir,
            node.section,
            node.key,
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
        self.status_message = f"Moved {node.section}.{node.key} -> {dest_labels} (draft)"

    def tree_node_header_and_preview(
        self, node: TreeNode | None = None
    ) -> tuple[list[str], Path | None, int | None, bool, list[str]]:
        target = node or self.selected_tree_node()
        if target is None:
            return (["No items match the current filter."], None, None, False, [])

        home = self.catalog.home_dir
        src_p, prev_lines = resolve_tree_node_preview(self.catalog, self.store, target)
        is_editable = bool(target.edit_path is not None and (target.is_native or target.kind == "marketplace"))

        owner_badge = "✎ NATIVE (editable)" if target.is_native else "MARKETPLACE (read-only content)"
        if target.kind == "root":
            hdr = [target.preview_title or target.title]
            return (hdr, None, None, False, prev_lines)

        if self.mode == "studio" or target.section is None or target.key is None:
            hdr = [f"{target.preview_title or target.title}  [{owner_badge}]"]
            if target.origin_registry:
                ov_s = f" (overrides: {', '.join(target.overridden_registries)})" if target.overridden_registries else ""
                hdr.append(f"Registry: {target.origin_registry}{ov_s}")
            if target.tags:
                hdr.append("Tags: " + " ".join(f"#{t}" for t in target.tags))
            if target.section in ("skills", "plugins") or (
                target.kind == "plugin_mcp" and set(target.targets) != set(VALID_CLIENTS)
            ):
                hdr.append("Drivers: " + ", ".join(target.targets))
            if target.edit_path is not None:
                ln_s = f" (line {target.edit_line})" if target.edit_line and target.edit_line > 1 else ""
                hdr.append(f"Edit target: {short_home_path(target.edit_path, home)}{ln_s}")
            elif src_p is not None:
                hdr.append(f"Source (read-only): {short_home_path(src_p, home)}")
            return (hdr, target.edit_path, target.edit_line, is_editable, prev_lines)

        # Project mode item header
        item: ResolvedItem = getattr(self.profile, target.section)[target.key]
        is_var_child = target.kind in ("mcp_variant", "rule_variant") and bool(target.variant)
        loc_tbl = self._local_section_dict(target.section)
        loc_v = loc_tbl.get(target.key)

        if is_var_child and target.variant:
            is_this_on = bool(item.enabled and item.variant == target.variant)
            if is_this_on:
                eff = "ON"
            elif item.enabled and item.variant and item.variant != "default":
                eff = f"OFF · active: @{item.variant}"
            else:
                eff = "OFF"
            title_key = f"{target.section}.{target.key}@{target.variant}"
            if loc_v == f"@{target.variant}":
                loc = repr(loc_v)
            elif loc_v is not None:
                loc = f"not selected (layer sets {loc_v!r})"
            else:
                loc = "inherit"
            shown_tags = target.tags
        else:
            shown_var = target.variant if target.kind == "plugin" else item.variant
            var_s = f" (@{shown_var})" if shown_var and shown_var != "default" else ""
            if target.partial_summary:
                eff = f"PARTIAL {target.partial_summary}{var_s}"
            else:
                eff = ("ON" if item.enabled else "OFF") + var_s
            title_key = f"{target.section}.{target.key}"
            loc = "inherit" if loc_v is None else repr(loc_v)
            shown_tags = item.tags or target.tags

        pend_badge = "  [★ UNAPPLIED — press p to Apply]" if target.is_pending else ""
        hdr = [
            f"{title_key}  [{eff}]  ({'✎ native' if target.is_native else 'marketplace'}){pend_badge}",
            f"In {self.layer_display_title(self.active_dir)}: {loc}",
        ]
        meta_bits: list[str] = []
        if target.origin_registry:
            meta_bits.append(f"registry: {target.origin_registry}")
        if target.variants_available:
            meta_bits.append("variants: " + "/".join(f"@{v}" for v in target.variants_available))
        if shown_tags:
            meta_bits.append("tags: " + " ".join(f"#{t}" for t in shown_tags))
        if item.via_plugin and (not is_var_child or (item.enabled and item.variant == target.variant)):
            meta_bits.append(f"via: {item.via_plugin}")
        if (target.section in ("skills", "plugins") or target.kind == "plugin_mcp") and set(target.targets) != set(VALID_CLIENTS):
            meta_bits.append("drivers: " + ",".join(target.targets))
        if meta_bits:
            hdr.append(" · ".join(meta_bits))
        if not item.steps:
            hdr.append("Origin: disabled by default")
        else:
            trail = " -> ".join(
                f"{short_home_path(st.layer_path, home)}={st.value!r}" for st in item.steps
            )
            if is_var_child and item.enabled and item.variant and item.variant != target.variant:
                hdr.append(f"Active (@{item.variant}): {trail}")
            else:
                hdr.append(f"Origin: {trail}")
        if target.edit_path is not None:
            hdr.append(f"Source: {short_home_path(target.edit_path, home)}")
        elif src_p is not None:
            hdr.append(f"Source (read-only): {short_home_path(src_p, home)}")
        return (hdr, target.edit_path, target.edit_line, bool(target.is_native and target.edit_path is not None), prev_lines)

    # ── Registry Studio Headless Operations ──
    def studio_check_editable(self, node: TreeNode | None = None) -> tuple[Path, int]:
        target = node or self.selected_tree_node()
        if target is None:
            raise ConfigError("No item selected.")
        if target.kind == "marketplace" and target.edit_path is not None:
            return (target.edit_path, target.edit_line or 1)
        if not target.is_native or target.edit_path is None:
            raise OwnershipConflictError(
                "🔒 Marketplace plugins and skills are read-only in harnbay — edit them in their marketplace repo, or press [t] to set #tags."
            )
        return (target.edit_path, target.edit_line or 1)

    def studio_create_rule(
        self,
        rule_name: str,
        *,
        reg_name: str | None = None,
        variant: str | None = None,
        tags: list[str] | None = None,
        body: str | None = None,
    ) -> Path:
        eff_reg = reg_name or self.active_studio_registry
        md_path, reg = create_native_rule(
            self.catalog, reg_name=eff_reg, rule_name=rule_name, variant=variant, tags=tags, body=body
        )
        self.reload_from_disk(reload_catalog=True, keep_drafts=True)
        self.studio_needs_rebuild = True
        v_s = f"@{variant}" if variant else ""
        self.status_message = f"✓ Created rules.{rule_name}{v_s} in registry {reg.name!r}"
        return md_path

    def studio_register_mcp(
        self,
        name: str,
        *,
        reg_name: str | None = None,
        variant: str | None = None,
        url: str | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        env_keys: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> Path:
        eff_reg = self.catalog.default_write_registry(reg_name or self.active_studio_registry)
        spec: dict[str, Any] = {}
        if url:
            spec["url"] = url
        elif command:
            spec["command"] = command
            if args:
                spec["args"] = list(args)
        else:
            raise ConfigError("Specify either a URL (https://...) or a command.")
        if env_keys:
            spec["env"] = list(env_keys)
        if tags:
            spec["tags"] = [t.lstrip("#") for t in tags if t.lstrip("#")]
        cur_txt = eff_reg.catalog_path.read_text(encoding="utf-8") if eff_reg.catalog_path.is_file() else ""
        new_txt = append_catalog_mcp_text(cur_txt, name=name, spec=spec, variant=variant)
        load_catalog(self.catalog.catalog_path, home_dir=self.catalog.home_dir, file_overrides={eff_reg.catalog_path.resolve(): new_txt})
        eff_reg.catalog_path.write_text(new_txt, encoding="utf-8")
        self.reload_from_disk(reload_catalog=True, keep_drafts=True)
        self.studio_needs_rebuild = True
        v_s = f"@{variant}" if variant else ""
        self.status_message = f"✓ Registered mcp.{name}{v_s} in registry {eff_reg.name!r}"
        return eff_reg.catalog_path

    def studio_set_tags(
        self,
        tags: list[str],
        *,
        reg_name: str | None = None,
        node: TreeNode | None = None,
    ) -> RegistrySpec:
        target = node or self.selected_tree_node()
        if target is None or target.section is None or target.key is None:
            raise ConfigError("Select a rule, MCP, plugin, or skill to edit #tags.")
        v_arg = target.variant if target.kind in ("mcp_variant", "rule_variant") else None
        reg = set_item_tags_in_registry(
            self.catalog,
            reg_name=reg_name or self.active_studio_registry,
            section=target.section,
            key=target.key,
            tags=tags,
            variant=v_arg,
        )
        self.reload_from_disk(reload_catalog=True, keep_drafts=True)
        self.studio_needs_rebuild = True
        self.status_message = f"✓ Updated #tags for {target.section}.{target.key} in {reg.name!r}"
        return reg

    def studio_update_marketplace_pick(
        self,
        mp_name: str,
        pick_specs: list[str],
        *,
        reg_name: str | None = None,
    ) -> tuple[RegistrySpec, tuple[str, ...]]:
        toml_dirs = discover_existing_toml_dirs(self.catalog, self.catalog.home_dir)
        reg, updated_pick = update_marketplace_pick_in_registry(
            self.catalog,
            mp_name=mp_name,
            pick_specs=pick_specs,
            reg_name=reg_name,
            toml_dirs=toml_dirs,
        )
        self.reload_from_disk(reload_catalog=True, keep_drafts=True)
        self.studio_needs_rebuild = True
        disp_p = ", ".join(updated_pick) if updated_pick else "ALL local plugins"
        self.status_message = f"✓ Registry {reg.name!r} plugins for {mp_name!r} -> {disp_p} (press [p] Apply to sync Store)"
        return reg, updated_pick

    def studio_toggle_plugin_in_pick(self, node: TreeNode | None = None) -> tuple[RegistrySpec, tuple[str, ...]]:
        target = node or self.selected_tree_node()
        if target is None:
            raise ConfigError("Select a marketplace or plugin to add/remove in registry.")
        if target.kind == "external_plugin":
            raise ConfigError(
                f"{target.title!r} is an external third-party Git URL, not a local plugin inside {target.variant!r}."
            )
        if target.kind in ("unpicked_plugin", "unpicked_skill", "unpicked_mcp") and target.variant and target.key:
            pl_name = target.key.split(":", 1)[0]
            mp_name = target.variant
            reg, updated_pick = self.studio_update_marketplace_pick(mp_name, [f"+{pl_name}"])
            new_pl_nid = f"plugin:{pl_name}@{mp_name}"
            if self.mode == "project":
                reg_ranks = {r.name: idx for idx, r in enumerate(self.catalog.registries)}
                self._frozen_order.setdefault(
                    new_pl_nid,
                    (50, reg_ranks.get(reg.name, 99), mp_name.lower(), pl_name.lower()),
                )
                self._tree_cache_key = None
            want_nid = (
                f"plugin_skill:{pl_name}@{mp_name}:{target.key}"
                if target.kind == "unpicked_skill"
                else new_pl_nid
            )
            if target.kind == "unpicked_skill":
                self.expanded_ids.add(new_pl_nid)
            for idx, cand in enumerate(self.tree_nodes()):
                if cand.node_id in (want_nid, new_pl_nid):
                    self.tree_cursor = idx
                    if cand.node_id == want_nid:
                        break
            self.status_message = f"✓ Added {pl_name!r} to registry {reg.name!r} (press [p] Apply to sync Store)"
            return reg, updated_pick
        if target.kind in ("plugin", "plugin_skill", "plugin_mcp") and target.key:
            pl_name = target.key.split(":", 1)[0] if target.kind != "plugin" else target.key
            mp_name = target.variant or (
                self.catalog.skills[target.key].marketplace if target.kind == "plugin_skill" and target.key in self.catalog.skills else None
            )
            if not mp_name or mp_name not in self.catalog.marketplaces:
                raise ConfigError("Could not determine parent marketplace for selected node.")
            # Guard against removing a plugin that is currently enabled in an unsaved TUI draft!
            if self.profile.plugins.get(pl_name) and self.profile.plugins[pl_name].enabled:
                raise OwnershipConflictError(
                    f"Cannot remove {pl_name!r} from registry while it is enabled in active profile; disable it first."
                )
            if any(
                sk.startswith(f"{pl_name}:") and sk_it.enabled
                for sk, sk_it in self.profile.skills.items()
            ):
                raise OwnershipConflictError(
                    f"Cannot remove {pl_name!r} from registry while one of its skills is enabled; disable it first."
                )
            reg, updated_pick = self.studio_update_marketplace_pick(mp_name, [f"-{pl_name}"])
            self.status_message = f"✓ Removed {pl_name!r} from registry {reg.name!r} (still available in {mp_name})"
            return reg, updated_pick
        raise ConfigError("Select a plugin (or marketplace in Studio) to add/remove in your registry.")

    def studio_set_targets(
        self,
        targets: list[str],
        *,
        reg_name: str | None = None,
        node: TreeNode | None = None,
    ) -> tuple[RegistrySpec, tuple[str, ...]]:
        target = node or self.selected_tree_node()
        if target is None or target.section not in ("skills", "plugins") or not target.key:
            raise ConfigError("Select a skill or plugin node to configure supported client drivers.")
        reg, clean_t = set_item_targets_in_registry(
            self.catalog,
            reg_name=reg_name or self.active_studio_registry,
            section=target.section,
            key=target.key,
            targets=targets,
        )
        self.reload_from_disk(reload_catalog=True, keep_drafts=True)
        self.studio_needs_rebuild = True
        self.status_message = (
            f"✓ Set drivers for {target.section}.{target.key} -> {', '.join(clean_t)} (registry={reg.name})"
        )
        return reg, clean_t

    def studio_move_to_registry(self, dst_reg_name: str, *, node: TreeNode | None = None) -> dict[str, Any]:
        target = node or self.selected_tree_node()
        if target is None or target.section not in ("rules", "mcp") or not target.key or not target.is_native:
            raise ConfigError("Only native registry rules and MCP definitions can be moved between registries.")
        v_arg = target.variant if target.kind in ("mcp_variant", "rule_variant") else None
        res = move_native_item_between_registries(
            self.catalog, section=target.section, key=target.key, dst_reg_name=dst_reg_name, variant=v_arg
        )
        self.reload_from_disk(reload_catalog=True, keep_drafts=True)
        self.studio_needs_rebuild = True
        warn_s = f" (note: {res['warnings'][0]})" if res["warnings"] else ""
        self.status_message = f"✓ Moved {res['item']}: {res['from_registry']} -> {res['to_registry']}{warn_s}"
        return res

    def studio_delete_item(self, *, clean_project_refs: bool = False, node: TreeNode | None = None) -> dict[str, Any]:
        target = node or self.selected_tree_node()
        if target is None or target.section not in ("rules", "mcp") or not target.key or not target.is_native:
            raise ConfigError("Only native registry rules and MCP definitions can be deleted from a registry.")
        v_arg = target.variant if target.kind in ("mcp_variant", "rule_variant") else None
        toml_dirs = discover_existing_toml_dirs(self.catalog, self.catalog.home_dir)
        res = delete_native_item_from_registry(
            self.catalog,
            toml_dirs=toml_dirs,
            section=target.section,
            key=target.key,
            variant=v_arg,
            clean_project_refs=clean_project_refs,
        )
        if res["project_patches"]:
            commit_toml_edits(self.history, self.catalog.home_dir, res["project_patches"], action="registry-rm-refs")
        self.reload_from_disk(reload_catalog=True, keep_drafts=False)
        self.studio_needs_rebuild = True
        self.status_message = f"✓ Deleted {target.section}.{target.key} from registry {res['registry']!r}"
        return res

    def studio_rebuild_and_sync(self, *, force: bool = False) -> dict[str, Any]:
        self.reload_from_disk(reload_catalog=True, keep_drafts=True)
        summary = sync_store_and_global(
            self.catalog, self.clients, self.store, self.history, force=force, action="studio-build"
        )
        updated_projs = 0
        for proj in self.all_projects():
            if proj == self.catalog.home_dir:
                continue
            _, _, plan, _ = self._plan_project_with_overrides(proj, force=force)
            if plan.has_changes:
                self.history.commit(plan, action="studio-up")
                updated_projs += 1
        self.studio_needs_rebuild = False
        self.status_message = f"✓ Rebuilt Store & synchronized clients ({updated_projs} project(s) updated)"
        return {**summary, "projects_updated": updated_projs}

    # ── Legacy flat-section methods preserved for 100% test & programmatic compatibility ──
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
        self.tree_cursor = 0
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
        if target_row.section in ("skills", "plugins") and set(item.targets) != set(VALID_CLIENTS):
            meta_bits.append("drivers: " + ",".join(item.targets))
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
            lines.append("Current layer is global root `~`. Press [p] to rebuild Store & global client configs.")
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
        if self.mode == "studio":
            res = self.studio_rebuild_and_sync(force=force)
            return res.get("history_id")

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

        need_global_build = (
            (self.active_dir == self.catalog.home_dir)
            or ((self.catalog.home_dir / CONFIG_FILENAME) in d_files)
            or self.studio_needs_rebuild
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
            self.studio_needs_rebuild = False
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


def _compact_source_label(label: str) -> str:
    s = label.replace(" · via plugin", "").replace(" · plugin", "").strip()
    if s == "Global (~)":
        return "~"
    if s.startswith("Off (") and s.endswith(")"):
        return "Off"
    for prefix in ("Group (", "Project ("):
        if s.startswith(prefix) and s.endswith(")"):
            return s[len(prefix) : -1]
    return s


@dataclass
class _UiPalette:
    normal: int = 0
    active_name: int = 0
    on: int = 0
    partial: int = 0
    title: int = 0
    variant: int = 0
    pending: int = 0
    studio_rev: int = 0
    err: int = 0
    native: int = 0
    meta_key: int = 0
    tag: int = 0
    muted: int = 0
    mp_colors: tuple[int, ...] = (0,)
    mp_index_map: dict[str, int] | None = None
    tag_colors: tuple[int, ...] = (0,)
    tag_index_map: dict[str, int] | None = None

    def mp_attr(self, mp_name: str, *, active: bool = True) -> int:
        if not self.mp_colors or self.mp_colors == (0,):
            return self.normal
        idx_map = self.mp_index_map or {}
        if mp_name in idx_map:
            base = self.mp_colors[idx_map[mp_name] % len(self.mp_colors)]
        else:
            h = zlib.crc32(mp_name.encode("utf-8"))
            base = self.mp_colors[h % len(self.mp_colors)]
        return (base | curses.A_BOLD) if active else base

    def tag_attr(self, tag_name: str) -> int:
        if not self.tag_colors or self.tag_colors == (0,):
            return self.tag
        idx_map = self.tag_index_map or {}
        if tag_name in idx_map:
            return self.tag_colors[idx_map[tag_name] % len(self.tag_colors)]
        h = zlib.crc32(tag_name.encode("utf-8"))
        return self.tag_colors[h % len(self.tag_colors)]


def _collect_known_tags(catalog: Catalog, nodes: list[TreeNode] | tuple[TreeNode, ...] = ()) -> set[str]:
    tags: set[str] = set()
    for pspec in catalog.plugins_by_id.values():
        tags.update(pspec.tags)
    for sk in catalog.skills.values():
        tags.update(sk.tags)
    for mp in catalog.marketplaces.values():
        tags.update(mp.tags)
    for rn in catalog.runners.values():
        tags.update(rn.tags)
    for m_ent in catalog.mcp.values():
        for vs in m_ent.variants.values():
            tags.update(vs.tags)
    for r_ent in catalog.rules.values():
        for vs in r_ent.variants.values():
            tags.update(vs.tags)
    for nd in nodes:
        tags.update(nd.tags)
    return tags


def _init_ui_palette(
    has_colors: bool,
    marketplace_names: tuple[str, ...],
    tag_names: tuple[str, ...] = (),
) -> _UiPalette:
    mp_idx = {name: i for i, name in enumerate(sorted(set(marketplace_names)))}
    tag_idx = {name: i for i, name in enumerate(sorted(set(tag_names)))}
    if not has_colors:
        return _UiPalette(
            normal=0,
            active_name=curses.A_BOLD,
            on=curses.A_BOLD,
            partial=curses.A_BOLD,
            title=curses.A_BOLD,
            variant=curses.A_BOLD,
            pending=curses.A_BOLD,
            studio_rev=curses.A_REVERSE | curses.A_BOLD,
            err=curses.A_STANDOUT,
            native=curses.A_BOLD,
            meta_key=curses.A_BOLD,
            tag=0,
            muted=curses.A_DIM,
            mp_colors=(0,),
            mp_index_map=mp_idx,
            tag_colors=(0,),
            tag_index_map=tag_idx,
        )

    curses.init_pair(1, curses.COLOR_GREEN, -1)
    curses.init_pair(2, curses.COLOR_CYAN, -1)
    curses.init_pair(3, curses.COLOR_YELLOW, -1)
    curses.init_pair(4, curses.COLOR_RED, -1)
    curses.init_pair(5, curses.COLOR_MAGENTA, -1)
    curses.init_pair(6, curses.COLOR_BLUE, -1)

    c_on = curses.color_pair(1) | curses.A_BOLD
    c_cyan = curses.color_pair(2)
    c_title = c_cyan | curses.A_BOLD
    c_pending = curses.color_pair(3) | curses.A_BOLD
    c_studio = c_pending | curses.A_REVERSE
    c_err = curses.color_pair(4) | curses.A_BOLD
    c_native = curses.color_pair(5) | curses.A_BOLD
    c_meta = curses.color_pair(6) | curses.A_BOLD
    c_tag = curses.color_pair(5)
    c_muted = curses.A_DIM
    c_act_name = curses.A_BOLD
    mp_cols: list[int] = [
        curses.color_pair(5),
        curses.color_pair(6),
        curses.color_pair(2),
    ]
    tag_cols: list[int] = [
        curses.color_pair(5),
        curses.color_pair(2),
        curses.color_pair(6),
        curses.color_pair(5) | curses.A_BOLD,
        curses.color_pair(2) | curses.A_BOLD,
        curses.color_pair(6) | curses.A_BOLD,
    ]

    if getattr(curses, "COLORS", 8) >= 256:
        with suppress(curses.error):
            curses.init_pair(10, 245, -1)  # crisp slate gray
            curses.init_pair(11, 255, -1)  # bright white for active item titles
            curses.init_pair(12, 110, -1)  # soft sky-steel blue for metadata/JSON/TOML keys
            curses.init_pair(13, 183, -1)  # soft orchid/lavender for #tags
            c_muted = curses.color_pair(10)
            c_act_name = curses.color_pair(11) | curses.A_BOLD
            c_meta = curses.color_pair(12)
            c_tag = curses.color_pair(13)

            # 6 distinct non-yellow, non-green marketplace badge colors (zero collision with Pending Yellow / Active Green)
            ext_mp_xterm = (141, 75, 175, 80, 173, 147)
            ext_pairs: list[int] = []
            for offset, xcol in enumerate(ext_mp_xterm):
                pnum = 20 + offset
                curses.init_pair(pnum, xcol, -1)
                ext_pairs.append(curses.color_pair(pnum))
            if ext_pairs:
                mp_cols = ext_pairs

            # 12 distinct readable xterm-256 tag badge colors (no collision with Active Green / Pending Yellow / Red / Muted Gray)
            ext_tag_xterm = (183, 81, 215, 114, 211, 75, 179, 147, 117, 216, 150, 219)
            ext_tag_pairs: list[int] = []
            for offset, xcol in enumerate(ext_tag_xterm):
                pnum = 30 + offset
                curses.init_pair(pnum, xcol, -1)
                ext_tag_pairs.append(curses.color_pair(pnum))
            if ext_tag_pairs:
                tag_cols = ext_tag_pairs

    return _UiPalette(
        normal=0,
        active_name=c_act_name,
        on=c_on,
        partial=c_title,
        title=c_title,
        variant=c_cyan,
        pending=c_pending,
        studio_rev=c_studio,
        err=c_err,
        native=c_native,
        meta_key=c_meta,
        tag=c_tag,
        muted=c_muted,
        mp_colors=tuple(mp_cols),
        mp_index_map=mp_idx,
        tag_colors=tuple(tag_cols),
        tag_index_map=tag_idx,
    )


def _segs_width(segs: list[tuple[str, int]]) -> int:
    return sum(disp_cols(t) for t, _ in segs)


def _fit_segments_to_width(
    segs: list[tuple[str, int]],
    width: int,
    *,
    pad: bool = True,
    pad_attr: int = 0,
) -> list[tuple[str, int]]:
    if width <= 0:
        return []
    total = _segs_width(segs)
    if total <= width:
        out = [(t, a) for t, a in segs if t]
        if pad and total < width:
            out.append((" " * (width - total), pad_attr))
        return out

    # Clip cleanly to `width` columns with trailing `…`
    if width == 1:
        first_attr = segs[0][1] if segs else pad_attr
        return [("…", first_attr)]
    limit = width - 1
    out = []
    used = 0
    last_attr = pad_attr
    for txt, attr in segs:
        if not txt:
            continue
        clean = _sanitize_printable(txt)
        last_attr = attr
        sw = disp_cols(clean)
        if used + sw <= limit:
            out.append((clean, attr))
            used += sw
            continue
        buf: list[str] = []
        for ch in clean:
            cw = char_cols(ch)
            if used + cw > limit:
                break
            buf.append(ch)
            used += cw
        if buf:
            out.append(("".join(buf), attr))
        break
    out.append(("…", last_attr))
    used += 1
    if pad and used < width:
        out.append((" " * (width - used), pad_attr))
    return out


def _draw_segments(win: Any, y: int, x: int, segs: list[tuple[str, int]], max_w: int, *, pad: bool = True, pad_attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x < 0 or x >= w or max_w <= 0:
        return
    budget = min(max_w, w - x - (1 if y == h - 1 else 0))
    if budget <= 0:
        return
    fitted = _fit_segments_to_width(segs, budget, pad=pad, pad_attr=pad_attr)
    cx = x
    for txt, attr in fitted:
        if not txt:
            continue
        with suppress(curses.error):
            win.addstr(y, cx, txt, attr)
        cx += disp_cols(txt)


def _right_provenance_attr(right: str, is_pending: bool, pal: _UiPalette) -> int:
    if is_pending:
        return pal.pending
    if right.startswith("● Here"):
        return pal.on
    if right in ("~", "not in registry", "external") or right.startswith("off"):
        return pal.muted
    return pal.variant


_DRIVERS_SUB_RE = re.compile(r"\s*\[drivers:[^\]]+\]")


def _build_tree_row_segments(
    node: TreeNode,
    mode: str,
    width: int,
    pal: _UiPalette | None = None,
    *,
    show_tags: bool = True,
) -> list[tuple[str, int]]:
    p = pal or _UiPalette()
    if node.kind == "root":
        exp_c = "▼" if node.expanded else "▶"
        if mode == "project" and node.is_pending and not node.expanded:
            return _fit_segments_to_width(
                [(f"*{exp_c} {node.title} {node.subtitle}  ★ unapplied".rstrip(), p.pending)],
                width,
                pad=False,
            )
        segs: list[tuple[str, int]] = []
        segs.append(("*" if (mode == "project" and node.is_pending) else " ", p.pending if node.is_pending else p.normal))
        segs.append((f"{exp_c} {node.title}", p.pending if mode == "studio" else p.title))
        if node.subtitle:
            sub_attr = p.muted if node.subtitle.startswith("(0 ") else (p.on if mode == "project" else p.muted)
            segs.append((f" {node.subtitle}", sub_attr))
        return _fit_segments_to_width(segs, width, pad=False)

    indent = "  " * node.depth
    branch_c = ("▼ " if node.expanded else "▶ ") if node.has_children else "• "

    left_segs: list[tuple[str, int]] = []
    right_txt = ""
    right_attr = p.muted
    mp_badge = ""
    mp_attr = p.muted
    sub_txt = f" {node.subtitle}" if node.subtitle else ""
    sub_attr = p.variant
    drv_badge = ""
    drv_attr = p.meta_key
    if node.section in ("plugins", "skills", "mcp") and set(node.targets) != set(VALID_CLIENTS):
        drv_badge = f" [drivers:{','.join(node.targets)}]"
        sub_txt = _DRIVERS_SUB_RE.sub("", sub_txt)
        if sub_txt and not sub_txt.strip():
            sub_txt = ""

    if mode == "project":
        if node.kind == "marketplace":
            left_segs = [
                (f"{indent}{branch_c}", p.muted),
                (f"◈ {node.title}", p.mp_attr(node.title, active=True)),
                (f" {node.subtitle}" if node.subtitle else "", p.muted),
            ]
            right_txt = f"{{reg:{node.origin_registry}}}" if node.origin_registry else ""
            right_attr = p.meta_key
            sub_txt = ""
        elif node.kind in ("unpicked_plugin", "unpicked_skill", "unpicked_mcp"):
            left_segs = [
                (f" {indent}{branch_c}◌ ", p.muted),
                (node.title, p.muted),
            ]
            if node.kind == "unpicked_plugin" and node.variant:
                mp_badge = f" @{node.variant}"
                mp_attr = p.mp_attr(node.variant, active=False)
                right_txt = "not in registry"
                right_attr = p.muted
                sub_txt = ""
            else:
                sub_attr = p.muted
        elif node.kind == "external_plugin":
            left_segs = [
                (f" {indent}{branch_c}↗ ", p.muted),
                (node.title, p.muted),
            ]
            sub_attr = p.muted
        else:
            is_pend = node.is_pending
            pin_s = "*" if is_pend else " "
            if node.partial_summary:
                st_b = f"◐ {node.partial_summary}"
                st_attr = p.pending if is_pend else p.partial
            elif node.enabled:
                st_b = "●"
                st_attr = p.pending if is_pend else p.on
            else:
                st_b = "○"
                st_attr = p.pending if is_pend else p.muted

            is_act = bool(node.enabled or node.partial_summary)
            name_attr = p.pending if is_pend else (p.active_name if is_act else p.normal)
            left_segs = [
                (pin_s, p.pending if is_pend else p.normal),
                (f"{indent}{branch_c}", p.pending if is_pend else p.muted),
                (f"{st_b} ", st_attr),
                (node.title, name_attr),
            ]
            if node.kind == "plugin" and node.variant:
                mp_badge = f" @{node.variant}"
                mp_attr = p.mp_attr(node.variant, active=is_act)
            if is_pend:
                sub_attr = p.pending
                drv_attr = p.pending

            if is_pend:
                if node.pending_label == "-> off":
                    right_txt = "-> off"
                elif node.pending_label.startswith("@"):
                    right_txt = node.pending_label
                else:
                    base_r = node.source_label.replace(" · via plugin", "").strip()
                    right_txt = f"{base_r} *" if base_r else "pending *"
            elif (
                node.kind in ("plugin_skill", "plugin_mcp")
                and node.local_value is None
                and node.source_label.endswith((" · via plugin", " · plugin"))
            ):
                right_txt = ""
            else:
                right_txt = node.source_label.replace(" · via plugin", "")
            right_attr = _right_provenance_attr(right_txt, is_pend, p)
    else:
        # Registry Studio mode
        if node.kind == "marketplace":
            left_segs = [
                (f" {indent}{branch_c}", p.muted),
                (f"◈ {node.title}", p.mp_attr(node.title, active=True)),
            ]
            sub_attr = p.muted
        elif node.kind in ("unpicked_plugin", "unpicked_skill", "unpicked_mcp"):
            left_segs = [
                (f" {indent}{branch_c}◌ ", p.muted),
                (node.title, p.muted),
            ]
            sub_attr = p.muted
        elif node.kind == "external_plugin":
            left_segs = [
                (f" {indent}{branch_c}↗ ", p.muted),
                (node.title, p.muted),
            ]
            sub_attr = p.muted
        elif node.is_native:
            left_segs = [
                (f" {indent}{branch_c}", p.muted),
                ("✎ ", p.native),
                (node.title, p.active_name),
            ]
            sub_attr = p.variant if sub_txt.strip().startswith("(@") else p.muted
        else:
            left_segs = [
                (f" {indent}{branch_c}", p.muted),
                (node.title, p.normal),
            ]
            sub_attr = p.muted

        right_txt = f"{{reg:{node.origin_registry}}}" if node.origin_registry else ""
        right_attr = p.meta_key if node.is_native else p.muted

    tag_items: list[tuple[str, int]] = (
        [(f" #{t}", p.tag_attr(t)) for t in node.tags]
        if (show_tags and node.tags)
        else []
    )

    # Responsive fitting: preserve title + driver badge + right provenance first; compact drivers/tags/marketplace when narrow
    base_left_w = _segs_width(left_segs)
    mp_w = disp_cols(mp_badge)
    sub_w = disp_cols(sub_txt)
    drv_w = disp_cols(drv_badge)
    tags_w = sum(disp_cols(t) for t, _ in tag_items)
    right_budget = (2 + disp_cols(right_txt)) if right_txt else 0

    if right_txt and (base_left_w + mp_w + sub_w + drv_w + tags_w + right_budget > width):
        right_txt = _compact_source_label(right_txt)
        right_budget = (2 + disp_cols(right_txt)) if right_txt else 0

    if drv_badge and (base_left_w + mp_w + sub_w + drv_w + tags_w + right_budget > width):
        drv_badge = drv_badge.replace("[drivers:", "[")
        drv_w = disp_cols(drv_badge)

    if mp_badge and (base_left_w + mp_w + sub_w + drv_w + right_budget > width):
        avail_mp = width - (base_left_w + sub_w + drv_w + right_budget)
        if avail_mp >= 8:
            mp_badge = _fit(mp_badge, avail_mp)
        elif len(node.variants_available) > 1:
            mp_badge = _fit(mp_badge, max(5, avail_mp))
        else:
            mp_badge = ""
        mp_w = disp_cols(mp_badge)

    if mp_badge:
        left_segs.append((mp_badge, mp_attr))
    if sub_txt:
        left_segs.append((sub_txt, sub_attr))
    if drv_badge:
        left_segs.append((drv_badge, drv_attr))

    if tag_items:
        tags_budget = width - (_segs_width(left_segs) + right_budget)
        used_tags_w = 0
        shown_tags = 0
        for t_txt, t_attr in tag_items:
            tw = disp_cols(t_txt)
            if used_tags_w + tw <= tags_budget:
                left_segs.append((t_txt, t_attr))
                used_tags_w += tw
                shown_tags += 1
            else:
                break
        hidden_tags = len(tag_items) - shown_tags
        if hidden_tags > 0:
            more_s = f" +{hidden_tags}" if shown_tags > 0 else f" #+{hidden_tags}"
            if used_tags_w + disp_cols(more_s) <= tags_budget:
                left_segs.append((more_s, p.muted))

    if not right_txt or width < 28:
        return _fit_segments_to_width(left_segs, width, pad=False)
    rw = disp_cols(right_txt)
    r_col = max(14, width - rw)
    if r_col <= 14 and rw > width - 15:
        return _fit_segments_to_width(left_segs, width, pad=False)

    padded_left = _fit_segments_to_width(left_segs, r_col - 1, pad=True, pad_attr=p.normal)
    fitted_right = _fit_segments_to_width([(right_txt, right_attr)], width - r_col, pad=False)
    return [*padded_left, (" ", p.normal), *fitted_right]


def _format_tree_left_line(node: TreeNode, mode: str, width: int, *, show_tags: bool = True) -> str:
    return "".join(txt for txt, _ in _build_tree_row_segments(node, mode, width, show_tags=show_tags)).rstrip()


_INLINE_TOKEN_RE = re.compile(
    r"(\[★ UNAPPLIED — press [pP] to Apply\]"
    r"|\[ON(?:\s+\(@[A-Za-z0-9_.-]+\))?\]"
    r"|\[PARTIAL[^\]]*\]"
    r"|\[OFF[^\]]*\]"
    r"|\(✎ native\)|\[✎ NATIVE \(editable\)\]"
    r"|\(marketplace\)|\[MARKETPLACE \(read-only content\)\]"
    r"|@[A-Za-z0-9_.-]+"
    r"|#[A-Za-z0-9_.-]+"
    r"|=(?:True|true)\b"
    r"|=(?:False|false)\b"
    r"|'@[A-Za-z0-9_.-]+'"
    r"|~\/[^\s'\"`)=]+"
    r"|`[^`]+`)"
)
_KV_LINE_RE = re.compile(
    r"^(\s*(?:In (?:GLOBAL|GROUP|PROJECT) \([^)]+\)|Source \(read-only\)|Edit target|[A-Za-z][A-Za-z0-9 _/-]{0,18})\s*:)(.*)$"
)
_TOML_HDR_RE = re.compile(r"^\s*(\[\[?[A-Za-z0-9_.\"-]+\]\]?)\s*$")
_TOML_KV_RE = re.compile(r"^(\s*[A-Za-z0-9_.\"-]+\s*=)(.*)$")
_JSON_KV_RE = re.compile(r'^(\s*"[^"]+"\s*:)(.*)$')


def _colorize_inline_tokens(
    text: str,
    base_attr: int,
    pal: _UiPalette,
    known_mps: set[str],
) -> list[tuple[str, int]]:
    if not text:
        return []
    out: list[tuple[str, int]] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text):
        start, end = m.span()
        if start > pos:
            out.append((text[pos:start], base_attr))
        tok = m.group(0)
        if tok.startswith("[★ UNAPPLIED"):
            out.append((tok, pal.pending))
        elif tok.startswith("[ON"):
            # Highlight `@marketplace` or `@variant` inside `[ON (@...)]` in its own color!
            if "(@" in tok and tok.endswith(")]"):
                pre, rest = tok.split("(@", 1)
                vname = rest[:-2]
                v_attr = pal.mp_attr(vname, active=True) if vname in known_mps else pal.variant
                out.append((pre + "(", pal.on))
                out.append((f"@{vname}", v_attr))
                out.append((")]", pal.on))
            else:
                out.append((tok, pal.on))
        elif tok.startswith("[PARTIAL"):
            if "(@" in tok and tok.endswith(")]"):
                pre, rest = tok.split("(@", 1)
                vname = rest[:-2]
                v_attr = pal.mp_attr(vname, active=True) if vname in known_mps else pal.variant
                out.append((pre + "(", pal.partial))
                out.append((f"@{vname}", v_attr))
                out.append((")]", pal.partial))
            else:
                out.append((tok, pal.partial))
        elif tok.startswith("[OFF"):
            if "(@" in tok and tok.endswith(")]"):
                pre, rest = tok.split("(@", 1)
                vname = rest[:-2]
                v_attr = pal.mp_attr(vname, active=True) if vname in known_mps else pal.variant
                out.append((pre + "(", pal.muted))
                out.append((f"@{vname}", v_attr))
                out.append((")]", pal.muted))
            elif "@" in tok:
                pre, vrest = tok.split("@", 1)
                vname = vrest.rstrip("]")
                tail = tok[len(pre) + 1 + len(vname) :]
                v_attr = pal.mp_attr(vname, active=True) if vname in known_mps else pal.variant
                out.append((pre, pal.muted))
                out.append((f"@{vname}", v_attr))
                if tail:
                    out.append((tail, pal.muted))
            else:
                out.append((tok, pal.muted))
        elif "✎" in tok:
            out.append((tok, pal.native))
        elif tok in ("(marketplace)", "[MARKETPLACE (read-only content)]"):
            out.append((tok, pal.muted))
        elif tok.startswith("@"):
            vname = tok[1:]
            v_attr = pal.mp_attr(vname, active=True) if vname in known_mps else pal.variant
            out.append((tok, v_attr))
        elif tok.startswith("'@" ) and tok.endswith("'"):
            vname = tok[2:-1]
            v_attr = pal.mp_attr(vname, active=True) if vname in known_mps else pal.on
            out.append(("'", pal.muted))
            out.append((f"@{vname}", v_attr))
            out.append(("'", pal.muted))
        elif tok.startswith("#"):
            out.append((tok, pal.tag_attr(tok[1:])))
        elif tok in ("=True", "=true"):
            out.append(("=", pal.muted))
            out.append((tok[1:], pal.on))
        elif tok in ("=False", "=false"):
            out.append(("=", pal.muted))
            out.append((tok[1:], pal.err))
        elif tok.startswith("~/"):
            out.append((tok, pal.muted))
        elif tok.startswith("`") and tok.endswith("`"):
            out.append((tok, pal.on))
        else:
            out.append((tok, base_attr))
        pos = end
    if pos < len(text):
        out.append((text[pos:], base_attr))
    return out


def _colorize_preview_header_line(
    line: str,
    is_first: bool,
    is_studio_mode: bool,
    pal: _UiPalette,
    known_mps: set[str],
) -> list[tuple[str, int]]:
    if is_first:
        base = pal.pending if is_studio_mode else pal.title
        return _colorize_inline_tokens(line, base, pal, known_mps)
    if " · " in line and ":" in line and not line.lstrip().startswith(("Source", "Origin", "In ")):
        parts = line.split(" · ")
        segs: list[tuple[str, int]] = []
        for idx, part in enumerate(parts):
            if idx > 0:
                segs.append((" · ", pal.muted))
            if ":" in part:
                k, v = part.split(":", 1)
                segs.append((k + ":", pal.meta_key))
                segs.extend(_colorize_inline_tokens(v, pal.normal, pal, known_mps))
            else:
                segs.extend(_colorize_inline_tokens(part, pal.normal, pal, known_mps))
        return segs
    m_kv = _KV_LINE_RE.match(line)
    if m_kv:
        k_part, v_part = m_kv.group(1), m_kv.group(2)
        v_strip = v_part.strip()
        v_base = pal.muted if v_strip in ("inherit", "disabled by default", "(none)") else pal.normal
        return [(k_part, pal.meta_key), *_colorize_inline_tokens(v_part, v_base, pal, known_mps)]
    return _colorize_inline_tokens(line, pal.normal, pal, known_mps)


def _style_Wrapped_preview_body(
    lines: list[str],
    pal: _UiPalette,
    known_mps: set[str],
    *,
    hint_suffix: str = "",
) -> list[list[tuple[str, int]]]:
    """Syntax-highlight wrapped preview body lines (structured summary, Markdown, TOML, JSON)."""
    mode = "toml" if hint_suffix == ".toml" else ("json" if hint_suffix == ".json" else "doc")
    in_frontmatter = False
    in_code_fence = False
    styled: list[list[tuple[str, int]]] = []

    for idx, ln in enumerate(lines):
        stripped = ln.strip()
        if not stripped:
            styled.append([])
            continue

        if stripped.startswith("── ") and stripped.endswith(" ──"):
            low_d = stripped.lower()
            if ".json" in low_d:
                mode = "json"
            elif ".toml" in low_d:
                mode = "toml"
            elif ".md" in low_d:
                mode = "md"
            styled.append([(ln, pal.variant)])
            continue

        if mode in ("doc", "md") and stripped == "---" and idx < 25 and not in_code_fence:
            in_frontmatter = not in_frontmatter
            styled.append([(ln, pal.muted)])
            continue

        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            styled.append([(ln, pal.muted)])
            continue

        if in_code_fence:
            styled.append([(ln, pal.on if not stripped.startswith("#") else pal.muted)])
            continue

        if mode == "json" or (mode == "doc" and stripped in ("{", "}", "[", "]", "},", "],")):
            if stripped in ("{", "}", "[", "]", "},", "],"):
                styled.append([(ln, pal.muted)])
                continue
            mj = _JSON_KV_RE.match(ln)
            if mj:
                k_s, v_s = mj.group(1), mj.group(2)
                vs_trim = v_s.strip().rstrip(",")
                v_attr = (
                    pal.on
                    if vs_trim.startswith('"')
                    else (pal.err if vs_trim == "false" else (pal.variant if vs_trim in ("true", "null") or vs_trim[:1].isdigit() else pal.normal))
                )
                styled.append([(k_s, pal.meta_key), (v_s, v_attr)])
                continue
            if stripped.startswith('"'):
                styled.append([(ln, pal.on)])
                continue

        if mode == "toml":
            if stripped.startswith("#"):
                styled.append([(ln, pal.muted)])
                continue
            if _TOML_HDR_RE.match(ln):
                styled.append([(ln, pal.title)])
                continue
            mt = _TOML_KV_RE.match(ln)
            if mt:
                k_s, v_s = mt.group(1), mt.group(2)
                vs_trim = v_s.strip()
                v_attr = pal.on if ('"' in vs_trim or "'" in vs_trim or vs_trim == "true") else (pal.err if vs_trim == "false" else pal.variant)
                styled.append([(k_s, pal.meta_key), *_colorize_inline_tokens(v_s, v_attr, pal, known_mps)])
                continue

        if in_frontmatter:
            mf = _KV_LINE_RE.match(ln)
            if mf:
                styled.append([(mf.group(1), pal.meta_key), *_colorize_inline_tokens(mf.group(2), pal.normal, pal, known_mps)])
                continue

        # Markdown headings (`# Title`, `## Section`)
        if stripped.startswith("#") and stripped.lstrip("#").startswith(" "):
            styled.append([(ln, pal.title)])
            continue

        # Structured key-value summary lines (`Plugin      : acme-suite@acme-tools`)
        mkv = _KV_LINE_RE.match(ln)
        if mkv and not stripped.startswith(("- ", "* ", "• ")):
            k_part, v_part = mkv.group(1), mkv.group(2)
            v_trim = v_part.strip()
            v_base = pal.muted if v_trim in ("(none)", "no") else (pal.active_name if k_part.strip().startswith("Plugin") else pal.normal)
            styled.append([(k_part, pal.meta_key), *_colorize_inline_tokens(v_part, v_base, pal, known_mps)])
            continue

        # Markdown bullets (`- `, `* `, `• `)
        lstripped = ln.lstrip(" ")
        if lstripped.startswith(("- ", "* ", "• ")):
            lead = ln[: len(ln) - len(lstripped) + 2]
            rest = ln[len(lead) :]
            styled.append([(lead, pal.variant), *_colorize_inline_tokens(rest, pal.normal, pal, known_mps)])
            continue

        styled.append(_colorize_inline_tokens(ln, pal.normal, pal, known_mps))

    return styled


def run_curses_tui(model: TuiModel) -> int:
    with suppress(locale.Error):
        locale.setlocale(locale.LC_ALL, "")

    def _loop(stdscr: Any) -> int:
        with suppress(curses.error):
            curses.curs_set(0)
        curses.use_default_colors()
        has_colors = curses.has_colors()
        pal = _init_ui_palette(
            has_colors,
            tuple(model.catalog.marketplaces),
            tuple(sorted(_collect_known_tags(model.catalog))),
        )
        c_title = pal.title
        c_on = pal.on
        c_warn = pal.pending
        c_studio = pal.studio_rev
        c_dim = pal.muted
        c_err = pal.err

        modal_title: str | None = None
        modal_lines: list[str] = []
        modal_wrap: bool = False
        modal_scroll = 0
        modal_hscroll = 0

        history_mode = False
        history_entries: list[dict[str, Any]] = []
        history_cursor = 0

        move_mode = False
        move_cursor = 0
        move_checked: set[Path] = set()
        move_query = ""
        move_filtering = False

        # Studio inline prompt state: ("tags" | "targets" | "new_rule" | "new_mcp" | "move_reg" | "delete_confirm" | "new_pick")
        studio_prompt_kind: str | None = None
        studio_prompt_label = ""
        studio_prompt_buf = ""

        quit_prompt = False
        search_editing = False

        def _suspend_curses_and_run_editor(target_file: Path, line_no: int | None = None) -> None:
            ed_cmd = resolve_editor_command(target_file, line_no)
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

        def _open_validated_file_in_editor(target_file: Path, line_no: int | None = None) -> None:
            existed_before = target_file.is_file()
            before_bytes = target_file.read_bytes() if existed_before else b""
            cur_line = line_no
            while True:
                _suspend_curses_and_run_editor(target_file, cur_line)
                try:
                    load_catalog(model.catalog.catalog_path, home_dir=model.catalog.home_dir)
                except HarnbayError as exc:
                    # Show recovery prompt inside curses so broken TOML never strands the user!
                    while True:
                        stdscr.erase()
                        _safe_addstr(stdscr, 1, 2, "✗ Catalog Validation Error After Editor Save", c_err)
                        for idx, ln in enumerate(wrap_lines_to_width([str(exc)], max(30, w - 6))[:6]):
                            _safe_addstr(stdscr, 3 + idx, 4, ln, c_warn)
                        _safe_addstr(
                            stdscr,
                            11,
                            2,
                            "[e] Re-open file in $EDITOR to fix    [r] Revert file to previous valid state",
                            c_title,
                        )
                        stdscr.refresh()
                        ans = normalize_hotkey(stdscr.get_wch())
                        if ans in ("e", "E", "\n", "\r"):
                            cur_line = 1
                            break
                        if ans in ("r", "R", "\x1b"):
                            if existed_before:
                                target_file.write_bytes(before_bytes)
                            else:
                                target_file.unlink(missing_ok=True)
                            model.reload_from_disk(reload_catalog=True, keep_drafts=True)
                            model.status_message = f"Reverted invalid edits in {short_home_path(target_file, model.catalog.home_dir)}"
                            return
                    continue
                break

            after_bytes = target_file.read_bytes() if target_file.is_file() else b""
            model.reload_from_disk(reload_catalog=True, keep_drafts=True)
            if after_bytes != before_bytes:
                model.studio_needs_rebuild = True
                model.status_message = (
                    f"✓ Updated {short_home_path(target_file, model.catalog.home_dir)} (press [p] to rebuild Store & sync projects)"
                )
            else:
                model.status_message = f"Closed {short_home_path(target_file, model.catalog.home_dir)} (unchanged)"

        def _edit_isolated_toml_snippet(node: TreeNode) -> None:
            if not node.is_native or not node.toml_headers or node.edit_path is None or node.edit_path.suffix != ".toml":
                fp, ln = model.studio_check_editable(node)
                _open_validated_file_in_editor(fp, ln)
                return
            cat_fp = node.edit_path
            full_before = cat_fp.read_text(encoding="utf-8")
            want_set = set(node.toml_headers)
            _, snippet = extract_and_remove_toml_sections(
                full_before,
                lambda norm: norm in want_set or any(norm.startswith(h + ".") for h in want_set),
            )
            if not snippet.strip():
                _open_validated_file_in_editor(cat_fp, node.edit_line)
                return
            with tempfile.NamedTemporaryFile("w+", suffix=".toml", prefix=f"{APP_NAME}-edit-", delete=False, encoding="utf-8") as tf:
                tmp_p = Path(tf.name)
                tf.write(f"# Editing isolated block from {cat_fp.name} (save & quit to validate)\n\n{snippet}")
            try:
                while True:
                    _suspend_curses_and_run_editor(tmp_p, 3)
                    edited_lines = [
                        ln for ln in tmp_p.read_text(encoding="utf-8").splitlines()
                        if not ln.startswith("# Editing isolated block from ")
                    ]
                    edited_snippet = "\n".join(edited_lines).strip()
                    try:
                        candidate_full = replace_toml_sections(
                            full_before,
                            lambda norm: norm in want_set or any(norm.startswith(h + ".") for h in want_set),
                            edited_snippet,
                        )
                        load_catalog(
                            model.catalog.catalog_path,
                            home_dir=model.catalog.home_dir,
                            file_overrides={cat_fp.resolve(): candidate_full},
                        )
                        if candidate_full != full_before:
                            cat_fp.write_text(candidate_full, encoding="utf-8")
                            model.reload_from_disk(reload_catalog=True, keep_drafts=True)
                            model.studio_needs_rebuild = True
                            model.status_message = f"✓ Updated block in {cat_fp.name} (press [p] to rebuild & sync)"
                        else:
                            model.status_message = "Snippet unchanged."
                        return
                    except HarnbayError as exc:
                        while True:
                            stdscr.erase()
                            _safe_addstr(stdscr, 1, 2, "✗ Snippet Validation Error", c_err)
                            for idx, ln in enumerate(wrap_lines_to_width([str(exc)], max(30, w - 6))[:6]):
                                _safe_addstr(stdscr, 3 + idx, 4, ln, c_warn)
                            _safe_addstr(stdscr, 11, 2, "[e] Re-open snippet in $EDITOR    [r] Discard changes", c_title)
                            stdscr.refresh()
                            ans = normalize_hotkey(stdscr.get_wch())
                            if ans in ("e", "E", "\n", "\r"):
                                break
                            if ans in ("r", "R", "\x1b"):
                                model.status_message = "Discarded invalid snippet edit."
                                return
            finally:
                tmp_p.unlink(missing_ok=True)

        def _render_preview_pane(y_top: int, y_bot: int, rx: int, pane_w: int, *, is_studio_mode: bool) -> None:
            avail_h = y_bot - y_top
            if avail_h <= 1 or pane_w < 16:
                return
            known_mps = set(model.catalog.marketplaces)
            pal.mp_index_map = {nm: idx for idx, nm in enumerate(sorted(known_mps))}
            pal.tag_index_map = {tg: idx for idx, tg in enumerate(sorted(_collect_known_tags(model.catalog)))}
            raw_hdr, edit_fp, _, is_ed, raw_prev_lines = model.tree_node_header_and_preview()
            title_wrapped = wrap_lines_to_width(raw_hdr[:1], pane_w)
            rest_hdr_wrapped = wrap_lines_to_width(raw_hdr[1:], pane_w)
            wrapped_prev = wrap_lines_to_width(raw_prev_lines, pane_w)

            y_cur = y_top
            max_hdr_rows = max(1, min(len(title_wrapped) + len(rest_hdr_wrapped), max(2, avail_h // 2)))
            combined_hdr = [*title_wrapped, *rest_hdr_wrapped][:max_hdr_rows]
            for idx, ln in enumerate(combined_hdr):
                hdr_segs = _colorize_preview_header_line(
                    ln,
                    is_first=(idx < len(title_wrapped)),
                    is_studio_mode=is_studio_mode,
                    pal=pal,
                    known_mps=known_mps,
                )
                _draw_segments(stdscr, y_cur, rx, hdr_segs, pane_w, pad=True)
                y_cur += 1

            if y_cur < y_bot:
                avail_prev_h = max(1, y_bot - (y_cur + 1))
                total_p = len(wrapped_prev)
                max_ps = max(0, total_p - avail_prev_h)
                model.preview_scroll = max(0, min(model.preview_scroll, max_ps))
                end_line = min(total_p, model.preview_scroll + avail_prev_h)
                pos_full = (
                    f"lines {model.preview_scroll + 1}-{end_line}/{total_p}"
                    if total_p > avail_prev_h
                    else f"{total_p} lines"
                )
                pos_short = f"{model.preview_scroll + 1}-{end_line}/{total_p}" if total_p > avail_prev_h else f"{total_p}L"
                ed_full = " · [o] edit" if is_ed else " · read-only"
                ed_short = " · [o]" if is_ed else " · ro"
                div_core = _pick_fitting(
                    pane_w,
                    f"── Preview ({pos_full}) · [^D/^U] scroll · [Tab] layout{ed_full} ",
                    f"── Preview ({pos_full}) · [^D/^U] scroll{ed_full} ",
                    f"── Preview ({pos_short}) · [^D/^U]{ed_short} ",
                    f"── {pos_short} [^D/^U] ",
                )
                div = div_core + ("─" * max(0, pane_w - disp_cols(div_core)))
                _draw_segments(stdscr, y_cur, rx, [(div, c_dim)], pane_w, pad=True)
                y_cur += 1

                hint_sfx = edit_fp.suffix.lower() if edit_fp is not None else ""
                styled_body = _style_Wrapped_preview_body(
                    wrapped_prev,
                    pal,
                    known_mps,
                    hint_suffix=hint_sfx,
                )
                vis_slice = styled_body[model.preview_scroll : end_line]
                for idx, body_segs in enumerate(vis_slice):
                    _draw_segments(stdscr, y_cur + idx, rx, body_segs, pane_w, pad=True)
                for clear_y in range(y_cur + len(vis_slice), y_bot):
                    _draw_segments(stdscr, clear_y, rx, [], pane_w, pad=True)

        while True:
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            if h < 14 or w < 56:
                _safe_addstr(stdscr, 0, 0, "Resize terminal window (min 56x14). Press Q to quit.")
                stdscr.refresh()
                ch = normalize_hotkey(stdscr.get_wch())
                if ch in ("q", "Q"):
                    return 0
                continue

            home = model.catalog.home_dir
            is_studio = model.mode == "studio"

            # ── Header Rows 0..3 (Responsive, zero-clipping Project Mode vs Registry Studio Mode) ──
            if not is_studio:
                dirty_set = set(model.dirty_files())
                chain = model.scope_chain()
                is_parent_edit = model.active_dir != model.launch_dir
                _safe_addstr(stdscr, 0, 1, "LAYERS ", c_dim | curses.A_BOLD)
                mode_hint = _pick_fitting(max(0, w // 3), "[[/]] layer · [g] Registry Studio", "[[/]] · [g] Studio", "")
                pill_specs: list[tuple[str, str, str, bool, bool]] = []
                for idx, d in enumerate(chain, start=1):
                    role, name = model.layer_role_and_name(d)
                    is_act = d == model.active_dir
                    is_drt = (d / CONFIG_FILENAME) in dirty_set
                    star = " *" if is_drt else ""
                    full_lbl = f" ● {idx}: {role} ({name}){star} " if is_act else f"[ {idx}: {role} ({name}){star} ]"
                    short_lbl = f" ● {role}: {name}{star} " if is_act else f"[{name}{star}]"
                    tiny_lbl = f" ● {name}{star} " if is_act else f"[{name}{star}]"
                    pill_specs.append((full_lbl, short_lbl, tiny_lbl, is_act, is_drt))
                avail_pill_w = w - 9 - (disp_cols(mode_hint) + 3 if mode_hint else 1)
                full_total_w = sum(disp_cols(p[0]) for p in pill_specs) + 5 * max(0, len(pill_specs) - 1)
                short_total_w = sum(disp_cols(p[1]) for p in pill_specs) + 3 * max(0, len(pill_specs) - 1)
                tier = 0 if full_total_w <= avail_pill_w else (1 if short_total_w <= avail_pill_w else 2)
                sep_s = " ──▶ " if tier == 0 else " ▶ "
                px = 8
                max_px = w - (disp_cols(mode_hint) + 3 if mode_hint else 2)
                for p_i, p_tuple in enumerate(pill_specs):
                    lbl = p_tuple[tier]
                    is_act, is_drt = p_tuple[3], p_tuple[4]
                    sep_w = disp_cols(sep_s) if p_i > 0 else 0
                    if px + sep_w + disp_cols(lbl) > max_px and not is_act:
                        continue
                    if p_i > 0 and px + sep_w < max_px:
                        _safe_addstr(stdscr, 0, px, sep_s, c_dim)
                        px += sep_w
                    p_attr = ((c_warn if is_parent_edit else c_on) | curses.A_REVERSE) if is_act else (c_warn if is_drt else c_dim)
                    _safe_addstr(stdscr, 0, px, lbl, p_attr)
                    px += disp_cols(lbl)
                if mode_hint and w > px + disp_cols(mode_hint) + 2:
                    _safe_addstr(stdscr, 0, w - disp_cols(mode_hint) - 2, mode_hint, c_dim)

                act_role, act_name = model.layer_role_and_name(model.active_dir)
                act_toml_disp = short_home_path(model.active_toml_path, home)
                if is_parent_edit:
                    cnt = model.affected_project_count(model.active_dir)
                    _, launch_name = model.layer_role_and_name(model.launch_dir)
                    banner = _pick_fitting(
                        max(1, w - 1),
                        f" ⚠ EDITING {act_role} LAYER: {act_name} · File: {act_toml_disp} (affects {cnt} project(s) · ']' for {launch_name}) ",
                        f" ⚠ EDITING {act_role}: {act_toml_disp} ({cnt} proj · ']' -> {launch_name}) ",
                        f" ⚠ {act_role}: {act_toml_disp} ({cnt} proj) ",
                    )
                    _safe_addstr(stdscr, 1, 0, _pad_cols(banner, max(1, w - 1)), c_warn | curses.A_REVERSE)
                else:
                    scope_note = (
                        "global machine base"
                        if model.active_dir == home
                        else (
                            f"group scope · {model.affected_project_count(model.active_dir)} project(s)"
                            if act_role == "GROUP"
                            else "local project scope"
                        )
                    )
                    pend_cnt = model.pending_change_count()
                    if pend_cnt:
                        pend_suffix = f" · ★ {pend_cnt} unapplied ([p] Apply)"
                    elif model.studio_needs_rebuild:
                        pend_suffix = " · ★ Store sync pending ([p] Apply)"
                    else:
                        pend_suffix = ""
                    row1_txt = _pick_fitting(
                        max(1, w - 2),
                        f"PROJECT MODE: {act_role} ({act_name}) · File: {act_toml_disp} ({scope_note}){pend_suffix}",
                        f"{act_role} ({act_name}) · {act_toml_disp}{pend_suffix}",
                        f"{act_role}: {act_toml_disp}{pend_suffix}",
                    )
                    _safe_addstr(stdscr, 1, 1, row1_txt, c_warn if (pend_cnt or model.studio_needs_rebuild) else c_title)
            else:
                # High-contrast Amber/Yellow header for REGISTRY STUDIO
                studio_badge = _pick_fitting(w // 2, " ★ REGISTRY STUDIO ★ ", " ★ STUDIO ★ ")
                _safe_addstr(stdscr, 0, 1, studio_badge, c_studio)
                px = 1 + disp_cols(studio_badge) + 1
                act_reg = model.active_studio_registry
                reg_hint = _pick_fitting(max(0, w // 3), "[[/]] registry · [g] Project TUI", "[[/]] · [g] Project", "")
                pills: list[tuple[str, str, bool]] = [
                    (
                        " ● ALL (merged) " if act_reg is None else "[ ALL ]",
                        " ● ALL " if act_reg is None else "[ALL]",
                        act_reg is None,
                    )
                ]
                for rspec in model.catalog.registries:
                    is_sel_r = act_reg == rspec.name
                    git_star = "*" if model.registry_is_git_dirty(rspec.root_dir) else ""
                    def_star = "★" if rspec.is_default_write else ""
                    suffix = f" {def_star}{git_star}".rstrip()
                    full_p = f" ● {rspec.priority}:{rspec.name}{suffix} " if is_sel_r else f"[ {rspec.priority}:{rspec.name}{suffix} ]"
                    short_p = f" ● {rspec.name}{git_star} " if is_sel_r else f"[{rspec.name}{git_star}]"
                    pills.append((full_p, short_p, is_sel_r))
                max_px = w - (disp_cols(reg_hint) + 3 if reg_hint else 2)
                full_pw = sum(disp_cols(p[0]) + 1 for p in pills)
                use_short_p = (px + full_pw) > max_px
                for full_p, short_p, is_sel_r in pills:
                    lbl = short_p if use_short_p else full_p
                    if px + disp_cols(lbl) > max_px and not is_sel_r:
                        continue
                    _safe_addstr(stdscr, 0, px, lbl, c_studio if is_sel_r else c_warn)
                    px += disp_cols(lbl) + 1
                if reg_hint and w > px + disp_cols(reg_hint) + 2:
                    _safe_addstr(stdscr, 0, w - disp_cols(reg_hint) - 2, reg_hint, c_dim)

                def_w = model.catalog.default_write_registry(act_reg)
                reb_full = " · ⚠ REBUILD PENDING ([p] Apply)" if model.studio_needs_rebuild else ""
                reb_short = " · ⚠ [p] Rebuild" if model.studio_needs_rebuild else ""
                sub_banner = _pick_fitting(
                    max(1, w - 2),
                    f"✎ Native (Rules, MCP, Policy) = editable in $EDITOR   │   ◈ Marketplaces (Plugins, Skills) = read-only   │   Write target: {def_w.name}{reb_full}",
                    f"✎ Native = editable   │   ◈ Marketplaces = read-only   │   Write: {def_w.name}{reb_short}",
                    f"✎ Editable  │  ◈ Read-only  │  Write: {def_w.name}{reb_short}",
                )
                _safe_addstr(stdscr, 1, 1, sub_banner, c_warn)

            _safe_addstr(stdscr, 2, 0, "─" * max(1, w - 1), c_dim)

            # Row 3: Quick Tree Section Jump Bar + Filter / Search (guaranteed non-overlapping)
            eff_layout = model.effective_layout(w, h)
            lay_tag = {"split": "Split", "stacked": "Stack", "tree": "Tree"}[eff_layout]
            flt_bits: list[str] = []
            if set(model.clients) != set(VALID_CLIENTS):
                flt_bits.append(f"Clients:{','.join(model.clients)}")
            if not model.show_tags:
                flt_bits.append("Tags:OFF")
            if model.show_unpicked_plugins:
                flt_bits.append("AllMP:ON")
            if not is_studio:
                flt_bits.append(f"Filter:{model.current_filter}")
            if model.search_query or search_editing:
                flt_bits.append(f"/{model.search_query}")
            flt_raw = "  ".join(flt_bits)
            flt_info = _fit(flt_raw, max(16, w // 3)) if flt_raw else ""
            jump_avail = max(20, w - 2 - (disp_cols(flt_info) + 3 if flt_info else 0))
            if is_studio:
                jump_txt = _pick_fitting(
                    jump_avail,
                    f"Jump: [1] Plugins  [2] MCP  [3] Rules  [4] Config  ·  [#] Tags  [a] All MP  [z] Fold  [Tab] {lay_tag}",
                    f"[1] Plugins [2] MCP [3] Rules [4] Config · [#] Tags [a] AllMP [z] Fold [Tab] {lay_tag}",
                    f"[1..4] Jump · [#] Tags · [a] AllMP · [Tab] {lay_tag}",
                )
            else:
                jump_txt = _pick_fitting(
                    jump_avail,
                    f"Jump: [1] Plugins  [2] MCP  [3] Rules  ·  [#] Tags  [a] All MP  [z] Fold  [Tab] {lay_tag}",
                    f"[1] Plugins [2] MCP [3] Rules · [#] Tags [a] AllMP [z] Fold [Tab] {lay_tag}",
                    f"[1..3] Jump · [#] Tags · [a] AllMP · [Tab] {lay_tag}",
                )
            _safe_addstr(stdscr, 3, 1, jump_txt, c_dim)
            if flt_info:
                _safe_addstr(stdscr, 3, max(2, w - disp_cols(flt_info) - 2), flt_info, c_warn)
            _safe_addstr(stdscr, 4, 0, "─" * max(1, w - 1), c_dim)

            # Pre-compute status / prompt rows at bottom (wraps errors/status up to 2 lines so nothing clips!)
            status_lines: list[str] = []
            status_attr = c_warn if is_studio else c_title
            if quit_prompt:
                d_names = ", ".join(short_home_path(p, home) for p in model.dirty_files())
                q_msg = f"Unsaved edits ({d_names}): [s] Save TOML  [p] Save & Apply  [d] Don't Save  [Esc] Cancel"
                status_lines = wrap_lines_to_width([q_msg], max(20, w - 2))[:2]
                status_attr = c_warn
            elif studio_prompt_kind is not None:
                hint_s = "  (Enter confirm, Esc cancel)"
                core_in = f"{studio_prompt_label}{studio_prompt_buf}█"
                if disp_cols(core_in) + disp_cols(hint_s) <= w - 2:
                    status_lines = [core_in + hint_s]
                else:
                    status_lines = [_tail_fit(core_in, max(12, w - 2))]
                status_attr = c_warn
            elif search_editing:
                core_s = f"Search: /{model.search_query}█"
                hint_s = "  (Enter done, Esc clear)"
                status_lines = [
                    core_s + hint_s
                    if disp_cols(core_s) + disp_cols(hint_s) <= w - 2
                    else _tail_fit(core_s, max(12, w - 2))
                ]
                status_attr = c_title
            elif not is_studio and model.policy_error:
                status_lines = wrap_lines_to_width([f"✗ {model.policy_error}"], max(20, w - 2))[:2]
                status_attr = c_err
            elif not is_studio and any(d.hard for d in model.profile.missing_deps):
                miss = ", ".join(d.target for d in model.profile.missing_deps if d.hard)
                status_lines = wrap_lines_to_width(
                    [f"⚠ Missing required dependencies: {miss}  ([d] auto-add)"], max(20, w - 2)
                )[:2]
                status_attr = c_warn
            elif model.status_message:
                status_lines = wrap_lines_to_width([model.status_message], max(20, w - 2))[:2]

            status_row_cnt = max(1, len(status_lines))
            footer_div_y = h - 2 - status_row_cnt
            body_top = 5
            body_bottom = max(body_top + 1, footer_div_y)
            body_h = max(1, body_bottom - body_top)

            if move_mode:
                cur_n = model.selected_tree_node()
                r_name = f"{cur_n.section}.{cur_n.key}" if cur_n else ""
                m_hdr = f"Move {r_name} from {short_home_path(model.active_toml_path, home)}"
                _safe_addstr(stdscr, body_top, 2, m_hdr, c_title)
                sub_h = (
                    _tail_fit(f"Filter: /{move_query}█", max(20, w - 4))
                    if move_filtering
                    else _pick_fitting(
                        max(20, w - 4),
                        "[↑/↓] select  [Enter] move to parent/checked  [Space] check child  [a] select all  [/] filter  [Esc] cancel",
                        "[↑/↓] select  [Enter] move  [Space] check  [a] all  [/] filter  [Esc] cancel",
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
                        prefix = "  [↑ Promote ] " if cand.kind == "up" else f"  [{'x' if cand.path in move_checked else ' '} PushDown] "
                        _safe_addstr(stdscr, body_top + 3 + vi, 2, _pad_cols(prefix + cand.label, max(1, w - 4)), sel)

            elif history_mode:
                h_hdr = _pick_fitting(
                    max(20, w - 4),
                    "Client & Layer Write History ([↑/↓] select, [Enter] details, [R] restore, [Esc] back)",
                    "Write History ([↑/↓] select, [Enter] details, [R] restore, [Esc] back)",
                )
                _safe_addstr(stdscr, body_top, 2, h_hdr, c_title)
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
                        line = f" {entry['id']}  [{entry['status']}]  {entry['action']:<12}  {files_cnt} file(s){rest} "
                        _safe_addstr(stdscr, body_top + 2 + r_idx, 2, _pad_cols(line, max(1, w - 4)), sel)

            elif modal_title is not None:
                pane_mw = max(20, w - 4)
                disp_modal = wrap_lines_to_width(modal_lines, pane_mw) if modal_wrap else modal_lines
                max_line_w = max((disp_cols(ln) for ln in disp_modal), default=0)
                max_hscroll = 0 if modal_wrap else max(0, max_line_w - pane_mw)
                modal_hscroll = max(0, min(modal_hscroll, max_hscroll))
                pan_hint = ", [←/→] pan" if max_hscroll > 0 else ""
                _safe_addstr(
                    stdscr,
                    body_top,
                    2,
                    f"{modal_title}  ([↑/↓/PgUp/PgDn] scroll{pan_hint}, [Esc/q] close)",
                    c_title,
                )
                max_scroll = max(0, len(disp_modal) - (body_h - 2))
                modal_scroll = max(0, min(modal_scroll, max_scroll))
                known_mps_m = set(model.catalog.marketplaces)
                pal.mp_index_map = {nm: idx for idx, nm in enumerate(sorted(known_mps_m))}
                pal.tag_index_map = {tg: idx for idx, tg in enumerate(sorted(_collect_known_tags(model.catalog)))}
                for idx, ln in enumerate(disp_modal[modal_scroll : modal_scroll + body_h - 2]):
                    out_ln = ln if modal_wrap else _slice_cols(ln, modal_hscroll, pane_mw)
                    s_trim = out_ln.lstrip()
                    if out_ln.startswith("+++") or out_ln.startswith("---"):
                        m_attr = c_dim
                    elif out_ln.startswith("+"):
                        m_attr = c_on
                    elif out_ln.startswith("-"):
                        m_attr = c_err
                    elif out_ln.startswith("@@"):
                        m_attr = pal.variant
                    elif s_trim.startswith("── "):
                        m_attr = c_title
                    else:
                        m_segs = _colorize_inline_tokens(out_ln, pal.normal, pal, known_mps_m)
                        _draw_segments(stdscr, body_top + 2 + idx, 2, m_segs, pane_mw, pad=True)
                        continue
                    _safe_addstr(stdscr, body_top + 2 + idx, 2, _pad_cols(out_ln, pane_mw), m_attr)

            else:
                nodes = model.tree_nodes()
                if nodes:
                    model.tree_cursor = max(0, min(model.tree_cursor, len(nodes) - 1))

                if eff_layout == "split":
                    split_x = max(44, min(w - 40, int(w * model.split_ratio)))
                    tree_h = body_h
                    avail_w = max(12, split_x - 2)
                elif eff_layout == "stacked":
                    split_x = w
                    tree_h = max(5, int(body_h * 0.56))
                    if body_h - tree_h < 5:
                        tree_h = body_h
                    avail_w = max(12, w - 2)
                else:
                    split_x = w
                    tree_h = body_h
                    avail_w = max(12, w - 2)

                start = max(0, model.tree_cursor - tree_h + 2) if nodes else 0
                known_mps_t = set(model.catalog.marketplaces)
                pal.mp_index_map = {nm: idx for idx, nm in enumerate(sorted(known_mps_t))}
                pal.tag_index_map = {tg: idx for idx, tg in enumerate(sorted(_collect_known_tags(model.catalog, nodes)))}
                if not nodes:
                    _safe_addstr(stdscr, body_top + 1, 3, "No items match the current filter.", c_dim)
                for vis_i, node in enumerate(nodes[start : start + tree_h]):
                    idx = start + vis_i
                    is_sel = idx == model.tree_cursor
                    if is_sel:
                        rendered_ln = _format_tree_left_line(node, model.mode, avail_w, show_tags=model.show_tags)
                        sel_attr = (c_warn | curses.A_REVERSE) if (not is_studio and node.is_pending) else (curses.A_REVERSE | curses.A_BOLD)
                        _safe_addstr(stdscr, body_top + vis_i, 1, _pad_cols(rendered_ln, avail_w), sel_attr)
                    else:
                        row_segs = _build_tree_row_segments(node, model.mode, avail_w, pal, show_tags=model.show_tags)
                        _draw_segments(stdscr, body_top + vis_i, 1, row_segs, avail_w, pad=True)

                if eff_layout == "split":
                    for ry in range(body_top, body_bottom):
                        _safe_addstr(stdscr, ry, split_x, "│", c_dim)
                    rx = split_x + 2
                    pane_w = max(20, w - rx - 2)
                    _render_preview_pane(body_top, body_bottom, rx, pane_w, is_studio_mode=is_studio)
                elif eff_layout == "stacked" and tree_h < body_h:
                    sep_y = body_top + tree_h
                    _safe_addstr(stdscr, sep_y, 0, "─" * max(1, w - 1), c_dim)
                    _render_preview_pane(sep_y + 1, body_bottom, 2, max(20, w - 4), is_studio_mode=is_studio)

            # Footer prompt & responsive shortcut bar
            _safe_addstr(stdscr, footer_div_y, 0, "─" * max(1, w - 1), c_dim)
            for s_idx, s_ln in enumerate(status_lines):
                _safe_addstr(stdscr, footer_div_y + 1 + s_idx, 1, s_ln, status_attr)

            if is_studio:
                footer_keys = _pick_fitting(
                    max(20, w - 2),
                    "[o] Edit  [e] TOML  [n] New  [i] +/–Reg  [t] Tags  [c] Drivers  [m/x] Mv/Del  [[/]] Reg  [p] Rebuild  [g] Project  [?] Help  [q] Quit",
                    "[o/e] Edit [n] New [i] +/–Reg [t] Tags [c] Drv [m/x] Mv/Del [p] Rebuild [g] Proj [?] Help [q] Quit",
                    "[o] Edit [n] New [i] +/–Reg [c] Drv [p] Rebuild [g] Proj [?] Help [q] Quit",
                )
            else:
                cur_sel_f = model.selected_tree_node()
                if cur_sel_f and cur_sel_f.kind in ("unpicked_plugin", "unpicked_skill", "unpicked_mcp"):
                    footer_keys = _pick_fitting(
                        max(20, w - 2),
                        "[Space] +Registry & Enable  [i] +Registry Only  [a] Hide Not-in-Reg  [p] Apply  [g] Studio  [?] Help  [q] Quit",
                        "[Space] +Reg & Enable [i] +Registry [a] Hide [p] Apply [g] Studio [?] Help [q] Quit",
                        "[Space] +Reg&On [i] +Reg [p] Apply [g] Studio [q] Quit",
                    )
                else:
                    footer_keys = _pick_fitting(
                        max(20, w - 2),
                        "[Space] Toggle  [→/←] Tree  [m] Move  [[/]] Layer  [c] Drivers  [a] All MP  [s] Diagram  [v] Diff  [p] Apply  [g] Studio  [?] Help  [q] Quit",
                        "[Space] Toggle [m] Move [[/]] Layer [c] Drv [a] AllMP [s/v] Info [p] Apply [g] Studio [?] Help [q] Quit",
                        "[Space] Toggle [m] Move [[/]] Layer [p] Apply [g] Studio [?] Help [q] Quit",
                    )
            _safe_addstr(stdscr, h - 1, 1, footer_keys, c_dim)
            stdscr.refresh()

            try:
                key = stdscr.get_wch()
            except curses.error:
                continue

            # 0. Studio inline prompt handler
            if studio_prompt_kind is not None:
                if key == "\x1b":
                    studio_prompt_kind = None
                    studio_prompt_buf = ""
                    model.status_message = "Cancelled."
                    continue
                if key in ("\x7f", "\b") or key == curses.KEY_BACKSPACE:
                    studio_prompt_buf = studio_prompt_buf[:-1]
                    continue
                if key in ("\n", "\r") or key == curses.KEY_ENTER:
                    val_s = studio_prompt_buf.strip()
                    kind_now = studio_prompt_kind
                    studio_prompt_kind = None
                    studio_prompt_buf = ""
                    try:
                        if kind_now == "new_pick":
                            choice = normalize_hotkey(val_s).lower()
                            if choice in ("1", "r", "rule"):
                                studio_prompt_kind = "new_rule"
                                studio_prompt_label = "New rule (`<name>` or `<name>@<variant>`): "
                            elif choice in ("2", "m", "mcp"):
                                studio_prompt_kind = "new_mcp"
                                studio_prompt_label = "New MCP (`<name>[@variant] <https://url | cmd args...>`): "
                            else:
                                model.status_message = "Specify 1 (rule) or 2 (mcp)."
                        elif kind_now == "new_rule" and val_s:
                            r_nm, r_var = (val_s.split("@", 1)[0], val_s.split("@", 1)[1]) if "@" in val_s else (val_s, None)
                            md_fp = model.studio_create_rule(r_nm.strip(), variant=r_var.strip() if r_var else None)
                            _open_validated_file_in_editor(md_fp, 1)
                        elif kind_now == "new_mcp" and val_s:
                            tokens = shlex.split(val_s)
                            if len(tokens) < 2:
                                raise ConfigError("Expected: <name>[@variant] <https://url | command [args...]>")
                            head, rest = tokens[0], tokens[1:]
                            m_nm, m_var = (head.split("@", 1)[0], head.split("@", 1)[1]) if "@" in head else (head, None)
                            if rest[0].startswith("https://") and len(rest) == 1:
                                cat_fp = model.studio_register_mcp(m_nm, variant=m_var, url=rest[0])
                            else:
                                cat_fp = model.studio_register_mcp(m_nm, variant=m_var, command=rest[0], args=rest[1:])
                            _open_validated_file_in_editor(cat_fp, 1)
                        elif kind_now == "tags":
                            t_list = [x.strip() for x in val_s.replace(",", " ").split() if x.strip()]
                            model.studio_set_tags(t_list)
                        elif kind_now == "targets":
                            drv_list = [x.strip() for x in val_s.replace(",", " ").split() if x.strip()]
                            model.studio_set_targets(drv_list)
                        elif kind_now == "mp_pick":
                            sel_n = model.selected_tree_node()
                            if sel_n and sel_n.kind == "marketplace" and sel_n.key:
                                p_list = [x.strip() for x in val_s.replace(",", " ").split() if x.strip()]
                                model.studio_update_marketplace_pick(sel_n.key, p_list or ["all"])
                        elif kind_now == "move_reg" and val_s:
                            reg_names = [r.name for r in model.catalog.registries]
                            picked_reg = reg_names[int(val_s) - 1] if (val_s.isdigit() and 1 <= int(val_s) <= len(reg_names)) else val_s
                            model.studio_move_to_registry(picked_reg)
                        elif kind_now == "delete_confirm":
                            if val_s.lower() in ("y", "yes"):
                                model.studio_delete_item(clean_project_refs=True)
                            else:
                                model.status_message = "Delete cancelled."
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                    continue
                if isinstance(key, str) and key.isprintable():
                    studio_prompt_buf += key
                continue

            # 1. Quit confirmation prompt mode
            if quit_prompt:
                q_key = normalize_hotkey(key)
                if q_key in ("s", "S"):
                    try:
                        model.save_toml()
                        return 0
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        quit_prompt = False
                elif q_key in ("p", "P"):
                    try:
                        model.save_and_apply()
                        return 0
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        quit_prompt = False
                elif q_key in ("d", "D"):
                    return 0
                elif q_key in ("\x1b", "c", "C"):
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
                    model.tree_cursor = 0
                    model.preview_scroll = 0
                continue

            # 3. Project Layer Move modal (`m` in Project mode)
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

                key = normalize_hotkey(key)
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
                        model.move_tree_node_to(chosen)
                        move_mode = False
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        move_mode = False
                continue

            # Normalize single-key hotkeys across non-Latin keyboard layouts (search/prompt inputs already returned above)
            key = normalize_hotkey(key)

            # 4. History browser mode
            if history_mode:
                if key in ("\x1b", "q", "b", "h"):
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
                elif key == "r" and history_entries:
                    ent = history_entries[history_cursor]
                    try:
                        model.restore_entry(ent["id"])
                        history_mode = False
                    except HarnbayError as exc:
                        model.status_message = f"✗ {exc}"
                        history_mode = False
                continue

            # 5. Full-screen modal viewer
            if modal_title is not None:
                if key in ("\x1b", "q", "s", "v", "?"):
                    modal_title = None
                    modal_hscroll = 0
                elif key in (curses.KEY_UP, "k"):
                    modal_scroll = max(0, modal_scroll - 1)
                elif key in (curses.KEY_DOWN, "j"):
                    modal_scroll += 1
                elif key in (curses.KEY_PPAGE, "\x15"):
                    modal_scroll = max(0, modal_scroll - max(1, body_h - 4))
                elif key in (curses.KEY_NPAGE, "\x04"):
                    modal_scroll += max(1, body_h - 4)
                elif not modal_wrap and key in (curses.KEY_RIGHT, "l"):
                    modal_hscroll += 8
                elif not modal_wrap and key in (curses.KEY_LEFT, "h"):
                    modal_hscroll = max(0, modal_hscroll - 8)
                continue

            # 6. Main Tree Navigation & Mode Actions
            try:
                if key == "q":
                    if model.dirty:
                        quit_prompt = True
                    else:
                        return 0
                elif key == "\x1b":
                    if model.search_query:
                        model.search_query = ""
                        model.preview_scroll = 0
                        model.status_message = "Cleared search filter."
                elif key == "g":
                    model.switch_mode()
                elif key == "a":
                    model.toggle_show_unpicked_plugins()
                elif key == "#":
                    model.toggle_show_tags()
                elif key == "\t":
                    model.cycle_layout_mode()
                elif key in (",", "<"):
                    model.adjust_split_ratio(-0.05)
                elif key in (".", ">"):
                    model.adjust_split_ratio(0.05)
                elif key in (curses.KEY_UP, "k"):
                    model.move_tree_cursor(-1)
                elif key in (curses.KEY_DOWN, "j"):
                    model.move_tree_cursor(1)
                elif key in (curses.KEY_RIGHT, "l"):
                    model.expand_collapse_tree_node(True)
                elif key in (curses.KEY_LEFT, "h"):
                    model.expand_collapse_tree_node(False)
                elif key == "z":
                    model.toggle_all_tree_expanded()
                elif key in ("1", "2", "3", "4"):
                    model.jump_to_tree_root(int(key))
                elif key in ("\x04", curses.KEY_NPAGE):
                    model.preview_scroll += 5
                elif key in ("\x15", curses.KEY_PPAGE):
                    model.preview_scroll = max(0, model.preview_scroll - 5)
                elif key == "[":
                    model.switch_layer(-1)
                elif key == "]":
                    model.switch_layer(1)
                elif key == "/":
                    search_editing = True
                elif key == "?":
                    modal_title = f"{APP_NAME} Keyboard Shortcuts"
                    modal_lines = list(STUDIO_HELP_LINES if is_studio else PROJECT_HELP_LINES)
                    modal_wrap = True
                    modal_scroll = 0
                    modal_hscroll = 0
                elif key in ("\n", "\r") or key == curses.KEY_ENTER:
                    sel_n = model.selected_tree_node()
                    if sel_n and sel_n.has_children:
                        model.expand_collapse_tree_node(None)
                    elif sel_n:
                        hdr_l, _, _, _, prev_l = model.tree_node_header_and_preview(sel_n)
                        modal_title = sel_n.title
                        modal_lines = [*hdr_l, "", "── Content Preview ──", *prev_l]
                        modal_wrap = True
                        modal_scroll = 0
                        modal_hscroll = 0
                elif key == "o":
                    fp, ln = model.studio_check_editable()
                    _open_validated_file_in_editor(fp, ln)
                elif key == "c":
                    sel_n = model.selected_tree_node()
                    if sel_n is None or sel_n.section not in ("skills", "plugins") or not sel_n.key:
                        raise ConfigError("Select a skill or plugin to configure client drivers (agy, codex, claude).")
                    studio_prompt_kind = "targets"
                    studio_prompt_label = f"Drivers for {sel_n.section}.{sel_n.key} (agy, codex, claude; 'all' resets): "
                    studio_prompt_buf = ", ".join(sel_n.targets)
                elif key == "p":
                    model.save_and_apply()
                elif key == "b":
                    history_entries = model.history.list_entries(scope=None if is_studio else model.active_dir)
                    history_cursor = 0
                    history_mode = True
                elif key == "u":
                    model.undo_last()
                elif not is_studio:
                    # Project-only keys
                    if key == " ":
                        model.toggle_tree_node()
                    elif key == "i":
                        model.studio_toggle_plugin_in_pick()
                    elif key == "r":
                        model.reset_inherit_tree_node()
                    elif key in ("+", "="):
                        model.pin_tree_node(True)
                    elif key == "-":
                        model.pin_tree_node(False)
                    elif key == "f":
                        model.cycle_filter()
                    elif key == "d":
                        added = model.add_missing_deps_to_draft()
                        if not added:
                            model.status_message = "No unambiguous missing required dependencies."
                    elif key == "s":
                        modal_title = f"Project Architecture & Routing ({CLI_NAME} status)"
                        modal_lines = model.render_overview_lines()
                        modal_wrap = False
                        modal_scroll = 0
                        modal_hscroll = 0
                    elif key == "v":
                        modal_title = f"Pending File Changes ({CLI_NAME} diff)"
                        modal_lines = model.render_diff_lines()
                        modal_wrap = True
                        modal_scroll = 0
                        modal_hscroll = 0
                    elif key == "m":
                        sel_n = model.selected_tree_node()
                        if sel_n is None or sel_n.section is None or sel_n.key is None:
                            raise ConfigError("Select a plugin, MCP, skill, or rule to move between layers.")
                        cands = _build_move_candidates(model, "")
                        if not cands:
                            raise ConfigError("No parent or child directories available to move this key into.")
                        move_cursor = 0
                        move_checked = set()
                        move_query = ""
                        move_filtering = False
                        move_mode = True
                else:
                    # Registry Studio-only keys
                    if key == " ":
                        model.expand_collapse_tree_node(None)
                    elif key == "e":
                        sel_n = model.selected_tree_node()
                        if sel_n is not None:
                            _edit_isolated_toml_snippet(sel_n)
                    elif key == "n":
                        sel_n = model.selected_tree_node()
                        if sel_n and (sel_n.node_id == "root:rules" or sel_n.section == "rules" or sel_n.kind == "rule_base"):
                            studio_prompt_kind = "new_rule"
                            pre = f"{sel_n.key}@" if (sel_n.section == "rules" and sel_n.has_children and sel_n.key) else ""
                            studio_prompt_label = f"New rule in {model.catalog.default_write_registry(model.active_studio_registry).name} (`<name>` or `<name>@<variant>`): "
                            studio_prompt_buf = pre
                        elif sel_n and (sel_n.node_id == "root:mcp" or sel_n.section == "mcp"):
                            studio_prompt_kind = "new_mcp"
                            pre = f"{sel_n.key}@" if (sel_n.section == "mcp" and sel_n.has_children and sel_n.key) else ""
                            studio_prompt_label = f"New MCP in {model.catalog.default_write_registry(model.active_studio_registry).name} (`<name>[@var] <url | cmd args...>`): "
                            studio_prompt_buf = pre
                        else:
                            studio_prompt_kind = "new_pick"
                            studio_prompt_label = "Create native item — [1] Rule  [2] MCP: "
                            studio_prompt_buf = ""
                    elif key == "t":
                        sel_n = model.selected_tree_node()
                        if sel_n is None or sel_n.section is None or sel_n.key is None:
                            raise ConfigError("Select a rule, MCP, plugin, or skill to edit #tags.")
                        studio_prompt_kind = "tags"
                        studio_prompt_label = f"Tags for {sel_n.section}.{sel_n.key} (space/comma separated, empty clears): "
                        studio_prompt_buf = ", ".join(sel_n.tags)
                    elif key == "i":
                        sel_n = model.selected_tree_node()
                        if sel_n is not None and sel_n.kind == "marketplace" and sel_n.key:
                            mp_obj = model.catalog.marketplaces[sel_n.key]
                            studio_prompt_kind = "mp_pick"
                            studio_prompt_label = f"Pick plugins for {sel_n.key} (comma-separated, or 'all' for all): "
                            studio_prompt_buf = ", ".join(mp_obj.pick) if mp_obj.pick else "all"
                        else:
                            model.studio_toggle_plugin_in_pick(sel_n)
                    elif key == "m":
                        sel_n = model.selected_tree_node()
                        if sel_n is None or not sel_n.is_native or sel_n.section not in ("rules", "mcp"):
                            raise ConfigError("Only native registry rules and MCP definitions can be moved between registries.")
                        if len(model.catalog.registries) < 2:
                            raise ConfigError("Configure at least 2 registries (`hb registry add ...`) to move items between registries.")
                        opts_disp = "  ".join(f"[{i + 1}] {r.name}" for i, r in enumerate(model.catalog.registries))
                        studio_prompt_kind = "move_reg"
                        studio_prompt_label = f"Move {sel_n.section}.{sel_n.key} to registry ({opts_disp}): "
                        studio_prompt_buf = ""
                    elif key == "x":
                        sel_n = model.selected_tree_node()
                        if sel_n is None or not sel_n.is_native or sel_n.section not in ("rules", "mcp") or not sel_n.key:
                            raise ConfigError("Only native registry rules and MCP definitions can be deleted here.")
                        v_arg = sel_n.variant if sel_n.kind in ("mcp_variant", "rule_variant") else None
                        refs = find_project_toml_references(
                            discover_existing_toml_dirs(model.catalog, home), sel_n.section, sel_n.key, v_arg
                        )
                        ref_warn = f" (also removes from {len(refs)} {CONFIG_FILENAME} file(s)!)" if refs else ""
                        lbl_it = f"{sel_n.section}.{sel_n.key}" + (f"@{v_arg}" if v_arg else "")
                        studio_prompt_kind = "delete_confirm"
                        studio_prompt_label = f"Delete native {lbl_it}{ref_warn}? Type 'yes' to confirm: "
                        studio_prompt_buf = ""
            except HarnbayError as exc:
                model.status_message = f"✗ {exc}"

    return curses.wrapper(_loop)
