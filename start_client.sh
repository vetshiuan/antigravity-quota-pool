#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$SCRIPT_DIR/client_agent.pid"
LOG_FILE="$SCRIPT_DIR/client_agent.log"

if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "[ag-quota-pool] 已在运行中 (PID=$(cat "$PID_FILE"))"
  exit 0
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
nohup "$PYTHON_BIN" "$SCRIPT_DIR/client_agent.py" --quiet >>"$LOG_FILE" 2>&1 &
echo $! > "$PID_FILE"
echo "[ag-quota-pool] 已后台启动 (PID=$(cat "$PID_FILE"))，日志：$LOG_FILE"
