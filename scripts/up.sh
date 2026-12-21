#!/usr/bin/env bash
# Start the local lab CTFd stack and wait until http://127.0.0.1:8000/ answers.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LAB="${CTFSOLVE_LAB_DIR:-$ROOT/lab/ctfd}"   # override only for a disposable copy
URL="${CTFSOLVE_URL:-http://127.0.0.1:8000/}"

if [ ! -f "$LAB/.env" ]; then
  echo "error: $LAB/.env is missing; run lab/ctfd/setup.sh first" >&2
  exit 1
fi
if [ -z "${DOCKER_HOST+x}" ]; then
  export DOCKER_HOST=unix:///var/run/docker.sock
fi

docker compose -f "$LAB/docker-compose.yml" up -d

deadline=$((SECONDS + 120))
until curl -s -o /dev/null --max-time 5 "$URL"; do
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "error: $URL did not answer within 120s" >&2
    exit 1
  fi
  sleep 2
done
echo "CTFd is up: $URL"
