# Promise tests

A pull request can break something and edit the test that would have caught it, in one change, and CI stays green. `promise-tests` closes that for a few key tests: it runs main's copy of them on the pull request's code.

It copies the commit into a clean temporary folder, puts the merge base's version of the listed test files over it, and runs the listed tests there. The list and the command also come from the merge base, so a pull request that edits either is still judged by main's version. A listed test that is missing, skipped or deleted counts as a failure.

A pull request that changes the list, or a file the list names, is also run with its own copy. That copy judges the next pull request, so a misspelled or renamed test would stop everything after it, the repair too. When you rename a listed test, change the list in the same pull request.

In this repo the list is [tests/promises.toml](../tests/promises.toml) and the CI step is `scripts/ci-promise-tests.sh`, which `scripts/ci-linux.sh` runs on one leg. Run that script by hand to see what CI will say about your commit; it reads commits, not uncommitted edits.

## When it fails

It prints the promise in plain words and the test that failed. Fix the code. If the promise itself should change, that needs the owner's answer. Today a yes is not enough to merge it: `land` still needs green tests, with an override too. A follow-up has to close that gap.

## The list

```toml
[[promise]]
says = "A backup that cannot be read back is reported as failed."
tests = ["tests/backup/test_readback.py::ReadBack"]
files = ["tests/support"]

[[promise]]
says = "The engine never merges a change nobody approved."
command = "cargo test --test merge"
expect = ["test refuses_unapproved ... ok"]
files = ["tests/merge.rs"]
```

- `says`: the promise, in a sentence the owner would recognise.
- `tests`: Python unittest names, `FILE::CLASS` or `FILE::CLASS.METHOD`. Each FILE comes from main and is loaded by its path, so nothing else with its name can run instead.
- `command` with `expect`, in place of `tests`: any other test runner. It must exit 0 and print a line holding each expected text. Name each test there, so one that is gone or skipped fails. The folder is a fresh copy with no `.git` and nothing installed, so the command installs what it needs.
- `files`: what else the tests need from main: helpers and data, and with `command` the test files too. A helper that is not listed is the branch's. Name whole folders where you can: then a branch cannot add a module beside a helper that replaces it.

A misspelled key or table, a text where a list belongs, or `tests` and `command` together stops the check.

Keep the list short, and pick tests that check what a caller sees. A test that reads internals, or the exact words of a message, blocks honest changes.

## In another repo

On a machine that has these dotfiles, `promise-tests` is installed (personal profile). Add a `tests/promises.toml`, and this line to the repo's test script:

```sh
promise-tests . origin/main tests/promises.toml
```

A CI machine has no installed copy. Commit the command to the repo, for example as `scripts/promise-tests`, and run main's copy of it (Python 3.11 or newer, and a checkout with full history):

```sh
promise_base=$(git merge-base origin/main HEAD)
promise_script=$(mktemp)
trap 'rm -f "$promise_script"' EXIT
git show "$promise_base:scripts/promise-tests" > "$promise_script"
python3 -I "$promise_script" . origin/main tests/promises.toml
```

Put these lines in a script of their own that starts with `set -eu`. They work from the second pull request on: the first one has to put the command on main.

## Count the false blocks

Each run writes one JSON line to `~/.local/state/promise-tests/log.jsonl` (under `$XDG_STATE_HOME` when it is set) and prints the same line after `promise-tests: `. It holds the UTC time, an id for the run, the repo, the head and base commits, the outcome, the exit code, each promise with its result, seconds and failures, and the duration. A failure has its kind (`failed test`, `test error`, `marked as failing`, `skipped test`, `missing test`, `missing file`, `early stop`, `process exit` or `wrong output`), the test's name and the exit code of the test process. A `failed test` is an assertion that did not hold; a `test error` is a crash in the test or in the code it calls; `marked as failing` is a test marked as an expected failure, whether it fails, crashes or passes. All of them block. The repo is OWNER/REPO, or the folder's name when the remote address does not give that; nothing else of the address is kept. The outcome is `kept`, `broken`, `nothing-to-compare` or `could-not-run`, and the last one has a `reason`. A test's output is never in it.

The runs on this machine that stopped someone:

```sh
grep -hE '"outcome": "(broken|could-not-run)"' ~/.local/state/promise-tests/log.jsonl
```

A CI machine is thrown away after its run, so read the same line from the CI log:

```sh
gh run list --workflow ci.yml --event pull_request --status failure --limit 100 --json databaseId --jq '.[].databaseId' |
  while read -r id; do gh run view "$id" --log-failed | grep -hE 'promise-tests: \{.*"outcome": "(broken|could-not-run)"' | sed "s/^/$id /"; done
```

A false block is either of these on a change that kept the promise. A guard that wrongly refuses a text counts too: those are the rows with the outcome `skipped` in `~/.local/state/public-text-check/log.jsonl`. After two in both logs together, change course: narrow the test or the guard that did it, or take the test off the list.

## Way back

One marked block in `scripts/ci-linux.sh` runs the step, and one in `tests/promise-tests/test_promise_tests.py` tests that CI starts it. This deletes both, on Linux and macOS, and the rest runs as before. The commit needs a `Test-edit:` line, because one block is a test:

```sh
sed -i.bak '/^# promise tests: start/,/^# promise tests: end/d' scripts/ci-linux.sh tests/promise-tests/test_promise_tests.py &&
  rm scripts/ci-linux.sh.bak tests/promise-tests/test_promise_tests.py.bak
```

## What it does not stop

- It judges one pull request at a time. A pull request that weakens a test and breaks nothing passes, and so does one that takes a promise off the list; the next one is judged by what they left. Review has to catch those edits.
- A pull request can delete the CI step itself, because `scripts/ci-linux.sh` runs from the pull request. Review has to catch that too.
- The merge promise runs the installed hook. Whether a harness's settings still call it is checked by that harness's ordinary tests. A pull request that changes the settings and rewrites those tests passes, so review has to catch it.
- The leak promise runs the leak check's command, not the git hook installed on the work computer. That hook has its own tests, which a pull request can edit.
- The work computer's golden file is not on the list, because honest pull requests refresh it.
