#!/usr/bin/env bash
# Independent review of a committed phase by Codex. Usage: scripts/codex-review.sh <phase> <base-ref> <brief-file>
# Codex works read-only in a clone of tracked files, so runtime data, answers and .env are not in reach of its checkout.
set -eu
cd "$(dirname "$0")/.."
phase=$1 base=$2 brief=$3
model=${CODEX_REVIEW_MODEL:-gpt-6.2-astra}
effort=${CODEX_REVIEW_EFFORT:-high}
mkdir -p review
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git clone -q --no-hardlinks . "$tmp/repo"
base_sha=$(git rev-parse "$base")
out="$PWD/review/phase-$phase.md"
{
  echo "You are an independent reviewer. The checkout is a clean clone; review the change: git diff $base_sha HEAD"
  echo "Specification: FAST_SOLVER_PROMPT.md. Stay inside this checkout: read no other files, use no network."
  echo "Check: do the tests exercise what the phase claims (the 9 ctf-dl/ctfbridge problems, gate rules, caps, resume,"
  echo "network scope); does the gate reject invented and placeholder flags; is the sandbox scope real (internet, host and"
  echo "platform unreachable from a solver); any correctness or security gap. Report only what you can support from the"
  echo "code, with file:line, a concrete failure scenario and a suggested fix. Do not report style."
  echo "Output markdown: first line 'VERDICT: BLOCK' or 'VERDICT: PASS'; then '## Blocking' and '## Non-blocking' lists."
  echo "Blocking means a wrong result, a security hole, a spec requirement of this phase that is missing, or a test that"
  echo "does not test its claim. Work planned for a later phase, as listed below, is not blocking."
  echo
  cat "$brief"
} > "$tmp/prompt.txt"
codex exec -C "$tmp/repo" -s read-only --ephemeral --ignore-user-config -m "$model" \
  -c 'model_reasoning_effort="'"$effort"'"' -c 'web_search="disabled"' -o "$tmp/answer.md" - \
  < "$tmp/prompt.txt" > "$tmp/log.txt" 2>&1 || { tail -5 "$tmp/log.txt"; exit 1; }
{
  echo "# Phase $phase review"
  echo
  echo "Reviewer: Codex \`$model\`, effort $effort. Reviewed \`$(git rev-parse --short "$base")..$(git rev-parse --short HEAD)\` on $(date +%F)."
  echo
  cat "$tmp/answer.md"
} > "$out"
head -c 400 "$out"
