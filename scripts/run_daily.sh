#!/usr/bin/env bash
# macOS/Linux/WSL: add to crontab with  0 9 * * * /path/to/job-tracker/scripts/run_daily.sh
cd "$(dirname "$0")/.." || exit 1
PY=.venv/bin/python; [ -x "$PY" ] || PY=python3
mkdir -p data
{ echo "=== $(date -Is) ==="; "$PY" -m jobtracker daily; } >> data/daily.log 2>&1
