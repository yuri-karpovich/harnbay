from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any, Callable

from .catalog import Catalog, load_catalog, validate_name, validate_tag
from .models import CONFIG_FILENAME, VALID_CLIENTS, VALID_SECTIONS, ConfigError, OwnershipConflictError, RegistrySpec
from .toml_edit import SECTION_HDR_RE, format_toml_key, patch_harnbay_toml_text


def _normalize_header_name(raw_hdr_inner: str) -> str:
    parts: list[str] = []
    cur = ""
    in_q: str | None = None
    for ch in raw_hdr_inner.strip():
        if in_q:
            if ch == in_q:
                in_q = None
            else:
                cur += ch
        elif ch in ('"', "'"):
            in_q = ch
        elif ch == ".":
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return ".".join(parts)


def split_toml_sections(text: str) -> list[tuple[str | None, str | None, list[str]]]:
    sections: list[tuple[str | None, str | None, list[str]]] = []
    cur_norm: str | None = None
    cur_hdr: str | None = None
    cur_body: list[str] = []
    for ln in text.splitlines():
        m = SECTION_HDR_RE.match(ln)
        if m:
            sections.append((cur_norm, cur_hdr, cur_body))
            cur_norm = _normalize_header_name(m.group(1))
            cur_hdr = ln
            cur_body = []
        else:
            cur_body.append(ln)
    sections.append((cur_norm, cur_hdr, cur_body))
    return sections


_TOML_LINE_MAP_CACHE: dict[Path, tuple[int, int, dict[str, int]]] = {}


def find_toml_section_line(catalog_path: Path, candidates: tuple[str, ...]) -> int:
    try:
        st = catalog_path.stat()
    except OSError:
        return 1
    cached = _TOML_LINE_MAP_CACHE.get(catalog_path)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        hdr_lines = cached[2]
    else:
        hdr_lines = {}
        for lineno, ln in enumerate(catalog_path.read_text(encoding="utf-8").splitlines(), start=1):
            m = SECTION_HDR_RE.match(ln)
            if m:
                norm = _normalize_header_name(m.group(1))
                hdr_lines.setdefault(norm, lineno)
        _TOML_LINE_MAP_CACHE[catalog_path] = (st.st_mtime_ns, st.st_size, hdr_lines)

    want = [_normalize_header_name(c) for c in candidates]
    for w in want:
        if w in hdr_lines:
            return hdr_lines[w]
    prefixes = tuple(w + "." for w in want)
    for norm, lineno in hdr_lines.items():
        if norm.startswith(prefixes):
            return lineno
    return 1


def extract_and_remove_toml_sections(
    text: str,
    match_fn: Callable[[str], bool],
) -> tuple[str, str]:
    kept_lines: list[str] = []
    removed_blocks: list[str] = []
    for norm_name, hdr_line, body in split_toml_sections(text):
        if norm_name is not None and match_fn(norm_name):
            blk = "\n".join([hdr_line or "", *body]).strip()
            if blk:
                removed_blocks.append(blk)
        else:
            if hdr_line is not None:
                kept_lines.append(hdr_line)
            kept_lines.extend(body)

    kept_str = "\n".join(kept_lines).strip()
    kept_final = (kept_str + "\n") if kept_str else ""
    if kept_final:
        tomllib.loads(kept_final)
    extracted_final = ("\n\n".join(removed_blocks) + "\n") if removed_blocks else ""
    return kept_final, extracted_final


def replace_toml_sections(
    text: str,
    match_fn: Callable[[str], bool],
    new_snippet: str,
) -> str:
    clean_snippet = new_snippet.strip()
    if clean_snippet:
        tomllib.loads(clean_snippet + "\n")
    out_lines: list[str] = []
    inserted = False
    for norm_name, hdr_line, body in split_toml_sections(text):
        if norm_name is not None and match_fn(norm_name):
            if not inserted and clean_snippet:
                if out_lines and out_lines[-1].strip() != "":
                    out_lines.append("")
                out_lines.extend(clean_snippet.splitlines())
                out_lines.append("")
                inserted = True
            continue
        if hdr_line is not None:
            out_lines.append(hdr_line)
        out_lines.extend(body)
    if not inserted and clean_snippet:
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        out_lines.extend(clean_snippet.splitlines())
    rendered = "\n".join(out_lines).strip()
    final_txt = (rendered + "\n") if rendered else ""
    if final_txt:
        tomllib.loads(final_txt)
    return final_txt


def _upsert_key_in_section(
    text: str,
    target_norm_section: str,
    key_name: str,
    rendered_rhs: str | None,
) -> tuple[str, bool]:
    """Update or insert `key_name = rendered_rhs` inside `target_norm_section` if that section exists."""
    sections = split_toml_sections(text)
    found_section = False
    out_lines: list[str] = []

    for norm_name, hdr_line, body in sections:
        if norm_name != target_norm_section:
            if hdr_line is not None:
                out_lines.append(hdr_line)
            out_lines.extend(body)
            continue

        found_section = True
        new_body: list[str] = []
        matched = False
        for ln in body:
            stripped = ln.lstrip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                lhs = stripped.split("=", 1)[0].strip().strip('"').strip("'")
                if lhs == key_name:
                    matched = True
                    if rendered_rhs is not None:
                        new_body.append(f"{format_toml_key(key_name)} = {rendered_rhs}")
                    continue
            new_body.append(ln)

        if not matched and rendered_rhs is not None:
            ins = len(new_body)
            while ins > 0 and new_body[ins - 1].strip() == "":
                ins -= 1
            new_body.insert(ins, f"{format_toml_key(key_name)} = {rendered_rhs}")

        has_keys = any(ln.strip() and not ln.lstrip().startswith("#") for ln in new_body)
        has_comments = any(ln.lstrip().startswith("#") for ln in new_body)
        if has_keys or has_comments:
            out_lines.append(hdr_line or f"[{target_norm_section}]")
            out_lines.extend(new_body)

    rendered = "\n".join(out_lines).strip()
    final_txt = (rendered + "\n") if rendered else ""
    if final_txt:
        tomllib.loads(final_txt)
    return final_txt, found_section


def create_native_rule(
    catalog: Catalog,
    *,
    reg_name: str | None = None,
    rule_name: str,
    variant: str | None = None,
    tags: list[str] | None = None,
    body: str | None = None,
) -> tuple[Path, RegistrySpec]:
    validate_name(rule_name, "rule")
    if variant is not None:
        validate_name(variant, f"variant of rules.{rule_name}")
    clean_tags = [validate_tag(t.lstrip("#"), "rule tag") for t in (tags or []) if t.lstrip("#")]

    reg = catalog.default_write_registry(reg_name)
    existing = catalog.rules.get(rule_name)
    if existing is not None:
        if variant is None and "default" in existing.variants and existing.variants["default"].origin_registry == reg.name:
            raise OwnershipConflictError(f"Rule {rule_name!r} already exists in registry {reg.name!r}.")
        if variant is not None and variant in existing.variants and existing.variants[variant].origin_registry == reg.name:
            raise OwnershipConflictError(f"Rule {rule_name}@{variant} already exists in registry {reg.name!r}.")
        if variant is not None and "default" in existing.variants:
            raise ConfigError(
                f"Rule {rule_name!r} is currently a single-variant rule; convert it to variants before adding @{variant}."
            )
        if variant is None and set(existing.variants.keys()) - {"default"}:
            raise ConfigError(f"Rule {rule_name!r} already uses @variants; specify a variant name.")

    filename = f"{rule_name}-{variant}.md" if variant else f"{rule_name}.md"
    md_path = (reg.root_dir / "rules" / filename).resolve()
    if md_path.exists():
        raise OwnershipConflictError(f"Rule file already exists: {md_path}")

    hdr = (
        f"[rules.{format_toml_key(rule_name)}.variants.{format_toml_key(variant)}]"
        if variant
        else f"[rules.{format_toml_key(rule_name)}]"
    )
    rel_str = f"./rules/{filename}"
    block_lines = [hdr, f"path = {json.dumps(rel_str, ensure_ascii=False)}"]
    if clean_tags:
        arr = ", ".join(json.dumps(t, ensure_ascii=False) for t in clean_tags)
        block_lines.append(f"tags = [{arr}]")

    cur_cat = reg.catalog_path.read_text(encoding="utf-8") if reg.catalog_path.is_file() else ""
    new_cat = (cur_cat.rstrip() + "\n\n" + "\n".join(block_lines) + "\n") if cur_cat.strip() else ("\n".join(block_lines) + "\n")

    title = rule_name.replace("-", " ").title() + (f" ({variant})" if variant else "")
    initial_md = body if body is not None else f"# {title}\n\n- \n"

    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(initial_md, encoding="utf-8")
    try:
        load_catalog(catalog.catalog_path, home_dir=catalog.home_dir, file_overrides={reg.catalog_path.resolve(): new_cat})
    except Exception:
        md_path.unlink(missing_ok=True)
        raise
    reg.catalog_path.write_text(new_cat, encoding="utf-8")
    return md_path, reg


def set_item_tags_in_registry(
    catalog: Catalog,
    *,
    reg_name: str | None = None,
    section: str,
    key: str,
    tags: list[str],
    variant: str | None = None,
) -> RegistrySpec:
    if section not in VALID_SECTIONS:
        raise ConfigError(f"Unsupported section {section!r}.")
    clean_tags = [validate_tag(t.lstrip("#"), "tag") for t in tags if t.lstrip("#")]
    arr_rhs = "[" + ", ".join(json.dumps(t, ensure_ascii=False) for t in clean_tags) + "]"

    # Default to the item's origin registry when native and reg_name is omitted
    chosen_reg_name = reg_name
    if chosen_reg_name is None:
        if section == "rules" and key in catalog.rules:
            vspec = catalog.rules[key].get_variant(variant)
            if vspec.is_native and any(r.name == vspec.origin_registry for r in catalog.registries):
                chosen_reg_name = vspec.origin_registry
        elif section == "mcp" and key in catalog.mcp:
            mentry = catalog.mcp[key]
            vk = variant or mentry.default_variant or next(iter(mentry.variants))
            if vk in mentry.variants and mentry.variants[vk].is_native:
                cand_r = mentry.variants[vk].origin_registry
                if any(r.name == cand_r for r in catalog.registries):
                    chosen_reg_name = cand_r

    reg = catalog.default_write_registry(chosen_reg_name)
    cur_cat = reg.catalog_path.read_text(encoding="utf-8") if reg.catalog_path.is_file() else ""

    target_native_sec: str | None = None
    if section in ("rules", "mcp"):
        if variant and variant != "default":
            target_native_sec = f"{section}.{key}.variants.{variant}"
        else:
            target_native_sec = f"{section}.{key}"

    new_cat = cur_cat
    updated_in_place = False
    if target_native_sec is not None:
        rhs_or_none = arr_rhs if clean_tags else None
        cand_cat, found = _upsert_key_in_section(cur_cat, target_native_sec, "tags", rhs_or_none)
        if found:
            new_cat = cand_cat
            updated_in_place = True

    if not updated_in_place:
        # Write into `[tags.<section>]` (works for plugins, skills, and cross-registry overrides!)
        tags_sec = f"tags.{section}"
        cand_cat, found = _upsert_key_in_section(cur_cat, tags_sec, key, arr_rhs)
        if found:
            new_cat = cand_cat
        else:
            blk = f"[{tags_sec}]\n{format_toml_key(key)} = {arr_rhs}\n"
            new_cat = (cur_cat.rstrip() + "\n\n" + blk) if cur_cat.strip() else blk

    load_catalog(catalog.catalog_path, home_dir=catalog.home_dir, file_overrides={reg.catalog_path.resolve(): new_cat})
    reg.catalog_path.write_text(new_cat, encoding="utf-8")
    return reg


def set_item_targets_in_registry(
    catalog: Catalog,
    *,
    reg_name: str | None = None,
    section: str,
    key: str,
    targets: list[str],
) -> tuple[RegistrySpec, tuple[str, ...]]:
    if section not in ("skills", "plugins"):
        raise ConfigError(f"Driver targets can only be restricted on skills or plugins (got {section}.{key}).")

    norm_in = [t.strip().lower() for t in targets if t.strip()]
    if not norm_in or norm_in == ["all"]:
        clean_targets: tuple[str, ...] = VALID_CLIENTS
        clear_override = True
    else:
        bad = [c for c in norm_in if c not in VALID_CLIENTS]
        if bad:
            raise ConfigError(f"Unknown client driver(s) {bad!r}; valid drivers: {', '.join(VALID_CLIENTS)} (or 'all').")
        clean_targets = tuple(dict.fromkeys(norm_in))
        clear_override = set(clean_targets) == set(VALID_CLIENTS)

    chosen_reg_name = reg_name
    if chosen_reg_name is None:
        if section == "skills" and key in catalog.skills:
            cand_r = catalog.skills[key].origin_registry
            if any(r.name == cand_r for r in catalog.registries):
                chosen_reg_name = cand_r
        elif section == "plugins" and key in catalog.plugins_by_name:
            cand_r = catalog.plugins_by_name[key][0].origin_registry
            if any(r.name == cand_r for r in catalog.registries):
                chosen_reg_name = cand_r

    reg = catalog.default_write_registry(chosen_reg_name)
    cur_cat = reg.catalog_path.read_text(encoding="utf-8") if reg.catalog_path.is_file() else ""
    parsed_cur = tomllib.loads(cur_cat) if cur_cat.strip() else {}
    map_field = "skill_targets" if section == "skills" else "plugin_targets"
    subtable_name = f"compat.{map_field}"

    rhs_val = "[" + ", ".join(json.dumps(c, ensure_ascii=False) for c in clean_targets) + "]"
    sections = split_toml_sections(cur_cat)
    has_subtable = any(n == subtable_name for n, _, _ in sections)
    has_inline_in_compat = (
        not has_subtable
        and isinstance(parsed_cur.get("compat"), dict)
        and map_field in parsed_cur["compat"]
        and any(n == "compat" and any(ln.lstrip().startswith(map_field) for ln in b) for n, _, b in sections)
    )

    if has_inline_in_compat:
        cur_map = dict(parsed_cur["compat"].get(map_field, {}))
        if clear_override:
            cur_map.pop(key, None)
        else:
            cur_map[key] = list(clean_targets)
        if cur_map:
            inline_pairs = ", ".join(
                f"{format_toml_key(mk)} = [" + ", ".join(json.dumps(x, ensure_ascii=False) for x in mv) + "]"
                for mk, mv in cur_map.items()
            )
            inline_rhs: str | None = f"{{ {inline_pairs} }}"
        else:
            inline_rhs = None
        new_cat, _ = _upsert_key_in_section(cur_cat, "compat", map_field, inline_rhs)
    else:
        cand_cat, found = _upsert_key_in_section(cur_cat, subtable_name, key, None if clear_override else rhs_val)
        if found:
            new_cat = cand_cat
        elif clear_override:
            new_cat = cur_cat
        else:
            blk = f"[{subtable_name}]\n{format_toml_key(key)} = {rhs_val}\n"
            new_cat = (cur_cat.rstrip() + "\n\n" + blk) if cur_cat.strip() else blk

    load_catalog(catalog.catalog_path, home_dir=catalog.home_dir, file_overrides={reg.catalog_path.resolve(): new_cat})
    reg.catalog_path.write_text(new_cat, encoding="utf-8")
    return reg, clean_targets


def _match_item_headers(section: str, key: str, variant: str | None) -> Callable[[str], bool]:
    if variant and variant != "default":
        exact = f"{section}.{key}.variants.{variant}"
        return lambda norm: norm == exact or norm.startswith(exact + ".")
    base = f"{section}.{key}"
    return lambda norm: norm == base or norm.startswith(base + ".")


def move_native_item_between_registries(
    catalog: Catalog,
    *,
    section: str,
    key: str,
    dst_reg_name: str,
    variant: str | None = None,
) -> dict[str, Any]:
    if section not in ("rules", "mcp"):
        raise ConfigError(
            f"Only native rules and MCP definitions belong to registries (got {section}.{key}; plugins and skills live in marketplaces)."
        )
    dst_reg = catalog.default_write_registry(dst_reg_name)

    if section == "rules":
        rentry = catalog.rules.get(key)
        if rentry is None:
            raise ConfigError(f"Unknown rule {key!r}.")
        target_vars = (
            [rentry.variants[variant]]
            if (variant and variant in rentry.variants)
            else list(rentry.variants.values())
        )
        if variant and variant not in rentry.variants:
            raise ConfigError(f"Unknown variant @{variant} for rules.{key}.")
        if any(not v.is_native for v in target_vars):
            raise ConfigError(f"rules.{key} is not a native registry rule.")
        origins = {v.origin_registry for v in target_vars}
        if len(origins) > 1:
            opts = ", ".join(f"@{v.variant} ({v.origin_registry})" for v in target_vars)
            raise ConfigError(f"rules.{key} has variants split across registries ({opts}); specify @variant to move.")
        src_reg = catalog.default_write_registry(next(iter(origins)))
        if src_reg.name == dst_reg.name:
            raise ConfigError(f"rules.{key} is already in registry {dst_reg.name!r}.")

        src_cat_txt = src_reg.catalog_path.read_text(encoding="utf-8")
        new_src_txt, extracted_blk = extract_and_remove_toml_sections(
            src_cat_txt, _match_item_headers("rules", key, variant if len(rentry.variants) > 1 or variant else None)
        )
        if not extracted_blk.strip():
            raise ConfigError(f"rules.{key} is defined via legacy [sources.rules] in {src_reg.catalog_path}; migrate to [rules.{key}] first.")

        copied_pairs: list[tuple[Path, Path]] = []
        for vspec in target_vars:
            rel = vspec.path.relative_to(src_reg.root_dir)
            dst_file = (dst_reg.root_dir / rel).resolve()
            if dst_file.exists():
                raise OwnershipConflictError(f"Target rule file already exists in {dst_reg.name}: {dst_file}")
            copied_pairs.append((vspec.path, dst_file))

        dst_cat_txt = dst_reg.catalog_path.read_text(encoding="utf-8")
        new_dst_txt = (dst_cat_txt.rstrip() + "\n\n" + extracted_blk) if dst_cat_txt.strip() else extracted_blk

        for src_f, dst_f in copied_pairs:
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)
        try:
            load_catalog(
                catalog.catalog_path,
                home_dir=catalog.home_dir,
                file_overrides={
                    src_reg.catalog_path.resolve(): new_src_txt,
                    dst_reg.catalog_path.resolve(): new_dst_txt,
                },
            )
        except Exception:
            for _, dst_f in copied_pairs:
                dst_f.unlink(missing_ok=True)
            raise

        src_reg.catalog_path.write_text(new_src_txt, encoding="utf-8")
        dst_reg.catalog_path.write_text(new_dst_txt, encoding="utf-8")
        for src_f, _ in copied_pairs:
            src_f.unlink(missing_ok=True)
        return {
            "item": f"rules.{key}" + (f"@{variant}" if variant else ""),
            "from_registry": src_reg.name,
            "to_registry": dst_reg.name,
            "moved_files": [str(dst_f) for _, dst_f in copied_pairs],
            "warnings": [],
        }

    # section == "mcp"
    mentry = catalog.mcp.get(key)
    if mentry is None or not mentry.declared_in_catalog:
        raise ConfigError(f"mcp.{key} is not a native registry MCP definition (plugins own their bundled .mcp.json).")
    target_mvars = (
        [mentry.variants[variant]]
        if (variant and variant in mentry.variants)
        else list(mentry.variants.values())
    )
    if variant and variant not in mentry.variants:
        raise ConfigError(f"Unknown variant @{variant} for mcp.{key}.")
    origins = {v.origin_registry for v in target_mvars}
    if len(origins) > 1:
        opts = ", ".join(f"@{v.variant} ({v.origin_registry})" for v in target_mvars)
        raise ConfigError(f"mcp.{key} has variants split across registries ({opts}); specify @variant to move.")
    src_reg = catalog.default_write_registry(next(iter(origins)))
    if src_reg.name == dst_reg.name:
        raise ConfigError(f"mcp.{key} is already in registry {dst_reg.name!r}.")

    src_cat_txt = src_reg.catalog_path.read_text(encoding="utf-8")
    new_src_txt, extracted_blk = extract_and_remove_toml_sections(
        src_cat_txt, _match_item_headers("mcp", key, variant if len(mentry.variants) > 1 or variant else None)
    )
    if not extracted_blk.strip():
        raise ConfigError(f"Could not locate [mcp.{key}] block in {src_reg.catalog_path}.")

    dst_cat_txt = dst_reg.catalog_path.read_text(encoding="utf-8")
    new_dst_txt = (dst_cat_txt.rstrip() + "\n\n" + extracted_blk) if dst_cat_txt.strip() else extracted_blk
    load_catalog(
        catalog.catalog_path,
        home_dir=catalog.home_dir,
        file_overrides={
            src_reg.catalog_path.resolve(): new_src_txt,
            dst_reg.catalog_path.resolve(): new_dst_txt,
        },
    )
    src_reg.catalog_path.write_text(new_src_txt, encoding="utf-8")
    dst_reg.catalog_path.write_text(new_dst_txt, encoding="utf-8")

    warns: list[str] = []
    for mv in target_mvars:
        if mv.runner and mv.runner in catalog.runners:
            r_reg_name = catalog.runners[mv.runner].origin_registry
            r_specs = [r for r in catalog.registries if r.name == r_reg_name]
            if r_specs and r_specs[0].priority > dst_reg.priority:
                warns.append(
                    f"mcp.{key} uses runner {mv.runner!r} from higher-priority registry {r_reg_name!r} (p{r_specs[0].priority})."
                )
    return {
        "item": f"mcp.{key}" + (f"@{variant}" if variant else ""),
        "from_registry": src_reg.name,
        "to_registry": dst_reg.name,
        "moved_files": [],
        "warnings": warns,
    }


def find_project_toml_references(
    toml_dirs: list[Path],
    section: str,
    key: str,
    variant: str | None = None,
) -> list[Path]:
    hits: list[Path] = []
    for d in toml_dirs:
        fp = d / CONFIG_FILENAME
        if not fp.is_file():
            continue
        try:
            doc = tomllib.loads(fp.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            continue
        sec_tbl = doc.get(section)
        if not isinstance(sec_tbl, dict) or key not in sec_tbl:
            continue
        val = sec_tbl[key]
        if variant and variant != "default":
            if val == f"@{variant}":
                hits.append(fp)
        else:
            hits.append(fp)
    return hits


def delete_native_item_from_registry(
    catalog: Catalog,
    *,
    toml_dirs: list[Path],
    section: str,
    key: str,
    variant: str | None = None,
    clean_project_refs: bool = False,
) -> dict[str, Any]:
    if section not in ("rules", "mcp"):
        raise ConfigError(
            f"Only native rules and MCP definitions can be deleted from a registry (got {section}.{key})."
        )
    refs = find_project_toml_references(toml_dirs, section, key, variant)
    if refs and not clean_project_refs:
        ref_list = ", ".join(str(p) for p in refs[:4])
        raise OwnershipConflictError(
            f"{section}.{key}" + (f"@{variant}" if variant else "")
            + f" is referenced in {len(refs)} {CONFIG_FILENAME} file(s) ({ref_list}); confirm cleanup or pass --clean-refs."
        )

    project_patches: dict[Path, str] = {}
    for fp in refs:
        cur = fp.read_text(encoding="utf-8")
        project_patches[fp] = patch_harnbay_toml_text(cur, {(section, key): None})

    removed_files: list[str] = []
    if section == "rules":
        rentry = catalog.rules.get(key)
        if rentry is None:
            raise ConfigError(f"Unknown rule {key!r}.")
        vspecs = [rentry.variants[variant]] if (variant and variant in rentry.variants) else list(rentry.variants.values())
        if variant and variant not in rentry.variants:
            raise ConfigError(f"Unknown variant @{variant} for rules.{key}.")
        if any(not v.is_native for v in vspecs):
            raise ConfigError(f"rules.{key} is not a native registry rule.")
        origins = {v.origin_registry for v in vspecs}
        if len(origins) > 1:
            raise ConfigError(f"rules.{key} spans multiple registries; specify @variant to delete.")
        src_reg = catalog.default_write_registry(next(iter(origins)))
        src_txt = src_reg.catalog_path.read_text(encoding="utf-8")
        new_txt, extracted = extract_and_remove_toml_sections(
            src_txt, _match_item_headers("rules", key, variant if len(rentry.variants) > 1 or variant else None)
        )
        if not extracted.strip():
            raise ConfigError(f"Could not remove [rules.{key}] from {src_reg.catalog_path}.")
        load_catalog(catalog.catalog_path, home_dir=catalog.home_dir, file_overrides={src_reg.catalog_path.resolve(): new_txt})
        src_reg.catalog_path.write_text(new_txt, encoding="utf-8")
        for vs in vspecs:
            if vs.path.is_file() and vs.path.is_relative_to(src_reg.root_dir):
                vs.path.unlink()
                removed_files.append(str(vs.path))
        return {
            "registry": src_reg.name,
            "catalog": str(src_reg.catalog_path),
            "removed_files": removed_files,
            "project_patches": project_patches,
        }

    # section == "mcp"
    mentry = catalog.mcp.get(key)
    if mentry is None or not mentry.declared_in_catalog:
        raise ConfigError(f"mcp.{key} is bundled by a plugin, not declared natively in catalog.toml.")
    vspecs_m = [mentry.variants[variant]] if (variant and variant in mentry.variants) else list(mentry.variants.values())
    if variant and variant not in mentry.variants:
        raise ConfigError(f"Unknown variant @{variant} for mcp.{key}.")
    origins = {v.origin_registry for v in vspecs_m}
    if len(origins) > 1:
        raise ConfigError(f"mcp.{key} spans multiple registries; specify @variant to delete.")
    src_reg = catalog.default_write_registry(next(iter(origins)))
    src_txt = src_reg.catalog_path.read_text(encoding="utf-8")
    new_txt, extracted = extract_and_remove_toml_sections(
        src_txt, _match_item_headers("mcp", key, variant if len(mentry.variants) > 1 or variant else None)
    )
    if not extracted.strip():
        raise ConfigError(f"Could not remove [mcp.{key}] from {src_reg.catalog_path}.")
    load_catalog(catalog.catalog_path, home_dir=catalog.home_dir, file_overrides={src_reg.catalog_path.resolve(): new_txt})
    src_reg.catalog_path.write_text(new_txt, encoding="utf-8")
    return {
        "registry": src_reg.name,
        "catalog": str(src_reg.catalog_path),
        "removed_files": [],
        "project_patches": project_patches,
    }


def _render_toml_inline_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_render_toml_inline_value(x) for x in val) + "]"
    if isinstance(val, dict):
        inner = ", ".join(f"{format_toml_key(str(k))} = {_render_toml_inline_value(v)}" for k, v in val.items())
        return "{ " + inner + " }"
    raise ConfigError(f"Unsupported TOML inline value: {val!r}")


def update_marketplace_pick_in_registry(
    catalog: Catalog,
    *,
    mp_name: str,
    pick_specs: list[str],
    reg_name: str | None = None,
    toml_dirs: list[Path] | None = None,
) -> tuple[RegistrySpec, tuple[str, ...]]:
    """Update or clear `pick = [...]` on `[sources.marketplaces.<mp_name>]`."""
    mp_src = catalog.marketplaces.get(mp_name)
    if mp_src is None:
        raise ConfigError(f"Unknown marketplace {mp_name!r}.")
    reg = catalog.default_write_registry(reg_name or mp_src.origin_registry)
    cur_txt = reg.catalog_path.read_text(encoding="utf-8") if reg.catalog_path.is_file() else ""
    raw_doc = tomllib.loads(cur_txt) if cur_txt.strip() else {}
    mp_tbl = raw_doc.get("sources", {}).get("marketplaces", {}) if isinstance(raw_doc.get("sources"), dict) else {}
    if not isinstance(mp_tbl, dict) or mp_name not in mp_tbl or not isinstance(mp_tbl[mp_name], dict):
        raise ConfigError(f"Marketplace {mp_name!r} is not declared in {reg.catalog_path}.")

    mp_cfg: dict[str, Any] = dict(mp_tbl[mp_name])
    filter_key = next((fk for fk in ("include", "plugins", "pick") if fk in mp_cfg), "pick")
    current_active = (
        list(mp_src.pick)
        if mp_src.pick
        else sorted(p.name for p in catalog.plugins_by_id.values() if p.marketplace == mp_name)
    )
    tokens = [t.strip() for t in pick_specs if t.strip()]

    if not tokens or (len(tokens) == 1 and tokens[0].lower() in ("all", "*")):
        for fk in ("pick", "include", "plugins"):
            mp_cfg.pop(fk, None)
        final_pick: tuple[str, ...] = ()
    elif all(t.startswith(("+", "-", "~")) for t in tokens):
        working = list(current_active)
        for tok in tokens:
            op, pname = tok[0], validate_name(tok[1:].strip(), "plugin")
            if op == "+":
                if pname not in working:
                    working.append(pname)
            else:
                if toml_dirs:
                    refs = find_project_toml_references(toml_dirs, "plugins", pname)
                    if refs:
                        raise OwnershipConflictError(
                            f"Cannot remove {pname!r} from registry while enabled in {refs[0]}; disable it there first."
                        )
                working = [x for x in working if x != pname]
        if not working:
            raise ConfigError("Marketplace plugin list cannot be empty; use 'all' to include all local plugins.")
        for fk in ("pick", "include", "plugins"):
            if fk != filter_key:
                mp_cfg.pop(fk, None)
        mp_cfg[filter_key] = working
        final_pick = tuple(working)
    else:
        explicit = list(dict.fromkeys(validate_name(t, "plugin") for t in tokens))
        if toml_dirs:
            removed = set(current_active) - set(explicit)
            for r_pl in sorted(removed):
                refs = find_project_toml_references(toml_dirs, "plugins", r_pl)
                if refs:
                    raise OwnershipConflictError(
                        f"Cannot remove {r_pl!r} from registry while enabled in {refs[0]}; disable it there first."
                    )
        for fk in ("pick", "include", "plugins"):
            if fk != filter_key:
                mp_cfg.pop(fk, None)
        mp_cfg[filter_key] = explicit
        final_pick = tuple(explicit)

    rendered_inline = _render_toml_inline_value(mp_cfg)
    new_txt, found = _upsert_key_in_section(cur_txt, "sources.marketplaces", mp_name, rendered_inline)
    if not found:
        raise ConfigError(f"[sources.marketplaces] section not found in {reg.catalog_path}.")
    load_catalog(catalog.catalog_path, home_dir=catalog.home_dir, file_overrides={reg.catalog_path.resolve(): new_txt})
    reg.catalog_path.write_text(new_txt, encoding="utf-8")
    return reg, final_pick
