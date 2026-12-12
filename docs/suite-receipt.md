# suite-receipt

`suite-receipt` makes a slow kgate suite run once per tree. A pass is written down, so a retry thread skips it. It exists for AGENT-38.

## The problem

A `change.ts` builder turn is cut off at 30 minutes. When it was running slow suites one after another (21 suites and a 12-minute heavy-gate), the retry
thread started with no memory of what had passed, ran suite 1 again and hit the cap again.

## The fix

The builder brief (`builderBrief` in `dot_t3/workflows/change.ts`, the "Slow suites" paragraph) tells the builder to launch each suite as its own parallel
job, with the wrapper **inside** `run-and-wake`, so the job outlives a dead turn:

    SUITE_RECEIPT_RUN=<run name> run-and-wake -- suite-receipt run --suite <suite> -- kgate -- <suite-cmd>

Then `run-and-wake --wait <JOB_ID>` for each job id. About 25 minutes in, the builder starts no new suite, commits and ends the turn. The jobs go on, write
their receipts, and the retry re-issues the same commands: a passed suite prints `HIT` at once, a still-running one is joined through its lock. The brief
is repo-agnostic (the base is the run's pinned `wt.baseSha`; the suite command is a placeholder, with `python3 -m unittest discover -s <suite>` as the dotfiles example).

## Contract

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

`suite-receipt report` counts the trees seen from two or more different `thread` values within one `run` (a retry), and the share where a later thread got a
`hit`, `hit-after-wait`, or a `status` that found passes.

**Decision rule.** If that share is below 20% over the next 10 change runs, receipts are not the fix: split the slow suites with `kgate-split` instead. If any
change run's builder still hits the 30-minute cap, change course.

## Way back

`SUITE_RECEIPT_DISABLE=1` runs the job and reads and writes nothing (logged `disabled`). Reverting the AGENT-38 pull request removes the helper, and the brief
paragraph with it.

## Known limits

- A `--profile` or a profile in the tree that names its image by a movable tag (`:latest`) keeps the same key after the image is rebuilt. Pin by digest (kgate asks for that).
- Amending a commit message without changing files keeps the tree hash, so a retry after an amend hits an earlier receipt. That is right for a suite that reads files; set `SUITE_RECEIPT_DISABLE=1` for one that reads git metadata.
- The second-cluster files under `~/.config/kgate/` are not in the key.
- Both profiles get the command, like `kgate` and `run-and-wake`; it writes only under `agent-ops` and only wraps `kgate`.
- A wake from `run-and-wake` goes to the thread that started the job. After a timeout that is the dead builder thread: the brief tells it to reply in one line and change nothing.
