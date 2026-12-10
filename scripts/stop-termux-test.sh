#!/usr/bin/env bash
set -euo pipefail
pkill -f "python3 -u bot.py" 2>/dev/null || pkill -f "bot.py" 2>/dev/null || true
sleep 1
ps aux | grep "[b]ot.py" || echo "Termux bot stopped."
