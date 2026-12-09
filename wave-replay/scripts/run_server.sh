#!/usr/bin/env bash
# 本地启动 BGZF 回放取段服务（单 worker uvicorn）。
# 用法: bash scripts/run_server.sh [run|start|stop]
set -euo pipefail
cd "$(dirname "$0")/.."

PY=.venv/bin/python
[ -x "$PY" ] || PY=python3

export WAVE_MOUNT_DIR="${WAVE_MOUNT_DIR:-$(pwd)/mount}"
export WAVE_HOST="${WAVE_HOST:-127.0.0.1}"
export WAVE_PORT="${WAVE_PORT:-8000}"

mkdir -p traces
case "${1:-run}" in
  run)
    exec "$PY" -m uvicorn app.server:app --host "$WAVE_HOST" --port "$WAVE_PORT" --workers 1
    ;;
  start)
    nohup "$PY" -m uvicorn app.server:app --host "$WAVE_HOST" --port "$WAVE_PORT" \
      --workers 1 > traces/bgzf-server.out 2>&1 &
    echo $! > traces/bgzf-server.pid
    echo "started pid=$(cat traces/bgzf-server.pid) http://$WAVE_HOST:$WAVE_PORT/ mount=$WAVE_MOUNT_DIR log=traces/bgzf-server.out"
    ;;
  stop)
    if [ -f traces/bgzf-server.pid ]; then
      kill "$(cat traces/bgzf-server.pid)" 2>/dev/null || true
      rm -f traces/bgzf-server.pid
      echo "stopped"
    else
      pkill -f "uvicorn app.server:app" 2>/dev/null || true
      echo "stopped (pkill)"
    fi
    ;;
  *)
    echo "usage: $0 [run|start|stop]" >&2
    exit 2
    ;;
esac
