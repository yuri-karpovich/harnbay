from __future__ import annotations

import json
import re
import tomllib
from typing import Any

from .models import VALID_SECTIONS, ConfigError

KEY_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SECTION_HDR_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")


def format_toml_key(key: str) -> str:
    return key if KEY_SAFE_RE.fullmatch(key) else json.dumps(key, ensure_ascii=False)


def format_toml_val(val: bool | str) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return json.dumps(val, ensure_ascii=False)


def _match_key_line(line: str, target_key: str) -> bool:
    stripped = line.lstrip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return False
    lhs = stripped.split("=", 1)[0].strip()
    if lhs == target_key:
        return True
    if lhs.startswith(('"', "'")) and len(lhs) >= 2 and lhs[0] == lhs[-1]:
        return lhs[1:-1] == target_key
    return False


def patch_harnbay_toml_text(
    existing_text: str,
    updates: dict[tuple[str, str], bool | str | None],
) -> str:
    """Update `(section, key) -> bool | '@variant' | None` while preserving comments."""
    if not updates:
        return existing_text

    by_sec: dict[str, dict[str, bool | str | None]] = {}
    for (sec, key), val in updates.items():
        if sec not in VALID_SECTIONS:
            raise ConfigError(f"Unsupported section {sec!r}.")
        by_sec.setdefault(sec, {})[key] = val

    raw_lines = existing_text.splitlines()
    sections: list[tuple[str | None, str | None, list[str]]] = []
    cur_sec: str | None = None
    cur_hdr: str | None = None
    cur_body: list[str] = []

    for ln in raw_lines:
        m = SECTION_HDR_RE.match(ln)
        if m:
            sections.append((cur_sec, cur_hdr, cur_body))
            cur_sec = m.group(1).strip().strip('"').strip("'")
            cur_hdr = ln
            cur_body = []
        else:
            cur_body.append(ln)
    sections.append((cur_sec, cur_hdr, cur_body))

    seen_sections: set[str] = set()
    lines: list[str] = []

    for sec_name, hdr_line, body in sections:
        if sec_name is None:
            lines.extend(body)
            continue

        sec_updates = by_sec.get(sec_name)
        if not sec_updates:
            lines.append(hdr_line)  # type: ignore[arg-type]
            lines.extend(body)
            continue

        seen_sections.add(sec_name)
        remaining = dict(sec_updates)
        new_body: list[str] = []
        for ln in body:
            matched_k: str | None = None
            for k in list(remaining):
                if _match_key_line(ln, k):
                    matched_k = k
                    break
            if matched_k is not None:
                val = remaining.pop(matched_k)
                if val is not None:
                    comment = ""
                    if "#" in ln:
                        rhs_part = ln.split("=", 1)[1]
                        if not rhs_part.lstrip().startswith('"') and "#" in rhs_part:
                            comment = "  #" + rhs_part.split("#", 1)[1]
                    new_body.append(f"{format_toml_key(matched_k)} = {format_toml_val(val)}{comment}")
            else:
                new_body.append(ln)

        to_append = [
            f"{format_toml_key(k)} = {format_toml_val(v)}"
            for k, v in remaining.items()
            if v is not None
        ]
        if to_append:
            ins = len(new_body)
            while ins > 0 and new_body[ins - 1].strip() == "":
                ins -= 1
            new_body[ins:ins] = to_append

        has_remaining_keys = any(
            ln.strip() and not ln.lstrip().startswith("#") for ln in new_body
        )
        has_comments = any(ln.lstrip().startswith("#") for ln in new_body)
        if has_remaining_keys or has_comments:
            lines.append(hdr_line)  # type: ignore[arg-type]
            lines.extend(new_body)

    for sec in VALID_SECTIONS:
        if sec in seen_sections or sec not in by_sec:
            continue
        new_entries = [
            f"{format_toml_key(k)} = {format_toml_val(v)}"
            for k, v in by_sec[sec].items()
            if v is not None
        ]
        if not new_entries:
            continue
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append(f"[{sec}]")
        lines.extend(new_entries)

    out = "\n".join(lines).strip()
    rendered = (out + "\n") if out else ""
    parsed = tomllib.loads(rendered) if rendered else {}
    for (sec, key), val in updates.items():
        actual = parsed.get(sec, {}).get(key)
        if val is None and actual is not None:
            raise ConfigError(f"Failed to remove {sec}.{key} cleanly (duplicate key in file?).")
        if val is not None and actual != val:
            raise ConfigError(f"Failed to verify TOML update for {sec}.{key}.")
    return rendered


def append_catalog_mcp_text(
    existing_catalog_text: str,
    *,
    name: str,
    spec: dict[str, Any],
    variant: str | None = None,
) -> str:
    header = (
        f"[mcp.{format_toml_key(name)}.variants.{format_toml_key(variant)}]"
        if variant
        else f"[mcp.{format_toml_key(name)}]"
    )
    block_lines = [header]
    for k, v in spec.items():
        if isinstance(v, str):
            block_lines.append(f"{k} = {json.dumps(v, ensure_ascii=False)}")
        elif isinstance(v, list):
            arr = ", ".join(json.dumps(x, ensure_ascii=False) for x in v)
            block_lines.append(f"{k} = [{arr}]")
        elif isinstance(v, dict):
            pairs = ", ".join(f"{format_toml_key(dk)} = {json.dumps(dv, ensure_ascii=False)}" for dk, dv in v.items())
            block_lines.append(f"{k} = {{ {pairs} }}")
    addition = "\n".join(block_lines)
    base = existing_catalog_text.rstrip()
    rendered = f"{base}\n\n{addition}\n" if base else f"{addition}\n"
    tomllib.loads(rendered)
    return rendered
