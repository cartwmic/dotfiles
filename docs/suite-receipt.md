# suite-receipt

`suite-receipt` makes a slow kgate suite run once per tree. A pass is written down, so a retry thread skips it. It exists for AGENT-38.

## The problem

A `change.ts` builder turn is cut off at 30 minutes. When it was running slow suites one after another (21 suites and a 12-minute heavy-gate), the retry
thread started with no memory of what had passed, ran suite 1 again and hit the cap again.

## Ordinary suite runs

For ordinary runs that must outlive a turn, put the wrapper inside the supervised job.

    SUITE_RECEIPT_RUN=<run name> run-and-wake -- suite-receipt run --suite <suite> -- kgate -- <suite-cmd>

Use `run-and-wake --wait <JOB_ID>` to collect its result. A retry can join a running job or reuse a passing receipt.

## Workflow verification

The change workflow owns verification. Builders edit and commit in the assigned worktree.
For the dotfiles workflow suite the host runs exactly this command at the checkout root.

    scripts/ci-suite tests/t3-workflows

The wrapper requests four CPUs. The worker supplies a fresh home and passes no extra command environment.
The workflow suite uses the `unittest-counted` parser. It requires one positive aggregate test count and an explicit `OK (skipped=0)` line, so a bare `OK` is refused.
The host checks the recorded output again on reuse. A refusal ends verification without a local retry.

The workflow log records `suite_elapsed_ms` from wrapper launch through the receipt and log checks, including lock wait.
Both fresh runs and hits must finish in under 120 seconds or the shorter requested timeout.
A separate check after the intent check-in reads the binding and receipt again without launching another job.
The receipt identifies the tested tree. Independent reviews and full pre-merge CI remain required.

## Obligation proofs

The personal workflow launches `~/.local/share/agent-harness/obligation_kernel/proof_receipt.py` with isolated Python.
It supplies a private JSON binding in `SUITE_RECEIPT_OBL_INPUT`
and a skip parser in `SUITE_RECEIPT_SKIP_PARSER`. The parsers are `unittest`, `unittest-counted`, `pytest`, `obl-replay` and `declared`. Only `unittest` reads a bare `OK` as zero skips; `unittest-counted` needs `OK (skipped=N)`, and the workflow suite must use it. A missing or unknown name is refused as `parser-missing`, and nothing defaults it. The binding fixes the command, approved environment, covered and watched
paths, author, producer, head and base. It pins four installed files by SHA-256. The host checks the personal wrapper before executing it.
The wrapper checks the shared `suite-receipt` helper, the `proof_run.py` worker and the `kgate` client.
Each digest contributes to the cache key and is checked again on reuse. The ordinary command remains unchanged on both profiles.
The wrapper rejects `SUITE_RECEIPT_KGATE_MODULE`, disabled caching, unhashable trees and missing or changed inputs.
It checks the job log, worker hostname, exact output, zero skipped checks and cleanup on every pass and cache hit.

The launcher can record a refusal even if the wrapper or shared helper changes before execution.
A digest mismatch exits 64, invalid suite arguments exit 2 and an unreadable wrapper or helper exits 3.
The launcher records the thread, job, run and elapsed time even on an early refusal.
Once the tree is known it also records the repository, directory and tree.
Unexpected launcher errors and failures to save evidence exit 3. If the log cannot be written,
the launcher tries to update the private receipt with the execution failure and the original reason.
If the receipt cannot be saved, the launcher reports that failure in the action log when available.
The caller checks the result against the matching action log before reporting the reasons for a refusal or failed run.

Read the final `OBL-RESULT` JSON line together with the process exit and the matching log entry. Failed attempts go to
`suite-receipts/obl-failures/` and remain there for investigation. They are never reused. The three-day cache cleanup
does not remove these files. Local records can share a writer. Before authorizing a change, the caller must independently
verify execution identity and the reviewed head and base. A matching nonce or a cache hit cannot establish that authority.

### Suite requirement policy

`dot_local/share/agent-harness/workflow_clients/suite-proof.ts` holds the single installed applicability policy (`SUITE_POLICIES`), shared by the producer (`suiteRoute`) and the obligation record adapter (`obligation_kernel/record.ts`). No PR, change record, or workflow input can override it.

- **When required:** on `cartwmic/dotfiles`, `scripts/ci-suite tests/t3-workflows` (`unittest-counted`, zero skips, both shards) is required whenever the committed diff between the reviewed `baseSha` and `prHead` (`git diff --name-only --no-renames -z <base>^{commit} <head>^{commit}`) touches any path under `dot_t3/workflows/`, `dot_local/share/agent-harness/workflow_clients/`, `dot_local/share/agent-harness/obligation_kernel/`, or `tests/t3-workflows/`, or equals `scripts/ci-suite` or `scripts/ci-par.py` (including deletions and both sides of a rename). Working-tree/untracked files and caller `verifyCommand` choices do not alter this obligation. Missing or invalid required suite evidence prints `HINT suite: run scripts/ci-suite tests/t3-workflows` to stderr and leaves the `suite` row unproven.
- **Outside scope:** for other `cartwmic/dotfiles` paths and other identified repositories, `record.ts` omits the `suite` row from `contract.json` and never manufactures a passing row. If the change record still claims `suiteProof`, `record.ts` validates the pair and receipts against `(prHead, tree, baseSha)` and refuses any invalid claim (`BLOCKED <cause>` or `BAD-INPUT bad-suite-key`).
- **Fail closed:** an unreadable origin remote (`repo-unknown`), an unreadable base/head diff (`suite-diff-unreadable`), or a malformed policy (`suite-policy-invalid`) stops `record.ts` with exit 1 (`BLOCKED`).
- **Telemetry:** `obl-record.jsonl` records `repo`, `base`, `tree`, and `suite_policy` (`{ result, suite, command, reason }`) on every call alongside `run_id` and `pr_head` for joining with `obl.jsonl` and `workflows.jsonl`.

## Ordinary cache contract

`suite-receipt run [--run NAME] --suite NAME -- kgate [kgate flags] -- CMD...`

| Part | Rule |
|---|---|
| Tree hash | kgate's own `worktree()` and `tree_hash()`, loaded read-only from the kgate script (`SUITE_RECEIPT_KGATE_MODULE`, else the real path of `kgate` on PATH). Same files as the pod gets. It writes no git objects and never touches the index. It hashes the tree, not HEAD: a commit of the same files keeps the hash |
| Key | sha256 of: tree hash, the folder relative to the repo root (symlinks resolved), the exact kgate argv, sha256 of the kgate script that was loaded, sha256 of the profile (`--profile`, else `kgate.toml` at the worktree root, even if git-ignored), the sorted `KGATE_*` environment (not `KGATE_PRIORITY_CLASS`, `KGATE_SCHED_WAIT`, `KGATE_SSH`, `KGATE_SSH_KEY`). `--suite` is a label for the log and `status`, not part of the key |
| Receipt | `${XDG_STATE_HOME:-~/.local/state}/agent-ops/suite-receipts/<key>.json`, written only for exit 0, no signal, and a tree that is still the hashed one when kgate ends (an edit during the run means the pod may have tested something else: no receipt, `tree_changed` in the log). Written atomically. A corrupt receipt is a miss. Pruned after 3 days |
| Lock | `suite-receipts/locks/<key>.lock`, `flock`. A second run with the same key waits for the first, then takes its receipt (`hit-after-wait`) or, if it failed, runs. The wait is capped (`SUITE_RECEIPT_LOCK_WAIT`, default 1800 s); after the cap it runs anyway (`lock_wait_expired`). A signal ends the wait. A lock file is removed only when it is old and nobody holds it |
| Signals | SIGTERM, SIGINT, SIGHUP go to kgate (SIGHUP as SIGTERM, so kgate cleans up its pod); the exit is 128+signal; no receipt |
| Refusals | exit 64, logged: not `kgate [flags] -- CMD` (so never `kgate cancel`, `report`, `prune`, `cluster-setup`), bad `--suite`, not a git repo, bad lock settings |
| Fail open | if kgate cannot be loaded or the tree cannot be hashed (a nested repo), kgate runs uncached (`nocache` in the log). The cache never blocks a job |

`suite-receipt status` lists what already passed for the current tree (a resumed builder runs it first). `suite-receipt report [--days N] [--json]` prints the
retry hit rate.

## Log and measure

`${XDG_STATE_HOME:-~/.local/state}/agent-ops/suite-receipts.jsonl`, one line per call, `status`, `report`, `--help` and every refusal included. Fields: `utc, sub,
outcome (hit|hit-after-wait|pass|fail|interrupted|refused|ok|error), exit, suite, tree, rel_cwd, repo, seconds, thread (T3CODE_THREAD_ID), job (RUN_AND_WAKE_JOB),
run (SUITE_RECEIPT_RUN or --run)` and the flags `lock_wait_expired`, `tree_changed`, `nocache`, `disabled`, with a `reason` where there is one.

Every run row also carries four fields: `lane` (`suite` for ordinary runs, `obl-proof` for obligation proofs), `wall_s` (the run's seconds), `starts`
(1 when kgate was asked to run, 0 for a hit or a refusal) and `cpu_util` (the share of the pod's CPUs used during the run, to 3 places). `cpu_util` is
measured only on the `obl-proof` lane. `null` means not measured, and it does not mean zero. A row that cannot be written fails its run (exit 3).

`suite-receipt report` counts the trees seen from two or more different `thread` values within one `run` (a retry), and the share where a later thread got a
`hit`, `hit-after-wait`, or a `status` that found passes.

**Decision rule.** If that share is below 20% over the next 10 change runs, receipts are not the fix: split the slow suites with `kgate-split` instead. If any
change run's builder still hits the 30-minute cap, change course.

## Proof deadline and idle guard

An obligation proof run (`proof_run.py`, in the kgate pod) has two limits.

- **Deadline.** A run past 300 s has its process group killed. Its receipt says `deadline`. If a process that left the group still holds the output
  pipe, the run waits 5 s more and then says `drain-timeout`. Either way the run ends within about 305 s.
- **Idle guard.** On a container with more than 4 CPUs, a run of 30 s or more that used under 15% of its CPUs fails with `idle-cpu`. A 5 s run with the
  same low use passes. `cpus` comes from the container's cgroup `cpu.max`. kgate always sets a limit, so a profile whose limit is above its request is
  measured against the limit. If `cpu.max` or `cpu.stat` cannot be read, the idle guard is skipped and the deadline still applies.

A process group is killed on every exit, including a stop signal. A descendant that called `setsid` is not in the group and is not killed. The drain bound
stops it from holding the run open, and the pod's end removes it.

The workflow path still stops at CI's 120 s budget first. The 300 s deadline bites on `obl prove`-style runs and direct kgate runs.

A failed log write fails the run with `log-write-failed` (exit 3), and a pass that run just remembered is removed. Proofs pinned to the old runner are
refused on re-check (`runner-sha-mismatch`) and run once more.

## Ordinary cache rollback

`SUITE_RECEIPT_DISABLE=1` runs the job and reads and writes nothing (logged `disabled`). Reverting the AGENT-38 pull request removes the helper, and the brief
paragraph with it.

**Deadline and idle guard off:** `SUITE_RECEIPT_DEADLINE_OFF=1` turns off both guards for obligation proofs. Nothing is printed inside the pod. The host
writes `suite-receipt: deadline and idle guards OFF (SUITE_RECEIPT_DEADLINE_OFF)` to stderr, and the receipt line carries `deadline_off: true`. The switch
has its own cache key, so a run with it on never reuses a run with it off. The log row still must be written. Reverting the pull request also removes the guards.

## Ordinary cache limits

- A `--profile` or a profile in the tree that names its image by a movable tag (`:latest`) keeps the same key after the image is rebuilt. Pin by digest (kgate asks for that).
- Amending a commit message without changing files keeps the tree hash, so a retry after an amend hits an earlier receipt. That is right for a suite that reads files; set `SUITE_RECEIPT_DISABLE=1` for one that reads git metadata.
- The second-cluster files under `~/.config/kgate/` are not in the key.
- Both profiles get the command, like `kgate` and `run-and-wake`; it writes only under `agent-ops` and only wraps `kgate`.
- A wake from `run-and-wake` goes to the thread that started the job. After a timeout that is the dead builder thread: the brief tells it to reply in one line and change nothing.
