# No-skip gate

Status: partly built. The gate cannot certify a run yet, so nothing it does can let a dotfiles pull request merge.

## The rule

A test that ran on a cluster node and was skipped on every node that ran it is a problem. It is allowed only if an approved-list entry covers it. A test with no row at all (not selected, not collected, or in a suite the run left out) is not judged. A test that passed on any node is fine. A test with only failed rows is not judged by this gate.

The approved list is `tests/no-skip-approved.toml`. It is empty today. Only the owner adds to it.

## Row files

The Python hook (`dot_local/share/test-ledger/hook/sitecustomize.py`) writes one file per Python process, `test-results/py-<pid>.jsonl`, under the job's output folder. Each line is one row:

```
{"test_id": "<file relative to NOSKIP_ROOT>::<unittest id>", "result": "passed|failed|skipped|unrecorded", "reason": "...", "real_path": false}
```

The last line is a totals line, `{"kind": "totals", "rows": N}`, where N is the number of row lines before it. A file with no totals line, or with a different count, is refused.

Nothing runs the hook on a cluster job yet. No job sets `NOSKIP_ROOT` or `PYTHONPATH`, so no cluster run writes rows today.

## Run file

`test-ledger judge`, `gate` and `explain` read a run file written by `test-ledger run` (dot_local/share/test-ledger/runner.py). `judge` and `gate` write the judged commit line into the run file as `commit_line`. The run file's `run_list` holds `[folder, pattern]` pairs; the silent-suite check names the folder.

```
{"commit": "<sha>", "pr": <int or null>, "suites": "all" | ["<suite>", ...], "merge_base": "<sha>", "wall_s": <int>,
 "run_list": ["<suite folder>", ...],
 "jobs": [{"node": "<name>", "job_id": "<kgate job id>", "state": "done|timeout", "exit": <int or null>}]}
```

`merge_base` (the merge base of the head and main) is needed by the real-path drop check. `run_list` is needed by the silent-suite check. `wall_s` is printed in the commit line. A run file without `merge_base` cannot certify a full run, and `gate` says so.

A job with state `timeout` is dropped whole. Its files are not read, and its node is listed as missing.

## Commands

- `judge`: applies the rule to a run and prints JSON. Posts nothing. `--proposed-as-covering` only sets `proposed_as_covering` in the output (the list is a proposal); it changes no result, because `judge` already takes the list as written. `gate` does not take it.
- `gate`: as `judge`, using only approved-list entries that have an approval record. It also refuses a drop in `@real_path` marks (below). A selective run (`suites` is a list) exits 0 or 1 and posts nothing. A full run with a PR exits 3 for now, because the suite-scope check and the status post are not built. A full run with no PR (`pr` null) that passes exits 0, posts nothing, and prints `no-skip-status: not posted (run has no PR)` to stderr.
- `explain`: one test's rows per node, and why each list entry did or did not cover it.

Exit codes: 0 pass, 1 fail, 2 usage error, 3 refused.

## Commit line

`judge` and `gate` print one line on stdout:

```
test-ledger: run_id=<uuid> commit=<sha> suites=<all|list> nodes=<n> nodes_missing=<n> ran=<n> failed=<n> skipped=<n> skipped_approved=<n> not_run_anywhere=<n> silent_suites=<n|unchecked> list_size=<n> job_exit=<node>:<exit|timeout>,... wall_s=<s|unknown>
```

`silent_suites=unchecked` means the run file has no `run_list`. `wall_s=unknown` means it has no `wall_s`. `run_id` is the run's uuid, the same one on the run file, the node lines, the decision row and the status log line.
The per-node job log line is built (`hook/node_line.py`).

## Decision row

Each `judge` or `gate` decision appends one JSON line to `$XDG_STATE_HOME/agent-ops/workflows.jsonl` (default `~/.local/state/agent-ops/workflows.jsonl`):

```
{ts, action:"no-skip-gate", cmd:"judge|gate", run_id, caller, head, duration_ms, run_wall_s, outcome:"pass|fail|refused", not_run, list_size, nodes_done, nodes_missing:[...], tests:[test_id...], commit_line}
```

`caller` is `--caller` (default `cli`). `duration_ms` is the time the decision took. `not_run` is the count; `tests` names them. A refusal before the verdict (for example an unreadable run file) writes no row.

## Approvals file

`$XDG_STATE_HOME/agent-ops/no-skip-approvals.jsonl` holds approval records. `gate` reads it. Nothing writes it yet: merge-gate's approval writes are not built.

Approval records are matched on the run's head. A `list-entry` record counts for a diff entry only if its `head` is the run's commit, so a later push needs a new answer. A `list-merged` record counts for a main entry only if its `merge_commit` is an ancestor of the run file's `merge_base` (checked with `git merge-base --is-ancestor` in `--repo`). With no `merge_base`, or a git error, the entry is unconfirmed.

When the writer exists, the file is append-only and nothing prunes it. No code may remove lines from it.

## Real-path marker

`@real_path` (from `tests/support/real_path.py`) marks a test that proves an outer path, such as a real browser, a real cluster or a real CLI run. The three real-browser tests in `tests/running-a-design-trial/test_check_design.py` carry it. `tests/test-ledger/test_real_path_lint.py` fails on any other spelling in `tests/`: an alias, an attribute form, arguments, a class decorator or a plain call.

`gate` counts the marks at the run file's `merge_base` and at its `commit`, statically (an AST scan of each `tests/**/*.py` read with `git show`; no test runs). If the head has fewer marks, the drop is named by test, and `gate` exits 1 unless a `realpath-drop` record matches the PR, the head, both counts and the hash of the removed set (`accept`). The record is written by merge-gate, which is not built, so no drop passes today. `judge` lists the drop in `asks`. A function nested inside another function (a test helper) is not counted.

## Not built

- Per-job kgate cancel on SIGTERM needs the pod id in the job log; a job that has not printed one yet is not cancelled.
- The JS recording wrappers (`hook/bin/node`, `hook/bin/bun`).
- The suite-scope check.
- The writer of the `realpath-drop` accept record (merge-gate).
- The `no-skip/passed` status post is built (`post_status`) but no full run can reach it yet: the suite-scope check still refuses every full run.
- The merge-gate, bump script and `ci-main-status` steps.
- The proposed first approved list. It needs a cluster run.

## Run list and nodes (part 1)

- `kgate nodes` (read-only) prints the cluster's nodes kgate may use, one per line. It reads `get nodes -o json` and keeps a node only if it is Ready, not unschedulable, amd64 (the pod's arch rule), and has no NoSchedule or NoExecute taint other than `homelab.cartwmic.com/optional` (the pod's toleration). It then drops `NEVER_NODES`, `OVERFLOW_NODES` and `PINNED_ONLY_NODES`. omarchy is arm64 with a `homelab.cartwmic.com/omarchy` NoSchedule taint, so it is left out. A failed read, or no node left, exits 69.
- The Linux run list is `dot_local/share/test-ledger/runlist.py` `linux_suites(text, tree_root)`. It reads every `python3 scripts/ci-par.py ... || status=1` command and every `unittest discover -s` line of the head's `scripts/ci-linux.sh` text. Flags and their values are never suites. A name that is not a folder, an unknown flag, or a command without `|| status=1` raises. `scripts/check-ci-coverage.py` uses the same module.

## Limits

- A test that fails only in the cluster full run is not blocked by any merge path.
- A test that passes only on GitHub CI and on no cluster node counts as not run.
- The approvals file is local and an agent could edit it. That can only keep entries already on main alive; it cannot add one.
- Installed on the `personal` profile only (see [profiles](./profiles.md)).
