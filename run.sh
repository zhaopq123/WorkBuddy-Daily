#!/data/data/com.termux/files/usr/bin/bash
# WorkBuddy Daily wrapper: loads private token env, keeps state persistent
BASE="$(cd "$(dirname "$0")" && pwd)"
export PATH="/data/data/com.termux/files/usr/bin:$PATH"
cd "$BASE" || exit 1
export WORKBUDDY_STATE_DIR="${WORKBUDDY_STATE_DIR:-$BASE/state}"
if [ -f .env ]; then set -a; . ./.env; set +a; fi
mkdir -p logs "$WORKBUDDY_STATE_DIR"
exec python3 -u workbuddy_daily.py "$@"
