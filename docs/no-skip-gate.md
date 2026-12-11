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

`test-ledger judge`, `gate` and `explain` read a run file written by the runner. The runner is not built.

```
{"commit": "<sha>", "pr": <int or null>, "suites": "all" | ["<suite>", ...],
 "jobs": [{"node": "<name>", "job_id": "<kgate job id>", "state": "done|timeout", "exit": <int or null>}]}
```

A job with state `timeout` is dropped whole. Its files are not read, and its node is listed as missing.

## Commands

- `judge`: applies the rule to a run and prints JSON. Posts nothing.
- `gate`: as `judge`, using only approved-list entries that have an approval record. A selective run (`suites` is a list) exits 0 or 1 and posts nothing. A full run always exits 3 for now, because the suite-scope check, the real-path drop check and the status post are not built.
- `explain`: one test's rows per node, and why each list entry did or did not cover it.

Exit codes: 0 pass, 1 fail, 2 usage error, 3 refused.

## Commit line

`judge` and `gate` print one line on stdout:

```
test-ledger: commit=<sha> suites=<all|list> nodes=<n> nodes_missing=<n> ran=<n> failed=<n> skipped=<n> skipped_approved=<n> not_run_anywhere=<n> list_size=<n> job_exit=<...>
```

The `silent_suites=`, `wall_s=` and per-node job log lines are not built.

## Approvals file

`$XDG_STATE_HOME/agent-ops/no-skip-approvals.jsonl` holds approval records. `gate` reads it. Nothing writes it yet: merge-gate's approval writes are not built.

When the writer exists, the file is append-only and nothing prunes it. No code may remove lines from it.

## Real-path marker

`@real_path` (from `tests/support/real_path.py`) marks a test that proves an outer path, such as a real browser, a real cluster or a real CLI run. The three real-browser tests in `tests/running-a-design-trial/test_check_design.py` carry it.

The gate does not yet compare the count of marks with the merge base. A drop in marks does not block anything.

## Not built

- The runner: `kgate nodes` and `test-ledger run`.
- The JS recording wrappers (`hook/bin/node`, `hook/bin/bun`).
- The suite-scope check and the silent-suite check on full runs (`gate` runs the silent-suite check only when the run file has a run list).
- The real-path drop check.
- The `no-skip/passed` status post.
- The merge-gate, bump script and `ci-main-status` steps.
- The proposed first approved list. It needs a cluster run.

## Limits

- A test that fails only in the cluster full run is not blocked by any merge path.
- A test that passes only on GitHub CI and on no cluster node counts as not run.
- The approvals file is local and an agent could edit it. That can only keep entries already on main alive; it cannot add one.
- Installed on the `personal` profile only (see [profiles](./profiles.md)).
