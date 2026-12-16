# OpenAndroid-A23 remote build recipe

This repository contains only the GitHub Actions workflow and the minimal
product configuration needed to build real upstream Android 17 graphics HAL
modules for the SM6225/MSM minigbm backend. It does not contain AOSP, GSI,
device images, kernel artifacts, local validated vendor binaries or credentials.

The workflow is manually run from **Actions → AOSP 17 graphics HALs → Run
workflow**. Start with `allocator`; use `mapper` and `hwc` only after that stage
is reviewed. `all` runs the three native module targets sequentially.

Sources are synced from the official Android manifest at
`android-vts-17.2_r1`; the workflow emits a resolved `repo manifest -r` with
the exact project commit IDs. The selective manifests are
`aosp17-graphics.xml` and `aosp17-graphics-hwc.xml`; they select projects
from that official tag. `ci/aosp-projects.txt` mirrors the common paths for
review. The HWC manifest adds `external/drm_hwcomposer` only for HWC.

Before source sync, the runner reports CPU, RAM, swap and filesystem capacity,
removes only its unrelated preinstalled Android SDK, and requires at least
18 GiB free. It checks again after sync and requires 3 GiB before Soong. Build
parallelism is selected from measured CPU and available RAM (2 by default, 4
only with at least 4 CPUs and 12 GiB available RAM). Soong intermediates are
cached across workflow runs. Logs, the resolved manifest, ARM64 outputs and
SHA-256 lists are uploaded even when a build fails.
