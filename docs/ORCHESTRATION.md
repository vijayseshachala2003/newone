# Phase1 + Phase2 Harbor orchestration

Automated two-phase benchmark runs for any Harbor job defined by `config.json`.

## Overview

```mermaid
flowchart TD
    subgraph phase1 [Phase1 Main Job]
        P1[harbor job resume] --> P1Fill[Fill missing good slots]
    end
    subgraph phase2 [Phase2 Sidecar]
        P2Create[create-rerun-job.py] --> P2Run[harbor job resume on sidecar]
        P2Run --> P2Merge[merge-rerun.py]
    end
    P1Fill --> P2Create
    P2Merge --> P1Fill
```

| Phase | Job | Purpose |
|-------|-----|---------|
| **Phase1 (main)** | `jobs_new/<job-name>/` | Fill remaining good trial slots (`need`) |
| **Phase2 (sidecar)** | `jobs_new/<job-name>_rerunN/` | Rerun **exception slots only** after a task completes its initial pass |
| **Merge** | main ← sidecar | Copy new goods, delete main exceptions, prune extras |

Phase2 starts only when a task has completed its initial `n_attempts × models` pass and still has rerunnable exceptions.

## Quick start

1. Start a Harbor job (creates `jobs_new/<job-name>/`):

```bash
cd harbor-strands
source .venv/bin/activate

export DATASET=/path/to/selected_tasks
export ENV_FILE="${DATASET}/.env"
export JOB_NAME=strands_claude_opus_pass5

harbor run \
  --path "${DATASET}" \
  --agent-import-path harbor_strands.installed_agent:StrandsInstalledAgent \
  --env-file "${ENV_FILE}" \
  --model anthropic/claude-opus-4-6 \
  --n-attempts 5 \
  --n-concurrent 5 \
  --jobs-dir ./jobs_new \
  --job-name "${JOB_NAME}" \
  -y
```

2. Start the orchestrator (runs Phase1 + Phase2 in parallel):

```bash
export JOB="jobs_new/${JOB_NAME}"
./scripts/run-harbor-orchestrator.sh
```

3. Monitor:

```bash
python scripts/check-harbor-job.py --job "${JOB}"
tail -f "${JOB}/orchestrator.log"
```

## Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `JOB` | `jobs_new/${JOB_NAME}` | Main job directory |
| `JOB_NAME` | `strands_thanos_pass16_partial30` | Folder name under `jobs_new/` |
| `DATASET` | `../Thanos-all-samples` | Task dataset path |
| `ENV_FILE` | `${DATASET}/.env` | API keys |
| `N_CONCURRENT` | from `config.json` | Override concurrency for resume |
| `MAIN_CONCURRENT` | from `config.json` | Phase1 concurrency |
| `SIDECAR_CONCURRENT` | `4` | Phase2 sidecar concurrency |
| `POLL` | `90` | Orchestrator poll interval (seconds) |

## Manual steps

Create a sidecar manually:

```bash
python scripts/create-rerun-job.py \
  --source "jobs_new/${JOB_NAME}" \
  --exceptions-only \
  --after-initial-pass
```

Resume sidecar only:

```bash
N_CONCURRENT=4 JOB="jobs_new/${JOB_NAME}_rerun1" ./scripts/run-job-resume.sh
```

Merge sidecar back into main:

```bash
python scripts/merge-rerun.py \
  --main "jobs_new/${JOB_NAME}" \
  --sidecar "jobs_new/${JOB_NAME}_rerun1" \
  --mark-merged
```

Prune extras beyond pass@N:

```bash
python scripts/prune-partial30-extras.py --job "jobs_new/${JOB_NAME}"
```

## EC2 bootstrap

```bash
./scripts/bootstrap-ec2.sh
# then in tmux:
export JOB=jobs_new/YOUR_JOB_NAME
./scripts/run-harbor-orchestrator.sh
```

## Output files

Under `jobs_new/<job-name>/`:

| File | Purpose |
|------|---------|
| `config.json` | Job config (attempts, agents, concurrency) |
| `result.json` | Aggregate pass@k stats |
| `orchestrator.log` | Orchestrator decisions |
| `RUN_SUMMARY.md` | Human-readable merge/completion log |
| `run_summary.json` | Machine-readable rerun stats |
| `<task>__<id>/` | Per-trial artifacts |

## Do not

- Run two orchestrators on the same job (file lock prevents this)
- Delete good trial directories under the main job
- Commit `jobs_new/`, logs, or `.env` (see `.gitignore`)
