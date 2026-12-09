#!/usr/bin/env bash
# macOS/Linux/WSL. Two runs a day (crontab -e):
#   0 6  * * * /home/you/job-app-tracker/scripts/run_daily.sh            # Gmail sync, discover, apply queue
#   0 18 * * * /home/you/job-app-tracker/scripts/run_daily.sh evening    # Gmail sync only
# On WSL, cron only runs while WSL is up; Windows Task Scheduler running
#   wsl.exe -e /home/you/job-app-tracker/scripts/run_daily.sh [evening]
# is more reliable.
cd "$(dirname "$0")/.." || exit 1
PY=.venv/bin/python; [ -x "$PY" ] || PY=python3
mkdir -p data
ARGS=(daily); [ "${1:-}" = "evening" ] && ARGS+=(--evening)
{ echo "=== $(date -Is) ${1:-morning} ==="; "$PY" -m jobtracker "${ARGS[@]}"; } >> data/daily.log 2>&1
