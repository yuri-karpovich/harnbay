from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_NAME = "harnbay"
CLI_NAME = "hb"
STATE_DIR_NAME = ".harnbay"
CONFIG_FILENAME = ".harnbay.toml"
INDEX_FILENAME = "catalog.index.json"
LOCAL_CATALOG_FILENAME = "catalog.local.toml"
REGISTRIES_FILENAME = "registries.toml"

VALID_CLIENTS = ("agy", "codex", "claude")
VALID_SECTIONS = ("plugins", "mcp", "skills", "rules")


class HarnbayError(Exception):
    """Base error for predictable configuration, policy, or state failures."""


class ConfigError(HarnbayError):
    """Invalid TOML syntax, schema, or unknown catalog reference."""


class PolicyConflictError(HarnbayError):
    """Active tags violate declarative `[policy]` constraints in catalog.toml."""

    def __init__(self, message: str, *, violations: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.violations = violations or []


class DependencyError(HarnbayError):
    """Missing hard dependencies (`requires`) when applying non-interactively."""

    def __init__(self, message: str, missing: tuple[MissingDep, ...]) -> None:
        super().__init__(message)
        self.missing = missing


class OwnershipConflictError(HarnbayError):
    """Target file/key is git-tracked or was manually modified since last write."""


@dataclass(frozen=True)
class RegistrySpec:
    name: str
    priority: int
    root_dir: Path
    catalog_path: Path
    index_path: Path
    mode: str  # "local" | "github" | "git"
    git_url: str | None = None
    local_path: str | None = None
    is_default_write: bool = False


@dataclass(frozen=True)
class PolicySpec:
    exclusive_tags: tuple[str, ...] = ()
    conflicts: tuple[tuple[str, str], ...] = ()
    tag_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    warn_over: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class RunnerSpec:
    name: str
    command: str
    args: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    auto_rule: str | None = None
    origin_registry: str = "default"
    overridden_registries: tuple[str, ...] = ()


@dataclass(frozen=True)
class McpVariantSpec:
    server_name: str
    variant: str
    transport: str  # "stdio" | "http"
    command: str | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    runner: str | None = None
    service: str | None = None
    env_keys: tuple[str, ...] = ()
    env_map: dict[str, str] = field(default_factory=dict)
    tags: tuple[str, ...] = ()
    auto_rule: str | None = None
    via_label: str = "local"
    origin_plugin: str | None = None
    origin_registry: str = "default"
    overridden_registries: tuple[str, ...] = ()
    is_native: bool = True


@dataclass(frozen=True)
class McpEntry:
    name: str
    variants: dict[str, McpVariantSpec]
    default_variant: str | None = None
    declared_in_catalog: bool = True


@dataclass(frozen=True)
class SkillSpec:
    key: str
    name: str
    directory: Path
    plugin: str | None = None
    plugin_id: str | None = None
    marketplace: str | None = None
    tags: tuple[str, ...] = ()
    targets: tuple[str, ...] = VALID_CLIENTS
    allowed_mcp_hints: tuple[str, ...] = ()
    escapes_skill_dir: bool = False
    fetched: bool = True
    origin_registry: str = "default"
    is_native: bool = False


@dataclass(frozen=True)
class RuleVariantSpec:
    rule_name: str
    variant: str
    path: Path
    tags: tuple[str, ...] = ()
    order: int = 0
    fetched: bool = True
    origin_registry: str = "default"
    overridden_registries: tuple[str, ...] = ()
    is_native: bool = True


@dataclass(frozen=True)
class RuleEntry:
    name: str
    variants: dict[str, RuleVariantSpec]
    default_variant: str | None = None
    order: int = 0

    def get_variant(self, variant: str | None = None) -> RuleVariantSpec:
        vname = variant or self.default_variant or next(iter(self.variants))
        return self.variants[vname]


@dataclass(frozen=True)
class MarketplaceSource:
    name: str
    kind: str  # "path" | "git"
    location: str
    root_dir: Path
    git_url: str | None = None
    pick: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    fetched: bool = True
    origin_registry: str = "default"
    overridden_registries: tuple[str, ...] = ()
    is_native: bool = False
    total_local_plugins: int = 0
    unpicked_plugins: tuple[str, ...] = ()


@dataclass(frozen=True)
class PluginSpec:
    name: str
    marketplace: str
    full_id: str
    version: str
    description: str
    author: str
    directory: Path
    targets: tuple[str, ...] = VALID_CLIENTS
    skills: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    raw_mcp: dict[str, dict[str, Any]] = field(default_factory=dict)
    has_hooks: bool = False
    agy_hook_script: Path | None = None
    tags: tuple[str, ...] = ()
    fetched: bool = True
    origin_registry: str = "default"
    is_native: bool = False


@dataclass(frozen=True)
class DepRule:
    subject: str
    requires: tuple[str, ...] = ()
    recommends: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProvenanceStep:
    layer_path: Path
    raw_key: str
    value: bool | str
    via_plugin: str | None = None


@dataclass(frozen=True)
class ResolvedItem:
    group: str
    key: str
    enabled: bool
    variant: str | None = None
    source_layer: Path | None = None
    via_plugin: str | None = None
    steps: tuple[ProvenanceStep, ...] = ()
    tags: tuple[str, ...] = ()
    targets: tuple[str, ...] = VALID_CLIENTS


@dataclass(frozen=True)
class MissingDep:
    required_by: str
    target: str
    hard: bool
    variant_choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedProfile:
    target_dir: Path
    home_dir: Path
    layer_files: tuple[Path, ...]
    plugins: dict[str, ResolvedItem]
    mcp: dict[str, ResolvedItem]
    skills: dict[str, ResolvedItem]
    rules: dict[str, ResolvedItem]
    whole_plugins: frozenset[str]
    decomposed_plugins: frozenset[str]
    auto_rules: frozenset[str]
    missing_deps: tuple[MissingDep, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class FileOp:
    kind: str  # "json_merge" | "text_block" | "write_text" | "symlink_dir" | "remove_path"
    path: Path
    client: str
    payload: Any = None
    list_merges: dict[str, list[Any]] = field(default_factory=dict)
    comment_style: str = "toml"  # "toml" | "markdown"
    prefix_text: str = ""
