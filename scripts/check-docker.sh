#!/usr/bin/env bash
set -euo pipefail
echo "=== CONTAINERS ==="
docker ps -a --format "table {{.Names}}\t{{.Status}}\t{{.Image}}"
echo "=== DISK USAGE ==="
docker system df || true
