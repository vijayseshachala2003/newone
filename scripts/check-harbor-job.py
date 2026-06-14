#!/usr/bin/env python3
"""Monitor Harbor job completion (config-driven)."""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harbor_job_lib import DEFAULT_MAIN, analyze, load_job_config

ROOT = Path(__file__).resolve().parents[1]


def print_report(data: dict) -> None:
    meta = data["meta"]
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n=== Harbor job status — {ts} ===")
    print(f"Job: {data['job']}")
    print(
        f"Complete: {data['full']}/{data['target']} tasks | "
        f"good={data['total_good']}/{data['n_total_slots']} "
        f"exc={data['total_exc']} rerunnable_exc={data['total_rerunnable_exc']} "
        f"running={data['total_running']} need={data['total_need']}"
    )
    print(
        f"Config: n_attempts={meta.n_attempts} agents={meta.n_agents} "
        f"slots_per_task={data['slots_per_task']}"
    )
    if data["full_tasks"]:
        print(f"\nFull ({data['slots_per_task']}/{data['slots_per_task']}):")
        for r in data["full_tasks"][:10]:
            print(f"  ✓ {r['task']} (good={r['good']} exc={r['exc']})")
        if len(data["full_tasks"]) > 10:
            print(f"  ... and {len(data['full_tasks']) - 10} more")
    if data["partial_tasks"]:
        print("\nIn progress:")
        for r in sorted(data["partial_tasks"], key=lambda x: (-x["good"], x["task"]))[:15]:
            ipc = "✓" if r.get("initial_pass_complete") else " "
            print(
                f"  [{ipc}] {r['task']:<48} {r['good']:>3}/{data['slots_per_task']} "
                f"exc={r['exc']} rerunnable={r.get('rerunnable_exc', 0)} "
                f"run={r['running']} need={r['need']}"
            )
        if len(data["partial_tasks"]) > 15:
            print(f"  ... and {len(data['partial_tasks']) - 15} more")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", type=Path, default=DEFAULT_MAIN)
    parser.add_argument("--watch", type=int, default=0, help="Poll every N seconds (0 = once)")
    parser.add_argument("-q", action="store_true", help="Exit 0 only when all tasks complete")
    args = parser.parse_args()

    meta = load_job_config(args.job)

    def once() -> bool:
        data = analyze(args.job, meta)
        print_report(data)
        return data["full"] >= data["target"] and data["total_exc"] == 0

    if args.watch <= 0:
        done = once()
        if args.q:
            sys.exit(0 if done else 1)
        return

    while True:
        done = once()
        if done:
            print(
                f"\nDone: {meta.n_tasks}/{meta.n_tasks} tasks at "
                f"{meta.slots_per_task}/{meta.slots_per_task}."
            )
            sys.exit(0)
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
