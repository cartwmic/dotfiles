#!/bin/sh
# ci-promise-tests.sh: run main's copy of the promise tests (tests/promises.toml) on this commit's code. docs/promise-tests.md says what that is for.
# The command and the list both come from the merge base with origin/main, so a pull request that edits either is still judged by main's version.
# Way back: the command in docs/promise-tests.md. It deletes two marked blocks, one in scripts/ci-linux.sh and one in tests/promise-tests/test_promise_tests.py.
set -eu
cd "$(dirname "$0")/.."
command=dot_local/bin/executable_promise-tests
base=$(git merge-base origin/main HEAD) || base=
from=${base:-HEAD}   # with no base the command says so and records it
if [ -z "$(git ls-tree "$from" -- "$command")" ]; then
  echo "promise-tests: main has no $command yet, so this branch's own copy runs"
  from=HEAD
fi
script=$(mktemp "${TMPDIR:-/tmp}/promise-tests.XXXXXX")
trap 'rm -f "$script"' EXIT
git show "$from:$command" >"$script"
python3 -I "$script" . origin/main tests/promises.toml
[ -n "$base" ] || exit 2   # the branch's own copy of the command ran, so its yes counts for nothing
