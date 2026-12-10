#!/usr/bin/env bash
set -euo pipefail
systemctl restart vps-ops-bot.service
systemctl status vps-ops-bot.service --no-pager -l
