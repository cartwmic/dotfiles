# No-skip gate

Status: partly built. The gate cannot certify a run yet, so nothing it does can let a dotfiles pull request merge.

## The rule

A test that ran on a cluster node and was skipped on every node that ran it is a problem. It is allowed only if an approved-list entry covers it. A test with no row at all (not selected, not collected, or in a suite the run left out) is not judged. A test that passed on any node is fine. A test with a failed row and no passed row fails the gate, and no list entry covers it: the owner's rule is that every test must pass on at least one node.

The approved list is `tests/no-skip-approved.toml`. It is empty today. Only the owner adds to it.

## Row files

The Python hook (`dot_local/share/test-ledger/hook/sitecustomize.py`) writes one file per Python process, `test-results/py-<pid>-<n>.jsonl` (`<n>` counts the files of one pid), under the job's output folder. Each line is one row:

```
{"test_id": "<file relative to NOSKIP_ROOT>::<unittest id>", "result": "passed|failed|skipped|unrecorded", "reason": "...", "real_path": false}
```

The first line is a start line, `{"kind": "start", "pid": N}`. The last line is a totals line, `{"kind": "totals", "rows": N}`, where N is the number of row lines before it. A file with a start line and no totals line is ended early: its process died part-way. It gives a FAIL verdict, named in `ended_early` (see the row-file revision below). A file with no start line, bad JSON, or a count that does not match is refused.

JS test files write rows too, from their junit reports. The wrappers `hook/bin/node` and `hook/bin/bun` (logic in `hook/jswrap.py`) put a junit reporter beside the normal one for a test run (`node ... --test`, `bun test`), and write `test-results/js-<pid>.start` first: `{"root": <the pod's tree>, "files": [the test files named]}`. The program's junit file is `js-<pid>.xml`. `ledger.py` (`read_js_rows`) pairs the two and turns each junit `<testcase>` into one row, `test_id` `<file relative to root>::<classname> > <name>`. A `skipped` child is `skipped` (its message is the reason); a `failure` or `error` child is `failed`. A named file with no case gets `<file>::(no test cases)`, `skipped`. A missing or unparseable xml gives `<file>::(no junit output)`, `unrecorded`, which counts as not run. The bun junit layout is not checked on a cluster node yet. The stop-checks: stop-check 1 finds `python3 -I -m zipfile` at `scripts/ci-install-tool.sh:58`, an unzip step for a zip tool that `ci-linux.sh` starts, not a test runner. Stop-check 2's precondition holds: a kgate pod has no bun on `PATH` and has node at `/usr/local/bin/node`. Stop-checks 2 and 3 have no recorded result.

`test-ledger run` puts the hook on each node's command (`runner.py` `node_command`): it copies `ledger.py`, the hook and the wrappers into `<tree>/.no-skip-hook/`, and sets `NOSKIP_ROOT`, `PYTHONPATH` and a `PATH` with the wrappers first. The rows are read from the job's output folder.

## Run file

`test-ledger judge`, `gate` and `explain` read a run file written by `test-ledger run` (dot_local/share/test-ledger/runner.py). `judge` and `gate` write the judged commit line into the run file as `commit_line`. The run file's `run_list` holds `[folder, pattern]` pairs; the silent-suite check names the folder.

Written by `test-ledger run` (`runner.py`), atomically:

```
{"run_id": "<uuid>", "commit": "<sha>", "pr": <int or null>, "caller": "<name>", "merge_base": "<sha>",
 "nodes": ["<node>", ...], "job_ids": ["<kgate job id>", ...], "nodes_done": ["<node>", ...],
 "nodes_missing": [{"node": "<node>", "why": "timeout|not_scheduled|unavailable"}],
 "suites": "all" | ["<suite folder>", ...], "run_list": [["<suite folder>", "<pattern>"], ...],
 "jobs": [{"node": "<node>", "job_id": "<kgate job id or null>", "state": "done|timeout|not_scheduled|unavailable", "exit": <int or null>, "wall_s": <s>}],
 "wall_s": <s>, "started": "<UTC>", "ended": "<UTC>", "commit_line": "<set by judge and gate>"}
```

`test-ledger run` prints one JSON object on stdout: `{"run_id", "commit", "run_file", "nodes_done", "nodes_missing", "wall_s"}`. Its human line goes to stderr. A refusal prints `{"refused": "<message>"}` on stdout: exit 2 for a usage error, exit 3 for a refusal (a moved head, a commit that cannot be fetched, no node finished), and exit 143 for SIGTERM.

The node logs of kgate go to a folder beside the clone, not inside it: a log written inside the clone would change the tree kgate packs and fail its hash check on the pod.

`merge_base` (the merge base of the head and main) is needed by the real-path drop check. `run_list` is needed by the silent-suite check. `wall_s` is `run`'s total time, cluster hold time included. `wall_s` is printed in the commit line. A run file without `merge_base` cannot certify a full run, and `gate` says so.

A job is `done` only if its node-done sentinel (below) is in its output with this run's `run_id`. Its `exit` is then the sentinel's. Any other job is not `done`: it is listed in `nodes_missing` and its files are dropped whole. Its state is `timeout` (`run` cancelled it at 2,700 s), `not_scheduled` (kgate exit 75), or `unavailable` (kgate exit 69, or any other code with no sentinel). kgate exit 64 stops the run with exit 3. A run with no `done` node exits 3.

## Node line and sentinel

`hook/node_line.py` wraps each node's command. It always prints one line and then writes `test-results/node-done.json` (`{"run_id", "node", "exit"}`, written atomically as its last act):

```
test-ledger-node: run_id=<uuid> commit=<sha> node=<node> ran=<n> passed=<n> failed=<n> skipped=<n> wall_s=<s> ended_early=<n>
```

`ran` counts every row, `unrecorded` included. A row file that does not parse fails the node (exit 70). An ended-early row file does not fail the node: the child's exit code passes on, and the gate's FAIL carries the verdict.

## Cancel

`run` cancels a job by the kgate id listed by `kgate cancel --list` for the pid of the kgate process it started. So a job is cancelled even before it has printed its pod id. A job still missing from the list is retried at the next poll. A job that times out is cancelled once, at 2,700 s (`NOSKIP_NODE_LIMIT_S` lowers it for tests). On SIGTERM, `run` cancels each job it started, once, then sends SIGTERM to any kgate that is running and waits 30 s for it to delete its pod and Secrets before a SIGKILL. Then it exits 143. kgate's `--wait` is the same limit (`NOSKIP_NODE_LIMIT_S`), so one value bounds the pod start and the run.

## Commands

- `judge`: applies the rule to a run and prints JSON. Posts nothing. `--proposed-as-covering` only sets `proposed_as_covering` in the output (the list is a proposal); it changes no result, because `judge` already takes the list as written. `gate` does not take it.
- `gate`: as `judge`, using only approved-list entries that have an approval record. It also refuses a drop in `@real_path` marks (below). A selective run (`suites` is a list) exits 0 or 1 and posts nothing. A full run with a PR exits 3 for now: the suite-scope check is not built, and the status post sits behind that refusal, so no full run reaches it. A full run with no PR (`pr` null) posts nothing and prints `no-skip-status: not posted (run has no PR)` to stderr whether it passes or fails: a passing one exits 0, a failing one exits 1.
- `test-ledger run --commit <id> [--pr N] [--suites FILE] [--caller NAME] --out RUNFILE`: runs the suites on every cluster node through kgate and writes the run file. A short commit id is resolved with `gh api` first (GitHub fetches by full id only). With `--pr`, the PR's head must still be that commit (exit 3, "head moved"). The run list comes from `scripts/ci-linux.sh`, read as text by `runlist.py`; the head's Python is not run. `--suites FILE` (one folder per line) runs `python3 -m unittest discover` on each folder, then its JS test files with node or bun. It does not run `ci-linux.sh`'s setup (see Limits).
- `explain`: one test's rows per node, and why each list entry did or did not cover it.

Exit codes: 0 pass, 1 fail, 2 usage error, 3 refused.

## Commit line

`judge` and `gate` print one line on stdout, and write it into the run file as `commit_line`:

```
test-ledger: run_id=<uuid> commit=<sha> suites=<all|list> nodes=<n> nodes_missing=<n> ran=<n> failed=<n> skipped=<n> skipped_approved=<n> not_run_anywhere=<n> silent_suites=<n|unchecked> list_size=<n> job_exit=<node>:<exit|timeout>,... wall_s=<s|unknown> ended_early=<n>
```

`silent_suites=unchecked` means the run file has no `run_list`. `wall_s=unknown` means it has no `wall_s`. `run_id` is the run's uuid, the same one on the run file, the node lines, the decision row and the status log line.
The per-node job log line is built (`hook/node_line.py`).

## Decision row

Each `judge` or `gate` decision appends one JSON line to `$XDG_STATE_HOME/agent-ops/workflows.jsonl` (default `~/.local/state/agent-ops/workflows.jsonl`):

```
{ts, action:"no-skip-gate", cmd:"judge|gate", run_id, caller, head, duration_ms, run_wall_s, outcome:"pass|fail|refused", not_run, list_size, nodes_done, nodes_missing:[...], tests:[test_id...], commit_line}
```

`caller` is `--caller` (default `cli`). `duration_ms` is the time the decision took. `not_run` is the count; `tests` names them. A refusal before the verdict (for example an unreadable run file) writes no row. The row and the commit line carry the run file's `run_id`, and so does the `no-skip-status-posted` log line of a status post.

## Approvals file

`$XDG_STATE_HOME/agent-ops/no-skip-approvals.jsonl` holds approval records. `gate` reads it. Nothing writes it yet: merge-gate's approval writes are not built.

Approval records are matched on the run's head. A `list-entry` record counts for a diff entry only if its `head` is the run's commit, so a later push needs a new answer. A `list-merged` record counts for a main entry only if its `merge_commit` is an ancestor of the run file's `merge_base` (checked with `git merge-base --is-ancestor` in `--repo`). With no `merge_base`, or a git error, the entry is unconfirmed.

When the writer exists, the file is append-only and nothing prunes it. No code may remove lines from it.

## Real-path marker

`@real_path` (from `tests/support/real_path.py`) marks a test that proves an outer path, such as a real browser, a real cluster or a real CLI run. The three real-browser tests in `tests/running-a-design-trial/test_check_design.py` and the two in `tests/running-a-design-trial/test_shoot.py` carry it (five marks). `tests/test-ledger/test_real_path_lint.py` fails on any other spelling in `tests/`: an alias, an attribute form, arguments, a class decorator or a plain call.

`gate` counts the marks at the run file's `merge_base` and at its `commit`, statically (an AST scan of each `tests/**/*.py` read with `git show`; no test runs). If the head has fewer marks, the drop is named by test, and `gate` exits 1 unless a `realpath-drop` record matches the PR, the head, both counts and the hash of the removed set (`accept`). The record is written by merge-gate, which is not built, so no drop passes today. `judge` lists the drop in `asks`. A function nested inside another function (a test helper) is not counted.

## Not built

- The suite-scope check. Until it is built, a full run refuses, and `gate` posts no `no-skip/passed` status.
- The writer of the `realpath-drop` accept record (merge-gate).
- The `no-skip/passed` status post (`post_status`) is built and unit-tested with a fake `gh`. It is behind the suite-scope refusal above, so no full run reaches it yet.
- The merge-gate, bump script and `ci-main-status` steps.
- The proposed first approved list. It needs a cluster run.

## Run list and nodes (part 1)

- `kgate nodes` (read-only) prints the cluster's nodes kgate may use, one per line. It reads `get nodes -o json` and keeps a node only if it is Ready, not unschedulable, amd64 (the pod's arch rule), and has no NoSchedule or NoExecute taint other than `homelab.cartwmic.com/optional` (the pod's toleration). It then drops `NEVER_NODES`, `OVERFLOW_NODES` and `PINNED_ONLY_NODES`. omarchy is arm64 with a `homelab.cartwmic.com/omarchy` NoSchedule taint, so it is left out. A failed read, or no node left, exits 69.
- The Linux run list is `dot_local/share/test-ledger/runlist.py` `linux_suites(text, tree_root)`. It reads every `python3 scripts/ci-par.py ... || status=1` command and every `unittest discover -s` line of the head's `scripts/ci-linux.sh` text. Flags and their values are never suites. A name that is not a folder, an unknown flag, or a command without `|| status=1` raises. `scripts/check-ci-coverage.py` uses the same module.
- `js_runs(text)` in the same module gives the JS test files of `ci-linux.sh`: 42 files in 3 commands (`node --test` 12 and 28, `bun test` 2). A `--suites` run runs the ones under each of its folders.

## Limits

- A `--suites` run is the bare command: it skips `ci-linux.sh`'s setup (`PYTHONPYCACHEPREFIX`, the offline `PATH`, `DOTFILES_TEST_SOURCE_DIR`, the node and npm setup, the shared `KGATE_SCRIPT` render). A suite that needs that setup may skip or fail on every node in a `--suites` run but not in a full run. One-suite runs of `tests/kgate` (191 rows) and `tests/running-a-design-trial` (47 rows) equal the full run's rows for those suites. This change does not patch the gap.
- The node limit and SIGTERM cancel are unit-tested with a fake kgate. On a cluster node (2026-12-11), a 300 s suite run with `NOSKIP_NODE_LIMIT_S=60` was listed `timeout`, its kgate job left `kgate cancel --list`, and `run` refused with exit 3. A SIGTERM during a second 300 s run made `run` refuse with its SIGTERM message, and that job was gone from `kgate cancel --list` after the 30 s wait. The exit code of that second run was not captured.
- On a cluster node (2026-12-11), a one-suite run of an always-skipping test on a scratch branch pushed to GitHub (no PR) made `gate` exit 1 and name the test. A one-suite run of a passing suite exited 0 and posted nothing (`selective run: no status is posted`). `gh api` showed no status on that commit. The scratch branch was deleted afterward.
- The plain run of `tests/running-a-design-trial` on `228d982f` (PR 1715's head) printed `OK (skipped=5)`, not `skipped=3`. Two more real-browser tests in `tests/running-a-design-trial/test_shoot.py` also skip on a node with no browser: `test_a_real_browser_reports_a_load_that_a_script_makes_at_run_time` and `test_a_real_browser_makes_pictures_of_the_asked_size_and_the_dark_one_differs`. They carry `@real_path`.
- A test that fails on every cluster node that runs it is blocked by `gate`, but no merge path uses `gate` yet, so no merge is blocked by it.
- A test that passes only on GitHub CI and on no cluster node counts as not run.
- The approvals file is local and an agent could edit it. That can only keep entries already on main alive; it cannot add one.
- Installed on the `personal` profile only (see [profiles](./profiles.md)).

## Hook causes and fixes

The recording hook changed four suites' results on PR 1715's head (`228d982f`). Each cause has a unit case in `tests/test-ledger/test_hook.py` that fails on the pre-fix hook. The line numbers below are for the code head of this change.

| Cause | Where | Fix | Unit case |
|---|---|---|---|
| 1. `run-and-wake`: `traceback` and other modules were loaded in every Python with the hook on `PYTHONPATH` | Before the fix, `sitecustomize.py` imported `unittest` at module level. Now it imports only `os` and `sys` (`hook/sitecustomize.py:25-26`), and it activates on the first `import unittest` (`_activate`, `:298`) | Lazy activation (process rule, steps 1 and 2) | `test_a_python_that_never_imports_unittest_loads_what_it_loads_without_the_hook` |
| 2. `container-mode` `FirstApplyHasNoNode` (`tests/container-mode/test_container_mode.py:165`, `:184`) | `runner.py:152` puts the wrapper folder first on `PATH`, so `shutil.which("node")` in a test returns `.no-skip-hook/bin/node` | `_strip_wrappers` (`hook/sitecustomize.py:185-192`, called at `:302`) removes every `PATH` entry whose realpath is the wrapper folder | `test_a_test_sees_the_same_node_with_the_hook_as_without_it`; `test_a_wrapper_folder_through_a_symlink_or_listed_twice_is_also_hidden`; `NoRealNode.test_every_probe_is_none_when_the_wrapper_folder_is_the_only_path_entry` |
| 3. `pi-idle-rss` `home-resolves-to-throwaway` (`tests/pi-idle-rss/test_pi_idle_rss.py:102-108`; `tests/pi-idle-rss/pi_idle_rss.py:771-772`) | The test takes `node_dir` from `shutil.which("node")`, which was the wrapper folder. The preflight probe then ran the wrapper under the throwaway `HOME` | Cause 2's fix | Cause 2's cases. One-suite run C3: 57 ran, 57 passed |
| 4. `lead-turn-end`: 5 rows and no totals line in one row file (full run, job `kgate-1796975280-2972567`) | `SeatGuardTest.test_an_unreadable_ledger_never_hides_a_lead` (`tests/lead-turn-end/test_global_stop.py:234`) calls `run_hook` twice in one process (`:236` and `:239`). The first in-process `node` call starts the wrapper for real (`tests/support/inproc.py:446-470`). The second runs it in the test process (`inproc.py:380`, `:414`). `hook/jswrap.py:118` and `:125` then `exec` over that process, so no totals line is written | Cause 2's PATH strip. The second in-process call no longer reaches the wrapper | `test_a_node_started_twice_inside_a_test_leaves_every_row`. Fails on the pre-fix hook with `no totals line at the end` |

Cause 4 is reproduced in a unit case, and the full run (Verification) confirms the fix.

## Process rule (current)

1. **Start-up.** `sitecustomize.py` imports only `os` and `sys`. It returns at once if `NOSKIP_ROOT` or the output folder is unset, if `NOSKIP_IN_TEST` is set, or if `NOSKIP_RUNNER_PID` is set (`_inert`, `:57`).
2. **Activation.** The first process that imports unittest activates the hook (`_activate`, `:298`, which also patches unittest in `_patch_unittest`, `:195`). It exports `NOSKIP_RUNNER_PID=<its pid>` (`:301`), so every Python it starts below is inert: a nested `-m unittest`, a fixture child, a setup script.
3. **PATH.** Activation removes the wrapper folder from `PATH` by realpath (`_strip_wrappers`, `:185-192`). The shell keeps the wrappers, so `node --test` and `bun test` started by the shell are still recorded. JS started inside a Python test is not recorded (`hook/jswrap.py:118`, `:125`).
4. **Recording.** `startTest` sets `NOSKIP_IN_TEST` to this process's pid (`:223`). A process writes rows only while `NOSKIP_IN_TEST` is unset or names its own pid (`_writes_here`, `:62-66`). A fork made inside a test writes nothing. A fork made outside a test (the children of `scripts/ci-par-suites.py` and `scripts/ci-par-fork.py`) writes its own file.
5. **When the file is created.** A row file, with its start line, is created at the first `startTest` or the first row (`_open_run`, `:68`). It is never created at activation. So a process that imports unittest but runs no test leaves no file. Such processes include the `ci-par-suites.py` and `ci-par-fork.py` parents and the `ci-par.py` listing child.

Only `PATH` is hidden from tests. `PYTHONPATH`, `NOSKIP_ROOT`, `NOSKIP_OUT`, `NOSKIP_RUNNER_PID`, and `NOSKIP_IN_TEST` (inside a test) stay visible. The C1 to C4 runs and C0h below show that no suite depends on them.

## Row-file revision (r12)

Each Python process writes one file, `test-results/py-<pid>-<n>.jsonl`, under the job's output folder (`<n>` counts files for one pid).

- Line 1: `{"kind": "start", "pid": N}`.
- Before each test: `{"kind": "started", "test_id": "..."}`.
- One row per result, in the form shown at the top of this file.
- Last line: `{"kind": "totals", "rows": N}`, written by `stopTestRun`. `atexit` is only a best-effort totals writer, and it writes totals only when no test is in progress.

**The one stated revision to r12 (Designs 1 and 2).** A file with a start line and no totals line is **ended early**: its process died part-way. It gets a FAIL verdict, and it is not refused.

- `ledger.py` `read_job_rows` (`:205`) returns the complete rows of an ended-early file. If its last `started` test has no row, that test gets an `unrecorded` row.
- `ledger.judge` (`:491`) sets `pass` to false for any ended-early file. Another node's pass or an approved-list entry cannot override it.
- `executable_test-ledger` puts `ended_early` (`file`, `pid`, `last_test`) in the JSON output, and one plain-words line in `guidance`: `ended early: <file> pid <N> last test <id or "between tests">`. Stdout stays one JSON object.
- `hook/node_line.py` prints `ended_early=N` at the end of the node line. The child's exit code passes on.
- Still refused, as r12 says: no start line, bad JSON, or a count that does not match. Those fail the node with exit 70 (`UNREADABLE`, `node_line.py:28`).

Interrupted runs: a `KeyboardInterrupt` inside a test still reaches `stopTestRun`, but `_interrupted` (`:88`) sees it and no totals line is written. The file is then ended early, and the interrupted test is not a pass.

## Verification

Checks ran at `80d8565e3`, the head when the runs started. Its tests are the test commit `c2b7fc230`; the head after this one changes only this file. The hook is copied from this branch into each clone (`ship_hook`, `dot_local/bin/executable_test-ledger:177-183`). The suites come from the named commit: C1 to C4 at `228d982f`, as the plan says, and C0h at this head.

Tools: C0 used the installed `kgate` through `suite-receipt`. The installed `kgate` has no `kgate nodes`, so the `test-ledger run` checks (C0h, C1 to C4) used a copy rendered from this branch's `dot_local/bin/executable_kgate.tmpl`, with `--remote` set to the local worktree, because the branch is not pushed.

| Check | Result | kgate job | run-and-wake job |
|---|---|---|---|
| C0, no hook: `python3 -m unittest discover -s tests/test-ledger` | Ran 205 tests, OK, exit 0 | `kgate-1796993566-798137` | `20261211T125245Z-12e2a7` |
| C0h, `tests/test-ledger` under the hook (`test-ledger run`, run id `6c1a66ea-d4c3-41b1-9e7e-9c5aef8df504`) | ran 205, failed 0, skipped 0, `ended_early=0`; gate exit 0, pass true | `kgate-1796993572-799420` | `20261211T125245Z-301f67` |
| C1 `tests/run-and-wake` at `228d982f` (run id `1caa40ad-6c43-4d7c-bc76-328db614f5bb`) | ran 111, failed 0, skipped 2, `ended_early=0`; gate exit 1, pass false: 2 not run anywhere, list empty (intended) | `kgate-1796993781-828054` | `20261211T125617Z-ea1300` |
| C2 `tests/container-mode` at `228d982f` (run id `5df482f2-4a4a-450d-99d7-44b8a2b98b57`) | ran 29, failed 0, skipped 1, `ended_early=0`; gate exit 1, pass false: 1 not run anywhere, list empty (intended) | `kgate-1796993572-799305` | `20261211T125246Z-e475f1` |
| C3 `tests/pi-idle-rss` at `228d982f` (run id `c67c98e7-b4ab-4545-aa2b-077183e545bf`) | ran 57, failed 0, skipped 0, `ended_early=0`; gate exit 0, pass true | `kgate-1796993572-799174` | `20261211T125246Z-58cadd` |
| C4 `tests/lead-turn-end` at `228d982f` (run id `9a445f39-1007-4f9b-8cb0-0628991a8f7b`) | ran 23, failed 0, skipped 0, `ended_early=0`; gate exit 0, pass true | `kgate-1796993572-799249` | `20261211T125246Z-649951` |

- C1 to C4 match the baseline: 111/2/0, 29/1/0, 57/0/0, 23/0/0.
- C0 and C0h ran the same 205 tests, both passing. The count went from 206 to 205 because the HookInvisible control was removed (commit `c2b7fc230`). The NoRealNode control was rewritten black-box and still passes.
- C5 holds. `gate` returned a verdict on each of the five run files, not a refusal. C1 and C2 are blocked on purpose: their skipped tests run on no node and no list entry covers them.
- The first C1 launch used the head instead of `228d982f`. It is not counted, and the C1 row above is the rerun at `228d982f`.
- The run files are in a scratch folder outside the repo. No list entries were added.
- The new NoRealNode control was not run under a mutation in this round.
- A full run on PR 1715's head `228d982f` under this hook exited 0 with ran=8821 failed=0 skipped=209 silent_suites=0 ended_early=0. The four suites (C1 to C4) match their no-hook counts inside the full run, which confirms the lead-turn-end fault is fixed in a full run.

## Open items

- **Cause 4, memory.** The full run exited 0 with `ended_early=0`, so it was not cut short. Its pod peaked at 1538883584 bytes, 95% of its 1536Mi limit, at one sampled point; that margin is a risk. A one-suite run that stopped at 5 rows peaked at 161 MB, so one suite does not hit the limit.
- **Commit order.** Causes 1 and 2 share commit `699d38dc4`, so the commit-per-cause rule was not kept. Eight unit cases in `3ae43c9a3` and `39f8253b8`, and the rule-step-5 cases in `1355314c6`, were committed after the fix they check. The cause-4 control in `73804e837` was also committed after its fix; it is removed in `c2b7fc230`. Failing-first is shown by run for each unit case, not by commit order. The one exception is the black-box NoRealNode control, which is a control and has no failing run. History was not rewritten. The per-round history and the superseded job ids are in the git history of this file, at `90ce164a6`.
- **Gate and failed tests.** A test with a failed row and no passed row makes `gate` and `judge` fail, and is listed as `failed_tests`. A list entry does not cover it. The owner's rule (intent point 2) asks for this: every test must pass on at least one node.
- **Gate and invalid entries.** Any invalid list entry (no decision reference, a decision for another PR, or past its end date) makes `gate` fail with `invalid_entries`, even if no test needs it.
