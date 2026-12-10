#!/usr/bin/env bash
set -euo pipefail
echo "=== UPTIME & LOAD ==="
uptime
echo "=== MEMORY (MB) ==="
free -m
echo "=== DISK (/) ==="
df -h /
echo "=== BOT SERVICE ==="
systemctl is-active vps-ops-bot.service || true
