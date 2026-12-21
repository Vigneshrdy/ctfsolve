#!/usr/bin/env bash
# Restore the lab CTFd DB and uploads from a backup made by scripts/backup.sh.
# WARNING: this OVERWRITES the lab database (mariadb dump drops and recreates tables) and uploads with the
# same names. Requires --yes. Verifies SHA256SUMS first and refuses on any mismatch.
# Usage: scripts/restore.sh <backup-dir> --yes
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LAB="${CTFSOLVE_LAB_DIR:-$ROOT/lab/ctfd}"   # override only for a disposable copy
if [ -z "${DOCKER_HOST+x}" ]; then
  export DOCKER_HOST=unix:///var/run/docker.sock
fi
dc() { docker compose -f "$LAB/docker-compose.yml" "$@"; }

usage() { echo "usage: scripts/restore.sh <backup-dir> --yes" >&2; exit 2; }
[ $# -eq 2 ] && [ "$2" = "--yes" ] || usage
backup="$1"
[ -f "$backup/SHA256SUMS" ] || { echo "error: $backup/SHA256SUMS not found" >&2; exit 1; }
if ! (cd "$backup" && sha256sum -c --quiet SHA256SUMS); then
  echo "error: checksum mismatch; refusing to restore" >&2
  exit 1
fi
for f in ctfd-db.sql ctfd-uploads.tar.gz; do
  [ -f "$backup/$f" ] || { echo "error: $f missing from backup" >&2; exit 1; }
done
if ! dc ps --status running --services | grep -qx db || ! dc ps --status running --services | grep -qx ctfd; then
  echo "error: the lab must be running (scripts/up.sh) before restore" >&2
  exit 1
fi

echo "restoring DB (overwrites the lab database) from $backup/ctfd-db.sql"
dc exec -T db sh -c 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" exec mariadb -u root ctfd' < "$backup/ctfd-db.sql"
echo "restoring uploads from $backup/ctfd-uploads.tar.gz"
dc exec -T ctfd tar xzf - -C /var/uploads < "$backup/ctfd-uploads.tar.gz"
# CTFd caches config in Redis. If the stack was up before the restore (for example, it cached "not set up"
# on an empty database), a restart alone keeps the stale cache and the site redirects to /setup. Flush it.
dc exec -T cache redis-cli FLUSHALL
dc restart ctfd
echo "restored lab from $backup; cache flushed and ctfd restarted"
