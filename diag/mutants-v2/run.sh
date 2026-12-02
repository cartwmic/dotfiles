#!/bin/bash
# Mutant holdout for the macOS CI job `mise-tests`.
#
# For each mutant: copy HEAD of this repo to a scratch directory, apply the mutant's patch there, run the unittest suites listed for it in
# index.tsv (python3 -m unittest discover -s <suite>, from the copy's root, 300 s limit each), and print
#   KILLED <id>     a suite failed, errored or timed out
#   SURVIVED <id>   every suite passed
#   SKIPPED-ALL <id>  (extra line, before SURVIVED) every test of its suites was skipped, so a survivor tells you nothing
# It ends with `killed=<n> survived=<n> total=<n>`, also written to $HOLDOUT_OUT (default holdout-result.txt in the current directory).
#
# Usage:  bash run.sh [ids...]       ids are m07 or 7; no ids means every row of index.tsv.
# Env:    HOLDOUT_SCRATCH  scratch parent dir (default: scratch/ next to this script); it is emptied of what this run made, and removed if empty
#         HOLDOUT_OUT      result file (default holdout-result.txt)
#         HOLDOUT_JOBS     mutants run at once (default 1)
#         HOLDOUT_TIMEOUT  seconds per suite (default 300)
# Needs bash 3.2+, git, tar, python3 and (macOS or Linux) nothing GNU-only. A mutant is judged on the suites that can run on this host: a suite that
# skips everything here (macOS-only tests on Linux) cannot kill, so run the real thing on a Mac.
# Exit: 0 when the run completed, 2 when a patch did not apply or the setup failed.

# Linux means a host with no macOS-only tests, so this is only ever a Linux check: it runs in a kgate pod (kgate sets KGATE_OUT there), never on
# the agent host (parallel suite runs there took its load to 42). macOS (the GitHub runner) is not affected.
if [ "$(uname -s)" = Linux ] && [ -z "${KGATE_OUT:-}" ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "run.sh: refusing to run on a Linux host that is not a kgate pod. Run: run-and-wake -- kgate --cpu 4 -- bash <path>/run.sh" >&2
  exit 2
fi

HERE=$(cd "$(dirname "$0")" && pwd -P)
REPO=$(cd "$HERE" && git rev-parse --show-toplevel) || { echo "run.sh: not inside a git repository" >&2; exit 2; }
SCRATCH=${HOLDOUT_SCRATCH:-$HERE/scratch}
OUT=${HOLDOUT_OUT:-holdout-result.txt}
JOBS=${HOLDOUT_JOBS:-1}
LIMIT=${HOLDOUT_TIMEOUT:-300}

# A command with a time limit; macOS has no timeout(1), perl is always there.
if command -v timeout >/dev/null 2>&1; then
  limited() { timeout "$LIMIT" "$@"; }
elif command -v gtimeout >/dev/null 2>&1; then
  limited() { gtimeout "$LIMIT" "$@"; }
else
  limited() { perl -e 'my $t = shift; $SIG{ALRM} = sub { kill "KILL", $pid; exit 124 }; $pid = fork(); if (!$pid) { exec @ARGV or exit 127 } alarm $t; waitpid($pid, 0); exit($? >> 8) if !($? & 127); exit 128 + ($? & 127)' "$LIMIT" "$@"; }
fi

mkdir -p "$SCRATCH" || exit 2
RES=$(mktemp -d "$SCRATCH/res.XXXXXX") || exit 2
cleanup() { [ -n "${HOLDOUT_KEEP:-}" ] && mkdir -p "$HOLDOUT_KEEP" && cp "$RES"/*.log "$HOLDOUT_KEEP"/ 2>/dev/null; rm -rf "$RES"; for d in "$SCRATCH"/[mv][0-9]*; do [ -d "$d" ] && rm -rf "$d"; done; rmdir "$SCRATCH" 2>/dev/null; }
trap 'cleanup; exit 130' INT TERM
trap cleanup EXIT

normalise() { # 7 -> m07; m07 -> m07
  case $1 in m*|v*) echo "$1";; *) printf 'm%02d\n' "$((10#$1))";; esac
}

run_one() { # run_one ID
  id=$1
  row=$(grep "^$id	" "$HERE/index.tsv")
  suites=$(printf '%s\n' "$row" | cut -f3 | tr ',' ' ')
  patch=$(ls "$HERE/$id"-*.patch 2>/dev/null | head -n 1)
  if [ -z "$row" ] || [ -z "$patch" ]; then echo "ERROR $id no such mutant"; echo error >"$RES/$id"; return; fi
  work=$SCRATCH/$id
  rm -rf "$work"; mkdir -p "$work"
  if ! (cd "$REPO" && git archive HEAD) | tar -x -C "$work"; then echo "ERROR $id could not copy the repo"; echo error >"$RES/$id"; return; fi
  # The copy is a repo of its own: git apply inside a plain subdirectory of another repo silently skips paths outside it, and tests that call git
  # then see a checkout, as in CI.
  if ! (cd "$work" && git init -q && git add -A && git -c user.name=holdout -c user.email=holdout@localhost commit -q -m base) >"$RES/$id.init" 2>&1; then
    echo "ERROR $id could not make the scratch repo"; echo error >"$RES/$id"; return
  fi
  if ! (cd "$work" && git apply "$patch" && [ -n "$(git status --porcelain)" ]) 2>"$RES/$id.apply"; then
    echo "ERROR $id patch does not apply: $(head -n 1 "$RES/$id.apply")"; echo error >"$RES/$id"; rm -rf "$work"; return
  fi
  killed=0; ran=0; skipped=0
  for s in $suites; do
    log=$RES/$id.$(echo "$s" | tr '/' '_').log
    (cd "$work" && limited python3 -m unittest discover -s "$s") >"$log" 2>&1
    rc=$?
    [ "$rc" -ne 0 ] && killed=1
    n=$(sed -n 's/^Ran \([0-9][0-9]*\) test.*/\1/p' "$log" | tail -n 1)
    k=$(sed -n 's/.*skipped=\([0-9][0-9]*\).*/\1/p' "$log" | tail -n 1)
    ran=$((ran + ${n:-0})); skipped=$((skipped + ${k:-0}))
    [ "$killed" = 1 ] && break
  done
  if [ "$killed" = 1 ]; then
    echo "KILLED $id"; echo killed >"$RES/$id"
  else
    if [ "$ran" -eq 0 ] || [ "$ran" -le "$skipped" ]; then echo "SKIPPED-ALL $id"; fi
    echo "SURVIVED $id"; echo survived >"$RES/$id"
  fi
  rm -rf "$work"
}

if [ $# -gt 0 ]; then ids=$(for a in "$@"; do normalise "$a"; done); else ids=$(cut -f1 "$HERE/index.tsv"); fi

total=0
for id in $ids; do
  total=$((total + 1))
  while [ "$(jobs -r | wc -l | tr -d ' ')" -ge "$JOBS" ]; do sleep 1; done
  run_one "$id" &
done
wait

killed=0; survived=0; errors=0
for id in $ids; do
  case $(cat "$RES/$id" 2>/dev/null) in killed) killed=$((killed + 1));; survived) survived=$((survived + 1));; *) errors=$((errors + 1));; esac
done
line="killed=$killed survived=$survived total=$total"
echo "$line"
echo "$line" >"$OUT"
[ "$errors" -eq 0 ] || { echo "run.sh: $errors mutant(s) could not be run" >&2; exit 2; }
exit 0
