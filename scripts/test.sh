#!/usr/bin/env bash
# Run the unit tests. CTFD_TOKEN comes from lab/ctfd/.env only when the lab platform answers, and is never printed.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
if [ -z "${DOCKER_HOST+x}" ]; then
  export DOCKER_HOST=unix:///var/run/docker.sock
fi

extra=()
if [ -f lab/ctfd/.env ] && curl -s -o /dev/null --max-time 3 http://127.0.0.1:8000/; then
  tok=$(sed -n 's/^CTFD_TOKEN=//p' lab/ctfd/.env | tail -1)
  if [ -n "$tok" ]; then
    extra=(CTFD_TOKEN="$tok")
  fi
fi
exec env -u CTFD_TOKEN ${extra[@]+"${extra[@]}"} python3 -m unittest discover -s tests -p "test_*.py"
