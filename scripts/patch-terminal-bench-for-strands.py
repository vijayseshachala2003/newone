#!/usr/bin/env python3
"""Apply Thanos-validated Dockerfile fixes, then prebake Strands into Terminal-Bench-All-Samples."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TERMINAL_BENCH = ROOT.parent / "Terminal-Bench-All-Samples"
THANOS = ROOT.parent / "Thanos-all-samples"
BAKE_SCRIPT = ROOT / "scripts" / "bake-strands-into-dockerfiles.py"

# Tasks that need allow_internet=true so Strands can call the LLM API inside the container.
THANOS_ALLOW_INTERNET_SYNC = [
    "auth-lockout-debugger",
    "generational-gc-write-barrier",
    "xlsx-audit-chain-recovery",
]

# Tasks where Thanos has validated Strands-related Dockerfile fixes beyond prebake.
THANOS_DOCKERFILE_SYNC = [
    "ab-analysis-with-r-lang-colab",
    "apache-audit-3coVD",
    "auth-lockout-debugger",
    "dp12-cpp-malformed-input-handling",
    "generational-gc-write-barrier",
    "ledger-index-repair-v3-FXsSs",
    "log_level_counter",
    "parse-network-packet-captures-and-detect-anomalies",
    "tls-cert-bundle-audit-vVVbm",
    "uri-reference-resolver-HpA7R",
    "xlsx-audit-chain-recovery",
]


def sync_thanos_allow_internet() -> None:
    """Copy task.toml from Thanos when TB still blocks agent network access."""
    for name in THANOS_ALLOW_INTERNET_SYNC:
        src = THANOS / name / "task.toml"
        dst = TERMINAL_BENCH / name / "task.toml"
        if not src.is_file():
            print(f"WARN missing Thanos task.toml: {src}")
            continue
        if not dst.is_file():
            print(f"WARN missing TB task.toml: {dst}")
            continue
        shutil.copy2(src, dst)
        print(f"SYNCED task.toml  {name} (allow_internet=true)")


def sync_thanos_dockerfiles() -> None:
    for name in THANOS_DOCKERFILE_SYNC:
        src = THANOS / name / "environment" / "Dockerfile"
        dst = TERMINAL_BENCH / name / "environment" / "Dockerfile"
        if not src.is_file():
            print(f"WARN missing Thanos Dockerfile: {src}")
            continue
        shutil.copy2(src, dst)
        runner = THANOS / name / "environment" / "strands_runner.py"
        if runner.is_file():
            shutil.copy2(runner, TERMINAL_BENCH / name / "environment" / "strands_runner.py")
        print(f"SYNCED  {name}")


def run_bake() -> None:
    cmd = [
        sys.executable,
        str(BAKE_SCRIPT),
        "--dataset",
        str(TERMINAL_BENCH),
    ]
    subprocess.run(cmd, check=True)


def main() -> None:
    print("Step 1: sync allow_internet task.toml fixes from Thanos")
    sync_thanos_allow_internet()
    print("\nStep 2: sync Thanos-validated Dockerfile fixes")
    sync_thanos_dockerfiles()
    print("\nStep 3: bake Strands runtime into all task Dockerfiles")
    run_bake()


if __name__ == "__main__":
    main()
