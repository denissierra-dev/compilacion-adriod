#!/usr/bin/env bash
set -Eeuo pipefail

# Reproducible Soong gate, graph export and sequential graphics HAL build.
# Run from a persistent workspace; this script intentionally never cleans out/.
OPENANDROID_ROOT=${OPENANDROID_ROOT:-"$HOME/OpenAndroid-A23"}
AOSP_TOP=${AOSP_TOP:-"$OPENANDROID_ROOT/aosp17"}
TARGET_PRODUCT=${TARGET_PRODUCT:-aosp_cf_arm64_phone-trunk_staging-userdebug}
BUILD_JOBS=${BUILD_JOBS:-12}
REVISION=${REVISION:-android-vts-17.2_r1}
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
RUN_TAG="${STAMP}-${TARGET_PRODUCT}"
LOG_DIR="$OPENANDROID_ROOT/logs"
RUN_LOG="$LOG_DIR/build-${RUN_TAG}.log"
ARTIFACT_DIR="$OPENANDROID_ROOT/artifacts/${RUN_TAG}"
STATUS_FILE="$LOG_DIR/build-${RUN_TAG}.status"

mkdir -p "$LOG_DIR" "$ARTIFACT_DIR/bin" "$ARTIFACT_DIR/soong-graph"
exec > >(tee -a "$RUN_LOG") 2>&1

printf 'build_started_utc=%s\nrevision=%s\nmanifest_commit=%s\nproduct=%s\njobs=%s\n' \
  "$(date -u +%FT%TZ)" "$REVISION" \
  "$(cat "$OPENANDROID_ROOT/bootstrap/evidence/commit.txt")" \
  "$TARGET_PRODUCT" "$BUILD_JOBS"
df -hT "$OPENANDROID_ROOT"
free -h

cd "$AOSP_TOP"
export PATH="$OPENANDROID_ROOT/bin:$PATH"
python3 "$OPENANDROID_ROOT/bootstrap/ci/declare_llvm_soong_environment.py" "$AOSP_TOP"
source build/envsetup.sh
lunch "$TARGET_PRODUCT"
TARGET_ARCH=$(get_build_var TARGET_ARCH)
PRODUCT_OUT=$(get_build_var PRODUCT_OUT)
if [[ "$PRODUCT_OUT" != /* ]]; then PRODUCT_OUT="$AOSP_TOP/$PRODUCT_OUT"; fi
printf 'target_arch=%s\nproduct_out=%s\n' "$TARGET_ARCH" "$PRODUCT_OUT"
if [[ "$TARGET_ARCH" != arm64 ]]; then
  echo "Expected ARM64 target, got $TARGET_ARCH" >&2
  exit 65
fi

if m -j"$BUILD_JOBS" nothing; then
  printf 'm_nothing=PASS\n' | tee "$LOG_DIR/m-nothing.status"
else
  rc=$?
  printf 'm_nothing=FAIL exit=%s\n' "$rc" | tee "$LOG_DIR/m-nothing.status"
  printf 'result=BLOCKED_AT_M_NOTHING exit=%s\nfinished_utc=%s\n' "$rc" "$(date -u +%FT%TZ)" \
    | tee "$STATUS_FILE"
  exit "$rc"
fi

GRAPH_RC=0
if m -j"$BUILD_JOBS" json-module-graph; then
  if [[ -s out/soong/module-graph.json && -s out/soong/module-actions.json ]]; then
    cp -a out/soong/module-graph.json out/soong/module-actions.json "$ARTIFACT_DIR/soong-graph/"
    sha256sum "$ARTIFACT_DIR/soong-graph/module-graph.json" \
      "$ARTIFACT_DIR/soong-graph/module-actions.json" \
      | tee "$ARTIFACT_DIR/soong-graph/SHA256SUMS"
    printf 'status=PASS\nmodule_graph_bytes=%s\nmodule_actions_bytes=%s\n' \
      "$(stat -c %s out/soong/module-graph.json)" \
      "$(stat -c %s out/soong/module-actions.json)" \
      | tee "$ARTIFACT_DIR/soong-graph/status.txt"
  else
    GRAPH_RC=78
    echo 'status=FAIL reason=JSON graph output missing or empty' \
      | tee "$ARTIFACT_DIR/soong-graph/status.txt"
  fi
else
  GRAPH_RC=$?
  printf 'status=FAIL exit=%s\n' "$GRAPH_RC" | tee "$ARTIFACT_DIR/soong-graph/status.txt"
fi

FAILURES=0
RESULTS="$ARTIFACT_DIR/hal-build-results.txt"
: > "$RESULTS"
build_one() {
  local label="$1" target="$2"
  echo "=== BUILD_BEGIN $label target=$target utc=$(date -u +%FT%TZ) ==="
  if m -j"$BUILD_JOBS" "$target"; then
    printf 'BUILD_RESULT=%s PASS\n' "$label" | tee -a "$RESULTS"
  else
    local rc=$?
    printf 'BUILD_RESULT=%s FAIL exit=%s\n' "$label" "$rc" | tee -a "$RESULTS"
    FAILURES=$((FAILURES + 1))
  fi
  echo "=== BUILD_END $label utc=$(date -u +%FT%TZ) ==="
}

# Keep one Soong process at a time and retain successful binaries independently.
build_one IAllocator android.hardware.graphics.allocator-service.minigbm
build_one IMapper5 mapper.minigbm
build_one HWC3 android.hardware.composer.hwc3-service.drm

OUTPUTS=(
  "$PRODUCT_OUT/vendor/bin/hw/android.hardware.graphics.allocator-service.minigbm"
  "$PRODUCT_OUT/vendor/lib64/hw/mapper.minigbm.so"
  "$PRODUCT_OUT/vendor/bin/hw/android.hardware.composer.hwc3-service.drm"
)
ELF_STATUS="$ARTIFACT_DIR/elf-validation.txt"
: > "$ELF_STATUS"
for source in "${OUTPUTS[@]}"; do
  if [[ ! -s "$source" ]]; then
    printf 'MISSING %s\n' "$source" | tee -a "$ELF_STATUS"
    continue
  fi
  dest="$ARTIFACT_DIR/bin/$(basename "$source")"
  cp -a "$source" "$dest"
  file "$dest" | tee -a "$ELF_STATUS"
  if readelf -h "$dest" | grep -q 'Machine:.*AArch64'; then
    printf 'ELF_ARM64 PASS %s\n' "$dest" | tee -a "$ELF_STATUS"
  else
    printf 'ELF_ARM64 FAIL %s\n' "$dest" | tee -a "$ELF_STATUS"
    FAILURES=$((FAILURES + 1))
  fi
  readelf -d "$dest" | grep -E 'NEEDED|SONAME' > "$dest.dynamic.txt" || true
done
find "$ARTIFACT_DIR/bin" -maxdepth 1 -type f ! -name '*.dynamic.txt' -print0 \
  | sort -z | xargs -0 -r sha256sum > "$ARTIFACT_DIR/SHA256SUMS"
printf 'build_finished_utc=%s\ngraph_exit=%s\nhal_failures=%s\n' \
  "$(date -u +%FT%TZ)" "$GRAPH_RC" "$FAILURES" | tee "$STATUS_FILE"
df -hT "$OPENANDROID_ROOT"
du -sh "$AOSP_TOP/.repo/project-objects" "$AOSP_TOP/out/soong" "$ARTIFACT_DIR"

if (( GRAPH_RC != 0 || FAILURES != 0 )); then exit 1; fi
