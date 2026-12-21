#!/usr/bin/env bash
# Find stale benchmark work dirs and ctfsolve instance containers/networks. Dry-run unless --apply.
# Benchmark runs are classified from their run.json by `python3 -m ctfsolve.runmeta classify`; runs without
# metadata are kept. Never touches runtime/ctf/ or lab/.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -z "${DOCKER_HOST+x}" ]; then
  export DOCKER_HOST=unix:///var/run/docker.sock
fi

days=30
apply=0
usage() { echo "usage: scripts/clean.sh [--older-than-days N] [--apply]" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --older-than-days) [ $# -ge 2 ] || usage; days="$2"; shift 2 ;;
    --apply) apply=1; shift ;;
    *) usage ;;
  esac
done
case "$days" in ''|*[!0-9]*) usage ;; esac
max=$((days * 86400))
now=$(date +%s)

# Bench: whole run directories. Only "delete-candidate" runs (completed, not the newest completed, finished more
# than N days ago) are removed; active, interrupted and unknown runs are always kept.
bench="$ROOT/data/bench"
classify() { (cd "$ROOT" && python3 -m ctfsolve.runmeta classify --root "$bench" --older-than-days "$days" "$@"); }
if [ "$apply" -eq 0 ]; then
  bench_json=$(classify)
else
  bench_json=$(classify --apply)
fi
echo "bench runs older than $days days (decisions from run.json):"
printf '%s\n' "$bench_json" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for r in d["runs"]:
    print("  %-22s %s (%s)" % (r["decision"], r["name"], r["status"]))
print("  removed: %d" % len(d["removed"]))
'

# Instances: containers by ctfsolve.started label, networks by their creation time.
if ! docker info >/dev/null 2>&1; then
  echo "error: docker is not reachable at $DOCKER_HOST" >&2
  exit 1
fi
ctrs=()
for c in $(docker ps -a --filter label=ctfsolve.instance --format '{{.Names}}'); do
  started=$(docker inspect -f '{{index .Config.Labels "ctfsolve.started"}}' "$c")
  case "$started" in ''|*[!0-9]*) continue ;; esac
  if [ $((now - started)) -ge "$max" ]; then
    ctrs+=("$c")
  fi
done
nets=()
for n in $(docker network ls --filter label=ctfsolve.instance --format '{{.Name}}'); do
  read -r d t off _ <<< "$(docker network inspect -f '{{.Created}}' "$n")"
  created=$(date -d "$d $t $off" +%s)
  if [ $((now - created)) -ge "$max" ]; then
    nets+=("$n")
  fi
done

echo "instance containers older than $days days:"
for c in ${ctrs[@]+"${ctrs[@]}"}; do echo "  $c"; done
echo "instance networks older than $days days:"
for n in ${nets[@]+"${nets[@]}"}; do echo "  $n"; done
echo "summary: ${#ctrs[@]} containers, ${#nets[@]} networks"

if [ "$apply" -eq 0 ]; then
  echo "dry run: nothing removed; rerun with --apply to delete"
  exit 0
fi

if [ ${#ctrs[@]} -gt 0 ]; then
  (cd "$ROOT" && python3 -m ctfsolve instance cleanup --max-age "$max")
fi
for n in ${nets[@]+"${nets[@]}"}; do
  docker network rm "$n" >/dev/null 2>&1 && echo "removed network $n" || echo "kept network $n (still in use)"
done
echo "applied"
