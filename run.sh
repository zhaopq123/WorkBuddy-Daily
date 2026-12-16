#!/data/data/com.termux/files/usr/bin/bash
# WorkBuddy Daily wrapper: loads private token env, keeps state persistent
export PATH=/data/data/com.termux/files/usr/bin:$PATH
cd /data/data/com.termux/files/home/apps/WorkBuddy-Daily || exit 1
export WORKBUDDY_STATE_DIR=/data/data/com.termux/files/home/apps/WorkBuddy-Daily/state
if [ -f .env ]; then set -a; . ./.env; set +a; fi
mkdir -p logs state
exec python3 -u workbuddy_daily.py "$@"
