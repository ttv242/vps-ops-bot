#!/usr/bin/env bash
set -euo pipefail
cd "${HOME}/vps-ops-bot"
mkdir -p data
set -a && . ./.env && set +a
pkill -f "python3 -u bot.py" 2>/dev/null || true
nohup python3 -u bot.py > data/bot.log 2>&1 &
sleep 2
ps aux | grep "[b]ot.py" || echo "Bot failed to start; check data/poll_err.log"
