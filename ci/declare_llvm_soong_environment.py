#!/usr/bin/env python3
"""Declare the environment inputs read by Android 17's LLVM Soong plugin.

The pinned LLVM plugin calls Config.IsEnvTrue for these names, while the
matching pinned Soong allowlist omits them. Soong intentionally rejects every
undeclared Getenv call. Add only names actually read by llvm.go; do not disable
the allowlist or alter any build validation.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


REVISION = "android-vts-17.2_r1"
LLVM_SOURCE = Path("external/llvm/soong/llvm.go")
ALLOWLIST = Path("build/soong/soong_used_env_vars.txt")


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <android-source-root>", file=sys.stderr)
        return 64

    top = Path(sys.argv[1]).resolve()
    source = top / LLVM_SOURCE
    allowlist = top / ALLOWLIST
    if not source.is_file() or not allowlist.is_file():
        print("Expected pinned LLVM source or Soong allowlist is missing", file=sys.stderr)
        return 66

    source_text = source.read_text(encoding="utf-8")
    used = sorted(set(re.findall(r'IsEnvTrue\("([A-Z0-9_]+)"\)', source_text)))
    expected = {
        "DISABLE_LLVM_DEVICE_BUILDS",
        "FORCE_BUILD_LLVM_COMPONENTS",
        "FORCE_BUILD_LLVM_DEBUG",
        "FORCE_BUILD_LLVM_DISABLE_NDEBUG",
    }
    if set(used) != expected:
        print(f"Unexpected {REVISION} LLVM environment inputs: {used}", file=sys.stderr)
        return 65

    original = allowlist.read_text(encoding="utf-8")
    existing = set(original.splitlines())
    missing = [name for name in used if name not in existing]
    if not missing:
        print("Pinned LLVM environment inputs already declared; no change needed.")
        return 0

    suffix = "" if not original or original.endswith("\n") else "\n"
    allowlist.write_text(
        original + suffix + "\n".join(missing) + "\n", encoding="utf-8"
    )
    print("Declared LLVM Soong environment inputs: " + ", ".join(missing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
