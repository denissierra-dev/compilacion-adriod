#!/usr/bin/env bash
set -Eeuo pipefail

# Expand an existing checkout to the official pinned manifest without deleting
# old sources. Synchronize only projects that are not already checked out, in
# bounded batches, and stop before using the 100 GiB storage safety reserve.
OPENANDROID_ROOT=${OPENANDROID_ROOT:-"$HOME/OpenAndroid-A23"}
AOSP_TOP=${AOSP_TOP:-"$OPENANDROID_ROOT/aosp17"}
REPO=${REPO:-"$OPENANDROID_ROOT/bin/repo"}
JOBS=${JOBS:-6}
BATCH_SIZE=${BATCH_SIZE:-12}
MIN_FREE_GIB=${MIN_FREE_GIB:-100}
LOG="$OPENANDROID_ROOT/logs/full-manifest-sync.log"

mkdir -p "$OPENANDROID_ROOT/logs"
exec > >(tee -a "$LOG") 2>&1
echo "sync_start_utc=$(date -u +%FT%TZ)"
df -hT "$OPENANDROID_ROOT"
cd "$AOSP_TOP"

"$REPO" init -u https://android.googlesource.com/platform/manifest \
  -b android-vts-17.2_r1 --depth=1
"$REPO" manifest -r -o "$OPENANDROID_ROOT/logs/full-manifest-resolved.xml"

python3 - "$OPENANDROID_ROOT/logs/full-manifest-resolved.xml" "$AOSP_TOP" \
  "$OPENANDROID_ROOT/logs/full-manifest-pending.txt" <<'PY'
import pathlib
import sys
import xml.etree.ElementTree as ET

manifest, top, output = map(pathlib.Path, sys.argv[1:])
root = ET.parse(manifest).getroot()
projects = root.findall("project")
pending = []
for project in projects:
    path = project.get("path") or project.get("name")
    if not path:
        continue
    git_metadata = top / path / ".git"
    if not git_metadata.exists():
        pending.append(path)
output.write_text("".join(f"{path}\n" for path in pending))
print(f"official_projects={len(projects)} missing_checkouts={len(pending)}")
PY

mapfile -t PENDING < "$OPENANDROID_ROOT/logs/full-manifest-pending.txt"
TOTAL=${#PENDING[@]}
if (( TOTAL == 0 )); then
  echo "No missing project worktrees; full-manifest checkout already present."
fi

for ((offset=0; offset<TOTAL; offset+=BATCH_SIZE)); do
  batch=("${PENDING[@]:offset:BATCH_SIZE}")
  echo "sync_batch_start=$((offset/BATCH_SIZE+1)) projects=${#batch[@]} first=${batch[0]}"
  if "$REPO" sync -c --no-clone-bundle --jobs="$JOBS" "${batch[@]}"; then
    :
  else
    rc=$?
    echo "sync_batch_failed exit=$rc"
    exit "$rc"
  fi
  df -hT "$OPENANDROID_ROOT"
  free_kib=$(df -Pk "$OPENANDROID_ROOT" | awk 'NR==2 {print $4}')
  min_kib=$((MIN_FREE_GIB * 1024 * 1024))
  if (( free_kib < min_kib )); then
    echo "STOP: free space fell below ${MIN_FREE_GIB} GiB; keeping all completed sources."
    exit 70
  fi
done

"$REPO" manifest -r -o "$OPENANDROID_ROOT/logs/full-manifest-resolved.xml"
python3 - "$OPENANDROID_ROOT/logs/full-manifest-resolved.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET
print("resolved_project_count", len(ET.parse(sys.argv[1]).getroot().findall("project")))
PY
df -hT "$OPENANDROID_ROOT"
du -sh "$AOSP_TOP/.repo/project-objects" "$AOSP_TOP"
echo "sync_finished_utc=$(date -u +%FT%TZ)"
echo "sync_status=PASS"
