#!/usr/bin/env bash
# Stop the local lab CTFd stack. Volumes are kept (no -v), so the lab DB and uploads survive.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LAB="${CTFSOLVE_LAB_DIR:-$ROOT/lab/ctfd}"   # override only for a disposable copy
if [ -z "${DOCKER_HOST+x}" ]; then
  export DOCKER_HOST=unix:///var/run/docker.sock
fi

running=$(docker compose -f "$LAB/docker-compose.yml" ps --services --status running | tr '\n' ' ')
if [ -z "$running" ]; then
  echo "lab is not running; nothing to stop"
  exit 0
fi
echo "stopping: $running"
docker compose -f "$LAB/docker-compose.yml" down
echo "stopped lab stack; volumes kept"
