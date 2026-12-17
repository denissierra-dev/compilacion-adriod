#!/usr/bin/env python3
"""Static provider/dependency inventory for a selective AOSP checkout.

This is a preflight aid, not a replacement for Soong: dynamic generators,
product-variable branches, namespaces, and versioned AIDL backends are reported
as such and remain subject to the official `m nothing` validation.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote
import xml.etree.ElementTree as ET


DEPENDENCY_PROPERTIES = {
    "defaults", "static_libs", "shared_libs", "whole_static_libs",
    "header_libs", "generated_headers", "generated_sources",
    "export_generated_headers", "export_generated_sources", "required",
    "runtime_libs", "data_libs", "data_bins", "native_binaries", "tools", "plugins", "licenses",
    "default_applicable_licenses", "imports", "aidl_interfaces",
}
def tokenize(text: str) -> list[str]:
    """Remove comments and tokenize the Blueprint subset needed for indexing."""
    tokens: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i + 2)
            i = n if end < 0 else end + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif c == '"':
            j, value = i + 1, []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    value.extend((text[j], text[j + 1])); j += 2
                elif text[j] == '"':
                    j += 1; break
                else:
                    value.append(text[j]); j += 1
            tokens.append('"' + ''.join(value) + '"')
            i = j
        elif c.isalnum() or c in "_.$-":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "_.$-/"):
                j += 1
            tokens.append(text[i:j]); i = j
        else:
            tokens.append(c); i += 1
    return tokens


def string_value(token: str) -> str | None:
    if len(token) >= 2 and token[0] == token[-1] == '"':
        return token[1:-1]
    return None


def top_level_modules(tokens: list[str]):
    """Yield (module type, balanced body tokens) for root Blueprint objects."""
    i = 0
    while i + 1 < len(tokens):
        typ = tokens[i]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", typ) or tokens[i + 1] != "{":
            i += 1
            continue
        start, depth, j = i + 2, 1, i + 2
        while j < len(tokens) and depth:
            if tokens[j] == "{": depth += 1
            elif tokens[j] == "}": depth -= 1
            j += 1
        yield typ, tokens[start:j - 1]
        i = j


def direct_property_strings(body: list[str], wanted: set[str]):
    """Read direct string properties without attributing nested properties to the module."""
    refs: list[tuple[str, str]] = []
    i = 0
    while i < len(body):
        t = body[i]
        if t in {"{", "["}:
            opening, closing = t, "}" if t == "{" else "]"
            depth, j = 1, i + 1
            while j < len(body) and depth:
                if body[j] == opening: depth += 1
                elif body[j] == closing: depth -= 1
                j += 1
            i = j
            continue
        if t in wanted and i + 1 < len(body) and body[i + 1] == ":":
            prop, j = t, i + 2
            if j < len(body) and body[j] == "[":
                level, object_depth, j = 1, 0, j + 1
                while j < len(body) and level:
                    if body[j] == "[": level += 1
                    elif body[j] == "]": level -= 1
                    elif body[j] == "{": object_depth += 1
                    elif body[j] == "}": object_depth -= 1
                    elif level == 1 and object_depth == 0:
                        val = string_value(body[j])
                        if val is not None: refs.append((prop, val))
                    j += 1
                i = j
                continue
            val = string_value(body[j]) if j < len(body) else None
            if val is not None:
                refs.append((prop, val))
            elif j < len(body) and body[j] in {"{", "["}:
                opening, closing = body[j], "}" if body[j] == "{" else "]"
                depth, j = 1, j + 1
                while j < len(body) and depth:
                    if body[j] == opening: depth += 1
                    elif body[j] == closing: depth -= 1
                    j += 1
                i = j
                continue
        i += 1
    return refs


def parse_project_manifest(manifest: Path):
    root = ET.parse(manifest).getroot()
    revision = root.find("default")
    expected = "refs/tags/android-vts-17.2_r1"
    if revision is None or revision.attrib.get("revision") != expected:
        actual = None if revision is None else revision.attrib.get("revision")
        raise ValueError(f"manifest revision must be {expected}; got {actual!r}")
    return [(p.attrib["path"], p.attrib.get("name", "")) for p in root.findall("project")]


def build_aidl_symbols(root: Path, project_paths: list[str]):
    symbols: dict[str, list[str]] = defaultdict(list)
    imports: list[tuple[str, str, int]] = []
    for project in project_paths:
        base = root / project
        if not base.is_dir():
            continue
        for aidl in base.rglob("*.aidl"):
            try: text = aidl.read_text(errors="replace")
            except OSError: continue
            text = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
            package = re.search(r"\bpackage\s+([\w.]+)\s*;", text)
            if package:
                for name in re.findall(r"\b(?:interface|parcelable|enum|union)\s+(\w+)", text):
                    symbols[package.group(1) + "." + name].append(str(aidl.relative_to(root)))
            for lineno, line in enumerate(text.splitlines(), 1):
                m = re.match(r"\s*import\s+(?:static\s+)?([\w.]+)\s*;", line)
                if m:
                    imports.append((str(aidl.relative_to(root)), m.group(1), lineno))
    return symbols, imports


def audit(top: Path, manifest: Path, revision: str):
    projects = parse_project_manifest(manifest)
    definitions: dict[str, list[dict]] = defaultdict(list)
    references: list[dict] = []
    namespaces: list[dict] = []
    missing_projects = []
    seen_bp = 0
    for project, repo_name in projects:
        base = top / project
        if not base.is_dir():
            missing_projects.append(project)
            continue
        for bp in base.rglob("Android.bp"):
            seen_bp += 1
            rel = str(bp.relative_to(top))
            toks = tokenize(bp.read_text(errors="replace"))
            for typ, body in top_level_modules(toks):
                name = next((value for _, value in direct_property_strings(body, {"name"})), None)
                display_name = name or f"<{typ}:{rel}>"
                item = {"name": display_name, "type": typ, "file": rel, "project": project}
                if name:
                    definitions[name].append(item)
                if typ == "soong_namespace":
                    namespaces.append({**item, "directory": str(bp.parent.relative_to(top)), "imports": [v for p, v in direct_property_strings(body, {"imports"})]})
                for prop, value in direct_property_strings(body, DEPENDENCY_PROPERTIES):
                    if typ == "soong_namespace" and prop == "imports":
                        continue
                    if value.startswith(":"):
                        value = value[1:]
                    if value and not value.startswith("__"):
                        references.append({"from": display_name, "file": rel, "property": prop, "to": value})

        # Legacy Make modules can satisfy names referenced by Blueprint modules.
        for mk in base.rglob("Android.mk"):
            try: text = mk.read_text(errors="replace")
            except OSError: continue
            text = re.sub(r"\\\n", "", text)
            for name in re.findall(r"(?m)^\s*LOCAL_MODULE\s*:?=\s*([A-Za-z0-9_.+-]+)\s*(?:#.*)?$", text):
                definitions[name].append({"name": name, "type": "Android.mk", "file": str(mk.relative_to(top)), "project": project})

    # The service-fuzzer registry is consumed globally by a Soong mutator.
    fuzzer_registry = []
    for go in (top / "system/sepolicy").rglob("service_fuzzer_bindings.go") if (top / "system/sepolicy").exists() else []:
        text = go.read_text(errors="replace")
        fuzzer_registry.extend((str(go.relative_to(top)), f) for f in sorted(set(re.findall(r'"([\w.\-]+_fuzzer)"', text))))

    providers = set(definitions)
    aidl_interfaces = {name for name, mods in definitions.items() if any(m["type"] == "aidl_interface" for m in mods)}
    hidl_interfaces = {name for name, mods in definitions.items() if any(m["type"] == "hidl_interface" for m in mods)}
    missing_refs = []
    generated_suffix = re.compile(r"(?:-V\d+(?:-\d+)?(?:-(?:ndk|cpp|java|rust)(?:-source)?)?|-(?:ndk|cpp|java|rust)(?:-source)?|_gen|_generated|_headers|_sources|\.srcjar)$")
    data_asset = re.compile(r"\.(?:ttf|ttc|otf|otc|png|jpg|jpeg|webp|xml|json|pem|crt|cer|der|bin|dat)$", re.I)
    for ref in references:
        target = ref["to"]
        if target in providers:
            continue
        # Soong-qualified references use //namespace:module. The provider map
        # is keyed by the module name, independent of its namespace spelling.
        if target.startswith("//") and ":" in target:
            namespace, qualified_name = target[2:].split(":", 1)
            if qualified_name in providers:
                continue
            ref["namespace"] = namespace
            ref["qualified_module"] = qualified_name
        if ref["property"] == "imports":
            ref["classification"] = "AIDL package import; resolve through aidl_interface/Soong"
            missing_refs.append(ref)
            continue
        if ref["property"] == "required" and data_asset.search(target):
            ref["classification"] = "required data asset; not a module-provider repository candidate"
            missing_refs.append(ref)
            continue
        generated = False
        for base in aidl_interfaces:
            if target.startswith(base) and generated_suffix.fullmatch(target[len(base):]):
                generated = True
                break
        if not generated:
            for base in hidl_interfaces:
                if target.startswith(base) and target[len(base):].startswith(("_", "-")):
                    generated = True
                    break
        if target in {"libc", "libm", "libdl", "liblog", "libandroid", "libz", "libc++"}:
            continue
        missing_refs.append({**ref, "classification": "generated AIDL/HIDL backend; Soong provider resolution required" if generated else "unresolved static provider candidate"})

    missing_fuzzers = [
        {"file": f, "module": name}
        for f, name in fuzzer_registry if name not in providers
    ]
    aidl_symbols, aidl_imports = build_aidl_symbols(top, [p for p, _ in projects])
    missing_aidl = [
        {"file": f, "line": n, "import": name}
        for f, name, n in aidl_imports if name not in aidl_symbols
    ]
    provider_candidates = sorted({x["to"] for x in missing_refs
                                  if x["classification"] == "unresolved static provider candidate"})
    classification_counts: dict[str, int] = defaultdict(int)
    for item in missing_refs:
        classification_counts[item["classification"]] += 1
    return {
        "revision": revision,
        "manifest": str(manifest),
        "project_count": len(projects),
        "missing_project_checkouts": missing_projects,
        "android_bp_files_indexed": seen_bp,
        "module_definition_count": sum(map(len, definitions.values())),
        "unique_module_names": len(definitions),
        "legacy_make_module_count": sum(1 for providers in definitions.values() for item in providers if item["type"] == "Android.mk"),
        "duplicate_module_names": {k: v for k, v in definitions.items() if len(v) > 1},
        "reference_count": len(references),
        "static_unresolved_candidates": missing_refs,
        "unresolved_module_names": provider_candidates,
        "provider_candidate_count": len(provider_candidates),
        "provider_candidate_names": provider_candidates,
        "static_finding_classifications": dict(classification_counts),
        "codesearch_queries": {
            x: f"https://cs.android.com/search?q={quote(x + ' Android.bp')}&sq=&ss=android"
            for x in provider_candidates
        },
        "fuzzer_registry_count": len(fuzzer_registry),
        "missing_fuzzer_providers": missing_fuzzers,
        "aidl_import_count": len(aidl_imports),
        "aidl_symbols_count": len(aidl_symbols),
        "unresolved_aidl_imports": missing_aidl,
        "namespace_definitions": namespaces,
        "notes": [
            "Static findings are candidates; Soong evaluates namespaces, conditional branches, generated modules, source imports and platform backends authoritatively.",
            "A PASS requires the unmodified official Soong graph command `m nothing` to succeed.",
        ],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--revision", default="android-vts-17.2_r1")
    ap.add_argument("--output", type=Path)
    args = ap.parse_args()
    result = audit(args.top.resolve(), args.manifest.resolve(), args.revision)
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered)
    else:
        sys.stdout.write(rendered)
    print(
        f"Indexed {result['android_bp_files_indexed']} Android.bp files, "
        f"{result['unique_module_names']} unique modules; "
        f"static candidates={len(result['static_unresolved_candidates'])}, "
        f"missing fuzzers={len(result['missing_fuzzer_providers'])}, "
        f"unresolved AIDL imports={len(result['unresolved_aidl_imports'])}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
