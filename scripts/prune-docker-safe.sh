#!/usr/bin/env bash
set -euo pipefail
echo "Pruning stopped containers and dangling images only..."
docker container prune -f
docker image prune -f
