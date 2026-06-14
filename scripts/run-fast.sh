#!/usr/bin/env bash
# Fast harbor-strands runs: reuse Docker images and Strands install between trials.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONFIG="${HARBOR_STRANDS_FAST_CONFIG:-${ROOT}/configs/fast.yaml}"

exec harbor run \
  -c "${CONFIG}" \
  --no-delete \
  --no-force-build \
  --agent-import-path harbor_strands.installed_agent:StrandsInstalledAgent \
  "$@"
