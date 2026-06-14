#!/usr/bin/env bash
# Generic Harbor job resume (env-driven).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
JOB="${JOB:-${ROOT}/jobs_new/${JOB_NAME:-strands_thanos_pass16_partial30}}"
DATASET="${DATASET:-${REPO_DATASET:-${ROOT}/../Thanos-all-samples}}"
ENV_FILE="${ENV_FILE:-${DATASET}/.env}"

export PATH="${ROOT}/.venv/bin:${PATH}"

die() {
  echo "error: $*" >&2
  exit 1
}

[[ -d "${JOB}" ]] || die "job not found: ${JOB}"
[[ -f "${JOB}/config.json" ]] || die "missing config.json in ${JOB}"

if [[ -f "${ENV_FILE}" ]]; then
  # shellcheck disable=SC1090
  set -a && source "${ENV_FILE}" && set +a
fi
[[ -n "${ANTHROPIC_API_KEY:-}" ]] || die "ANTHROPIC_API_KEY missing (set ENV_FILE or export key)"
[[ -n "${OPENROUTER_API_KEY:-}" ]] || die "OPENROUTER_API_KEY missing (set ENV_FILE or export key)"

docker info >/dev/null 2>&1 || die "docker daemon not running"

rm -f "${JOB}/lock.json"

if [[ -n "${N_CONCURRENT:-}" ]]; then
  python3 - "${JOB}/config.json" "${N_CONCURRENT}" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
n = int(sys.argv[2])
cfg = json.loads(path.read_text())
if cfg.get("n_concurrent_trials") != n:
    cfg["n_concurrent_trials"] = n
    path.write_text(json.dumps(cfg, indent=4) + "\n")
    print(f"Set n_concurrent_trials={n} in {path}")
PY
fi

echo "Resuming job: ${JOB}"
exec harbor job resume -p "${JOB}" -y "$@"
