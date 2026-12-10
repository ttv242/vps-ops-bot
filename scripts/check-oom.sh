#!/usr/bin/env bash
set -euo pipefail
dmesg -T 2>/dev/null | grep -iE "oom|out of memory|killed process" | tail -n 30 || echo "No OOM entries found."
