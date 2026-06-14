#!/usr/bin/env bash
# Daemonize Harbor orchestrator (parallel Phase1 main + Phase2 sidecar).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
JOB="${JOB:-${ROOT}/jobs_new/${JOB_NAME:-strands_thanos_pass16_partial30}}"
POLL="${POLL:-90}"
MAIN_CONCURRENT="${MAIN_CONCURRENT:-}"
SIDECAR_CONCURRENT="${SIDECAR_CONCURRENT:-4}"
LOG="${JOB}/orchestrator.log"
PID_FILE="${JOB}/orchestrator.pid"

export PATH="${ROOT}/.venv/bin:${PATH}"

# Source ENV_FILE so API keys are in the orchestrator's environment.
# The Python orchestrator also resolves ENV_FILE from config.json per-job.
if [[ -n "${ENV_FILE:-}" && -f "${ENV_FILE}" ]]; then
  # shellcheck disable=SC1090
  set -a && source "${ENV_FILE}" && set +a
fi

cd "${ROOT}"

ARGS=(--daemon --poll "${POLL}" --job "${JOB}" --sidecar-concurrent "${SIDECAR_CONCURRENT}")
if [[ -n "${MAIN_CONCURRENT}" ]]; then
  ARGS+=(--main-concurrent "${MAIN_CONCURRENT}")
fi

python scripts/run-harbor-orchestrator.py "${ARGS[@]}"
sleep 1
if pgrep -f "run-harbor-orchestrator.py" >/dev/null 2>&1; then
  echo "orchestrator PID=$(cat "${PID_FILE}" 2>/dev/null || pgrep -f run-harbor-orchestrator.py | head -1) log=${LOG}"
else
  echo "orchestrator not running (may already be locked; see ${LOG})"
fi
