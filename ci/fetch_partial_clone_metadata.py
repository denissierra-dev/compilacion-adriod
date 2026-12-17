#!/usr/bin/env python3
"""Resume a pinned AOSP build-metadata inventory using blobless partial clones.

Git tree objects are used only to enumerate paths (`git ls-tree -r`). File
contents are fetched from Gitiles only for Android.bp/Android.mk/AIDL and the
global Soong service-fuzzer registry. The older Gitiles directory checkpoint
is read, never deleted or rewritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

REVISION = "android-vts-17.2_r1"
TAG = f"refs/tags/{REVISION}"
WANTED_NAMES = {"Android.mk", "service_fuzzer_bindings.go"}
METADATA_SCOPE_VERSION = 2
RESERVE_BYTES = 4 * 1024**3


def is_metadata(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in WANTED_NAMES or name.endswith((".aidl", ".bp"))


def git(args: list[str], *, cwd: Path | None = None) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.STDOUT)


def manifest_projects(manifest: Path, extras: list[str]):
    root = ET.parse(manifest).getroot()
    default = root.find("default")
    if default is None or default.attrib.get("revision") != TAG:
        raise ValueError(f"manifest revision must be {TAG}")
    remotes = {r.attrib["name"]: r.attrib["fetch"] for r in root.findall("remote")}
    projects = []
    for p in root.findall("project"):
        remote = p.attrib.get("remote", default.attrib.get("remote", ""))
        fetch = remotes.get(remote)
        if not fetch:
            raise ValueError(f"no fetch URL for remote {remote!r}")
        projects.append({"name": p.attrib["name"], "path": p.attrib.get("path", p.attrib["name"]),
                         "url": fetch.rstrip("/") + "/" + p.attrib["name"]})
    for item in extras:
        if "=" not in item:
            raise ValueError("--extra-project must be repo-name=checkout-path")
        name, path = item.split("=", 1)
        if not name or not path or Path(path).is_absolute() or ".." in Path(path).parts:
            raise ValueError(f"invalid extra project mapping {item!r}")
        if any(p["name"] == name for p in projects):
            continue
        remote_name = root.find("default").attrib.get("remote", "")
        fetch = remotes.get(remote_name)
        if not fetch:
            raise ValueError(f"no default fetch URL for extra project {name!r}")
        projects.append({"name": name, "path": path, "url": fetch.rstrip("/") + "/" + name})
    return root, projects


def load_or_init_index(index_file: Path, gitiles_checkpoint: Path, projects: list[dict]):
    signature = sorted((p["name"], p["path"]) for p in projects)
    if index_file.exists():
        state = json.loads(index_file.read_text())
        saved_signature = sorted(map(tuple, state.get("project_signature", [])))
        if state.get("revision") != REVISION or not set(saved_signature).issubset(set(signature)):
            raise ValueError("partial metadata checkpoint revision/project set differs; preserve it and choose another index")
        if saved_signature != signature:
            state["project_signature"] = signature
            state["project_count"] = len(projects)
            state.setdefault("added_projects", []).extend(sorted(set(signature) - set(saved_signature)))
        if state.get("metadata_scope_version") != METADATA_SCOPE_VERSION:
            old_scope_version = state.get("metadata_scope_version")
            state["metadata_scope_version"] = METADATA_SCOPE_VERSION
            state.setdefault("scope_migrations", []).append({
                "from": old_scope_version,
                "to": METADATA_SCOPE_VERSION,
                "reason": "include all *.bp files, not only Android.bp",
            })
        return state
    legacy = json.loads(gitiles_checkpoint.read_text()) if gitiles_checkpoint.exists() else {}
    state = {
        "revision": REVISION,
        "metadata_scope_version": METADATA_SCOPE_VERSION,
        "project_signature": signature,
        "project_count": len(projects),
        "completed_projects": {},
        "fetched": [],
        "failed_blobs": [],
        "errors": [],
        "source_gitiles_index": str(gitiles_checkpoint),
        "legacy_candidates": legacy.get("wanted_blobs", []),
    }
    index_file.parent.mkdir(parents=True, exist_ok=True)
    index_file.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    return state


def tree_paths(project: dict, clone: Path):
    if not clone.exists():
        clone.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(clone.parent).free
        if free < RESERVE_BYTES:
            raise RuntimeError(f"free space {free} is below 4 GiB reserve; refusing clone {project['name']}")
        subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout", "--depth=1",
                        "--branch", REVISION, project["url"], str(clone)], check=True)
    partial = git(["-C", str(clone), "config", "--get", "remote.origin.partialclonefilter"]).strip()
    if partial != "blob:none":
        raise RuntimeError(f"clone {project['name']} is not blob:none: {partial!r}")
    head = git(["-C", str(clone), "rev-parse", "HEAD"]).strip()
    tagged = git(["-C", str(clone), "rev-parse", f"{TAG}^{{commit}}"]).strip()
    if head != tagged:
        raise RuntimeError(f"clone revision mismatch for {project['name']}: HEAD={head} tag={tagged}")
    listing = git(["-C", str(clone), "ls-tree", "-r", TAG]).splitlines()
    selected = {}
    for line in listing:
        meta, rel = line.split("\t", 1)
        _mode, _kind, oid = meta.split()
        if is_metadata(rel):
            selected[rel] = oid
    return selected, head


def fetch_blob_batch(clone: Path, oids: list[str], chunk_size: int = 2000):
    """Fetch the requested promisor blobs in Git protocol batches, then read them locally."""
    unique = sorted(set(oids))
    # Do not probe promised blobs with cat-file first: Git's lazy object fetch
    # would request them one at a time. The server deduplicates objects already
    # present when this single batched want-list is negotiated.
    for start in range(0, len(unique), chunk_size):
        chunk = unique[start:start + chunk_size]
        result = subprocess.run(["git", "-C", str(clone), "fetch", "--no-tags", "--filter=blob:none",
                                 "origin", *chunk], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError(f"git batch fetch exited {result.returncode}: {result.stdout[-2000:]}")
    if not unique:
        return {}
    raw = subprocess.run(["git", "-C", str(clone), "cat-file", "--batch"],
                         input="".join(oid + "\n" for oid in unique).encode(),
                         stdout=subprocess.PIPE, check=True).stdout
    data_by_oid = {}
    cursor = 0
    for expected in unique:
        end = raw.find(b"\n", cursor)
        if end < 0:
            raise RuntimeError("truncated git cat-file batch header")
        header = raw[cursor:end].decode().split()
        cursor = end + 1
        if len(header) != 3 or header[1] != "blob" or header[0] != expected:
            raise RuntimeError(f"unexpected git cat-file response: {header!r}")
        size = int(header[2])
        data = raw[cursor:cursor + size]
        cursor += size
        if raw[cursor:cursor + 1] != b"\n":
            raise RuntimeError("malformed git cat-file batch separator")
        cursor += 1
        actual = hashlib.sha1(b"blob " + str(size).encode() + b"\0" + data).hexdigest()
        if actual != expected:
            raise RuntimeError(f"Git blob hash mismatch {actual} != {expected}")
        data_by_oid[expected] = data
    return data_by_oid


def save(path: Path, state: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def run(args):
    root, projects = manifest_projects(args.manifest.resolve(), args.extra_project)
    out = args.out.resolve()
    clones = out / "partial-repos"
    index_file = out / "partial-metadata-index.json"
    old_index = out / "gitiles-index.json"
    state = load_or_init_index(index_file, old_index, projects)
    started_at = time.monotonic()
    initial_metadata_bytes = sum(x.get("bytes", 0) for x in state.get("fetched", []))
    initial_used_bytes = shutil.disk_usage(out).used
    signature = sorted((p["name"], p["path"]) for p in projects)
    if sorted(map(tuple, state["project_signature"])) != signature:
        raise ValueError("project signature mismatch")

    old = json.loads(old_index.read_text()) if old_index.exists() else {}
    old_seen = {tuple(x) for x in old.get("seen_dirs", [])}
    old_candidates = {(x[0], x[1], x[2]) for x in state.get("legacy_candidates", [])}
    already = {(x["repo"], x["project"], x["path"]) for x in state.get("fetched", [])}
    fetched_by_repo: dict[str, list[dict]] = {}
    for record in state.get("fetched", []):
        fetched_by_repo.setdefault(record["repo"], []).append(record)

    for start in range(0, len(projects), args.batch_size):
        batch = projects[start:start + args.batch_size]
        for project in batch:
            elapsed = time.monotonic() - started_at
            metadata_bytes = sum(x.get("bytes", 0) for x in state.get("fetched", []))
            filesystem_growth = max(0, shutil.disk_usage(out).used - initial_used_bytes)
            reasons = []
            if args.max_seconds and elapsed >= args.max_seconds:
                reasons.append("time budget")
            if (args.max_new_metadata_bytes and
                    metadata_bytes - initial_metadata_bytes >= args.max_new_metadata_bytes):
                reasons.append("new metadata byte budget")
            if args.max_partial_clone_bytes and filesystem_growth >= args.max_partial_clone_bytes:
                reasons.append("filesystem growth budget")
            if reasons:
                state["budget_stop"] = {
                    "reasons": reasons,
                    "elapsed_seconds": round(elapsed, 2),
                    "new_metadata_bytes": metadata_bytes - initial_metadata_bytes,
                    "filesystem_growth_bytes": filesystem_growth,
                    "next_project": project["name"],
                }
                save(index_file, state)
                print(json.dumps({"budget_stop": state["budget_stop"],
                                  "completed_projects": len(state.get("completed_projects", {})),
                                  "project_count": len(projects), "index": str(index_file)}, indent=2),
                      flush=True)
                return
            repo = project["name"]
            path = project["path"]
            prior = state.get("completed_projects", {}).get(repo)
            records = fetched_by_repo.get(repo, [])
            if (prior and prior.get("path") == path
                    and prior.get("metadata_scope_version") == METADATA_SCOPE_VERSION
                    and prior.get("metadata_paths") == len(records)):
                # The checkpoint already contains the exact file list, byte counts,
                # SHA-256 values and verified Git blob OIDs. Verify the materialized
                # files still exist with the recorded lengths, then avoid re-fetching
                # or re-enumerating this repository's tree on resume.
                if all((out / rec["project"] / rec["path"]).is_file()
                       and (out / rec["project"] / rec["path"]).stat().st_size == rec["bytes"]
                       for rec in records):
                    print(f"projects={start + batch.index(project) + 1}/{len(projects)} "
                          f"project={repo} resumed=checkpoint metadata_paths={len(records)} "
                          f"fetched_total={len(state['fetched'])} free_bytes={shutil.disk_usage(out).free}",
                          flush=True)
                    continue
            root_seen = (repo, "") in old_seen
            clone = clones / path
            path_oids, head = tree_paths(project, clone)
            method = "partial-clone+git-ls-tree+git-fetch-batch"
            if root_seen and repo not in {x[0] for x in old.get("pending_dirs", [])} and repo not in {x[0] for x in old.get("failed_dirs", [])}:
                indexed = {rel for r, p, rel in old_candidates if r == repo and p == path}
                if indexed != set(path_oids):
                    raise RuntimeError(f"Gitiles/partial-clone path mismatch for completed project {repo}: "
                                       f"gitiles-only={len(indexed-set(path_oids))} partial-only={len(set(path_oids)-indexed)}")
            state["completed_projects"][repo] = {"path": path, "method": method, "head": head,
                                                  "metadata_scope_version": METADATA_SCOPE_VERSION,
                                                  "metadata_paths": len(path_oids), "tree_enumerated": True}
            tasks = []
            for rel, oid in path_oids.items():
                key = (repo, path, rel)
                target = out / path / rel
                if key in already and target.is_file():
                    continue
                if target.is_file():
                    # Reuse metadata copied from another verified partial-clone
                    # checkpoint when the content matches the pinned Git blob.
                    actual_oid = subprocess.check_output(
                        ["git", "hash-object", str(target)], text=True).strip()
                    if actual_oid == oid:
                        state["fetched"].append({
                            "repo": repo, "project": path, "path": rel,
                            "bytes": target.stat().st_size,
                            "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                            "git_blob_oid": oid,
                            "reused_materialized_file": True,
                        })
                        fetched_by_repo.setdefault(repo, []).append(state["fetched"][-1])
                        already.add(key)
                        continue
                if key not in already or not target.is_file():
                    tasks.append((project, rel, oid))
            try:
                fetch_started = time.monotonic()
                contents = fetch_blob_batch(clone, [oid for _, _, oid in tasks])
                fetch_elapsed = round(time.monotonic() - fetch_started, 3)
                if contents:
                    state.setdefault("git_fetch_batches", []).append({
                        "repo": repo, "unique_blob_oids": len(contents),
                        "bytes": sum(len(data) for data in contents.values()),
                        "elapsed_seconds": fetch_elapsed,
                    })
                for _, rel, oid in tasks:
                    data = contents[oid]
                    target = out / path / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    state["fetched"].append({"repo": repo, "project": path, "path": rel,
                                              "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                              "git_blob_oid": oid})
                    fetched_by_repo.setdefault(repo, []).append(state["fetched"][-1])
                    already.add((repo, path, rel))
            except Exception as exc:
                state["errors"].append({"repo": repo, "error": str(exc)})
                state["failed_blobs"] = [[repo, path, rel] for _, rel, _ in tasks]
                save(index_file, state)
                raise RuntimeError(f"Git blob batch failed for {repo}; resume from {index_file}: {exc}") from exc
            state["failed_blobs"] = []
            # One atomic checkpoint per project. Files written before a crash
            # but not yet indexed are safely reused on resume after their Git
            # blob OIDs are rechecked against the pinned tree.
            save(index_file, state)
            print(f"projects={start + batch.index(project) + 1}/{len(projects)} "
                  f"project={repo} metadata_paths={len(path_oids)} fetched_total={len(state['fetched'])} "
                  f"blobs_in_batch={len(tasks)} batch_seconds={fetch_elapsed:.3f} "
                  f"free_bytes={shutil.disk_usage(out).free}", flush=True)

    state["bytes"] = sum(x["bytes"] for x in state["fetched"])
    state["fetched"].sort(key=lambda x: (x["project"], x["path"]))
    state["failed_blobs"] = []
    save(index_file, state)
    print(json.dumps({"revision": REVISION, "projects": len(projects), "metadata_files": len(state["fetched"]),
                      "bytes": state["bytes"], "index": str(index_file)}, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--blob-workers", type=int, default=1, help="retained for CLI compatibility; Git fetch batches are not threaded")
    parser.add_argument("--extra-project", action="append", default=[], help="official repo-name=checkout-path")
    parser.add_argument("--max-seconds", type=int, default=0,
                        help="stop cleanly at a project boundary after this many seconds; 0 is unlimited")
    parser.add_argument("--max-new-metadata-bytes", type=int, default=0,
                        help="maximum additional materialized metadata bytes; 0 is unlimited")
    parser.add_argument("--max-partial-clone-bytes", type=int, default=0,
                        help="maximum additional partial-clone file bytes; 0 is unlimited")
    args = parser.parse_args()
    if args.batch_size < 1 or args.blob_workers < 1 or args.blob_workers > 8:
        parser.error("batch-size must be positive and blob-workers must be 1..8")
    run(args)


if __name__ == "__main__":
    main()
