#!/usr/bin/env bash
# Run the `play` tests, one process per test class, a few at a time. Usage: scripts/test-play.sh [module ...]
set -u
cd "$(dirname "$0")/.."
PY=.venv/bin/python
export DOCKER_HOST="${CTFSOLVE_DOCKER_HOST:-unix:///var/run/docker.sock}"
logs=$(mktemp -d)
trap 'rm -r "$logs"' EXIT
mods=("$@")
if [ ${#mods[@]} -eq 0 ]; then
  for f in tests/play/test_*.py; do mods+=("$(basename "$f" .py)"); done
fi
for m in "${mods[@]}"; do
  grep -oP '^class \K\w+(?=\(.*(TestCase|Test|Base)\))' "tests/play/$m.py" | sed "s/^/tests.play.$m./"
done | xargs -P 6 -I{} sh -c "$PY -m unittest {} > '$logs/{}' 2>&1 || [ \$? -eq 5 ] || touch '$logs/{}.failed'"   # 5 = shared base class without tests
failed=0
for f in "$logs"/*.failed; do
  [ -e "$f" ] || continue
  failed=1
  grep -v '^Executing <' "${f%.failed}" | tail -40
done
cat "$logs"/* | awk '/^Ran /{n+=$2} /skipped=/{match($0,/skipped=[0-9]+/); s+=substr($0,RSTART+8,RLENGTH-8)} END{print "ran " n+0 " tests, skipped " s+0}'
[ $failed -eq 0 ] && echo "all passed" || echo "FAILURES above"
exit $failed
