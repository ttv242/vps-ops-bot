#!/usr/bin/env bash
set -euo pipefail
journalctl -u vps-ops-bot.service -n 50 --no-pager
