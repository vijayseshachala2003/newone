#!/usr/bin/env python3
"""Orchestrate Harbor jobs with parallel Phase1 (main) and Phase2 (sidecar rerun)."""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"

sys.path.insert(0, str(SCRIPTS))
from harbor_job_lib import (  # noqa: E402
    DEFAULT_MAIN,
    active_sidecar,
    analyze,
    cleanup_incomplete,
    harbor_running,
    load_job_config,
    mark_sidecar_merged,
    mark_sidecar_started,
    sidecar_has_new_goods,
    sidecar_merged,
    sidecar_needs_harbor,
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def log(msg: str, log_path: Path) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with log_path.open("a") as f:
        f.write(line + "\n")


def run_cmd(cmd: list[str], log_path: Path) -> int:
    log(f"exec: {' '.join(cmd)}", log_path)
    with log_path.open("a") as f:
        proc = subprocess.run(cmd, cwd=ROOT, stdout=f, stderr=subprocess.STDOUT)
    return proc.returncode


def _resolve_env_file(job: Path) -> str | None:
    """Derive ENV_FILE from the job's config.json dataset path.

    Checks: dataset/.env, then ../Thanos-all-samples/.env as fallback
    (TB33 uses Terminal-Bench-All-Samples but keys live in Thanos).
    """
    cfg_path = job / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        raw = json.loads(cfg_path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    for ds in raw.get("datasets") or []:
        ds_path = ds.get("path")
        if ds_path:
            env_file = Path(ds_path) / ".env"
            if env_file.is_file():
                return str(env_file)
            # Keys may live in a sibling dataset dir (e.g. Thanos-all-samples)
            parent = Path(ds_path).parent
            for sibling in ("Thanos-all-samples", "selected_tasks"):
                fallback = parent / sibling / ".env"
                if fallback.is_file():
                    return str(fallback)
    return None


def start_harbor(job: Path, n_concurrent: int | None, run_script: Path, log_path: Path) -> None:
    if harbor_running(job):
        return
    cmd = [str(run_script)]
    env = os.environ.copy()
    env["JOB"] = str(job)
    if n_concurrent is not None:
        env["N_CONCURRENT"] = str(n_concurrent)

    env_file = _resolve_env_file(job)
    if env_file:
        env["ENV_FILE"] = env_file
        env["DATASET"] = str(Path(env_file).parent)

    log(f"start harbor: JOB={job.name} N_CONCURRENT={n_concurrent} ENV_FILE={env_file}", log_path)
    with log_path.open("a") as f:
        subprocess.Popen(
            cmd,
            cwd=ROOT,
            env=env,
            stdout=f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    if "_rerun" in job.name:
        mark_sidecar_started(job)


def daemonize() -> None:
    if os.fork() > 0:
        raise SystemExit(0)
    os.setsid()
    if os.fork() > 0:
        raise SystemExit(0)
    os.chdir(ROOT)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    if devnull > 2:
        os.close(devnull)


def acquire_lock(job: Path) -> tuple[int, Path]:
    lock_path = job / "orchestrator.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SystemExit(0)
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd, lock_path


def maybe_start_main(
    job: Path,
    stats: dict,
    run_script: Path,
    main_concurrent: int,
    log_path: Path,
) -> None:
    if harbor_running(job):
        return
    if stats["total_need"] <= 0:
        return
    if stats["total_running"] > 0:
        n = cleanup_incomplete(job)
        if n:
            log(f"main: removed {n} orphan incomplete trial dirs", log_path)
        return
    log("phase 1: start/resume main", log_path)
    start_harbor(job, main_concurrent, run_script, log_path)


def maybe_create_sidecar(
    job: Path,
    stats: dict,
    exc_threshold: int,
    sidecar_concurrent: int,
    log_path: Path,
) -> Path | None:
    meta = stats["meta"]
    sidecar = active_sidecar(job, meta)
    if sidecar is not None:
        return sidecar
    rerunnable = stats["total_rerunnable_exc"]
    if rerunnable < exc_threshold:
        return None
    log(f"phase 2: create sidecar ({rerunnable} rerunnable exceptions)", log_path)
    rc = run_cmd(
        [
            sys.executable,
            str(SCRIPTS / "create-rerun-job.py"),
            "--source",
            str(job),
            "--exceptions-only",
            "--after-initial-pass",
            "--sidecar-concurrent",
            str(sidecar_concurrent),
        ],
        log_path,
    )
    if rc != 0:
        log(f"create sidecar failed rc={rc}", log_path)
        return None
    return active_sidecar(job, meta)


def maybe_start_sidecar(
    sidecar: Path | None,
    sidecar_concurrent: int,
    run_script: Path,
    log_path: Path,
) -> None:
    if sidecar is None or sidecar_merged(sidecar):
        return
    if harbor_running(sidecar):
        return
    if sidecar_needs_harbor(sidecar):
        log(f"phase 2: start/resume sidecar {sidecar.name}", log_path)
        start_harbor(sidecar, sidecar_concurrent, run_script, log_path)


def maybe_merge_sidecar(job: Path, sidecar: Path | None, log_path: Path) -> None:
    if sidecar is None or sidecar_merged(sidecar):
        return
    if harbor_running(sidecar):
        return
    if sidecar_needs_harbor(sidecar):
        return
    if not sidecar_has_new_goods(sidecar):
        log(f"phase 2: sidecar {sidecar.name} idle with no new goods; marking merged", log_path)
        mark_sidecar_merged(sidecar)
        return

    keep_incomplete = harbor_running(job)
    log(
        f"phase 2: merge {sidecar.name} -> {job.name} "
        f"(keep_incomplete={keep_incomplete})",
        log_path,
    )

    merge_mod = _load_module("merge_rerun", SCRIPTS / "merge-rerun.py")
    summary_mod = _load_module("update_run_summary", SCRIPTS / "update-run-summary.py")

    merge_stats = merge_mod.merge_rerun(
        job,
        sidecar,
        keep_incomplete=keep_incomplete,
        mark_merged=True,
    )
    summary = summary_mod.record_merge_round(job, merge_stats)
    summary_mod.append_markdown_block(job, merge_stats, summary)
    log(
        f"merge done: new_goods={merge_stats['new_goods']} "
        f"removed_exc={merge_stats['removed_exceptions']} "
        f"pruned={merge_stats['extras_pruned']}",
        log_path,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", type=Path, default=DEFAULT_MAIN)
    parser.add_argument("--poll", type=int, default=60, help="Seconds between checks")
    parser.add_argument("--once", action="store_true", help="Single decision step then exit")
    parser.add_argument("--daemon", action="store_true", help="Detach from terminal (double-fork)")
    parser.add_argument("--main-concurrent", type=int, default=None)
    parser.add_argument("--sidecar-concurrent", type=int, default=4)
    parser.add_argument(
        "--exc-threshold",
        type=int,
        default=1,
        help="Min rerunnable exceptions before creating sidecar",
    )
    args = parser.parse_args()

    job: Path = args.job
    meta = load_job_config(job)
    main_concurrent = args.main_concurrent or meta.n_concurrent_trials
    log_path = job / "orchestrator.log"
    run_script = SCRIPTS / "run-job-resume.sh"

    if args.daemon and not args.once:
        daemonize()
        acquire_lock(job)
        (job / "orchestrator.pid").write_text(str(os.getpid()))
    elif not args.once:
        acquire_lock(job)

    log(
        "orchestrator started "
        f"job={meta.job_name} n_attempts={meta.n_attempts} "
        f"main_n={main_concurrent} sidecar_n={args.sidecar_concurrent}",
        log_path,
    )

    while True:
        stats = analyze(job)
        sidecar = active_sidecar(job, meta)
        sidecar_stats = analyze(sidecar) if sidecar else None
        main_h = harbor_running(job)
        sidecar_h = harbor_running(sidecar) if sidecar else False

        sidecar_line = ""
        if sidecar_stats:
            sidecar_line = (
                f" sidecar={sidecar.name} s_good={sidecar_stats['total_good']} "
                f"s_exc={sidecar_stats['total_exc']} s_run={sidecar_stats['total_running']} "
                f"s_need={sidecar_stats['total_need']}"
            )
        log(
            f"status: complete={stats['full']}/{stats['target']} good={stats['total_good']} "
            f"exc={stats['total_exc']} rerunnable_exc={stats['total_rerunnable_exc']} "
            f"running={stats['total_running']} need={stats['total_need']} "
            f"main_h={main_h} sidecar_h={sidecar_h}{sidecar_line}",
            log_path,
        )

        if (
            stats["full"] >= stats["target"]
            and stats["total_exc"] == 0
            and stats["total_need"] == 0
            and not main_h
            and not sidecar_h
            and (sidecar is None or sidecar_merged(sidecar))
        ):
            summary_mod = _load_module("update_run_summary", SCRIPTS / "update-run-summary.py")
            summary_mod.record_completion(job)
            log(
                f"DONE: {stats['target']}/{stats['target']} tasks at "
                f"{stats['slots_per_task']}/{stats['slots_per_task']}",
                log_path,
            )
            return

        maybe_merge_sidecar(job, sidecar, log_path)
        sidecar = active_sidecar(job, meta)

        maybe_start_main(job, stats, run_script, main_concurrent, log_path)

        sidecar = maybe_create_sidecar(
            job, stats, args.exc_threshold, args.sidecar_concurrent, log_path
        )
        maybe_start_sidecar(sidecar, args.sidecar_concurrent, run_script, log_path)

        if args.once:
            return
        time.sleep(args.poll)


if __name__ == "__main__":
    main()
