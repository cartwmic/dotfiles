#!/bin/sh
# ci-promise-tests.sh: run main's copy of the promise tests (tests/promises.toml) on this commit's code. docs/promise-tests.md says what that is for.
# The command and the list both come from the merge base with origin/main, so a pull request that edits either is still judged by main's version.
# Way back: delete the `promise` lines of scripts/ci-linux.sh.
set -eu
cd "$(dirname "$0")/.."
command=dot_local/bin/executable_promise-tests
from=$(git merge-base origin/main HEAD) || from=HEAD   # the command finds no base either: it says so, records it and exits 2
if [ -z "$(git ls-tree "$from" -- "$command")" ]; then
  echo "promise-tests: main has no $command yet, so this branch's own copy runs"
  from=HEAD
fi
script=$(mktemp "${TMPDIR:-/tmp}/promise-tests.XXXXXX")
trap 'rm -f "$script"' EXIT
git show "$from:$command" >"$script"
python3 -I "$script" . origin/main tests/promises.toml
