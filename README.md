# harbor-strands

Harbor installed-agent integration for [Strands Agents](https://strandsagents.com) (Terminal Bench / Harbor tasks).

## Setup

```bash
cd harbor-strands
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Run a task

**Recommended (fast, reuses Docker images and Strands install):**

```bash
./scripts/run-fast.sh \
  -p /path/to/task \
  --env-file /path/to/.env \
  -m anthropic/claude-sonnet-4-6 \
  -n 1
```

Or explicitly:

```bash
harbor run \
  -c configs/fast.yaml \
  --no-delete \
  --no-force-build \
  -p /path/to/task \
  --env-file /path/to/.env \
  --agent-import-path harbor_strands.installed_agent:StrandsInstalledAgent \
  -m anthropic/claude-sonnet-4-6 \
  -n 1
```

### Speed and Docker caching

Harbor defaults to `delete: true`, which runs `docker compose down --rmi all` after each trial and **removes task images** (`hb__<task-name>`). The next run then rebuilds the full image (R stack, apt, etc.).

| Setting | Effect |
|---------|--------|
| `--no-delete` + `configs/fast.yaml` | Keeps `hb__*` images; second run skips image rebuild |
| `--no-force-build` | Default; do not pass `--force-build` unless the task Dockerfile changed |

Use `--force-build` only when you changed the task’s Dockerfile or `docker-compose.yaml`.

### Optional agent kwargs

| Kwarg | Default | Description |
|-------|---------|-------------|
| `max_tokens` | `8192` | Max tokens per model response |
| `max_turns` | `80` | Max model turns before stopping |
| `shell_timeout` | `60` | Shell command timeout (seconds) |

Example:

```bash
harbor run ... --agent-kwarg max_tokens=16384
```

## Model notes

- Prefer **tool-capable** models (e.g. `anthropic/claude-sonnet-4-6`). Some OpenRouter models may ramble without calling the shell tool.
- The runner enforces non-interactive shell, retries once if the first turn skips tools, and surfaces `max_tokens` failures clearly.

## Orchestration (Phase1 + Phase2)

For long benchmark jobs with automatic exception reruns, see [docs/ORCHESTRATION.md](docs/ORCHESTRATION.md).

Quick resume:

```bash
export JOB_NAME=strands_tb33_pass16_opus_glm
./scripts/run-job-resume.sh
```

Patch Terminal-Bench Dockerfiles from Thanos-validated fixes:

```bash
python scripts/patch-terminal-bench-for-strands.py
```
