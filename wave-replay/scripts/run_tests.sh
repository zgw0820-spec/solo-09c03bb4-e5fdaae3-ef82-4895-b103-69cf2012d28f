#!/usr/bin/env bash
# 交付前核对：离线单元测试 + 自管服务的端到端 104 项。
# 若已用 docker compose / run_server.sh 起好服务，可：
#   BASE_URL=http://127.0.0.1:8000 bash scripts/run_tests.sh e2e
set -euo pipefail
cd "$(dirname "$0")/.."

PY=.venv/bin/python
[ -x "$PY" ] || PY=python3

case "${1:-all}" in
  unit)
    exec "$PY" tests/test_bgzf_unit.py
    ;;
  e2e)
    if [ -n "${BASE_URL:-}" ]; then
      exec "$PY" tests/e2e_bgzf.py --base-url "$BASE_URL"
    fi
    exec "$PY" tests/e2e_bgzf.py
    ;;
  all)
    "$PY" tests/test_bgzf_unit.py
    "$PY" tests/e2e_bgzf.py
    ;;
  *)
    echo "usage: $0 [all|unit|e2e]" >&2
    exit 2
    ;;
esac
