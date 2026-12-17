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
                        # A string adjacent to `+` is a fragment of a
                        # Blueprint concatenation, not a dependency name by
                        # itself (for example `version + "-ndk"`).
                        if val is not None and body[j - 1] != "+" and (j + 1 >= len(body) or body[j + 1] != "+"):
                            refs.append((prop, val))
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


def top_level_bp_imports(tokens: list[str]):
    """Read literal top-level `build = [...]` imports, including nested selects."""
    imports: list[tuple[str, bool]] = []
    i = 0
    depth = 0
    while i < len(tokens):
        token = tokens[i]
        if depth == 0 and token == "build" and i + 2 < len(tokens) and tokens[i + 1] in {"=", "+="}:
            start = i + 2
            # The platform's build imports are literal list assignments. Bound
            # the scan to that list so later module src strings cannot be
            # mistaken for imported Blueprint filenames.
            if tokens[start] != "[":
                i += 2
                continue
            end, level = start, 0
            while end < len(tokens):
                if tokens[end] == "[": level += 1
                elif tokens[end] == "]":
                    level -= 1
                    if level == 0:
                        end += 1
                        break
                end += 1
            expr = tokens[start:end]
            conditional = "select" in expr or "soong_config_variable" in expr or "product_variable" in expr
            for value in (string_value(t) for t in expr):
                if value and value.endswith(".bp"):
                    imports.append((value, conditional))
            i = max(end, i + 1)
            continue
        if token in {"{", "[", "("}: depth += 1
        elif token in {"}", "]", ")"}: depth = max(0, depth - 1)
        i += 1
    return imports


def conditional_module(tokens: list[str]) -> bool:
    """Conservatively detect properties whose activation depends on Soong config."""
    conditional_tokens = {
        "select", "conditions_default", "target", "arch", "multilib",
        "product_variables", "soong_config_variables", "enabled",
        "os",
    }
    return any(token in conditional_tokens for token in tokens)


def direct_boolean_properties(body: list[str], wanted: set[str]) -> dict[str, bool]:
    values: dict[str, bool] = {}
    i = 0
    while i < len(body):
        if body[i] in {"{", "[", "("}:
            opening = body[i]
            closing = {"{": "}", "[": "]", "(": ")"}[opening]
            depth, j = 1, i + 1
            while j < len(body) and depth:
                if body[j] == opening: depth += 1
                elif body[j] == closing: depth -= 1
                j += 1
            i = j
            continue
        if body[i] in wanted and i + 2 < len(body) and body[i + 1] == ":" and body[i + 2] in {"true", "false"}:
            values[body[i]] = body[i + 2] == "true"
            i += 3
        else:
            i += 1
    return values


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


def index_legacy_make_modules(root: Path, project_paths: list[str], definitions: dict[str, list[dict]]) -> int:
    """Index literal LOCAL_MODULE/LOCAL_PACKAGE_NAME definitions from Android.mk.

    This is provider evidence only. Make condition evaluation and Make dependency
    expansion stay with the Android build system; the auditor must not treat a
    Make module as an Android.bp dependency edge.
    """
    count = 0
    assignment = re.compile(r"^\s*(LOCAL_MODULE|LOCAL_PACKAGE_NAME)\s*:?=\s*([A-Za-z0-9_.+#-]+)\s*$")
    conditional = re.compile(r"^\s*(?:ifneq|ifeq|ifdef|ifndef)\b", re.M)
    for project in project_paths:
        base = root / project
        if not base.is_dir():
            continue
        for makefile in base.rglob("Android.mk"):
            try:
                text = makefile.read_text(errors="replace")
            except OSError:
                continue
            text = re.sub(r"\\\r?\n", " ", text)
            text = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
            rel = str(makefile.relative_to(root))
            for line in text.splitlines():
                match = assignment.match(line)
                if not match:
                    continue
                name = match.group(2)
                if "$" in name or not name:
                    continue
                definitions[name].append({
                    "name": name, "type": "Android.mk module", "file": rel,
                    "project": project, "blueprint_origin": "legacy Android.mk",
                    "conditional": bool(conditional.search(text)),
                    "availability_flags": {}, "install_flags": {},
                })
                count += 1
    return count


def generated_interface_variant(target: str, aidl_interfaces: set[str], hidl_interfaces: set[str],
                                aidl_suffix: re.Pattern[str], expected_namespace: str | None = None,
                                interface_namespaces: dict[str, set[str | None]] | None = None) -> str | None:
    """Recognize variants generated by the official AIDL and HIDL Soong modules."""
    for base in aidl_interfaces:
        if expected_namespace is not None and interface_namespaces is not None and expected_namespace not in interface_namespaces.get(base, set()):
            continue
        if target.startswith(base) and aidl_suffix.fullmatch(target[len(base):]):
            return "generated Stable AIDL backend/variant"
    # system/tools/hidl/build/fqName.go (android-vts-17.2_r1) defines the
    # sanitized HIDL name as <package>-V<major>.<minor>; hidl_interface.go
    # generates these modules from each hidl_interface declaration.
    for base in hidl_interfaces:
        if expected_namespace is not None and interface_namespaces is not None and expected_namespace not in interface_namespaces.get(base, set()):
            continue
        match = re.fullmatch(r"(.+)@(\d+)\.(\d+)", base)
        if not match:
            continue
        sanitized = f"{match.group(1)}-V{match.group(2)}.{match.group(3)}"
        generated_suffixes = (
            "-java", "-java-shallow", "-java-constants", "-java_gen_java",
            "-java-constants_gen_java",
        )
        if target == base or target == base + "_hal" or target == base + "_genc++" or target == base + "_genc++_headers":
            return "generated HIDL module/source/header variant"
        if target.startswith(base) and target[len(base):].startswith(("_", "-")):
            return "generated HIDL backend/variant"
        if any(target == sanitized + suffix for suffix in generated_suffixes):
            return "generated HIDL Java backend/variant"
    return None


def audit(top: Path, manifest: Path, revision: str):
    projects = parse_project_manifest(manifest)
    manifest_root = ET.parse(manifest).getroot()
    manifest_link_bp_roots: dict[str, list[str]] = defaultdict(list)
    for project_node in manifest_root.findall("project"):
        project_path = project_node.attrib.get("path", project_node.attrib.get("name", ""))
        for link in project_node.findall("linkfile"):
            source = link.attrib.get("src", "")
            destination = link.attrib.get("dest", "")
            if source.endswith(".bp") or destination.endswith(".bp"):
                manifest_link_bp_roots[project_path].append(source)
    definitions: dict[str, list[dict]] = defaultdict(list)
    references: list[dict] = []
    namespaces: list[dict] = []
    missing_projects = []
    seen_bp = 0
    seen_android_bp = 0
    seen_all_bp = 0
    all_bp_file_index: list[str] = []
    imported_bp_files: set[str] = set()
    manifest_bp_roots: set[str] = set()
    bp_import_edges: list[dict] = []
    unreferenced_bp_files: list[str] = []
    missing_bp_imports: list[dict] = []
    conditional_module_names: set[str] = set()
    aconfig_declarations: set[str] = set()
    for project, repo_name in projects:
        base = top / project
        if not base.is_dir():
            missing_projects.append(project)
            continue
        all_bp_files = sorted(base.rglob("*.bp"))
        seen_all_bp += len(all_bp_files)
        seen_android_bp += sum(1 for p in all_bp_files if p.name == "Android.bp")
        all_bp_file_index.extend(str(p.relative_to(top)) for p in all_bp_files)
        bp_by_rel = {str(p.relative_to(base)): p for p in all_bp_files}
        parse_queue = [(p, "Android.bp package") for p in all_bp_files if p.name == "Android.bp"]
        for source in manifest_link_bp_roots.get(project, []):
            linked = (base / source).resolve()
            if linked.is_file():
                parse_queue.append((linked, "manifest linkfile root"))
                manifest_bp_roots.add(str(linked.relative_to(top)))
            else:
                missing_bp_imports.append({
                    "file": project, "import": source,
                    "classification": "missing Blueprint source declared by manifest linkfile",
                })
        parsed: set[Path] = set()
        while parse_queue:
            bp, origin = parse_queue.pop()
            if bp in parsed:
                continue
            parsed.add(bp)
            rel = str(bp.relative_to(top))
            seen_bp += 1
            toks = tokenize(bp.read_text(errors="replace"))
            if origin == "build import":
                imported_bp_files.add(rel)
            for import_name, import_conditional in top_level_bp_imports(toks):
                imported = (bp.parent / import_name).resolve()
                try:
                    imported.relative_to(base.resolve())
                except ValueError:
                    missing_bp_imports.append({
                        "file": rel, "import": import_name,
                        "classification": "Blueprint import escapes project root; Soong path resolution required",
                    })
                    continue
                import_rel = str(imported.relative_to(base.resolve()))
                if import_rel not in bp_by_rel:
                    record = {
                        "file": rel, "import": import_name,
                        "classification": "missing imported Blueprint file",
                        "conditional": import_conditional,
                    }
                    missing_bp_imports.append(record)
                    bp_import_edges.append({**record, "status": "missing"})
                    continue
                bp_import_edges.append({
                    "file": rel, "import": import_name,
                    "resolved_file": str((base / import_rel).relative_to(top)),
                    "conditional": import_conditional,
                    "status": "Soong build import",
                })
                parse_queue.append((bp_by_rel[import_rel], "build import"))
            for typ, body in top_level_modules(toks):
                name = next((value for _, value in direct_property_strings(body, {"name"})), None)
                display_name = name or f"<{typ}:{rel}>"
                is_conditional = conditional_module(body)
                availability_flags = direct_boolean_properties(body, {
                    "vendor_available", "product_available", "system_ext_available",
                    "host_supported", "device_supported",
                })
                install_flags = direct_boolean_properties(body, {
                    "vendor", "soc_specific", "device_specific", "odm_specific",
                    "product_specific", "system_ext_specific", "vendor_ramdisk",
                    "recovery", "proprietary",
                })
                item = {"name": display_name, "type": typ, "file": rel, "project": project,
                        "blueprint_origin": origin,
                        "conditional": is_conditional,
                        "availability_flags": availability_flags,
                        "install_flags": install_flags}
                if name:
                    definitions[name].append(item)
                    if is_conditional:
                        conditional_module_names.add(name)
                if typ == "soong_namespace":
                    namespaces.append({**item, "directory": str(bp.parent.relative_to(top)), "imports": [v for p, v in direct_property_strings(body, {"imports"})]})
                if typ == "aconfig_declarations" and name:
                    aconfig_declarations.add(name)
                for prop, value in direct_property_strings(body, DEPENDENCY_PROPERTIES):
                    if typ == "soong_namespace" and prop == "imports":
                        continue
                    if value.startswith(":"):
                        value = value[1:]
                    if value and not value.startswith("__"):
                        references.append({"from": display_name, "file": rel, "property": prop, "to": value,
                                           "conditional": is_conditional,
                                           "source_module_type": typ,
                                           "source_project": project,
                                           "source_availability_flags": availability_flags,
                                           "source_install_flags": install_flags})

        parsed_rel = {str(p.relative_to(base)) for p in parsed}
        unreferenced_bp_files.extend(str(p.relative_to(top)) for p in all_bp_files
                                     if str(p.relative_to(base)) not in parsed_rel)

    unreferenced_bp_classifications = []
    for rel in sorted(unreferenced_bp_files):
        if "/mainline_modules_sdks_test_data/" in rel:
            classification = "test fixture matched as data by a filegroup/module; not parsed as Blueprint"
        elif rel.endswith(("/host_dependencies.bp", "/cargo2android_cc.bp")):
            classification = "generated Rust build fragment with no Android.bp build import or manifest linkfile in this revision"
        else:
            classification = "unreferenced .bp file; no Android.bp build import or manifest linkfile found"
        unreferenced_bp_classifications.append({"file": rel, "classification": classification})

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

    legacy_make_module_count = index_legacy_make_modules(top, [p for p, _ in projects], definitions)
    providers = set(definitions)
    aidl_interfaces = {name for name, mods in definitions.items() if any(m["type"] == "aidl_interface" for m in mods)}
    hidl_interfaces = {name for name, mods in definitions.items() if any(m["type"] == "hidl_interface" for m in mods)}
    namespace_records = {item["directory"]: item for item in namespaces}

    def namespace_for_file(filename: str):
        parent = str(Path(filename).parent)
        matches = [directory for directory in namespace_records
                   if parent == directory or parent.startswith(directory.rstrip("/") + "/")]
        return max(matches, key=len) if matches else None

    def provider_namespaces(module_name: str):
        return sorted({namespace_for_file(item["file"]) for item in definitions.get(module_name, [])},
                      key=lambda x: "" if x is None else x)

    interface_namespaces = {
        name: set(provider_namespaces(name))
        for name in aidl_interfaces | hidl_interfaces
    }

    namespace_resolution_candidates: dict[str, dict] = {}
    missing_refs = []
    generated_suffix = re.compile(r"(?:-V\d+(?:-\d+)?(?:-(?:ndk|cpp|java|rust)(?:-source)?)?|-(?:ndk|cpp|java|rust)(?:-source)?|_gen|_generated|_headers|_sources|\.srcjar)$")
    generated_module_variants: dict[str, str] = {}
    data_asset = re.compile(r"\.(?:ttf|ttc|otf|otc|png|jpg|jpeg|webp|xml|json|pem|crt|cer|der|bin|dat)$", re.I)
    for ref in references:
        target = ref["to"]
        source_namespace = namespace_for_file(ref["file"])
        ref["source_namespace"] = source_namespace
        if target in providers:
            target_namespaces = provider_namespaces(target)
            imported_namespaces = set(namespace_records.get(source_namespace, {}).get("imports", [])) if source_namespace else set()
            namespace_visible = (None in target_namespaces if source_namespace is None
                                 else source_namespace in target_namespaces or any(ns in imported_namespaces for ns in target_namespaces if ns))
            if not namespace_visible:
                ref["classification"] = "defined provider; namespace resolution requires Soong"
                namespace_resolution_candidates.setdefault(target, {
                    "module": target, "source_namespace": source_namespace,
                    "provider_namespaces": target_namespaces,
                    "source_file_example": ref["file"],
                })
            else:
                ref["classification"] = "defined module" if not ref.get("conditional") else "defined module in conditional module"
            continue
        # Soong-qualified references use //namespace:module. The provider map
        # is keyed by the module name, independent of its namespace spelling.
        if target.startswith("//") and ":" in target:
            namespace, qualified_name = target[2:].split(":", 1)
            if qualified_name in providers:
                ref["classification"] = "defined fully qualified module"
                continue
            ref["namespace"] = namespace
            ref["qualified_module"] = qualified_name
            # A fully-qualified Soong dependency may name a module generated
            # from an aidl_interface/hidl_interface in the qualified namespace.
            # Resolve its generated variant against the interface declarations,
            # just as for an unqualified reference; otherwise these are false
            # missing-provider findings.
            generated_reason = generated_interface_variant(qualified_name, aidl_interfaces, hidl_interfaces,
                                                           generated_suffix, namespace, interface_namespaces)
            if generated_reason:
                generated_module_variants[qualified_name] = generated_reason
                missing_refs.append({**ref, "classification": generated_reason})
                continue
        if ref["property"] == "imports":
            ref["classification"] = "AIDL package import; resolve through aidl_interface/Soong"
            missing_refs.append(ref)
            continue
        if ref["property"] == "required" and data_asset.search(target):
            ref["classification"] = "required data asset; not a module-provider repository candidate"
            missing_refs.append(ref)
            continue
        generated_reason = generated_interface_variant(target, aidl_interfaces, hidl_interfaces, generated_suffix)
        generated = generated_reason is not None
        if not generated and target.endswith("#impl") and target[:-5] in providers:
            generated = True
            generated_reason = "Soong implementation variant (#impl)"
        if not generated and ref["property"] == "plugins" and target.endswith("-plugin") and target[:-7] in providers:
            generated = True
            generated_reason = "Soong Java plugin variation of a host Java module"
        if not generated and target.endswith("-aconfig-java-export"):
            generated = True
            generated_reason = "generated aconfig Java export"
        if target in {"libc", "libm", "libdl", "liblog", "libandroid", "libz", "libc++"}:
            ref["classification"] = "platform built-in module"
            continue
        if generated:
            generated_module_variants[target] = generated_reason or "generated Soong module"
            missing_refs.append({**ref, "classification": generated_reason or "generated Soong module"})
        elif ref.get("conditional"):
            missing_refs.append({**ref, "classification": "unresolved reference in a conditional module; active branch requires Soong configuration"})
        else:
            missing_refs.append({**ref, "classification": "unresolved provider candidate"})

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
                                  if x["classification"] == "unresolved provider candidate"})
    classification_counts: dict[str, int] = defaultdict(int)
    for item in references:
        if item.get("classification"):
            classification_counts[item["classification"]] += 1
    for item in missing_refs:
        classification_counts[item["classification"]] += 1
    definition_type_counts: dict[str, int] = defaultdict(int)
    explicit_vendor_install_modules: list[dict] = []
    install_scope_counts: dict[str, int] = defaultdict(int)
    for modules in definitions.values():
        for item in modules:
            definition_type_counts[item["type"]] += 1
            flags = item.get("install_flags", {})
            if flags:
                scopes = [k for k, value in flags.items() if value]
                if scopes:
                    for scope in scopes:
                        install_scope_counts[scope] += 1
                    if any(flags.get(k) for k in ("vendor", "soc_specific", "device_specific", "odm_specific")):
                        explicit_vendor_install_modules.append({
                            "name": item["name"], "type": item["type"],
                            "file": item["file"], "flags": flags,
                        })
    return {
        "revision": revision,
        "manifest": str(manifest),
        "project_count": len(projects),
        "missing_project_checkouts": missing_projects,
        "android_bp_files_indexed": seen_android_bp,
        "soong_blueprint_files_parsed": seen_bp,
        "all_bp_files_indexed": seen_all_bp,
        "all_bp_file_index": sorted(all_bp_file_index),
        "imported_bp_files": sorted(imported_bp_files),
        "manifest_bp_roots": sorted(manifest_bp_roots),
        "bp_import_edges": bp_import_edges,
        "unreferenced_bp_files": sorted(unreferenced_bp_files),
        "unreferenced_bp_classifications": unreferenced_bp_classifications,
        "missing_bp_imports": missing_bp_imports,
        "module_definition_count": sum(map(len, definitions.values())),
        "module_definition_types": dict(sorted(definition_type_counts.items())),
        "explicit_install_scope_counts": dict(sorted(install_scope_counts.items())),
        "explicit_vendor_install_modules": explicit_vendor_install_modules,
        "unique_module_names": len(definitions),
        "legacy_make_module_count": legacy_make_module_count,
        "duplicate_module_names": {k: v for k, v in definitions.items() if len(v) > 1},
        "reference_count": len(references),
        "static_unresolved_candidates": missing_refs,
        "generated_module_variants": generated_module_variants,
        "conditional_module_count": len(conditional_module_names),
        "conditional_module_names": sorted(conditional_module_names),
        "aconfig_declarations": sorted(aconfig_declarations),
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
        "namespace_resolution_candidates": sorted(namespace_resolution_candidates.values(), key=lambda x: x["module"]),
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
        f"Indexed {result['all_bp_files_indexed']} *.bp files; parsed "
        f"{result['soong_blueprint_files_parsed']} Soong roots/imports, "
        f"{result['unique_module_names']} unique modules; "
        f"static candidates={len(result['static_unresolved_candidates'])}, "
        f"missing fuzzers={len(result['missing_fuzzer_providers'])}, "
        f"unresolved AIDL imports={len(result['unresolved_aidl_imports'])}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
