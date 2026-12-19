# Change and land

On `personal`, the `raw_merge` Bash rule requires `land <pr>` by default for
both repository bars. Set `LAND_RAW_MERGE=0` in the hook environment to
restore the previous merge checks. `axon-work-computer` keeps its existing
PR body and merge rules. Branch protection is unchanged.

## Before code

Run `change intent intent.json` outside version control. Fill in the template,
then run `change intent intent.json --ask`. The command hashes the following
fields in order as compact UTF-8 JSON with SHA-256.

| Field | Required value |
| --- | --- |
| `repo`, `source` | GitHub owner/repo and original owner ask or message ID |
| `lines` | Verbatim strings starting with `1. `, `2. ` and so on |
| `exclusions` | One string per exclusion, or `[]` |
| `plane` | `Plane: PROJ-N` |
| `design` | `design: reviewed <id>` or `design: skipped <one reversible sentence>` |
| `exceptions` | Any of `spend`, `protected-paths`, `one-way-door`, `work-machine`, or `[]` |

The file gains `sha256` and `card` (the decision run ID). No vouch round
rewrites the owner's words. The card shows the exact record. Direct
approval needs a mobile or desktop session. Main can relay an exact listed
choice with `decision-answer send --owner-message <id>` only from a fresh
owner message in Main during that decision. Never reuse a message.
A change to a hashed field requires fresh approval.

After approval, `change verify-intent intent.json` and `change brief intent.json`
verify the card and store the record under `coordinator/intents/<sha256>.json`
in the state directory. Copy the brief's Plane, Builder and Intent lines
to each PR. The builder supplies its own model ID. The gate checks the
reviewer's requested model against the seat and its executed model against
the completed T3 provider turn. A missing execution record blocks review.
The owner and reviewer check fidelity to the original request and any
undeclared exceptions.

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
3. Choose the first reviewer in `seat-models.json` whose model family
   differs from every builder's, or the first configured reviewer if
   none qualifies. The same model may review in a fresh plan-mode thread.
   Never use the builder's thread. Flag rulings continue the ledger
   thread. Semantic review starts a fresh plan-mode thread.
   The reviewer supplies `rows` with keys `intent-N`,
   `exclusion-N`, `extras` and `principle-1` through `principle-16`, each
   exactly once. Each row has a `pass` or `fail` verdict, a list of hunk IDs
   and a reason string. An empty list requires a reason. Every hunk must be
   cited. Any failure or cited extra blocks landing. Only after recording
   this ledger does the reviewer see flags. Each needs a reason and one
   ruling of `confirmed-new` (blocks), `duplicate` or `dismissed`. Code
   checks coverage. The reviewer decides whether the claims are true.
   Reuse requires a passing ledger, matching intent, PR, bar, builder and
   reviewer, and identical diff bytes including whitespace.
4. Compose against current main. Batches, changed bases and reused reviews
   get a semantic conflict review. A single current PR already contains
   the combined tree. Otherwise a private local Git ref supplies a dedicated
   integration branch and PR for CI. GitHub branches inherit repository
   visibility. Only existing same-repository PR commits and main enter that
   branch. Require strict up-to-date protection and successful full CI on
   the exact target head. Wait for GitHub Actions to register and complete
   `ci-ok` on dotfiles or the required CI checks on other repositories.
   Exclude `land/reviewed` from that wait.
5. Recheck PRs, comments and base. After review and CI succeed, publish
   `land/reviewed=success` on the target head before the pinned merge.
   Read back the first parent and tree. A mismatch opens an urgent
   fix-forward card. Record a merge receipt only after successful readback.

To override review, `land --override <card-id>` requires decision key
`land-override:OWNER/REPO#N@HEAD` and question
`Override review for OWNER/REPO#N@HEAD?` with the full head SHA, choice
`override` and a nonblank reason. This permits an administrative merge of
that PR only. It never publishes a review status or creates an integration
PR. A moved base or a head that needs recomposition blocks the override.
Comments, CI, pinning and readback still apply.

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
