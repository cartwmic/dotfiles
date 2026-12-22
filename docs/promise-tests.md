# Promise tests

A pull request can break something and edit the test that would have caught it, in one change, and CI stays green. `promise-tests` closes that for a few key tests: it runs main's copy of them on the pull request's code.

It copies the commit into a clean temporary folder, puts the merge base's version of the listed test files over it, and runs the listed tests there. The list and the command also come from the merge base, so a pull request that edits either is still judged by main's version. A listed test that is missing, skipped or deleted counts as a failure.

In this repo the list is [tests/promises.toml](../tests/promises.toml) and the CI step is `scripts/ci-promise-tests.sh`, which `scripts/ci-linux.sh` runs on one leg. Run that script by hand to see what CI will say about your commit; it reads commits, not uncommitted edits.

## When it fails

It prints the promise in plain words and the test that failed. Fix the code. If the promise itself should change, that needs the owner's answer. Today a yes is not enough to merge it: `land` still needs green tests, with an override too. A follow-up has to close that gap.

## The list

```toml
[[promise]]
says = "A schedule with no approved row does not run."
tests = ["tests/schedules/test_approval.py::ApprovalCases"]
files = ["tests/schedules", "tests/support"]

[[promise]]
says = "The engine never merges a change nobody approved."
command = "cargo test --test merge"
expect = ["test refuses_unapproved ... ok"]
files = ["tests/merge.rs"]
```

- `says`: the promise, in a sentence the owner would recognise.
- `tests`: Python unittest names, `FILE::CLASS` or `FILE::CLASS.METHOD`.
- `command` with `expect`: any other test runner. It must exit 0 and print a line holding each expected text. Name each test there, so one that is gone or skipped fails. The folder is a fresh copy with no `.git` and nothing installed, so the command installs what it needs.
- `files`: what the tests need from main: the test files, their helpers and their data. Name whole folders where you can: then a branch cannot add a module beside a test that replaces one the test imports.

Keep the list short, and pick tests that check what a caller sees. A test that reads internals blocks honest changes.

## In another repo

On a machine that has these dotfiles, `promise-tests` is installed (personal profile). Add a `tests/promises.toml`, and this line to the repo's test script:

```sh
promise-tests . origin/main tests/promises.toml
```

A CI machine has no installed copy. Commit the command to the repo, for example as `scripts/promise-tests`, and run main's copy of it (Python 3.11 or newer, and a checkout with full history):

```sh
git show "$(git merge-base origin/main HEAD):scripts/promise-tests" > /tmp/promise-tests && python3 -I /tmp/promise-tests . origin/main tests/promises.toml
```

That line works from the second pull request on: the first one has to put the command on main.

## Count the false blocks

Each run prints one line per promise: `promise-tests: {"promise": ..., "tests_run": ..., "result": ..., "seconds": ...}`. To list the pull request runs it failed:

```sh
gh run list --workflow ci.yml --event pull_request --status failure --limit 100 --json databaseId --jq '.[].databaseId' |
  while read -r id; do gh run view "$id" --log-failed | grep -h 'promise-tests: {.*"result": "failed"' | sed "s/^/$id /"; done
```

A false block is a failure on a change that kept the promise. After two of them, change course: narrow the test or take it off the list.

Way back: delete the `promise` lines of `scripts/ci-linux.sh`.

## What it does not stop

- It judges one pull request at a time. A pull request that weakens a test and breaks nothing passes, and so does one that takes a promise off the list; the next one is judged by what they left. Review has to catch those edits.
- A pull request can delete the CI step itself, because `scripts/ci-linux.sh` runs from the pull request. Review has to catch that too.
- The work computer's golden file is not on the list, because honest pull requests refresh it.
