#!/usr/bin/env bash
# jarvis-daemon 배포 전 점검 (Linux / macOS / WSL / 무료 VM)
#   deploy/preflight.sh [--mode cloud|hybrid|local]
# 유료 모델·Slack 호출 없음. 종료 코드 0 통과 / 1 실패 항목 있음.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
fi
exec "$PY" deploy/check-env.py "$@"
