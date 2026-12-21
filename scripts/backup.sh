#!/usr/bin/env bash
# Back up the lab CTFd: DB dump, uploads, manifest and evaluator copies, SHA256SUMS.
# Usage: scripts/backup.sh <dest-dir>. Writes <dest-dir>/ctfd-backup-<UTC timestamp>/ (never overwrites).
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LAB="${CTFSOLVE_LAB_DIR:-$ROOT/lab/ctfd}"   # override only for a disposable copy
if [ -z "${DOCKER_HOST+x}" ]; then
  export DOCKER_HOST=unix:///var/run/docker.sock
fi
dc() { docker compose -f "$LAB/docker-compose.yml" "$@"; }

[ $# -eq 1 ] || { echo "usage: scripts/backup.sh <dest-dir>" >&2; exit 2; }
dest="$1"
out="$dest/ctfd-backup-$(date -u +%Y%m%dT%H%M%SZ)"
if [ -e "$out" ]; then
  echo "error: $out already exists; refusing to overwrite" >&2
  exit 1
fi
mkdir -p "$dest"
mkdir -m 700 "$out"
trap 'rm -rf "$out"' ERR

# The root password is read inside the container, so it never reaches the host shell.
dc exec -T db sh -c 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" exec mariadb-dump -u root --single-transaction ctfd' > "$out/ctfd-db.sql"
dc exec -T ctfd tar czf - -C /var/uploads . > "$out/ctfd-uploads.tar.gz"

mkdir -m 700 "$out/runtime-ctf"
cp "$ROOT/runtime/ctf/manifest.json" "$out/runtime-ctf/manifest.json"
tar -C "$ROOT/runtime/ctf" --exclude='.env' -cf - evaluator | tar -C "$out/runtime-ctf" -xf -

if find "$out" -name '.env' | grep -q .; then
  echo "error: a .env file ended up in the backup" >&2
  exit 1
fi
find "$out" -type f -exec chmod 600 {} +
find "$out" -type d -exec chmod 700 {} +
(cd "$out" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
chmod 600 "$out/SHA256SUMS"

echo "backup written: $out"
(cd "$out" && find . -type f | sort)
