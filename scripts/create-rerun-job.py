#!/usr/bin/env python3
"""Create a sidecar rerun job: copy good trials, reserve need slots, rerun exceptions."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harbor.models.job.result import JobResult, JobStats
from harbor.models.trial.result import TrialResult

from harbor_job_lib import (
    DEFAULT_MAIN,
    analyze,
    ensure_task_list,
    index_existing_trials,
    iter_exception_trials,
    iter_good_trials,
    load_job_config,
    load_planned_configs,
    match_planned_to_existing,
    next_rerun_name,
    patch_trial_dir,
    reserved_trial_name,
    resolve_task_name,
    write_phase1_reserved_trial,
)

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_MAIN)
    parser.add_argument("--dest-name", help="Default: auto {job_name}_rerunN")
    parser.add_argument("--jobs-dir", help="Override jobs_dir from source config")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--exceptions-only",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Reserve phase-1 need slots; sidecar reruns exceptions only (default)",
    )
    parser.add_argument(
        "--after-initial-pass",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Only include exceptions from tasks that completed initial pass (default)",
    )
    parser.add_argument(
        "--sidecar-concurrent",
        type=int,
        default=4,
        help="n_concurrent_trials written into sidecar config.json",
    )
    args = parser.parse_args()

    source: Path = args.source
    if not source.is_dir():
        raise SystemExit(f"Source job not found: {source}")

    meta = load_job_config(source)
    ensure_task_list(source, meta)
    task_names = meta.task_names

    dest_name = args.dest_name or next_rerun_name(source, meta)
    jobs_dir = args.jobs_dir or meta.jobs_dir
    dest = ROOT / jobs_dir / dest_name
    if dest.exists():
        if not args.overwrite:
            raise SystemExit(f"Refusing to overwrite {dest} (pass --overwrite)")
        shutil.rmtree(dest)
    dest.mkdir(parents=True)

    try:
        _create_sidecar(source, dest, dest_name, jobs_dir, meta, task_names, args)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _create_sidecar(
    source: Path,
    dest: Path,
    dest_name: str,
    jobs_dir: str,
    meta,
    task_names: list[str],
    args,
) -> None:
    template = json.loads((source / "config.json").read_text())
    cfg = json.loads(json.dumps(template))
    cfg["job_name"] = dest_name
    cfg["jobs_dir"] = jobs_dir
    cfg["n_concurrent_trials"] = args.sidecar_concurrent
    (dest / "config.json").write_text(json.dumps(cfg, indent=4) + "\n")

    trials_dir_rel = f"{jobs_dir}/{dest_name}"
    selected = set(task_names)
    copied_names: list[str] = []
    exception_slots: list[str] = []
    reserved_slots: list[str] = []
    by_task: dict[str, int] = defaultdict(int)

    for src in iter_good_trials(source):
        name = resolve_task_name(src)
        if name not in selected:
            continue
        dest_trial = dest / src.name
        if dest_trial.exists():
            raise SystemExit(f"Duplicate trial name while copying: {src.name}")
        shutil.copytree(src, dest_trial)
        patch_trial_dir(dest_trial, trials_dir_rel, cfg)
        copied_names.append(src.name)
        by_task[name] += 1

    if not copied_names:
        raise SystemExit("No good trials copied from source")

    if args.exceptions_only:
        rerunnable = {
            d.name
            for d in iter_exception_trials(source, rerunnable_only=args.after_initial_pass)
        }
        planned = load_planned_configs(source)
        existing = index_existing_trials(source)
        matched, unmatched = match_planned_to_existing(planned, existing)
        for ei, _pi in matched.items():
            _ec, tr, trial_dir = existing[ei]
            if tr.get("exception_info") and trial_dir.name in rerunnable:
                exception_slots.append(trial_dir.name)
        for planned_cfg in unmatched:
            write_phase1_reserved_trial(dest, planned_cfg, trials_dir_rel, cfg)
            reserved_slots.append(reserved_trial_name(planned_cfg))

    (dest / "copied_trials.txt").write_text("\n".join(sorted(copied_names)) + "\n")
    if exception_slots:
        (dest / "exception_slots.txt").write_text("\n".join(sorted(exception_slots)) + "\n")
    if reserved_slots:
        (dest / "reserved_slots.txt").write_text("\n".join(sorted(reserved_slots)) + "\n")
    (dest / "task_list.txt").write_text("\n".join(task_names) + "\n")

    trial_dirs = [d for d in dest.iterdir() if d.is_dir() and (d / "result.json").is_file()]
    trials = [
        TrialResult.model_validate_json((d / "result.json").read_text()) for d in trial_dirs
    ]
    n_total = meta.n_total_trials
    stats = JobStats.from_trial_results(trials, n_total_trials=n_total, n_retries=0)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    job = JobResult(
        id=str(uuid.uuid4()),
        started_at=now,
        updated_at=now,
        finished_at=None,
        n_total_trials=n_total,
        stats=stats,
    )
    (dest / "result.json").write_text(job.model_dump_json(indent=4) + "\n")

    sidecar_slots = len(exception_slots) if args.exceptions_only else n_total - len(copied_names)

    print(f"Created rerun job: {dest.relative_to(ROOT)}")
    print(f"  copied good trials: {len(copied_names)}")
    print(f"  exception slots to rerun: {len(exception_slots)}")
    print(f"  phase-1 reserved slots: {len(reserved_slots)}")
    print(f"  sidecar n_concurrent_trials: {args.sidecar_concurrent}")
    print(f"  harbor slots to run: {sidecar_slots}")


if __name__ == "__main__":
    main()
