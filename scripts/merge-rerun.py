#!/usr/bin/env python3
"""Merge new good trials from a sidecar rerun job back into the main job."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harbor_job_lib import (
    DEFAULT_MAIN,
    JOB_FILES,
    iter_good_trials,
    load_job_config,
    mark_sidecar_merged,
    patch_trial_dir,
    rebuild_result_json,
    select_pruned_trials,
)

ROOT = Path(__file__).resolve().parents[1]


def delete_exceptions_and_incomplete(
    main: Path, *, keep_incomplete: bool = False
) -> tuple[int, int]:
    removed_exc = 0
    removed_inc = 0
    for d in list(main.iterdir()):
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        rp = d / "result.json"
        if not rp.is_file():
            if keep_incomplete:
                continue
            shutil.rmtree(d)
            removed_inc += 1
            continue
        tr = json.loads(rp.read_text())
        if tr.get("exception_info"):
            shutil.rmtree(d)
            removed_exc += 1
    return removed_exc, removed_inc


def load_copied_set(sidecar: Path) -> set[str]:
    p = sidecar / "copied_trials.txt"
    if not p.is_file():
        return set()
    return {ln.strip() for ln in p.read_text().splitlines() if ln.strip()}


def copy_new_goods(main: Path, sidecar: Path, main_cfg: dict) -> list[Path]:
    copied_at_create = load_copied_set(sidecar)
    main_names = {
        d.name
        for d in main.iterdir()
        if d.is_dir() and "__" in d.name and d.name not in JOB_FILES
    }
    trials_dir_rel = f"{main_cfg.get('jobs_dir', 'jobs_new')}/{main_cfg['job_name']}"
    added: list[Path] = []

    for src in iter_good_trials(sidecar):
        if src.name in copied_at_create:
            continue
        if src.name in main_names:
            raise SystemExit(f"Trial already exists in main job: {src.name}")
        dest = main / src.name
        shutil.copytree(src, dest)
        patch_trial_dir(dest, trials_dir_rel, main_cfg)
        added.append(dest)
        main_names.add(src.name)

    return added


def merge_rerun(
    main: Path,
    sidecar: Path,
    *,
    keep_exceptions: bool = False,
    keep_incomplete: bool = False,
    mark_merged: bool = False,
) -> dict:
    if not main.is_dir() or not sidecar.is_dir():
        raise SystemExit("Main or sidecar job directory missing")

    meta = load_job_config(main)
    main_cfg = meta.raw_config
    added = copy_new_goods(main, sidecar, main_cfg)
    removed_exc, removed_inc = (0, 0)
    if not keep_exceptions:
        removed_exc, removed_inc = delete_exceptions_and_incomplete(
            main, keep_incomplete=keep_incomplete
        )

    _trials_before_prune, pruned_dirs = select_pruned_trials(main, meta, dry_run=False)
    extras_pruned = len(pruned_dirs)

    lock = main / "lock.json"
    if lock.is_file():
        lock.unlink()

    rebuild_result_json(main, meta)

    if mark_merged:
        mark_sidecar_merged(sidecar)

    manifest = main / "pruned_trials.txt"
    if pruned_dirs:
        manifest.write_text(
            f"# pruned {datetime.now(timezone.utc).isoformat()} attempts={meta.n_attempts}\n"
            + "\n".join(d.name for d in pruned_dirs)
            + "\n"
        )

    exc_slots_path = sidecar / "exception_slots.txt"
    exceptions_rerun = 0
    if exc_slots_path.is_file():
        exceptions_rerun = len([ln for ln in exc_slots_path.read_text().splitlines() if ln.strip()])

    return {
        "sidecar": sidecar.name,
        "new_goods": len(added),
        "removed_exceptions": removed_exc,
        "removed_incomplete": removed_inc,
        "extras_pruned": extras_pruned,
        "exceptions_rerun": exceptions_rerun,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main", type=Path, default=DEFAULT_MAIN)
    parser.add_argument("--sidecar", type=Path, required=True)
    parser.add_argument("--keep-exceptions", action="store_true", help="Do not delete exc dirs")
    parser.add_argument(
        "--keep-incomplete",
        action="store_true",
        help="Do not delete incomplete dirs (safe while main harbor is running)",
    )
    parser.add_argument("--mark-merged", action="store_true", help="Write merged.marker on sidecar")
    args = parser.parse_args()

    stats = merge_rerun(
        args.main,
        args.sidecar,
        keep_exceptions=args.keep_exceptions,
        keep_incomplete=args.keep_incomplete,
        mark_merged=args.mark_merged,
    )

    print(f"Merged {stats['sidecar']} -> {args.main.name}")
    print(f"  new good trials copied: {stats['new_goods']}")
    print(f"  removed exceptions: {stats['removed_exceptions']}")
    print(f"  removed incomplete: {stats['removed_incomplete']}")
    print(f"  extras pruned: {stats['extras_pruned']}")


if __name__ == "__main__":
    main()
