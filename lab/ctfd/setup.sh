#!/usr/bin/env bash
# Generate lab-only secrets and start the local CTFd stack. Re-running keeps existing secrets.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  umask 077
  {
    echo "CTFD_SECRET_KEY=$(openssl rand -hex 32)"
    echo "DB_PASSWORD=$(openssl rand -hex 16)"
    echo "DB_ROOT_PASSWORD=$(openssl rand -hex 16)"
  } > .env
  echo "wrote lab/ctfd/.env (mode 600)"
fi
docker compose up -d
echo "CTFd starting at http://127.0.0.1:8000 (first run needs the /setup wizard)"
