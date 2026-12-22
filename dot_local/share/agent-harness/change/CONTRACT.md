# Change and land

On `personal`, the `raw_merge` Bash rule requires `land <pr>` when the
target repository requires `land/reviewed` on main. The hook queries GitHub
only for merges. If protection is absent, unreadable or does not require
that status, the existing merge checks apply. Set `LAND_RAW_MERGE=1` in the
hook environment to require `land` everywhere on personal, or
`LAND_RAW_MERGE=0` to restore the existing checks everywhere.
`axon-work-computer` keeps its existing checks. Neither switch changes GitHub.

## Before code

Run `change intent intent.json` outside version control. Fill in the template
and run the command again. Add `--ask` for shared repositories and changes
to `shared_paths` in personal repositories. Other personal changes need
a hashed intent without an owner card. The command hashes the following
fields in order as compact UTF-8 JSON with SHA-256.

| Field | Required value |
| --- | --- |
| `repo`, `source` | GitHub owner/repo and original owner ask or message ID |
| `lines` | Verbatim strings starting with `1. `, `2. ` and so on |
| `exclusions` | One string per exclusion, or `[]` |
| `plane` | `Plane: PROJ-N` |
| `design` | `design: reviewed <id>` or `design: skipped <one reversible sentence>` |
| `exceptions` | Any of `spend`, `protected-paths`, `one-way-door`, `work-machine`, or `[]` |
| `examples` | A few plain sentences on what the owner will be able to do. Each one becomes a test |

`examples` is hashed last and only when present, so an intent approved before
the field existed keeps its hash. `change intent` refuses a new or edited
intent without it. `change brief` prints the examples first.

The file gains `sha256` and, with `--ask`, `card` (the decision run ID). No vouch round
rewrites the owner's words. The card shows the exact record. The owner can
answer directly on desktop or mobile. Main can relay a listed choice with
`decision-answer send --owner-message <id>` using a nonblank user message
sent in Main from mobile or web. Main interprets natural language and T3
inline quotes. One message can answer several cards if it arrived after
each card opened and before each answer. The gate checks the recorded
choice for each card. Shared work requires fresh approval after any change
to a hashed field.

`change verify-intent intent.json` and `change brief intent.json` verify
the hash and any card and store the record under `coordinator/intents/<sha256>.json`
in the state directory. Copy the brief's Plane, Builder and Intent lines
to each PR. The builder supplies its own model ID. The gate checks the
reviewer's requested model against the seat and its executed model against
the completed T3 provider turn. A missing execution record blocks review.
The owner and reviewer check fidelity to the original request and any
undeclared exceptions.

## Closing out

When the last PR for an intent is live, run `change closeout intent.json` from
a checkout of the intent's repository. The first run writes a form and prints
its path: `coordinator/closeouts/<sha256>.json` in the state folder, outside
the checkout, because it holds the owner's words. Fill it in and run the
command again.

| Field | Required value |
| --- | --- |
| `asked` | Each thing the owner asked for, as `words` copied from the owner's own messages |
| `lines`, `examples` | Prefilled from the intent, in order |
| `test` | For each example shown working, `path::name` of its test on `origin/main` |
| `not_run` | Empty, or why that test cannot run here |
| `proof` or `not_done` | On every row, exactly one: what was seen working, or why it was not done and where it went |
| `friction` | One line on what slowed the work, or `none` |

The command runs each named test once in a clean copy of `origin/main`. It
counts as passed only if the runner's own list has a test of exactly that name
and says it passed. Exit code 0 alone proves nothing. Anything else is refused,
and the log says which: `failed`, `skipped`, `missing` or `unclear` (the
runner's list has no plain answer), with the test, the commit and the intent.
It can run a Python file that calls `unittest.main()` and a file of Node tests.
For any other runner, one that does not list each test by name, and a test that
needs a browser, a live system or another computer, write the reason in
`not_run`: the report lists that example as not proven, with the test and the
reason, and never as done. Whether a test proves its sentence is for the
reviewer of its PR.

The command refuses a checkout of another repository, an unfilled row, a
changed line or example, a missing field, and a second closeout of the same
intent. When git itself fails it refuses with git's own error. It does not notice an ask that
was left out of `asked`: copying every one is up to the lead. Whether a proof
is true is for the lead and the owner.

It then adds one line to the one log every repository shares
(`agent-harness/agent-reports.jsonl`, the log `agent-report` writes, stage
`closeout`): the repository and the friction, or `none`. That line is what
closes the intent, so a log that is switched off or cannot be written leaves
the intent open. The command writes it itself, while it holds a lock, so no
helper can write it later. If it is stopped at any point, run it again. Two closeouts at
the same moment cannot both log: the second is refused. Last, it prints the
report.

An ask the owner finds dropped is logged with
`agent-report <Plane key> dropped-ask owner "<words>"`. One such row is the
signal to change course. Count them with
`jq -s 'map(select(.stage == "dropped-ask")) | length'` on that log.

## Landing and review

Run `land 42` or `land --batch 42 43` from the checkout. Both use the same
composition and CI checks. The launcher prints the workflow and change IDs.
Read the run with `t3 workflow show <run-id>` and use `change replay <id>`
to print that change's log records in append order.

1. Load pins open, same-repository PRs targeting main. Check comments,
   hashes, approvals and protected paths. A match in `shared_paths` raises
   the review bar to shared. Declared reserved actions trigger a separate
   owner decision for the intent, PR and exact head. Retry after approval.
   Both cases still require independent review. To resolve unread comments,
   run `comment-sync check --pr OWNER/REPO#42`, respond, then run
   `comment-sync ack --pr OWNER/REPO#42`.
2. While PR checks run, the advisory model reads hunks sized from the
   configured route's reported context length. Oversized hunks record
   `abstain` with reason `oversized`. Every hunk still goes to review.
3. Run every configured reviewer in `seat-models.json` in parallel on
   every review step (ledger, advisory flag rulings, and semantic
   composition), requiring all of them to pass and reporting each
   reviewer's verdict and findings in the action log and refusal summary.
   Each reviewer runs in a fresh plan-mode thread.
   Never use the builder's thread. Flag rulings continue that reviewer's
   ledger thread. Semantic review starts a fresh plan-mode thread per
   reviewer.
   Ledger prompts up to 80,000 characters include the principles and diff
   inline. For larger prompts the reviewers read only the principles file
   and the exact indexed diff staged once under `coordinator/land-diffs/`
   in the state directory. The file has mode `0600`. After all reviewers
   finish, including refusal, `land` attempts to remove it.
   Each reviewer supplies `rows` with keys `intent-N`,
   `exclusion-N`, `extras` and `principle-1` through `principle-16`, each
   exactly once. Each row has a `pass` or `fail` verdict, a list of hunk IDs
   and a reason string. An empty list requires a reason. Every hunk must be
   cited. Any failing verdict blocks landing. Only after recording
   this ledger does the reviewer see flags. Each needs a reason and one
   ruling of `confirmed-new` (blocks), `duplicate` or `dismissed`. Code
   checks coverage. The reviewer decides whether the claims are true.
   Reuse is keyed per reviewer and requires a passing ledger, matching
   repo, PR, intent SHA-256, bar, builder, reviewer, requested model,
   verified executed model, `design-principles.md` SHA-256 digest, prompt
   version, exact ordered active flags and flag rulings (with no
   `confirmed-new` ruling), and identical diff bytes including whitespace. Active flags are
   computed before cache lookup so a cache hit can never skip an unseen
   flag. Cache hits and misses (with reason) are logged per reviewer.
   Dismissed failures are never saved as cached passes.
   If any reviewer hits an infra error (timeout, non-`done` turn, missing
   or wrong `executedModel`, malformed ledger or flag rulings, or
   blank-reason composition judgment), `land` refuses immediately as an
   incomplete review without running adjudication.
   When all reviewers finish cleanly and at least one valid finding exists
   (`verdict === "fail"`, `confirmed-new` flag ruling, or reasoned
   `compatible: false` composition judgment), `land` runs one fresh,
   read-only `lead`-seat adjudication turn (`plan` mode, verified
   `executedModel`) for that scope (`pr-<n>` or `compose`). Clean passes
   skip adjudication. Prompts over 80,000 characters stage a private `0600`
   packet under `coordinator/land-diffs/` and remove it in `finally`.
   The adjudication input includes the pinned intent, principles, indexed
   diff, all reviewer ledgers (passing and failing; composition also
   includes every PR's ledger and flag rulings), and PR body / claimed
   Builder / optional caller `context` JSON-encoded inside the unchecked
   caller claims fence (never valid evidence). The Lead returns one `{ id, reviewer, key,
   disposition: "fix" | "dismiss" | "unsure", reason, evidence }` ruling
   per finding, plus nonblank `question` and `recommendation` if and only
   if any ruling is `unsure` (else both `""`). `dismiss` requires at least
   one pinned evidence reference (hunk ID, pinned `path:line` verified as a
   Git blob via `git cat-file -t <head>:<path>` and `git show <head>:<path>`,
   or obligation key);
   dismissing an `intent-*` or `exclusion-*` row requires both that exact
   key and counterevidence (`H<n>` or pinned `path:line`) proving the
   reviewer's claim false. Genuine departures or trade-offs must be `fix`
   or `unsure`. Every ruling is logged to `actions.jsonl` as
   `stage: "adjudicate"`, `action: "adjudication"`, `outcome: disposition`.
   Additional log records emitted by this change:
   - `stage: "adjudicate"`, `action: "adjudication-escalation"`,
     `outcome: "sent" | "failed" | "skipped"` (carries `scope`, `question`,
     `recommendation`, `combined`, and when available `thread_id`, `route`,
     and `detail`).
   - `stage: "adjudicate"`, `action: "adjudication-packet-cleanup"`,
     `outcome: "cleanup-failed"` (carries `scope`, `packet`, and
     `error_code` when removing a packet owned by this run fails).
   - `stage: "review"`, `outcome: "reused"` (`cache: "hit"`,
     `cache_reason: "all-inputs-match"`) and `outcome: "cache-miss"`
     (`cache: "miss"`, `cache_reason`).
   - `stage: "notify"`, `action: "end-notice"`,
     `outcome: "sent" | "failed" | "skipped"` (carries `run_outcome`,
     `merged: false | "unknown"`, `summary`, `thread_id`, `thread_source`,
     and when available `merge_lookup_error`, `route`, and `detail`).
     Non-merge notices are fired after `body` returns a non-merge outcome
     and from `onEnd` only for terminal `cancelled` or `failed` outcomes
     (never on `agent.try` fiber suspend or `completed`). Before sending,
     `notifyNonMerge` checks `actions.jsonl` via pure
     `mergeStatusFromLines` for that run ID: `action: "land", stage: "merge",
     outcome: "ok", step: "merge"`, or `action: "land", stage: "result",
     outcome: "merged"` with a 40-hex `merge_sha`, or
     `action: "owner-override", stage: "result", outcome: "approved"` with a
     40-hex `merge_sha`. A valid merge marker for the run ID takes precedence
     over corrupt/non-object lines (returning `merged` in either line order).
     An `ENOENT` log means `unmerged`; non-`ENOENT` read errors, or
     corrupt/non-object lines matching the run ID with no valid merge marker,
     yield `status: "unknown"`, logging `merged: "unknown"` with
     `merge_lookup_error` and warning to check GitHub before retrying. If
     appending `end-notice` to `actions.jsonl` fails, `land` falls back to
     `agent-ops/workflows.jsonl` (`safeWorkflowRow`) with `action_log_error`.
   Code derives the terminal action: all `dismiss` continues through normal
   gates with no extra owner card; any `fix` refuses listing the fixes; any
   `unsure` (even alongside `fix`) escalates once to the pinned Coordinator
   and refuses. `land` forwards optional `notifyThreadId` (from
   `T3CODE_THREAD_ID`, falling back to the pinned Coordinator) and fires
   `endNoticeOnce` on every non-merge exit (combining it into one message
   when an `unsure` escalation goes to the same destination).
4. Compose against current main. Batches, changed bases and reused reviews
   get a semantic conflict review. A single PR up to date with main can
   use its own head on dotfiles or with strict protection. Other protected
   repositories with missing or false `strict` always use an integration
   PR. Test the exact combined commit on `land/<runId>` and delete that
   temporary branch after merge or refusal if it still points to that commit.
   Cleanup failures appear in the action log.
   Wait for `ci-ok` on dotfiles and required CI checks on other protected
   repositories. If GitHub returns 404 for required checks on personal
   work, check the available runs and latest commit status per context
   instead. Pending checks wait and failures block. Exclude `land/reviewed`.
5. Recheck each PR's head, title, body and comments. Check public text,
   unresolved review threads and live Plane keys on every source and
   integration PR. Stop on any error or movement of main. After review and CI succeed, publish
   `land/reviewed=success` on the target head before the pinned merge.
   Read back the first parent and tree. A mismatch opens an urgent
   fix-forward card. Record a merge receipt only after successful readback.

To override review, `land --override <card-id>` requires decision key
`land-override:OWNER/REPO#N@HEAD` and question
`Override review for OWNER/REPO#N@HEAD?` with the full head SHA, choice
`override` and a nonblank reason. This permits an administrative merge of
that PR only. It never publishes a review status or creates an integration
PR. A moved base or a head that needs recomposition blocks the override.
Intent, public text, review threads, Plane, comments, CI, pinning and readback still apply.

## Action log v1

On the personal profile, call `appendAction(record, path?)` in TypeScript or
`append_action(record, path=None)` in Python. The optional path names a file.
The default is `${XDG_STATE_HOME:-$HOME/.local/state}/coordinator/actions.jsonl`.
Each call validates before opening, then appends one compact UTF-8 JSON object
and LF in one write. Errors propagate, including a short write.

| Required field | Value |
| --- | --- |
| `ts` | UTC calendar time `YYYY-MM-DDTHH:mm:ss` with optional 1–6 fractional digits and `Z` or `+00:00`. Hours run from 00 through 23. |
| `action`, `outcome`, `change_id` | Nonblank strings. Use the same change ID throughout the run, including refusals. |
| `duration_ms` | Finite nonnegative number of milliseconds. Fractions are allowed. |

Pass plain JSON data with unique keys, Unicode strings and finite numbers.
All integer values, including whole floats and nested values, must be between
`-9007199254740991` and `9007199254740991` inclusive. Use strings for larger
identifiers so both runtimes preserve every digit.

Each stage, ruling, override or refusal gets its own record. Include `stage`,
`pr`, `reason`, `fault` or nested `details` as needed to reconstruct the request,
steps and visible result. Keep credentials out. Count terminal results per
action and outcome for usage, excluding intermediate steps.

When `change` forwards to the kit, it records one `forward` result with
`command` (the subcommand or `protocol`), `exit` and outcome `ok` or `error`.
A signal adds `signal`, and a failed launch adds `error_code`. Both use
`exit` 1 when no exit status exists. Arguments and protocol input stay out of the log.

`validateAction` / `validate_action` throw on invalid input.
`formatAction` / `format_action` return the validated line including LF.
Both operations are pure. Run `python3 tests/log-probe/test_actionlog.py`
to compare both adapters on the same fixture.

Run `log-probe --changed --expect REGEX -- COMMAND` once per changed path.
The command gets scratch state. Only new action lines count. All must be
valid and at least one must match the optional expression. Older coordinator
lines can coexist in the file. The default probe keeps its broader JSON check.
`python3 tests/log-probe/test_replay.py` checks the recorded sequence, fault
and usage against known runs. A single missed fault fails the check.

For these commands only `stage=result` is terminal. Count once per
`(change_id, action)` by terminal outcome in a UTC interval including
the start and excluding the end. Keep refusals separate from successes.
A `change-land` result counts a launch. The workflow result counts a
landing attempt. Intermediate `load`, `flag`, `review`, `compose` and
`merge` rows, including `flag-ruling`, never add usage. A missing or
duplicate terminal row needs investigation. A confirmed merge has
`action=land`, `outcome=merged` or `action=owner-override`,
`outcome=approved` with the card and reason. Both carry the full 40-digit
`merge_sha`. A launch alone gives no merge receipt.

Investigate any readback mismatch or missed seeded fault immediately.
Compare PR creation times with receipt times. Revisit the gate if median
time to merge rises above the previous median. Disable the flagger if
fewer than three new findings are confirmed in 50 PRs. Profile CI if its
median exceeds two minutes over ten PRs. Roll back the source with
`git revert <squash-commit>`.
