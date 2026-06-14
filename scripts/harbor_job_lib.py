"""Config-driven helpers for Harbor job orchestration (Phase1 + Phase2 sidecar)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from harbor.models.job.result import JobResult, JobStats
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult

ROOT = Path(__file__).resolve().parents[1]
JOBS_DIR = ROOT / "jobs_new"
_DEFAULT_JOB_NAME = os.environ.get("JOB_NAME", "strands_thanos_pass16_partial30")
DEFAULT_MAIN = Path(os.environ.get("JOB", str(JOBS_DIR / _DEFAULT_JOB_NAME)))

JOB_FILES = {
    "config.json",
    "result.json",
    "job.log",
    "lock.json",
    "resume.log",
    "partial30.log",
    "orchestrator.log",
    "orchestrator.lock",
    "orchestrator.pid",
    "task_list.txt",
    "copied_trials.txt",
    "exception_slots.txt",
    "reserved_slots.txt",
    "merged.marker",
    "started.marker",
    "RUN_SUMMARY.md",
    "run_summary.json",
    "pruned_trials.txt",
}

PHASE1_RESERVED_EXCEPTION = "Phase1ReservedError"


@dataclass
class JobMeta:
    job: Path
    n_attempts: int
    agents: list[dict]
    n_agents: int
    slots_per_task: int
    task_names: list[str]
    n_tasks: int
    n_total_trials: int
    n_concurrent_trials: int
    jobs_dir: str
    job_name: str
    raw_config: dict


def load_job_config(job: Path) -> JobMeta:
    cfg_path = job / "config.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Missing config.json in {job}")
    raw = json.loads(cfg_path.read_text())
    n_attempts = int(raw.get("n_attempts", 1))
    agents = raw.get("agents") or []
    n_agents = len(agents)
    slots_per_task = n_attempts * n_agents

    task_names = task_names_for_job(job, raw)
    n_tasks = len(task_names)
    jobs_dir = raw.get("jobs_dir", "jobs_new")
    job_name = raw.get("job_name", job.name)

    return JobMeta(
        job=job,
        n_attempts=n_attempts,
        agents=agents,
        n_agents=n_agents,
        slots_per_task=slots_per_task,
        task_names=task_names,
        n_tasks=n_tasks,
        n_total_trials=n_tasks * slots_per_task,
        n_concurrent_trials=int(raw.get("n_concurrent_trials", 8)),
        jobs_dir=jobs_dir,
        job_name=job_name,
        raw_config=raw,
    )


def task_names_for_job(job: Path, cfg: dict | None = None) -> list[str]:
    task_list = job / "task_list.txt"
    if task_list.is_file():
        names = [ln.strip() for ln in task_list.read_text().splitlines() if ln.strip()]
        if names:
            return names

    if cfg is None:
        cfg_path = job / "config.json"
        if cfg_path.is_file():
            cfg = json.loads(cfg_path.read_text())
        else:
            cfg = {}

    for ds in cfg.get("datasets") or []:
        names = ds.get("task_names")
        if names:
            return list(names)

    seen: set[str] = set()
    for d in sorted(job.iterdir()):
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        seen.add(task_key(d))
    return sorted(seen)


def ensure_task_list(job: Path, meta: JobMeta | None = None) -> None:
    task_list = job / "task_list.txt"
    if task_list.is_file():
        return
    meta = meta or load_job_config(job)
    task_list.write_text("\n".join(meta.task_names) + "\n")


def model_bucket(model_name: str, agents: list[dict]) -> str:
    if not model_name:
        return "unknown"
    for i, agent in enumerate(agents):
        agent_model = agent.get("model_name") or ""
        if agent_model and agent_model == model_name:
            return f"agent{i}:{agent_model}"
    return model_name


def resolve_task_name(trial_dir: Path) -> str | None:
    cfg_path = trial_dir / "config.json"
    if cfg_path.is_file():
        task_path = json.loads(cfg_path.read_text()).get("task", {}).get("path")
        if task_path:
            return Path(task_path).name
    rp = trial_dir / "result.json"
    if rp.is_file():
        task_path = json.loads(rp.read_text()).get("config", {}).get("task", {}).get("path")
        if task_path:
            return Path(task_path).name
    return None


def task_key(trial_dir: Path) -> str:
    for name in ("config.json", "result.json"):
        p = trial_dir / name
        if not p.is_file():
            continue
        data = json.loads(p.read_text())
        if name == "config.json":
            task_path = data.get("task", {}).get("path")
        else:
            task_path = (data.get("config") or {}).get("task", {}).get("path")
        if task_path:
            return Path(task_path).name
    return trial_dir.name.rsplit("__", 1)[0]


def is_real_exception(tr: dict) -> bool:
    exc = tr.get("exception_info")
    if not exc:
        return False
    return exc.get("exception_type") != PHASE1_RESERVED_EXCEPTION


def iter_exception_trials(source: Path, *, rerunnable_only: bool = False) -> list[Path]:
    meta = load_job_config(source)
    stats = analyze(source, meta=meta)
    rerunnable_tasks = {
        row["task"] for row in stats["tasks"] if row.get("initial_pass_complete")
    }

    trials: list[Path] = []
    for d in sorted(source.iterdir()):
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        rp = d / "result.json"
        if not rp.is_file():
            continue
        tr = json.loads(rp.read_text())
        if not is_real_exception(tr):
            continue
        if rerunnable_only:
            task = task_key(d)
            if task not in rerunnable_tasks:
                continue
        trials.append(d)
    return trials


def iter_good_trials(source: Path) -> list[Path]:
    trials: list[Path] = []
    for d in sorted(source.iterdir()):
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        rp = d / "result.json"
        if not rp.is_file():
            continue
        tr = json.loads(rp.read_text())
        if tr.get("exception_info"):
            continue
        trials.append(d)
    return trials


def patch_trial_dir(dest: Path, trials_dir_rel: str, job_cfg: dict) -> None:
    cfg_path = dest / "config.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["trials_dir"] = trials_dir_rel
    cfg["agent_setup_timeout_multiplier"] = job_cfg.get("agent_setup_timeout_multiplier")
    cfg["environment_build_timeout_multiplier"] = job_cfg.get(
        "environment_build_timeout_multiplier"
    )
    cfg_path.write_text(json.dumps(cfg, indent=4) + "\n")

    rp = dest / "result.json"
    if rp.is_file():
        data = json.loads(rp.read_text())
        data["trial_uri"] = f"file://{dest.resolve()}"
        if data.get("config") is not None:
            data["config"]["trials_dir"] = trials_dir_rel
            data["config"]["agent_setup_timeout_multiplier"] = job_cfg.get(
                "agent_setup_timeout_multiplier"
            )
            data["config"]["environment_build_timeout_multiplier"] = job_cfg.get(
                "environment_build_timeout_multiplier"
            )
        rp.write_text(json.dumps(data, indent=4) + "\n")


def cleanup_incomplete(job: Path) -> int:
    removed = 0
    for d in list(job.iterdir()):
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        if not (d / "result.json").is_file():
            shutil.rmtree(d)
            removed += 1
    return removed


def _empty_task_row(meta: JobMeta) -> dict:
    row: dict = {"good": 0, "exc": 0, "running": 0, "rerunnable_exc": 0, "need": 0}
    for i in range(meta.n_agents):
        bucket = model_bucket(meta.agents[i].get("model_name") or "", meta.agents)
        row[f"good_{bucket}"] = 0
        row[f"exc_{bucket}"] = 0
        row[f"attempted_{bucket}"] = 0
    return row


def _task_initial_pass_complete(row: dict, meta: JobMeta) -> bool:
    for i in range(meta.n_agents):
        bucket = model_bucket(meta.agents[i].get("model_name") or "", meta.agents)
        attempted = row.get(f"attempted_{bucket}", 0)
        if attempted < meta.n_attempts:
            return False
    return True


def analyze(job: Path, meta: JobMeta | None = None) -> dict:
    meta = meta or load_job_config(job)
    by_task: dict[str, dict] = defaultdict(lambda: _empty_task_row(meta))

    for d in job.iterdir():
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        task = task_key(d)
        rp = d / "result.json"
        if not rp.is_file():
            by_task[task]["running"] += 1
            continue

        tr = json.loads(rp.read_text())
        if tr.get("exception_info") and tr["exception_info"].get("exception_type") == PHASE1_RESERVED_EXCEPTION:
            continue

        model = (tr.get("config") or {}).get("agent", {}).get("model_name") or ""
        bucket = model_bucket(model, meta.agents)

        if is_real_exception(tr):
            by_task[task]["exc"] += 1
            by_task[task][f"exc_{bucket}"] = by_task[task].get(f"exc_{bucket}", 0) + 1
            by_task[task][f"attempted_{bucket}"] = by_task[task].get(f"attempted_{bucket}", 0) + 1
            continue

        by_task[task]["good"] += 1
        by_task[task][f"good_{bucket}"] = by_task[task].get(f"good_{bucket}", 0) + 1
        by_task[task][f"attempted_{bucket}"] = by_task[task].get(f"attempted_{bucket}", 0) + 1

    tasks_out: list[dict] = []
    full: list[dict] = []
    partial: list[dict] = []

    for task in meta.task_names:
        c = dict(by_task.get(task, _empty_task_row(meta)))
        c["task"] = task
        c["need"] = max(0, meta.slots_per_task - c["good"])
        c["initial_pass_complete"] = _task_initial_pass_complete(c, meta)
        if c["initial_pass_complete"] and c["exc"] > 0:
            c["rerunnable_exc"] = c["exc"]
        else:
            c["rerunnable_exc"] = 0
        tasks_out.append(c)
        if c["good"] >= meta.slots_per_task:
            full.append(c)
        else:
            partial.append(c)

    total_good = sum(r["good"] for r in tasks_out)
    total_exc = sum(r["exc"] for r in tasks_out)
    total_running = sum(r["running"] for r in tasks_out)
    total_need = sum(r["need"] for r in tasks_out)
    total_rerunnable_exc = sum(r["rerunnable_exc"] for r in tasks_out)

    return {
        "job": job,
        "meta": meta,
        "target": meta.n_tasks,
        "n_total_slots": meta.n_total_trials,
        "slots_per_task": meta.slots_per_task,
        "n_attempts": meta.n_attempts,
        "full": len(full),
        "partial": len(partial),
        "total_good": total_good,
        "total_exc": total_exc,
        "total_rerunnable_exc": total_rerunnable_exc,
        "total_running": total_running,
        "total_need": total_need,
        "attempted": total_good + total_exc,
        "tasks": tasks_out,
        "full_tasks": full,
        "partial_tasks": partial,
    }


def select_pruned_trials(
    job: Path,
    meta: JobMeta | None = None,
    *,
    dry_run: bool = False,
) -> tuple[list[TrialResult], list[Path]]:
    """Keep earliest n_attempts good trials per (task, model); return trials + dirs to remove."""
    meta = meta or load_job_config(job)
    groups: dict[tuple[str, str], list[tuple[Path, str]]] = defaultdict(list)
    to_remove: list[Path] = []

    for d in sorted(job.iterdir()):
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        rp = d / "result.json"
        if not rp.is_file():
            if not dry_run:
                shutil.rmtree(d)
            to_remove.append(d)
            continue

        tr_raw = json.loads(rp.read_text())
        if tr_raw.get("exception_info"):
            if not dry_run:
                shutil.rmtree(d)
            to_remove.append(d)
            continue

        task = task_key(d)
        model = (tr_raw.get("config") or {}).get("agent", {}).get("model_name") or ""
        bucket = model_bucket(model, meta.agents)
        started = tr_raw.get("started_at") or ""
        groups[(task, bucket)].append((d, started))

    kept_dirs: list[Path] = []
    for (_task, _bucket), rows in sorted(groups.items()):
        rows.sort(key=lambda r: r[1])
        keep = rows[: meta.n_attempts]
        drop = rows[meta.n_attempts :]
        for trial_dir, _started in keep:
            kept_dirs.append(trial_dir)
        for trial_dir, _started in drop:
            to_remove.append(trial_dir)
            if not dry_run:
                shutil.rmtree(trial_dir)

    trials = [
        TrialResult.model_validate_json((d / "result.json").read_text()) for d in kept_dirs
    ]
    return trials, to_remove


def rebuild_result_json(job: Path, meta: JobMeta | None = None) -> None:
    meta = meta or load_job_config(job)
    ensure_task_list(job, meta)
    trials, _removed = select_pruned_trials(job, meta, dry_run=False)
    stats = JobStats.from_trial_results(
        trials, n_total_trials=meta.n_total_trials, n_retries=0
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    existing = job / "result.json"
    job_id = str(uuid.uuid4())
    started_at = now
    if existing.is_file():
        old = json.loads(existing.read_text())
        job_id = old.get("id", job_id)
        started_at = old.get("started_at", started_at)

    finished_at = None
    stats_data = analyze(job, meta)
    if (
        stats_data["full"] >= stats_data["target"]
        and stats_data["total_exc"] == 0
        and stats_data["total_need"] == 0
    ):
        finished_at = now

    job_result = JobResult(
        id=job_id,
        started_at=started_at,
        updated_at=now,
        finished_at=finished_at,
        n_total_trials=meta.n_total_trials,
        stats=stats,
    )
    (job / "result.json").write_text(job_result.model_dump_json(indent=4) + "\n")


def harbor_running(job: Path) -> bool:
    """True if harbor run or harbor job resume is active for this job."""
    job_str = str(job.resolve())
    job_name = job.name
    try:
        meta = load_job_config(job)
        job_name = meta.job_name
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        pass

    for pattern in ("harbor job resume", "harbor run"):
        try:
            out = subprocess.run(
                ["pgrep", "-fl", pattern],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            continue
        for line in out.stdout.splitlines():
            if job_str in line or f"--job-name {job_name}" in line:
                return True
            if f"/{job_name}/" in line or line.rstrip().endswith(f"/{job_name}"):
                return True
    return False


def jobs_dir_for(main_job: Path, meta: JobMeta | None = None) -> Path:
    meta = meta or load_job_config(main_job)
    return ROOT / meta.jobs_dir


def next_rerun_name(main_job: Path, meta: JobMeta | None = None) -> str:
    meta = meta or load_job_config(main_job)
    prefix = f"{meta.job_name}_rerun"
    jobs_root = jobs_dir_for(main_job, meta)
    n = 1
    while (jobs_root / f"{prefix}{n}").exists():
        n += 1
    return f"{prefix}{n}"


def trial_match_key(tc: TrialConfig) -> str:
    payload = tc.model_dump(exclude={"trial_name", "job_id", "trials_dir"}, mode="json")
    return json.dumps(payload, sort_keys=True)


def lock_trial_to_config(raw: dict) -> TrialConfig:
    data = copy.deepcopy(raw)
    task = data["task"]
    if task.get("path") and task.get("name"):
        del task["name"]
    return TrialConfig.model_validate(data)


def load_planned_configs(source: Path) -> list[TrialConfig]:
    lock_path = source / "lock.json"
    if not lock_path.is_file():
        raise FileNotFoundError(f"Missing lock.json in {source}")
    lock = json.loads(lock_path.read_text())
    return [lock_trial_to_config(t) for t in lock["trials"]]


def index_existing_trials(source: Path) -> list[tuple[TrialConfig, dict, Path]]:
    rows: list[tuple[TrialConfig, dict, Path]] = []
    for d in sorted(source.iterdir()):
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        cfg_path = d / "config.json"
        rp = d / "result.json"
        if not cfg_path.is_file() or not rp.is_file():
            continue
        rows.append(
            (
                TrialConfig.model_validate_json(cfg_path.read_text()),
                json.loads(rp.read_text()),
                d,
            )
        )
    return rows


def match_planned_to_existing(
    planned: list[TrialConfig],
    existing: list[tuple[TrialConfig, dict, Path]],
) -> tuple[dict[int, int], list[TrialConfig]]:
    matched: dict[int, int] = {}
    unmatched: list[TrialConfig] = []
    for pi, pc in enumerate(planned):
        pk = trial_match_key(pc)
        found: int | None = None
        for ei, (ec, _tr, _d) in enumerate(existing):
            if ei in matched:
                continue
            if trial_match_key(ec) == pk:
                found = ei
                break
        if found is None:
            unmatched.append(pc)
        else:
            matched[found] = pi
    return matched, unmatched


def reserved_trial_name(planned: TrialConfig) -> str:
    task_id = planned.task.get_task_id()
    task_name = task_id.get_name().split("/")[-1][:32].rstrip("_-")
    digest = hashlib.sha256(trial_match_key(planned).encode()).hexdigest()[:7]
    return f"{task_name}__p1r{digest}"


def write_phase1_reserved_trial(
    dest: Path,
    planned: TrialConfig,
    trials_dir_rel: str,
    job_cfg: dict,
) -> None:
    trial_name = reserved_trial_name(planned)
    trial_dir = dest / trial_name
    if trial_dir.exists():
        return
    trial_dir.mkdir(parents=True)

    cfg = planned.model_copy(deep=True)
    cfg.trial_name = trial_name
    cfg.trials_dir = Path(trials_dir_rel)
    (trial_dir / "config.json").write_text(cfg.model_dump_json(indent=4) + "\n")

    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    task_name = planned.task.get_task_id().get_name().split("/")[-1]
    result = {
        "id": str(uuid.uuid4()),
        "task_name": task_name,
        "trial_name": trial_name,
        "trial_uri": f"file://{trial_dir.resolve()}",
        "task_id": {"path": str(planned.task.path)} if planned.task.path else {},
        "source": planned.task.source,
        "task_checksum": "",
        "config": json.loads(cfg.model_dump_json()),
        "agent_info": {"name": "StrandsInstalledAgent", "version": "0.1.0", "model_info": None},
        "exception_info": {
            "exception_type": PHASE1_RESERVED_EXCEPTION,
            "exception_message": "Reserved for phase-1 main job; do not run on sidecar.",
            "exception_traceback": "",
            "occurred_at": now,
        },
        "started_at": now,
        "finished_at": now,
    }
    (trial_dir / "result.json").write_text(json.dumps(result, indent=4) + "\n")
    patch_trial_dir(trial_dir, trials_dir_rel, job_cfg)


def sidecar_merged(sidecar: Path) -> bool:
    return (sidecar / "merged.marker").is_file()


def mark_sidecar_merged(sidecar: Path) -> None:
    (sidecar / "merged.marker").write_text(
        datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "\n"
    )


def sidecar_started(sidecar: Path) -> bool:
    return (sidecar / "started.marker").is_file()


def mark_sidecar_started(sidecar: Path) -> None:
    (sidecar / "started.marker").write_text(
        datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "\n"
    )


def sidecar_has_incomplete(sidecar: Path) -> bool:
    for d in sidecar.iterdir():
        if not d.is_dir() or d.name in JOB_FILES or "__" not in d.name:
            continue
        if not (d / "result.json").is_file():
            return True
    return False


def active_sidecar(main: Path, meta: JobMeta | None = None) -> Path | None:
    meta = meta or load_job_config(main)
    prefix = f"{meta.job_name}_rerun"
    jobs_root = jobs_dir_for(main, meta)
    reruns = sorted(
        [p for p in jobs_root.iterdir() if p.is_dir() and p.name.startswith(prefix)],
        key=lambda p: p.stat().st_mtime,
    )
    for sidecar in reversed(reruns):
        if sidecar_merged(sidecar):
            continue
        if not (sidecar / "result.json").is_file():
            continue
        return sidecar
    return None


def load_copied_set(sidecar: Path) -> set[str]:
    p = sidecar / "copied_trials.txt"
    if not p.is_file():
        return set()
    return {ln.strip() for ln in p.read_text().splitlines() if ln.strip()}


def sidecar_has_new_goods(sidecar: Path) -> bool:
    copied = load_copied_set(sidecar)
    for d in iter_good_trials(sidecar):
        if d.name not in copied:
            return True
    return False


def sidecar_needs_harbor(sidecar: Path) -> bool:
    if sidecar_merged(sidecar):
        return False
    stats = analyze(sidecar)
    if stats["total_running"] > 0:
        return False
    if not sidecar_started(sidecar):
        return True
    if sidecar_has_incomplete(sidecar):
        return True
    if not (sidecar / "job.log").is_file():
        return True
    return False


def latest_rerun_job(main_job: Path, meta: JobMeta | None = None) -> Path | None:
    meta = meta or load_job_config(main_job)
    prefix = f"{meta.job_name}_rerun"
    jobs_root = jobs_dir_for(main_job, meta)
    reruns = sorted(
        [p for p in jobs_root.iterdir() if p.is_dir() and p.name.startswith(prefix)],
        key=lambda p: p.stat().st_mtime,
    )
    return reruns[-1] if reruns else None
