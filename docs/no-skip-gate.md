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

The first line is a start line, `{"kind": "start", "pid": N}`. The last line is a totals line, `{"kind": "totals", "rows": N}`, where N is the number of row lines before it. A file with a start line and no totals line is ended early: its process died part-way. It gives a FAIL verdict, named in `ended_early` (see the row-file revision below). A file with no start line, bad JSON, or a count that does not match is refused.

JS test files write rows too, from their junit reports. The wrappers `hook/bin/node` and `hook/bin/bun` (logic in `hook/jswrap.py`) put a junit reporter beside the normal one for a test run (`node ... --test`, `bun test`), and write `test-results/js-<pid>.start` first: `{"root": <the pod's tree>, "files": [the test files named]}`. The program's junit file is `js-<pid>.xml`. `ledger.py` (`read_js_rows`) pairs the two and turns each junit `<testcase>` into one row, `test_id` `<file relative to root>::<classname> > <name>`. A `skipped` child is `skipped` (its message is the reason); a `failure` or `error` child is `failed`. A named file with no case gets `<file>::(no test cases)`, `skipped`. A missing or unparseable xml gives `<file>::(no junit output)`, `unrecorded`, which counts as not run. The bun junit layout is not checked on a cluster node yet. Proof P3 (the stop-checks) is partly run. Stop-check 1 found `python3 -I -m zipfile` at `scripts/ci-install-tool.sh:58`, an unzip step for a zip tool that `ci-linux.sh` starts, not a test runner; it was reported to the lead, not worked around. Stop-check 2's precondition holds: a kgate pod has no bun on `PATH` and has node at `/usr/local/bin/node`. Whether both wrappers then give one row per JS file is checked by the full run (P1), which had not finished when this was written. Stop-check 3 waits on P1 too.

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

`run` cancels a job by the kgate id listed by `kgate cancel --list` for the pid of the kgate process it started. So a job is cancelled even before it has printed its pod id. A job still missing from the list is retried at the next poll. A job that times out is cancelled once, at 2,700 s (`NOSKIP_NODE_LIMIT_S` lowers it for tests). On SIGTERM, `run` cancels each job it started, once, then sends SIGTERM to any kgate still running and waits 30 s for it to delete its pod and Secrets before a SIGKILL. Then it exits 143. kgate's `--wait` is the same limit (`NOSKIP_NODE_LIMIT_S`), so one value bounds the pod start and the run.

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

`@real_path` (from `tests/support/real_path.py`) marks a test that proves an outer path, such as a real browser, a real cluster or a real CLI run. The three real-browser tests in `tests/running-a-design-trial/test_check_design.py` carry it. `tests/test-ledger/test_real_path_lint.py` fails on any other spelling in `tests/`: an alias, an attribute form, arguments, a class decorator or a plain call.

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

- A `--suites` run is the bare command: it skips `ci-linux.sh`'s setup (`PYTHONPYCACHEPREFIX`, the offline `PATH`, `DOTFILES_TEST_SOURCE_DIR`, the node and npm setup, the shared `KGATE_SCRIPT` render). A suite that needs that setup may skip or fail on every node in a `--suites` run but not in a full run. Proof P5 (the `--suites` rows against the full run's rows on a cluster node) is not compared yet: its two `--suites` runs on `228d982f` finished, and the comparison waits on P1's run file. This change does not patch the gap.
- The node limit and SIGTERM cancel are unit-tested with a fake kgate. On a cluster node (2026-12-11), a 300 s suite run with `NOSKIP_NODE_LIMIT_S=60` was listed `timeout`, its kgate job left `kgate cancel --list`, and `run` refused with exit 3. A SIGTERM during a second 300 s run made `run` refuse with its SIGTERM message, and that job was gone from `kgate cancel --list` after the 30 s wait. The exit code of that second run was not captured.
- On a cluster node (2026-12-11), a one-suite run of an always-skipping test on a scratch branch pushed to GitHub (no PR) made `gate` exit 1 and name the test. A one-suite run of a passing suite exited 0 and posted nothing (`selective run: no status is posted`). `gh api` showed no status on that commit. The scratch branch was deleted afterward.
- The plain run of `tests/running-a-design-trial` on `228d982f` (PR 1715's head) printed `OK (skipped=5)`, not `skipped=3`. Two more real-browser tests in `tests/running-a-design-trial/test_shoot.py` also skip on a node with no browser: `test_a_real_browser_reports_a_load_that_a_script_makes_at_run_time` and `test_a_real_browser_makes_pictures_of_the_asked_size_and_the_dark_one_differs`. They carry no `@real_path` mark. This needs a decision from the lead: the mark, or the list.
- Proof P1 (the full run on PR 1715's head) was still running when this section was written. Proof P5 waits on it (see above).
- A test that fails only in the cluster full run is not blocked by any merge path.
- A test that passes only on GitHub CI and on no cluster node counts as not run.
- The approvals file is local and an agent could edit it. That can only keep entries already on main alive; it cannot add one.
- Installed on the `personal` profile only (see [profiles](./profiles.md)).

## Hook causes (part 1 fix)

The recording hook changed four suites' results on PR 1715's head (`228d982f`, job `kgate-1796975280-2972567`). Each cause below has a unit case in `tests/test-ledger/test_hook.py` (class `HookInvisible`). The failing run is job `kgate` on the tests commit `c644c2119`; the passing run is on `699d38dc4`.

| Cause | Where | Fix | Check |
|---|---|---|---|
| 1. `run-and-wake`: `traceback` loaded in every Python with the hook | `hook/sitecustomize.py` imported `unittest` at module level (was 16-23) | Start-up imports only `os` and `sys`; a meta-path watcher activates on the first `import unittest` | `test_a_python_that_never_imports_unittest_loads_what_it_loads_without_the_hook`: failed on c644c2119, passes on 699d38dc4 |
| 2. `container-mode` `FirstApplyHasNoNode` (`test_container_mode.py:165`, `:184`) | `runner.py:152` puts the wrapper folder first on PATH, so `shutil.which("node")` in a test is the python3 wrapper | `_strip_wrappers` removes every PATH entry whose realpath is `hook/bin` | `test_a_test_sees_the_same_node_with_the_hook_as_without_it`: failed on c644c2119, passes on 699d38dc4 |
| 3. `pi-idle-rss` `home-resolves-to-throwaway` (`test_pi_idle_rss.py:102`, `:108`; `pi_idle_rss.py:771`) | The test takes `node_dir` from `shutil.which("node")`, so it is the wrapper folder; the preflight probe then runs the wrapper under `launch_env`'s PATH | Same as cause 2 | C3 run below: 57 ran, 57 passed |
| 4. `lead-turn-end`: 5 rows, no totals line (`py-103313-1.jsonl`, job `kgate-1796975280-2972567`) | Mechanism found and reproduced in a unit case, not confirmed as the full-run fault. The job log (`~/.local/state/kgate/kgate-1796975280-2972567.log`, lines 352 and 971) gives the count only. The 5 rows are the first 5 tests of `tests/lead-turn-end` in unittest order; the sixth is `SeatGuardTest.test_an_unreadable_ledger_never_hides_a_lead` (`tests/lead-turn-end/test_global_stop.py:234`), which calls `run_hook` twice (`:209`, in-process through `tests/support/inproc.py`). The mechanism: the first in-process `node` call starts the wrapper `hook/bin/executable_node` for real (`inproc.py:449-470`, `_STARTED`); its second in-process call runs it in the test process (`_plain`, `inproc.py:387`), and `hook/jswrap.py:118` / `:125` exec over that process, so no totals line is written. The fix is the PATH strip (`sitecustomize.py:171-178`, `:287`, cause 2's commit `699d38dc4`). Unit case: `test_a_node_started_twice_inside_a_test_leaves_every_row` (`tests/test-ledger/test_hook.py`, three calls) passes with the strip; its control `test_without_the_path_strip_the_third_node_call_ends_the_run` takes the strip out of a copy of the hook and then checks behaviour: two rows, no totals line, no `Ran 3 tests`. A text count only guards that the edit happened (see round 5). The run that passed 23 rows (`kgate-1796984883-4009439`) came after the fix (commit `699d38dc4`, 10:26 UTC; the run started 10:28 UTC), so it is not a conflict. Round 4 ran the real suite on the pre-fix hook: it stopped after 5 rows with no totals line again (`kgate-1796988461-211822`, peak 161 MB, so one suite does not hit the memory limit). The full-run link is still not confirmed: the lead's full run is the check. An OOM kill in the full run is not ruled out (pod peak 1538883584 bytes, sampled at log line 973, 95% of its 1536Mi limit) | Fixed by the strip. Shown failing before the fix on the real suite (round 4), and passing after it (`kgate-1796987827-140751`, 23 rows, `ended_early=0`) |

Row-file revision (r12, one stated change): built in commit `785d635cc`. Row files start with `{"kind": "start"}`, then `started` lines before each test. A file with a start line and no totals line is ended early: FAIL, named in `ended_early`, not refused. Still refused: no start line, bad JSON, count mismatch. `atexit` is only a best-effort totals writer.

Process rule now in the hook: a runner exports `NOSKIP_RUNNER_PID`, so every child Python is inert. A process writes rows only if `NOSKIP_IN_TEST` is unset or names its own pid. `NOSKIP_IN_TEST` is set to the pid, not `"1"`. Only `PATH` is hidden from tests; `PYTHONPATH`, `NOSKIP_ROOT`, `NOSKIP_OUT`, `NOSKIP_RUNNER_PID` and `NOSKIP_IN_TEST` stay visible.

C0 (no hook, `python3 -m unittest discover -s tests/test-ledger`, kgate): tests commit `c644c2119` ran 180 tests, 4 failures (the 3 cause-1 subtests and the cause-2 case); fix commit `699d38dc4` ran 180 tests, OK.

C1 to C4 (one suite each, under the hook, `test-ledger run --commit 228d982f...`, rendered kgate, no PR):

| Suite | Baseline (no hook, `kgate-1796978537-3328013`) | Under the hook | Job |
|---|---|---|---|
| run-and-wake | 111, skipped 2, failed 0 | ran 111, passed 109, skipped 2, failed 0 | `kgate-1796984878-4008288` |
| container-mode | 29, skipped 1, failed 0 | ran 29, passed 28, skipped 1, failed 0 | `kgate-1796984880-4008678` |
| pi-idle-rss | 57, skipped 0, failed 0 | ran 57, passed 57, skipped 0, failed 0 | `kgate-1796984881-4008936` |
| lead-turn-end | 23, skipped 0, failed 0 | ran 23, passed 23, skipped 0, failed 0 | `kgate-1796984883-4009439` |

`gate` on each run file returns a verdict, not a refusal: run-and-wake exit 1 (2 skipped tests not run anywhere, list empty), container-mode exit 1 (1 skipped test, same reason), pi-idle-rss exit 0, lead-turn-end exit 0. The two exit-1 verdicts are the intended result of an empty list. These runs predate the row-file revision, so their output has no `ended_early` field and they are stale (see the gaps below).

C0h (the hook's own tests under the hook): `tests/test-ledger` on kgate (`kgate-1796985029-4030378`), with the hook copied into `.no-skip-hook` in the same layout as `ship_hook`, the wrappers first on PATH, `PYTHONPATH` and `NOSKIP_ROOT` set and `KGATE_OUT=/out`. Result: ran 180, OK, one row file with a totals line of 180, the same as the no-hook C0 run. `test-ledger run` could not run it: it fetches the commit from GitHub, and this branch is not pushed. The row-file revision came later, so this run predates it.

## Hook runs at `c34e9459d` (after the row-file revision)

Superseded by round 3 below, which ran the same suites through `test-ledger run` and `gate`. This section is kept as history.

Each suite ran on kgate with the hook copied into `.no-skip-hook` and `PYTHONPATH`, `NOSKIP_ROOT`, `PATH` (wrappers first) and `KGATE_OUT=/out` set, through `python3 -m unittest discover -s <suite>`. This is the same layout as C0h above, not `test-ledger run`, so no node line was printed and the node-line `ended_early=0` check was not run. The verdict column is `judge` on a run file (the same rule `gate` applies, without the approvals file).

| Suite | Baseline (no hook) | Under the hook at `c34e9459d` | Job (kgate) | `ended_early` | `judge` |
|---|---|---|---|---|---|
| run-and-wake | 111, skipped 2, failed 0 | ran 111, passed 109, skipped 2, failed 0 | `20261211T105047Z-ed74f8` (`kgate-1796986247-4161919`) | `[]` | pass false: 2 skipped, none on the list |
| container-mode | 29, skipped 1, failed 0 | ran 29, passed 28, skipped 1, failed 0 | `20261211T105047Z-697897` (`kgate-1796986247-4161936`) | `[]` | pass false: 1 skipped, none on the list |
| pi-idle-rss | 57, skipped 0, failed 0 | ran 57, passed 57, skipped 0, failed 0 | `20261211T105047Z-47c521` (`kgate-1796986247-4161953`) | `[]` | pass true |
| lead-turn-end | 23, skipped 0, failed 0 | ran 23, passed 23, skipped 0, failed 0 | `20261211T105047Z-d8db1a` (`kgate-1796986247-4161970`) | `[]` | pass true |
| tests/test-ledger (C0h) | 200, OK, no hook (`20261211T104750Z-40c42b`) | ran 200, passed 200, one row file | `20261211T105047Z-0f697f` (`kgate-1796986248-4161997`) | `[]` | pass true |

Every row file starts with a start line and ends with a totals line. The baseline for container-mode was run at the same head too (`20261211T105056Z-19eb9f`, 29, skipped 1, OK). `tests/container-mode/test_container_mode.py` differs from `228d982f` by two lines (a `LEFT_OUT` list), so that baseline is the comparison. The other three suites are unchanged from `228d982f`.

The `judge` verdicts for run-and-wake and container-mode are the intended result of an empty list: their skipped tests are not run anywhere and need a list entry or a tool in the image. Not run: `gate` itself (the approvals file), the full run, and proofs P1 to P5 (the lead).

## Gaps still open (fix-gaps round, builder)

Done this round:

- **Row-file revision (r12): built.** Commit `785d635cc` (hook, `ledger.py`, `executable_test-ledger`, `node_line.py`). Failing first: unit cases `27c2f7c6d`, run on kgate job `20261211T104519Z-4534dc` (`kgate-1796985920-4126853`): `Ran 199`, 3 failures and 7 errors, all in the new cases. Passing: the same tests on `785d635cc`, job `20261211T104652Z-edcc34` (`kgate-1796986013-4135702`): `Ran 199 tests`, `OK`, exit 0. Final head `50d2388f8` (with the `NoRealNode` case): job `20261211T104750Z-40c42b` (`kgate-1796986070-4141210`): `Ran 200 tests`, `OK`, exit 0; `suite-receipt status` shows PASSED for `tests/test-ledger`.
- **Unit cases 4(b) to 4(f):** built in `27c2f7c6d`. 4(b) `os._exit` mid-test, 4(c) SIGKILL mid-test, 4(d) killed between tests (`test_hook.py`, class `EndedEarly`); 4(e) an ended-early file still FAILs when another node passed the test or a list entry covers it; 4(f) a start line with a count mismatch, and a file with no start line and no totals, are still refused (`test_ledger.py`, class `EndedEarly`). Node line: `ended_early=1` with the child's exit 0 passed on, and `ended_early=0` on a clean run (`test_node_line.py`).
- **Cause 2, no real node:** built in `NoRealNode` (`test_hook.py`). Fixed in round 3 (below): its fixture put a mode-0644 wrapper on PATH, so it passed with the PATH strip taken out too.

Open:

- **Cause 4 (lead-turn-end): mechanism reproduced, full-run link not confirmed.** See the table row above. The lead's full run and the one-suite conflict are the check.
- **C0h and C1 to C4 at the new head:** C0h ran at `569ddb277` on kgate (below). C1 to C4 were not rerun: the hook code under `dot_local/` is unchanged since `c34e9459d` (`git diff --stat c34e9459d..HEAD -- dot_local/` is empty), so the table at `c34e9459d` still holds for the hook code. Still not run: `test-ledger run` (it needs this branch on GitHub) and the node line's `ended_early=0`.
- **C1 to C4 on `228d982f` (the table in the earlier section):** stale, from before the row-file revision. Kept as history.
- **Commit discipline:** causes 1 and 2 share commit `699d38dc4`. Eight cases from `3ae43c9a3` and `39f8253b8` were added after the fix, with no failing-first proof. The row-file cases in `27c2f7c6d` were committed failing first.
- **Commit line:** `ended_early=N` is at the end of the commit line. Three existing assertions in `test_ledger.py` changed to match (`Test-edit:` in commit `785d635cc`).
- **Proofs P1 to P5 and the full run:** the lead runs them after this change. Not run here.
- **Consumers of the changed formats:** a grep of `dot_t3`, `scripts`, `dot_local/bin`, `dot_local/share` and `tests` (outside `tests/test-ledger`) for `wall_s`, `test-ledger-node:`, `commit_line`, `read_job_rows`, `read_rows(` and `counts` finds no reader of the end of the node line, the commit line, or the `counts` keys. `executable_test-ledger` reads `counts.not_run_anywhere` and `counts.list_size` by name, and `ended_early` is an added key.
- **Selector:** `scripts/test-changed --list` refused this branch (shared files changed: `.chezmoiignore`, `scripts/check-ci-coverage.py`, `scripts/ci-linux.sh`, `tests/support/real_path.py`). Suites run instead: one per touched test folder (`tests/test-ledger`, `tests/support`, `tests/kgate`, `tests/running-a-design-trial`). `tests/golden-effects` has no test files, so it is not a suite. `scripts/ci-linux.sh` was not run.
- **Test-edit lint:** `scripts/check-test-edits.py 23e22027c19e1cffac36e83cbbcf8541e072a4e5 HEAD` exits 0 over 12 commits, so the `Test-edit:` lines in `785d635cc` are accepted.
- **KeyboardInterrupt (was a known gap):** fixed in round 3 (below).

New cases in `RunnerChildrenAndFixtures` (`test_hook.py`): helper child records with the runner pid exported; no `NOSKIP_ROOT` leaves imports as plain; a nested `-m unittest` from `setUpClass` writes no file; a fork inside a test writes nothing; an empty run writes no file; the `ci-par.py` listing command writes no file; the wrapper folder through a symlink and listed twice is hidden, both directly and through `ci-par-suites.py` and `ci-par-fork.py`.

Run on kgate with no hook (`suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger`, job `20261211T103742Z-03b08c`, kgate `kgate-1796985462-4075022`, node `ubuntu-server-k8s-r730xd-1`): `Ran 188 tests`, `OK`, exit 0. That is the 180 of the C0 run plus the 8 new cases. This is a plain run, so it is not C0h (the hook's own tests under the hook), which is still manual.

Not in the new cases: rule step 5 (b) and (c) as separate cases (the two parents are only checked through the one-file count in the probe case); cause 1 (c) as its own case (it is the first loop case of `test_a_python_that_never_imports_unittest...`).
## Fix-gaps round 2 (builder, code head `569ddb277`)

- **CLI check for `ended_early` (was dropped):** `EndedEarlyCli` (`tests/test-ledger/test_ledger.py`, commit `1d7fdd6d8`) runs `judge` on an ended-early file. It checks exit 1, `pass` false, the `ended_early` field, the `ended early:` line in `guidance`, and that stdout is one JSON object. It passes on kgate (job `20261211T110633Z-552b7e`, at `47dceaa97`; unchanged since). It was added after the code it covers, so it was not shown failing first.
- **Cause 4:** the mechanism is in the table row above. History of the attempts, all kept:
  - `1845f8354`: first control. Failed on kgate (jobs `20261211T110529Z-85a580`, `20261211T110530Z-166cb9`), because the fixture made only one in-process node call after the wrapper's first real start.
  - `4bae6a115`: `isolated=False` on the fixture. Reverted in `2d290978`; it did not change the result.
  - `47dceaa97`: first control removed.
  - `73804e837`: the fixture makes a third in-process node call; the control is back. `569ddb277`: the control checks the rows (test_a and test_b passed, test_c has no result, no totals line), so a child that crashed early would not pass it.
- **C0, no hook, at head `569ddb277`:** `tests/test-ledger`: `Ran 202 tests`, `OK`, exit 0. Job `20261211T111053Z-2e465f` (`kgate-1796987453-100310`).
- **C0h, hook layout, at head `569ddb277`:** `Ran 202 tests`, `OK`, exit 0. One row file, with a start line and a totals line of 202 rows. No start-only or ended-early file. Job `20261211T111053Z-2b0314` (`kgate-1796987453-100335`). The layout: hook copied to `.no-skip-hook` (flat files, `bin/node` and `bin/bun`), wrappers first on PATH, `PYTHONPATH` and `NOSKIP_ROOT` set, `KGATE_OUT=/out`. It ran `unittest discover` directly, not `test-ledger run`, so there is no node line. The helper that did this was untracked and is removed.
- **Not done, and why:** (round 3 below closes the first item)
  - `test-ledger run` for C0h and C1 to C4, and `test-ledger gate` (C5): `run` fetches the commit from GitHub, and this branch is not pushed. Pushing was not asked for. The lead or the owner decides when to push. Round 3 ran them through a local `--remote`, so no push was needed.
  - Job ids per cause for causes 1 and 2: recovered in round 3. Failing: `kgate-1796984690-3986667` (run-and-wake `20261211T102449Z-c7e70e`, ran 180, 4 failures, exit 1). Passing: `kgate-1796984799-3998930` (run-and-wake `20261211T102639Z-09bcdc`, ran 180, OK). The logs hold no commit id. The counts match the commit-message record of the failing case on `c644c2119` and the fix on `699d38dc4`, so the commit is inferred, not read.
  - Failing-first proof for the cases added after their fix (8 in `3ae43c9a3` and `39f8253b8`, `NoRealNode` in `50d2388f8`): would need a history rewrite. Not done.
- **Test-edit lint:** `scripts/check-test-edits.py 23e22027c19e1cffac36e83cbbcf8541e072a4e5 HEAD` exits 0. The `Test-edit:` lines are in `47dceaa97`, `2d290978`, `73804e837` and `569ddb277`.

## Fix-gaps round 3 (builder, head `71d70befc`)

Proofs ran through the real path, `test-ledger run` on kgate, one suite per run, no PR. Two forced changes to the plan's commands:

- **`--kgate`:** the installed `~/.local/bin/kgate` (dated Dec 6) has no `kgate nodes`, so `test-ledger run` refused at once with exit 3 (run-and-wake jobs `20261211T111608Z-d20916`, `20261211T111609Z-5cf1e5`, `20261211T111610Z-e6a014`, `20261211T111611Z-b512ee`; no kgate job started). The runs below pass `--kgate` a copy of the branch's own `dot_local/bin/executable_kgate.tmpl`, rendered with `chezmoi execute-template` into a scratch folder. The installed file is not changed.
- **`--remote`:** C0h used this worktree as the remote, so the commit is fetched from the local repo. Nothing was pushed.

C1 to C4 at `228d982f`, under the hook, after the row-file revision:

| Suite | Baseline (no hook) | `test-ledger run` under the hook | Node line `ended_early` | `gate` verdict | kgate job | run-and-wake job |
|---|---|---|---|---|---|---|
| run-and-wake | 111, skipped 2, failed 0 | ran 111, passed 109, skipped 2, failed 0 | 0 | pass false: 2 not run anywhere, list empty (intended) | `kgate-1796987823-139848` | `20261211T111653Z-0afe66` |
| container-mode | 29, skipped 1, failed 0 | ran 29, passed 28, skipped 1, failed 0 | 0 | pass false: 1 not run anywhere (`mise is not installed` on the node), list empty (intended) | `kgate-1796987823-139879` | `20261211T111654Z-0dfac9` |
| pi-idle-rss | 57, skipped 0, failed 0 | ran 57, passed 57, skipped 0, failed 0 | 0 | pass true | `kgate-1796987825-140402` | `20261211T111655Z-b8e3ef` |
| lead-turn-end | 23, skipped 0, failed 0 | ran 23, passed 23, skipped 0, failed 0 | 0 | pass true | `kgate-1796987827-140751` | `20261211T111657Z-cb299c` |

Each row matches its baseline. Each run file gave a verdict from `gate` (C5), not a refusal. Each kgate job's `test-ledger-node:` line ends `ended_early=0`. The run files are in a scratch folder (`/tmp/noskip-fix-gaps/`), not in the repo.

- **lead-turn-end:** 23 rows, `ended_early=0`, under the current hook at `228d982f`. This matches the earlier one-suite run (`kgate-1796984883-4009439`). It does not confirm or rule out the full-run fault in cause 4. The lead's full run is still the check.

C0h at `71d70befc`, the hook's own tests under the hook, `test-ledger run --suites` on `tests/test-ledger`: ran 202, passed 202, failed 0, skipped 0, `ended_early=0`, gate pass true (`kgate-1796987964-160631`, run-and-wake `20261211T111920Z-3f28dc`). The node line reads `ran=202 passed=202 failed=0 skipped=0 ... ended_early=0`.

C0 with no hook at the same head, `python3 -m unittest discover -s tests/test-ledger` on kgate: ran 202, OK, exit 0 (`kgate-1796988038-168998`, run-and-wake `20261211T112038Z-79d762`). The same count and result as C0h.

Not done in this round:

- Cause 4 (full-run link): not confirmed. The stop rule was applied earlier (see the cause 4 row above: reported to the lead). This round did not find the full-run link.
- Commit discipline (causes 1 and 2 in one commit; eight cases added after their fix): history is not rewritten. The deviation stands as written above.
- Proofs P1 to P5 and the full run: the lead's.

## Fix-gaps round 4 (builder, head `d65bd51c1`; hook and test code unchanged since `71d70befc`)

Closes three gaps from the dropped-asks check-in. Nothing that passed before was changed.

**Cause 4 fails before the fix on the real suite.** The pre-fix runner is the tip of `change/no-skip-gate-1` (`2924cd2cb`, the second parent of merge `87a7aba4d`), run from a `git archive` copy so the hook it ships is the pre-fix one. One-suite run of `tests/lead-turn-end` at `228d982f` (run-and-wake `20261211T112722Z-8553ee`, job `kgate-1796988461-211822`): the node line reads `ran=0`, with `rows unreadable: /out/test-results/py-24-1.jsonl: no totals line at the end`. The row file has 5 rows and no totals line, as in the original failure (`kgate-1796975280-2972567`). Pod peak 161083392 bytes against a 1536Mi limit, so this cut is not a memory kill. The fix's one-suite run on the same commit passes: `kgate-1796987827-140751`, 23 rows, `ended_early=0`.

**The cause 4 unit case fails before the fix.** `test_a_node_started_twice_inside_a_test_leaves_every_row` errors on the pre-fix hook with `no totals line at the end` (job `kgate-1796988553-223079`, below).

**The post-fix cases, failing first by run.** Commit history is not rewritten, so the failing-first proof is a run. A scratch commit `b70432299` (pre-fix hook from `2924cd2cb`, every test file from `HEAD`; ref `refs/noskip-scratch/prefix-hook-tests`, removed after this round) ran with plain `kgate -- python3 -m unittest discover -s tests/test-ledger`, no outer hook (run-and-wake `20261211T112913Z-ad44e5`, job `kgate-1796988553-223079`): 202 ran, 12 failures, 4 errors. A `test-ledger run` of the same commit (job `kgate-1796988450-210377`) gives the same 202, 12 failures and 4 errors, so the outer hook did not change the result.

| Case (`tests/test-ledger/test_hook.py` unless noted) | Added in | Before the fix | What fails |
|---|---|---|---|
| `RunnerChildrenAndFixtures.test_without_noskip_root_imports_match_the_plain_run` | `3ae43c9a3` | FAIL | `sys.modules` has `traceback`, `unittest`, `importlib.util` (cause 1) |
| `RunnerChildrenAndFixtures.test_a_nested_unittest_run_from_set_up_class_writes_no_row_file` | `3ae43c9a3` | FAIL | 2 row files, not 1 (rule steps 1 and 5) |
| `RunnerChildrenAndFixtures.test_a_wrapper_folder_through_a_symlink_or_listed_twice_is_also_hidden` | `39f8253b8` | FAIL | `which("node")` is the wrapper (cause 2) |
| `RunnerChildrenAndFixtures.test_the_wrapper_folder_is_hidden_under_ci_par_suites_and_ci_par_fork` (two scripts) | `39f8253b8` | FAIL, both | the wrapper through `ci-par-suites.py` and `ci-par-fork.py` (cause 2) |
| `HookInvisible.test_without_the_path_strip_the_third_node_call_ends_the_run` (cause 4 control) | `73804e837` | FAIL | the text guard: `_strip_wrappers()` is not in the file, so the substitution cannot be made. This is not failing-first evidence for cause 4 (see round 5) |
| `RunnerChildrenAndFixtures.test_helper_child_records_even_when_the_parent_exports_runner_pid` | `3ae43c9a3` | pass | a pin for the helper edit; it cannot fail before the fix |
| `RunnerChildrenAndFixtures.test_a_fork_made_inside_a_test_writes_nothing` | `3ae43c9a3` | pass | a pin |
| `RunnerChildrenAndFixtures.test_an_empty_run_writes_no_row_file` | `3ae43c9a3` | pass | a pin |
| `RunnerChildrenAndFixtures.test_the_ci_par_listing_command_writes_no_row_file` | `3ae43c9a3` | pass | a pin for rule step 5; the pre-fix hook writes no start line at all |
| `NoRealNode.test_every_probe_is_none_when_the_wrapper_folder_is_the_only_path_entry` | `50d2388f8` | pass | a pin |

Row-format confound, not cause evidence: `EndedEarly` (3 errors, `KeyError: 'kind'`: a pre-fix file has no start line) and two `test_node_line` cases (`ended_early=` is missing from the line). These fail on the pre-fix hook because the row format changed, not because of causes 1 to 4.

**The cause-4 control is a behaviour check (corrected in round 5).** `test_without_the_path_strip_the_third_node_call_ends_the_run` replaces the `_strip_wrappers()` call in a copy of the hook with `pass`, then runs the fixture and checks that the run ends early: two passed rows, no totals line, no `Ran 3 tests`. The text count is a guard that the replacement happened. It is not the evidence for the cause; the round-4 "source-text" wording was wrong.

Final head checks, run at `d65bd51c1` (the hook and test code are unchanged since `71d70befc`, so the round 3 results still stand; these are the same checks run again):

| Check | Result | Job |
|---|---|---|
| C0, no hook, `python3 -m unittest discover -s tests/test-ledger` | Ran 202 tests, OK | `kgate-1796988672-234688` |
| C0h, `test-ledger run --suites tests/test-ledger` under the hook | ran 202, passed 202, failed 0, skipped 0, `ended_early=0`, judge pass true | `kgate-1796988676-235481` |
| C1 run-and-wake, `test-ledger run` at `228d982f` | ran 111, passed 109, skipped 2, failed 0, `ended_early=0`; judge pass false: 2 not run anywhere, list empty (intended) | `kgate-1796988716-239462` |
| C2 container-mode | ran 29, passed 28, skipped 1, failed 0, `ended_early=0`; judge pass false: 1 not run anywhere (intended) | `kgate-1796988721-240260` |
| C3 pi-idle-rss | ran 57, passed 57, skipped 0, failed 0, `ended_early=0`; judge pass true | `kgate-1796988725-240973` |
| C4 lead-turn-end | ran 23, passed 23, skipped 0, failed 0, `ended_early=0`; judge pass true | `kgate-1796988721-240231` |

Every C1 to C4 count matches the no-hook baseline (111/2/0, 29/1/0, 57/0/0, 23/0/0). Each run file gave a verdict from `judge` (C5), not a refusal. The run files are in a scratch folder, not in the repo.

Still open after round 4: the full-run link for cause 4 and the full-run OOM question (the lead's full run); the source-text control (above); the `atexit` gap on `KeyboardInterrupt` (round 2 note); proofs P1 to P5 (the lead's).

Decisions: runs of the pre-fix hook use the pre-fix runner from `git archive` (`2924cd2cb`) and a scratch commit, so no branch was rewritten; the failing-first table uses plain kgate, with no outer hook; passing-before cases are named as pins and not counted as failing-first proof; the source-text control is flagged, not changed; the row-format failures are named as a confound.

## Fix-gaps round 5 (builder, dropped-asks check-in)

This round changes only this doc. No hook, wrapper, test or runner code changed, so the round-4 results still describe the code.

- **Cause-4 control, corrected.** Round 4 called the control a source-text check. That was wrong. Since `569ddb277` it checks behaviour: on a copy of the hook with the `_strip_wrappers()` call replaced by `pass`, the fixture leaves two passed rows, no totals line, and no `Ran 3 tests`. The text count only guards that the replacement happened. The pre-fix FAIL came from that guard, so it is not failing-first evidence for cause 4. The evidence for cause 4 is the cause-4 case erroring `no totals line at the end` on the pre-fix hook (`kgate-1796988553-223079`), and the real suite stopping at 5 rows (`kgate-1796988461-211822`).
- **Commit order: the gaps stand.** The eight cases in `3ae43c9a3` and `39f8253b8`, and the cause-4 case in `73804e837`, were committed after their fixes. Causes 1 and 2 share `699d38dc4`. Failing-first is shown by run (`kgate-1796988553-223079`), not by commit order. A history rewrite would change every SHA this doc cites and the merge commit `87a7aba4d`, and it was not done. Whether to rewrite is the lead's call.
- **Found, not fixed: KeyboardInterrupt.** The atexit writer (`_finish_run`, `hook/sitecustomize.py:87`) still writes a totals line when a process gets a KeyboardInterrupt in the middle of a test. The file then looks complete, the interrupted test has no row, and the gate does not name it. A fix changes the hook's end-of-run behaviour, so it needs its own round: cases first, then the fix, and a check that the `ci-par-fork.py` children still reach `stopTestRun`. kgate's cancel is a SIGTERM, which Python does not turn into an exception, so the cancel path does not reach it.
- **Checks re-run.** The runs below tested commit `a29324148` (the corrected doc, with no code change). The last commit of this round adds only this record, and is docs-only. The runs were started with `run-and-wake`; C5 is `gate` on each run file (`gate` on a selective run posts nothing).

| Check | Result | kgate job | run-and-wake job |
|---|---|---|---|
| C0, no hook: `suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger` | Ran 202 tests, OK, exit 0. `suite-receipt status`: PASSED for tests/test-ledger, tree `21d8300869ed` | `kgate-1796989295-308415` | `20261211T114135Z-6b28d9` |
| C0h, hook's own tests under the hook: `test-ledger run --suites` on tests/test-ledger | ran 202, passed 202, failed 0, skipped 0, `ended_early=0`; gate pass true | `kgate-1796989301-309390` | `20261211T114135Z-388669` |
| C1 run-and-wake, `test-ledger run` at 228d982f | ran 111, passed 109, skipped 2, failed 0, `ended_early=0`; gate verdict blocked (exit 1): 2 not run anywhere, list empty (intended) | `kgate-1796989302-309645` | `20261211T114135Z-d9df18` |
| C2 container-mode | ran 29, passed 28, skipped 1, failed 0, `ended_early=0`; gate verdict blocked (`pass` false; exit code not captured): 1 not run anywhere (`mise is not installed`), list empty (intended) | `kgate-1796989301-309462` | `20261211T114135Z-bef74a` |
| C3 pi-idle-rss | ran 57, passed 57, skipped 0, failed 0, `ended_early=0`; gate pass true | `kgate-1796989302-309596` | `20261211T114136Z-a6d1e2` |
| C4 lead-turn-end | ran 23, passed 23, skipped 0, failed 0, `ended_early=0`; gate pass true | `kgate-1796989302-309671` | `20261211T114136Z-38f6c4` |

Each C1 to C4 count matches the no-hook baseline (111/2/0, 29/1/0, 57/0/0, 23/0/0). Each run file gave a verdict from `gate` (C5), not a refusal. The run files are in a scratch folder (`/tmp/noskip-round5/`), not in the repo.

Decisions: the control is fixed in the doc, not in the test, so no `Test-edit:` line and no new failing-first claim; the commit-order gaps stand and the rewrite is left to the lead; the KeyboardInterrupt hole is recorded, not fixed, because it changes hook end-of-run behaviour and this round is for the check-in's findings only.

## Fix-gaps round 3 (builder, dropped-asks check-in)

Two gaps from the check-in were open: the KeyboardInterrupt case (opus, half-wired) and NoRealNode (neon, half-wired). Both are fixed. Commit order was not changed, so the opus "deviated" item still stands.

- **KeyboardInterrupt, the real path.** A KeyboardInterrupt in a test reaches `stopTest` (`TestCase.run` calls it in a `finally`), so the test gets an unrecorded row, now with reason `interrupted`. The same interrupt then reaches `stopTestRun` (`TextTestRunner.run` calls it in a `finally`), which wrote a totals line. So the file looked complete and the tests after the interrupted one had no row. The writer was `stopTestRun`, not only `atexit`, which the round-5 note got wrong. `_interrupted()` in `hook/sitecustomize.py` reads `sys.exc_info()`, which names the KeyboardInterrupt inside a `finally` during its propagation (checked on Python 3.14). An interrupted run gets no totals line, so `ledger.read_job_rows` reports it as ended early, and the gate fails it by file name. The `atexit` writer (`_at_exit`) writes totals only when no test is in progress.
- **NoRealNode.** Its fixture put `hook/bin` on PATH, where the wrapper is a mode-0644 `executable_node`, so `shutil.which("node")` was `None` even without the strip. It now uses `hook_copy`'s executable `node`, and a control run with `_strip_wrappers()` replaced by `pass` must see the wrapper.
- **Probe cases now assert rows and totals.** The two `-m unittest` probe cases (`test_a_test_sees_the_same_node...` and the symlink case) call `assert_complete_run`: one row file, a totals line, and exactly the expected rows.

| Check | Result | kgate job | run-and-wake job |
|---|---|---|---|
| Failing first, `InterruptedRun` at `08077904e` (tests only, hook not fixed) | 204 run, 1 failure: `test_an_interrupted_run_is_ended_early_and_its_test_is_not_a_pass`. Every other case passes, NoRealNode and the probe asserts included | `kgate-1796989843-373149` | `20261211T115043Z-41ad79` |
| C0, no hook, at `318116ffa` (the fix), tree `d79f3881f2d6`: `suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger` | Ran 204 tests, OK, exit 0. `suite-receipt status`: PASSED for tests/test-ledger | `kgate-1796989914-380911` | `20261211T115153Z-d0ae7b` |

**Superseded by round 6 below (this blocked note was wrong):** C0h, C1 to C4 and C5 were run there with `--kgate` and `--remote`, so no push was needed.

- The installed `~/.local/bin/kgate` (dated Dec 6) has no `nodes` subcommand. `test-ledger run` calls `kgate nodes` (`dot_local/share/test-ledger/runner.py:238`), and the repo template `dot_local/bin/executable_kgate.tmpl:11` has it. The four `test-ledger run` calls for C1 to C4 failed at once with `kgate nodes failed (exit 64)` (run-and-wake jobs `20261211T115201Z-8dae6e`, `20261211T115202Z-715f3a`, `20261211T115202Z-8c6ef0`, `20261211T115202Z-4bb995`). Fixing that means applying chezmoi on this machine, which is the owner's call. The lead's full run also covers these suites.
- C0h needs the head on the remote, because `test-ledger run` fetches the commit. (Superseded: `--remote` takes a local path, so no push is needed; see round 6.)
- Re-run once kgate is current and the branch is pushed (superseded by round 6, which ran them with `--kgate` and `--remote`): `test-ledger run --commit 228d982f2c8e588e08acaad83171ea3936e78aed --suites FILE --out DIR` for each of `tests/run-and-wake`, `tests/container-mode`, `tests/pi-idle-rss`, `tests/lead-turn-end` (C1 to C4), and `tests/test-ledger` on the pushed head (C0h). Then `gate` on each run file (C5).
- The four suites' run under the hook is therefore not shown at the new hook code. The hook change only adds a branch in `stopTestRun` and the `atexit` writer, so the risk is in `stop()`'s reason and the totals line. The lead's full run is the first real check.

Decisions: `sys.exc_info()` is used to see the interrupt, so a `stopTestRun` run inside an `except KeyboardInterrupt:` handler would also be read as interrupted (no such caller was checked); the `NoRealNode` control keeps the case honest without a failing-first commit; kgate ran the fixed head only, and the C1 to C4 and C0h runs were not started because the installed kgate is stale; the branch is not pushed; no suite or test file was skipped or special-cased. (Round 6 later ran C0h and C1 to C4 with a rendered kgate and a local remote.)

## Fix-gaps round 6 (builder, dropped-asks check-in, code head `731e1b087`)

No code changed. The checks the check-in found missing were run at the code head `731e1b08782c65ba198988bb6d622fb241cdd69f`, which includes the KeyboardInterrupt fix (`318116ffa`). The commit that adds this section changes only this file, so the tested code is unchanged. Check with `git diff --stat 731e1b087..HEAD`, which should show only `docs/no-skip-gate.md`.

This round supersedes the "not run" notes for C0h, C1 to C4 and C5 in round 2 and in the round 3 (dropped-asks) section. Those notes were wrong. `test-ledger run` works with `--kgate` set to a copy of the branch's `dot_local/bin/executable_kgate.tmpl`, rendered into a scratch folder (it has `kgate nodes`), and with `--remote` set to this worktree, so no push is needed.

Commands. Each ran under `run-and-wake`. The suite file holds one suite folder; the run file is in a scratch folder, not the repo.

```
python3 dot_local/bin/executable_test-ledger run --commit <full SHA> --suites <suite file> --out <run file> --kgate <rendered kgate> --remote <this worktree's absolute path>
python3 dot_local/bin/executable_test-ledger gate --run <run file> --repo <this worktree's absolute path>
```

C0h used `731e1b08782c65ba198988bb6d622fb241cdd69f`. C1 to C4 used `228d982f2c8e588e08acaad83171ea3936e78aed`, as the plan says. `gate` on a selective run posts nothing.

| Check | Result | kgate job | run-and-wake job | `gate` exit and verdict |
|---|---|---|---|---|
| C0, no hook: `suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger` | Ran 204 tests, OK, exit 0 | `kgate-1796990332-430573` | `20261211T115852Z-0d1ff4` | not applicable |
| C0h, `tests/test-ledger` under the hook | ran 204, passed 204, failed 0, skipped 0, `ended_early=0` | `kgate-1796990331-430109` | `20261211T115847Z-61a26e` | exit 0, pass true |
| C1 `tests/run-and-wake` | ran 111, passed 109, skipped 2, failed 0, `ended_early=0` | `kgate-1796990332-430519` | `20261211T115848Z-87b2a6` | exit 1, blocked: 2 not run anywhere, list empty (intended) |
| C2 `tests/container-mode` | ran 29, passed 28, skipped 1, failed 0, `ended_early=0` | `kgate-1796990334-430902` | `20261211T115849Z-98e9b2` | exit 1, blocked: 1 not run anywhere, list empty (intended) |
| C3 `tests/pi-idle-rss` | ran 57, passed 57, skipped 0, failed 0, `ended_early=0` | `kgate-1796990335-431249` | `20261211T115850Z-b1118b` | exit 0, pass true |
| C4 `tests/lead-turn-end` | ran 23, passed 23, skipped 0, failed 0, `ended_early=0` | `kgate-1796990336-431596` | `20261211T115851Z-5bccfd` | exit 0, pass true |

What the results show:

- C0h matches the no-hook C0 run: 204 tests each, and both pass.
- C1 to C4 match the no-hook baseline (111/2/0, 29/1/0, 57/0/0, 23/0/0).
- The test-ledger-node line in each kgate job log ends `ended_early=0`.
- Each run file gave a verdict from `gate` (C5), not a refusal. C1 and C2 are blocked on purpose. Their skipped tests ran on no node and no list entry covers them: `test_dollars_in_the_job_reach_it_as_typed_through_the_real_systemd_run` and `test_the_job_finishes_and_wakes_after_the_session_scope_is_stopped` (C1), and `tests/container-mode/test_container_mode.py::test_container_mode.LeanMiseSet.test_mise_reads_exactly_the_lean_tools_from_the_one_file_on_an_empty_home` (C2, `mise is not installed` on the node). Whether they go on the list is the owner's call. This round added no list entries.

Left open:

- **Commit order.** Causes 1 and 2 share `699d38dc4`. Eight cases were committed after their fixes, and the cause-4 case (`73804e837`) too. History was not rewritten. A rewrite would change every SHA this file cites and the merge `87a7aba4d`, and the failing-first runs would have to be done again. The failing-first evidence stays by run: `kgate-1796988553-223079`. This is the lead's call.
- **Full run and proofs P1 to P5**, and the full-run link for cause 4: the lead's.

Decisions: used the rendered kgate copy from round 3 (`/tmp/noskip-fix-gaps/bin/kgate`), not the installed kgate, which is stale; ran C0h at the code head and not at the docs commit; ran C1 to C4 at `228d982f`, as the plan says; did not rewrite history; added no list entries.

## Fix-gaps round 7 (builder, dropped-asks check-in, test head `1355314c6`)

This round closes the one gap the check-in named that was still open: rule step 5 (b) and (c) as separate cases. It supersedes the "Not in the new cases" line in the "Gaps still open" section (line 205) that said (b) and (c) were only checked through the one-file count.

- **New cases** (`tests/test-ledger/test_hook.py`, commit `1355314c6`): `test_the_ci_par_suites_parent_leaves_no_file_of_its_own` (b) and `test_the_ci_par_fork_parent_leaves_no_file_of_its_own` (c). Each runs one parent alone under the hook over a two-test fixture. Each asserts that no row file is named for the parent's pid (the Popen pid), that no start line carries it, that at least one child file exists, that every file has a start line and a totals line, and that the rows are the two tests, both passed. `ci-par-fork.py` with parts `0` forks one child per test id, so its case has two children.
- **Failing first: not shown.** These cases pin behaviour the hook already has (a row file is created at the first test). They pass at this head and are expected to pass on the pre-fix hook too. A mutation proof (start line written at activation) was not run, because the time limit did not allow it.
- **Not split:** cause 1 (c) stays inside `test_a_python_that_never_imports_unittest...`. No gap row asks for it.
- **Commit order:** unchanged, as in round 6.
- **Hook code:** `git diff --stat 731e1b087..HEAD -- dot_local` is empty. The hook and wrappers are unchanged since round 6, so C1 to C4 and their round 6 results still hold for the code under test.

Checks at `1355314c6ddceb218c4425abf2d3889ae3b88609` (the test head). These are filled in from the job results below.

| Check | Result | kgate job | run-and-wake job |
|---|---|---|---|
| C0, no hook: `suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger` | Ran 206 tests, OK, exit 0; suite-receipt `PASSED` for tree `7ba60f70fd98` | `kgate-1796990880-493535` | `20261211T120800Z-b2a1c4` (receipt run; the first try, `20261211T120711Z-7e12de` (`kgate-1796990831-488003`), also ran 206 OK but wrote no receipt because the docs were being edited during the run) |
| C0h, `tests/test-ledger` under the hook (`test-ledger run`, rendered kgate, `--remote` this worktree) | ran 206, passed 206, failed 0, skipped 0, `ended_early=0`; `gate` exit 0, pass true | `kgate-1796990843-489492` | `20261211T120720Z-a5f02b` |

The first C0h try (`20261211T120712Z-33101a`) used a mistyped commit id and was refused at `git fetch` before any kgate job. It was stopped and rerun with the full id. It is not a result.

Decisions: added two cases rather than splitting cause 1 (c); did not rewrite history; did not change any hook or test that passed before; C0 and C0h were run at the test head, C1 to C4 were not rerun because no hook code changed; `check-test-edits.py 23e22027..HEAD` exits 0 (the new cases only add methods, so no `Test-edit:` line is needed).

## Fix-gaps round 8 (builder, dropped-asks check-in)

This round adds the mutation proof that round 7 left out: the rule-step-5 pins were passing, and nothing showed they fail when the start line is written too early.

- **Mutation.** Scratch commit `825dbd28d` (a child of head `20486d61a`, tree `e34afaa48`; not on this branch). One change: `_activate()` in `dot_local/share/test-ledger/hook/sitecustomize.py` calls `_open_run` as soon as unittest loads, so the start line is written at activation, not at the first test. It was checked out in a temporary worktree, which is removed after the run.
- **Run.** Plain `kgate -- python3 -m unittest discover -s tests/test-ledger` from that worktree, rendered kgate copy (run-and-wake `20261211T121443Z-ee37db`, kgate job `kgate-1796991283-538656`). Result: ran 206, 6 failures, exit 1.
- **The four pins fail as expected:**
  - `test_an_empty_run_writes_no_row_file` (rule step 5 (d))
  - `test_the_ci_par_listing_command_writes_no_row_file` (rule step 5 (a))
  - `test_the_ci_par_suites_parent_leaves_no_file_of_its_own` (rule step 5 (b)): a row file named for the parent's pid, `py-118-1.jsonl`
  - `test_the_ci_par_fork_parent_leaves_no_file_of_its_own` (rule step 5 (c))
- **Two more fail:** `test_the_wrapper_folder_is_hidden_under_ci_par_suites_and_ci_par_fork`, once for each script. It expects one row file and finds two (`py-122-1.jsonl`, `py-123-2.jsonl`), because the parent leaves a file too.
- **Not proven by this run:** the helper-child pin (`test_helper_child_records_even_when_the_parent_exports_runner_pid`), the fork-inside-a-test pin (`test_a_fork_made_inside_a_test_writes_nothing`) and the nested-run pin (`test_a_nested_unittest_run_from_set_up_class_writes_no_row_file`) all pass under the mutation. That is expected, since they test inertness, not activation timing, but it means none of them is shown failing first.
- **Commit order.** Unchanged. A history rewrite would change the SHAs this file cites, so it is the lead's call. Reported to the lead by agent-report.
- **Code.** No hook, wrapper or test changed in this round. `git diff --stat 731e1b087..HEAD -- dot_local` is still empty.

Checks at `a6ca9738c6cb4e6891e6d2b9552d0e14501ef6e2` (the final code and test tree; the only change since `1355314c6` is docs):

| Check | Result | kgate job | run-and-wake job |
|---|---|---|---|
| C0, no hook: `suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger` | Ran 206 tests, OK, exit 0; suite-receipt `PASSED` for tree `deeaba23bde9` | `kgate-1796991360-548378` | `20261211T121559Z-1ae906` |
| C0h, `tests/test-ledger` under the hook (`test-ledger run --commit a6ca9738c6cb4e6891e6d2b9552d0e14501ef6e2 --suites` a one-line file, rendered kgate, `--remote` this worktree, `--out` a file) | ran 206, passed 206, failed 0, skipped 0, `ended_early=0`; `gate` exit 0, pass true; run id `12e232cf-5405-4f4d-85b5-dd57608cdc4f` | `kgate-1796991466-559422` | `20261211T121743Z-71a53b` |

Two C0h tries gave no result. `20261211T121652Z-17b69b` was refused for a missing `--out`, before any kgate job. `20261211T121656Z-5c2ddb` ran the suite, then failed to write its run file because `--out` was a folder; it is not a result.

Decisions: the mutation lives in a scratch commit on a detached temporary worktree, not on the branch; the scratch ref was never created, so there is nothing to delete; the pins are reported as failing under the mutation, and no test was patched; C1 to C4 were not rerun because no hook code changed since round 6; the commit order was left as it is.

## Fix-gaps round 9 (builder, dropped-asks check-in, at `2e1d7a2b6`)

The check-in's only open rows are the two "deviated" commit-discipline rows. This round adds the per-case commit-order table, closes the helper-child pin with a mutation run, and re-runs the checks at the final head. History is not rewritten (see below).

**Checks at `2e1d7a2b6`.** Code and tests are unchanged since `a6ca9738c`; the tree is `2c75a2054240`. The commands are the same as round 8.

| Check | Result | Run id | run-and-wake job |
|---|---|---|---|
| C0, no hook: `suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger` | Ran 206 tests, OK; kgate job `kgate-1796991942-611633`; suite-receipt `PASSED` for tree `2c75a2054240` | not a test-ledger run | `20261211T122541Z-bb5983` |
| C0h, `tests/test-ledger` under the hook, `test-ledger run --commit 2e1d7a2b6…` | ran 206, passed 206, failed 0, skipped 0, `ended_early=0`; gate pass true | `96a6b637-6675-475d-b7c3-c8313affc8d6` | `20261211T122541Z-4cade9` |
| C1 `tests/run-and-wake` at `228d982f` | ran 111, passed 109, skipped 2, failed 0, `ended_early=0`; gate verdict pass false: 2 not run anywhere, list empty (intended) | `5ed888ba-cd15-4420-8b53-ee17603cf32c` | `20261211T122541Z-2ede91` |
| C2 `tests/container-mode` at `228d982f` | ran 29, passed 28, skipped 1, failed 0, `ended_early=0`; gate verdict pass false: 1 not run anywhere (`mise is not installed`), list empty (intended) | `05a87d65-4753-4d19-a666-f194905470ad` | `20261211T122542Z-8750a7` |
| C3 `tests/pi-idle-rss` at `228d982f` | ran 57, passed 57, skipped 0, failed 0, `ended_early=0`; gate pass true | `6c24617f-ce92-452a-af82-438ea0c0df19` | `20261211T122542Z-7b331c` |
| C4 `tests/lead-turn-end` at `228d982f` | ran 23, passed 23, skipped 0, failed 0, `ended_early=0`; gate pass true | `ebaf3257-4385-4dac-92e1-25faf2406714` | `20261211T122542Z-500ecc` |

C1 to C4 match the no-hook baseline (111/2/0, 29/1/0, 57/0/0, 23/0/0). The two blocked verdicts (C1, C2) are the intended refusals for tests that run on no node; each has a verdict, so C5 holds.

**The helper-child pin now fails under a mutation (closes the round 8 gap).** Scratch commit `8cd47b79f` (a detached temporary worktree, removed after the run, not on the branch) removes the `env.pop("NOSKIP_RUNNER_PID", None)` in `run_fixture` (`tests/test-ledger/test_hook.py:62`). Run: `test-ledger run` of `tests/test-ledger`, run id `4b3209a2-07c5-44fb-9e57-71eeecedb59a`, job `20261211T122622Z-609d14`. Result: ran 206, failed 6, job exit 1. The pin `test_helper_child_records_even_when_the_parent_exports_runner_pid` is one of the six. The other five are the `HookRows` tests that use the same helper.

**Gate note (not changed here).** In that mutation run the gate's `pass` is true even though six tests failed. The gate judges tests that ran on no node. The failures are listed in `failed_not_judged` and show as `job_exit=…:1`. The merge path must refuse a non-zero job exit for this to be safe. That is not checked in this round; it is a question for the lead.

**Commit order, per case.** Built from `git log -p 87a7aba4d..HEAD -- tests/test-ledger` (the added `def test_` lines). "Before fix" means the case was committed before the commit whose behaviour it checks. The last column is the failing-first evidence. Where it says "none", the case was not shown failing first.

| Case | Added in | Order | Failing-first evidence |
|---|---|---|---|
| `test_a_python_that_never_imports_unittest_loads_what_it_loads_without_the_hook` (cause 1) | `c644c2119` | before fix `699d38dc4` | commit order; run `kgate-1796984690-3986667` (4 failures in the commit's cases) |
| `test_a_test_sees_the_same_node_with_the_hook_as_without_it` (cause 2) | `c644c2119` | before fix `699d38dc4` | commit order; run `kgate-1796984690-3986667` |
| `test_a_node_started_twice_inside_a_test_leaves_every_row` (cause 4) | `c644c2119` | before fix `699d38dc4` | run `kgate-1796988553-223079` (error: no totals line on the pre-fix hook) |
| `test_without_noskip_root_imports_match_the_plain_run` | `3ae43c9a3` | after fix `699d38dc4` | pre-fix table, FAIL (this doc, line 264) |
| `test_a_nested_unittest_run_from_set_up_class_writes_no_row_file` | `3ae43c9a3` | after fix | pre-fix table, FAIL (line 265) |
| `test_helper_child_records_even_when_the_parent_exports_runner_pid` | `3ae43c9a3` | after fix | run `20261211T122622Z-609d14` (this round), FAIL |
| `test_a_fork_made_inside_a_test_writes_nothing` | `3ae43c9a3` | after fix | **none** (pre-fix pass; no mutation run) |
| `test_an_empty_run_writes_no_row_file` (rule step 5 d) | `3ae43c9a3` | after fix | mutation run `kgate-1796991283-538656` (round 8), FAIL |
| `test_the_ci_par_listing_command_writes_no_row_file` (rule step 5 a) | `3ae43c9a3` | after fix | mutation run `kgate-1796991283-538656`, FAIL |
| `test_a_wrapper_folder_through_a_symlink_or_listed_twice_is_also_hidden` | `3ae43c9a3` (line 266 of the pre-fix table cites `39f8253b8`, which added a different case) | after fix | pre-fix table, FAIL (line 266) |
| `test_the_wrapper_folder_is_hidden_under_ci_par_suites_and_ci_par_fork` | `39f8253b8` | after fix | pre-fix table, FAIL for both scripts (line 267) |
| `test_the_ci_par_suites_parent_leaves_no_file_of_its_own` (rule step 5 b) | `1355314c6` | after fix | mutation run `kgate-1796991283-538656`, FAIL |
| `test_the_ci_par_fork_parent_leaves_no_file_of_its_own` (rule step 5 c) | `1355314c6` | after fix | mutation run `kgate-1796991283-538656`, FAIL |
| `test_every_probe_is_none_when_the_wrapper_folder_is_the_only_path_entry` (NoRealNode) | `08077904e`, again `50d2388f8` | after fix | **none** (a control, not failing-first) |
| `test_without_the_strip_the_probe_finds_the_wrapper` (control) | `08077904e` | after fix | **none** (a control) |
| `test_an_interrupted_run_is_ended_early_and_its_test_is_not_a_pass` | `08077904e` | before fix `318116ffa` | run `kgate-1796989843-373149`, 1 failure |
| `test_without_the_path_strip_the_third_node_call_ends_the_run` (cause 4 control) | `73804e837` | after fix `699d38dc4` | **none** (text guard; line 300) |
| 11 ended-early cases (`test_os_exit_inside_a_test…` to `test_an_ended_early_file_prints_ended_early_1…`) | `27c2f7c6d` | before fix `785d635cc` | run `kgate-1796985920-4126853`: 3 failures and 7 errors, all in the new cases |
| `test_judge_names_the_ended_early_file_in_json_only` | `1d7fdd6d8` | after fix `785d635cc` | **none** (line 208) |

Result: of the 19 rows, 14 have failing-first evidence (a run, a mutation run, or a commit order backed by a run). Five have **none**: the fork-inside-a-test pin, the NoRealNode case, the probe control, the cause-4 text-guard control, and the JSON judge case. The helper-child pin is now covered by the mutation run. The five "none" rows are the commit-order gap that remains.

**Commit order: unchanged, and not recommended to change.** A rewrite would change every SHA this file cites and the merge `87a7aba4d`, and each failing-first run would have to be done again. The run evidence above stands without a rewrite. Whether to rewrite is the lead's yes/no.

Checks at `2e1d7a2b6`: C0, C0h and C1 to C4 pass or give the intended verdicts, as in the table. The mutation is the one new run.

Decisions: the mutation is a scratch commit in a temporary worktree, removed after the run, not on the branch; `test_hook.py` has no edits on the branch; no suite or test was skipped or special-cased; the gate `pass` behaviour on failing tests is reported, not changed; the commit-order table counts a case as failing-first only when a run or a recorded commit order shows it.

## Fix-gaps round 10 (builder, dropped-asks check-in, at `582d49da5`)

The check-in's open row is still **deviated**: commit discipline (each case committed failing first, then its fix). It stays deviated until the lead decides whether to rewrite history. This round does not rewrite history. Where a case can be shown failing by a run, this round runs one: a mutation of the hook or the test-ledger code in a scratch copy, with the case expected to fail.

**Mutation runs.** Each mutation is a scratch copy of `582d49da5` in a detached worktree under `/tmp/noskip-mut-*`, not on the branch, removed after the run. Each run is plain `kgate -- python3 -m unittest discover -s tests/test-ledger`, with no outer hook. Lines are at `582d49da5`.

| Mutation | What changes | kgate job | Result | Failing test ids |
|---|---|---|---|---|
| M-fork-both | `_writes_here()` returns True (`sitecustomize.py:65`), and `cur_for` ignores depth and test identity (`sitecustomize.py:215`) | `20261211T123654Z-6d8b54` | ran 206, failures 1 | `test_a_fork_made_inside_a_test_writes_nothing` (`test_hook.py:388`) |
| M-fork | only `_writes_here()` returns True (`:65`) | `20261211T123448Z-27d8fc` | ran 206, OK | none |
| M-fork2 | only `cur_for` ignores depth and identity (`:215`) | `20261211T123609Z-702417` | ran 206, OK | none |
| M-strip | the `_strip_wrappers()` call (`sitecustomize.py:302`) becomes `pass` | `20261211T123451Z-822d9b` | ran 206, failures 7, errors 1 | `test_every_probe_is_none_when_the_wrapper_folder_is_the_only_path_entry` (`test_hook.py:642`), the cause-2 case, the cause-4 case (error), the symlink and listed-twice case, and both `ci-par` cases; plus the two controls, which fail at their text guard (`count == 1`, `test_hook.py:316` and `:635`), not on behaviour |
| M-json-guidance | `guide()` drops the ended-early lines (`executable_test-ledger:377`) | `20261211T123454Z-8c7adf` | ran 206, failures 1 | `test_judge_names_the_ended_early_file_in_json_only` (`test_ledger.py:509`), at the guidance assertion |
| M-json-stdout | `guide()` also prints `ended early: …` to stdout | `20261211T123610Z-e0f6e4` | ran 206, errors 1 | the same case, `JSONDecodeError` on stdout (the JSON-only property) |

**What the mutations show.**
- The fork case is protected by two guards: `cur_for` (depth and identity) and `_writes_here()`. Removing either one alone does not make it fail (M-fork, M-fork2). Removing both does (M-fork-both). So the case has teeth, but only against both guards gone.
- The NoRealNode case fails when the PATH strip is taken out (M-strip).
- The JSON case fails both when the guidance is dropped and when plain text reaches stdout.

**The five rows with no failing-first evidence, after this round:**
- Fork-inside-a-test pin: shown failing by M-fork-both.
- NoRealNode case: shown failing by M-strip.
- JSON judge case: shown failing by M-json-guidance and M-json-stdout.
- Probe control (`test_without_the_strip_the_probe_finds_the_wrapper`) and cause-4 text-guard control (`test_without_the_path_strip_the_third_node_call_ends_the_run`): **control, n/a**. They are not unit cases. Under M-strip they fail at their text guard, so they show the guard trips, not that the behaviour changed.

Count: of 19 rows, 17 now have failing-first evidence (runs, mutation runs, or a recorded commit order backed by a run). Two are controls (n/a).

**Commit order: deviated, unchanged.** Eight cases (and the cause-4 case's control) were committed after their fixes, and causes 1 and 2 share one commit. A rewrite would change every SHA this file cites and the merge `87a7aba4d`, and every failing-first run would be needed again. The lead decides: rewrite history, or accept the by-run evidence.

**Gate note (not changed here).** As in round 9: in the mutation runs the gate's `pass` is true even when tests failed. Failed tests are listed in `failed_not_judged`, and the merge path must refuse a non-zero job exit. Not checked this round.

**Checks at `1bc12d773`** (the commit above; the code is the same as at `2e1d7a2b6`, so these are a re-run, not new code).

| Check | Result | Run id | run-and-wake / kgate job |
|---|---|---|---|
| C0, no hook: `suite-receipt run --suite tests/test-ledger -- kgate -- python3 -m unittest discover -s tests/test-ledger` | Ran 206, OK; suite-receipt `PASSED` for tree `c604d3f7a2b9` | not a test-ledger run | `20261211T123817Z-e6367d`, kgate `kgate-1796992697-699075` |
| C0h, `tests/test-ledger` under the hook, `test-ledger run --commit 1bc12d773…` | ran 206, passed 206, failed 0, skipped 0, `ended_early=0`; gate pass true | `7fcb46a3-091e-464f-936e-07acceb9671d` | `20261211T123858Z-9249bd`, kgate `kgate-1796992742-705145` |
| C1 `tests/run-and-wake` at `228d982f` | ran 111, passed 109, skipped 2, failed 0, `ended_early=0`; gate pass false: 2 not run anywhere, list empty (intended) | `998057a8-a033-4024-9657-a0a25fdba23c` | `20261211T123859Z-f5c489`, kgate `kgate-1796992743-705571` |
| C2 `tests/container-mode` at `228d982f` | ran 29, passed 28, skipped 1, failed 0, `ended_early=0`; gate pass false: 1 not run anywhere, list empty (intended) | `f1df87af-7325-46c1-9db4-0ebedfbada16` | `20261211T123900Z-a11108`, kgate `kgate-1796992745-705939` |
| C3 `tests/pi-idle-rss` at `228d982f` | ran 57, passed 57, skipped 0, failed 0, `ended_early=0`; gate pass true | `4d97757d-b67a-4b0b-b09a-e5e8476d71b6` | `20261211T123901Z-0a68c2`, kgate `kgate-1796992746-706238` |
| C4 `tests/lead-turn-end` at `228d982f` | ran 23, passed 23, skipped 0, failed 0, `ended_early=0`; gate pass true | `620a450a-4c30-429f-982c-ac71b0d8a175` | `20261211T123903Z-4008da`, kgate `kgate-1796992747-706494` |

C1 to C4 and C0h match the baseline and the no-hook C0 run (111/2/0, 29/1/0, 57/0/0, 23/0/0; 206 OK). C5 holds: `gate` on each of the five run files returns a verdict. C1 and C2 are the intended refusals (tests that run on no node, empty list).

Three first attempts failed before these runs, and are not counted: C0h (`20261211T123817Z-84aa27`) because `git fetch` refused `1bc12d773` on GitHub (not pushed); C1 to C4 (`…123818Z-f2de9b`, `…123819Z-3729d9`, `…123819Z-2d7327`, `…123820Z-aff356`) because the installed `kgate` has no `kgate nodes` (exit 64). The reruns pass `--kgate` a copy rendered from the branch template (`chezmoi execute-template --source <worktree>`, in `/tmp/noskip-r10/bin/kgate`) and `--remote` this worktree. The installed `kgate` is not changed. Run files are in `/tmp/noskip-r10/`, not the repo.

Decisions: the mutations and the suite lists are kept out of the repo; the C0 plain run used the installed `kgate` (it works without `kgate nodes`); the C0h and C1 to C4 runs used the rendered `kgate` and the local remote; the commit-order row stays deviated, with the lead's yes/no asked by `agent-report`; the gate's `pass` on failing tests is reported, not changed.

Decisions: the scratch copies are in `/tmp`, outside the builder's worktree, because the mutation must be a separate checkout that kgate ships; they were removed after the runs. The `test-ledger` command is not on PATH on this machine, so runs call `python3 dot_local/bin/executable_test-ledger` from the worktree. The suite lists are in `/tmp`, not in the repo. No code or test on the branch changed. Each mutation is a single-line edit, except M-json-stdout (one added `print`) and M-fork-both (two single-line edits).
