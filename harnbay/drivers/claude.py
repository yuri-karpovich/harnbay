from __future__ import annotations

from pathlib import Path
from typing import Any

from ..catalog import Catalog
from ..models import APP_NAME, FileOp, ResolvedProfile
from ..store import Store
from .base import (
    Capabilities,
    Diagnostic,
    select_extra_rules,
    select_project_mcps,
    select_standalone_skills,
)


class ClaudeDriver:
    """Passive configuration generator for Claude Code (never invokes `claude` binary)."""

    name = "claude"
    caps = Capabilities(
        can_disable_global_in_project=True,
        shares_dot_agents_skills=False,
        supports_native_plugins=True,
    )

    def _format_mcp_entry(self, rt: dict[str, Any]) -> dict[str, Any]:
        if "url" in rt:
            return {"type": "http", "url": rt["url"]}
        return {"type": "stdio", "command": rt["command"], "args": rt["args"]}

    def plan_global(self, catalog: Catalog, base_profile: ResolvedProfile, store: Store) -> list[FileOp]:
        enabled_map: dict[str, bool] = {}
        for full_id, pspec in sorted(catalog.plugins_by_id.items()):
            if "claude" not in pspec.targets:
                continue
            is_on = (
                pspec.name in base_profile.whole_plugins
                and (base_profile.plugins[pspec.name].variant or pspec.marketplace) == pspec.marketplace
            )
            if not pspec.fetched and not is_on:
                continue
            enabled_map[full_id] = is_on
        return [
            FileOp(
                kind="json_merge",
                path=catalog.home_dir / ".claude" / "settings.json",
                client="claude",
                payload={"enabledPlugins": enabled_map},
            )
        ]

    def plan_project(
        self,
        catalog: Catalog,
        project: Path,
        profile: ResolvedProfile,
        base_profile: ResolvedProfile,
        store: Store,
    ) -> list[FileOp]:
        # 1. Project plugin overrides in .claude/settings.local.json (preserves `permissions`)
        plugin_toggles: dict[str, bool] = {}
        for pname in sorted(profile.whole_plugins - base_profile.whole_plugins):
            p_item = profile.plugins[pname]
            if "claude" in p_item.targets:
                mp = p_item.variant or catalog.plugins_by_name[pname][0].marketplace
                plugin_toggles[f"{pname}@{mp}"] = True
        for pname in sorted(base_profile.whole_plugins - profile.whole_plugins):
            b_item = base_profile.plugins[pname]
            if "claude" in b_item.targets:
                mp = b_item.variant or catalog.plugins_by_name[pname][0].marketplace
                plugin_toggles[f"{pname}@{mp}"] = False
        for pname in sorted(profile.whole_plugins & base_profile.whole_plugins):
            b_mp = base_profile.plugins[pname].variant or catalog.plugins_by_name[pname][0].marketplace
            p_mp = profile.plugins[pname].variant or catalog.plugins_by_name[pname][0].marketplace
            if b_mp != p_mp and "claude" in profile.plugins[pname].targets:
                plugin_toggles[f"{pname}@{b_mp}"] = False
                plugin_toggles[f"{pname}@{p_mp}"] = True

        direct_specs, disabled_base = select_project_mcps(
            catalog, profile, base_profile, "claude", global_additive_only=False
        )
        denied_entries = [{"serverName": srv} for srv in disabled_base]

        ops: list[FileOp] = [
            FileOp(
                kind="json_merge",
                path=project / ".claude" / "settings.local.json",
                client="claude",
                payload={"enabledPlugins": plugin_toggles} if plugin_toggles else {"enabledPlugins": {}},
                list_merges={"deniedMcpServers": denied_entries},
            )
        ]

        # 2. Standalone/variant MCPs in local project scope of ~/.claude.json
        # (Reconciler redacts history and never archives full ~/.claude.json)
        mcp_map = {
            srv: self._format_mcp_entry(store.resolve_mcp_runtime(vspec))
            for srv, vspec in direct_specs.items()
        }
        claude_json = catalog.home_dir / ".claude.json"
        if mcp_map or claude_json.is_file():
            ops.append(
                FileOp(
                    kind="json_merge",
                    path=claude_json,
                    client="claude",
                    payload={"projects": {str(project.resolve()): {"mcpServers": mcp_map}}},
                )
            )

        # 3. Decomposed/standalone skills in .claude/skills/
        skill_links = select_standalone_skills(
            catalog, profile, base_profile, "claude", global_additive_only=False
        )
        ops.append(
            FileOp(
                kind="symlink_dir",
                path=project / ".claude" / "skills",
                client="claude",
                payload=skill_links,
            )
        )

        # 4. Project-specific extra rules in .claude/rules/harnbay.md
        extra_rules = select_extra_rules(profile, base_profile)
        rules_md = catalog.render_rules_markdown(extra_rules, include_base=False) if extra_rules else ""
        ops.append(
            FileOp(
                kind="text_block",
                path=project / ".claude" / "rules" / f"{APP_NAME}.md",
                client="claude",
                payload=rules_md,
                comment_style="markdown",
            )
        )
        return ops

    def probe(self, catalog: Catalog, project: Path | None = None) -> list[Diagnostic]:
        return [
            Diagnostic(
                "claude",
                "ok",
                "ClaudeDriver is in passive config-only mode (binary execution disabled).",
            )
        ]
