# Gate mover, run B: plan and what this change builds

Bar: cartwmic/dotfiles = shared. Approved plan: `coordinator-workspace/reliability-build/gate-mover-plan-v5.md` (Michael approved it). Umbrella: cartwmic/dotfiles#1753.

## What this change builds

**B2** (earlier stage): `gate-park`, the old `gate-recommend` as a shim, and the one-line Coordinator notice for owner gates (`askNoticeText` in `ask-owner.ts`, gets a `mover` option). Prose is NOT changed (see below).

**fix-gaps stage** (this commit): `fleet-view --gate-measures` counts the B2 and B5 outcomes in `workflows.jsonl` into `fleet.jsonl` (`workflow_rows_24h`); the B2 prose is done and the rule-tier pins are re-keyed. Nothing about the watchdog changed. The live probe is not run: a scratch decision card would land in Michael's queue.

**B5** (earlier stage): `decision-open` withdraws the other open decision cards with the same `item` after a card opens, and a new `decision-close ITEM --reason R` withdraws the open cards with that item. Rules: a missing, non-string or blank `item` supersedes and closes nothing (no list call at all); matching is exact after trimming; a same-key re-run finds only its own card; a refused open (exit 3) and a failed start withdraw nothing. Outcomes: `card-superseded`, `supersede-error` (the open still exits 0), `card-closed`, `card-close-none`, `card-close-error`, `card-close-usage`. None ends in `-failed` or starts with `refused-` (the watchdog's failure test in `stewards.ts:1197`). The one older row that broke that rule, decision-open's `dup-check-failed` (from #1770, written when the duplicate check fails), is renamed `dup-check-error` in this stage. `fleet-view --gate-measures` now reports `card_item_duplicates` (open cards beyond the first on each item; blank or missing items never count; null when `open-items --json` failed). Not done in B5: the live probe. `fleet-view` does not read `workflows.jsonl`, so the B2 and B5 rows are not counted into `fleet.jsonl` yet.

B1 is built in this stage (`1a72044f6`): `trackGates` in `stalled-items.ts`, run inside `scan-recent-logs`, records gates and sends nothing. B3 and B4 have no code on this branch (not started; this stage did not have time for them). B1, B3 and B4 change `stewards.ts` and `stalled-items.ts` and need a watchdog restart and a lead warning. The B2 notice change touches `ask-owner.ts` only, is replay-safe (the step journals `notified`, `reason` and `mover`, not the text), and needs no watchdog restart.
B1 deviations (this stage): the owner comes from the question's `thread` through `ownerOf` (no `t3 workflow show` call); `carded` is stored but never set; `open-carded` is not logged; rows carry no `id`; no fleet-view measure counts B1 rows yet; no `watchdog-hourly` replay fixture; no live probe. B1 sends nothing, so it needs no `STEWARD_WATCHDOG_GATES` switch yet.

## What already exists on main (checked at 4e7b7d26d)

| Plan step | On main already | Still to build |
|---|---|---|
| B1 tracking | Built in this stage (`1a72044f6`): `trackGates`, 60 s timeout, `gates-table-missing`, `gates-untracked`, `open-cleared` (with `ageMs`), `gate-track-miss`, `owner-lookup-error`, `gate-duplicate`. Test: `tests/t3-workflows/test_gate_tracking.py` | Not built: `open-carded`, `carded`, `waitingThreads` (B4), `id` on rows, fleet-view B1 measures, replay fixture, live probe |
| B2 `gate-park`, `--recommend` | `gate-recommend` (owner gates only, `--text`, `--by`) | Done here: `gate-park --recommend`, `--list`, the shim, agent gates allowed; `open-items` reads `gate-park` rows |
| B2 one-line notice (`askNoticeText` + `mover`) | `askNoticeText` in `ask-owner.ts:280-287` | Done in this change: the mover is already looked up in the notify step; an owner, `null` or `unknown` gate gets one line, agent and card movers keep the full text, and a caller that passes no mover keeps the full text |
| B2 prose | `coordinator.md`, `lead.md`, `main-inbox/SKILL.md` name `gate-recommend` | Done in fix-gaps: they name `gate-park --recommend`; `coordinator.md` no longer hand-opens gate cards; `main-inbox/SKILL.md` says every open owner gate. The rule-tier pins (S-LEAD-14, S-COORDINATOR-16, S-COORDINATOR-19, P-26) are re-keyed. `gate-recommend` still works |
| B3 park, ask, wake | Nothing | All of B3 |
| B4 remove `pendingAsks` and the ledger check | Both on main (`stewards.ts:1157,2614`; `stewards.ts:1962-2018`) | All of B4, including the writer list for ledger owner-waits (open finding) |
| B5 supersede, `decision-close` | `decision-open` refuses a duplicate gate card (exit 3) | All of B5 |
| #1754 mover table, `open-items` list | Merged | Nothing |
| #1770 refuse a second card, forward a card's answer | Merged | Nothing |
| #1771 fleet view Needs you / Waiting / Stuck | Merged | `needs_you_dupes`, Waiting for parks (B3) |

## Michael's words, where each lands

- **(a) one clean summary:** `open-items` and fleet view's Needs you block. Done so far: #1754, #1771 (gates live). A gate shows once. Parks (B3) and `needs_you_dupes` (B3) and card duplicates (B5) are not built.
- **(b) live state:** gate recommendations now come from `workflows.jsonl` rows that `open-items` reads at display time (`gate-park --recommend` writes `source: gate-park`, read in `ranked_recommendation`). No prose copy of a gate.
- **(c) auto-close:** answering a gate closing its cards in code (B3); a same-`item` card superseding the old one in code (B5); `decision-close` (B5). `t3_feedback` is a T3 host tool we cannot wrap; there the agent runs `decision-close <item>` by prose (kept, and named as the one prose close).
- **Where a topic key is truly needed:** only standalone cards with no gate or run behind them (feedback, spend, design calls). It is the existing `item` field, no new field. Gates key by `runId:name`; paused runs by the stalled-item key. Not needed for gates (their state is live).

## Not in this change

- **#1735** (an approve note typed on an approve-plan gate never reaches the builder): the fix is in `dot_t3/workflows/change.ts` (read the approve answer's reason into the intent-check notes and the findings file, as the blockers override does). That file is off limits for run B, so it is a separate change. Run B does not make it worse.
- **Finished leads (DESIGN.md S3):** not covered by plan v5. Needed: the quiet judge's "done" verdict becomes an open item `kind: finished`, told to the lead, raised to the Coordinator at 24 h, cleared on settle.
- **`STEWARD_WATCHDOG_GATES`:** not built (B1 onward). Stated default: on when unset; `=0` turns off gate messages, card withdrawals and chases, and tracking and display continue.

## Intent-check findings: status

| Finding | Status |
|---|---|
| B5: no rule for cards with no or empty `item` | Closed in B5 (`executable_decision-open`, `executable_decision-close`). Supersede and close act only on a non-empty `item` that matches exactly after trimming; missing and blank never match, and no list call is made. Tests: `tests/t3-workflows/test_decision_cli.py` (`Supersede`, `Close`) |
| B4: every writer of ledger owner-waits | Open (B4). Partial list, not complete. Found by grepping this tree for `ledger open`: (1) the lead hand-up on the work profile, `canonical/instructions/profile-work.md:39` (a lead records a decision with `ledger open` and stops); (2) on personal, `hooks/lead_turn_end.py:94-97` rewrites that line to a native T3 ask, so no ledger write there. Neither is gate- or card-backed. The `ledger` CLI is not in this tree, and writers on the live host or in other repos were not checked. Until the list is complete and each writer is gate- or card-backed, `ledgerOpenOwnerRefs` stays. B4 must not delete it |
| `STEWARD_WATCHDOG_GATES` default unstated | Stated above (on when unset). Not built yet: the unset-default test lands with B3 |
| B1: per-call timeout (60 s) on `open-items --json` | Closed in `1a72044f6`: `GATE_LIST_TIMEOUT_MS`; a timeout logs `gates-untracked`. Test checks the 60000 ms timeout |
| Golden digest (`tests/golden-effects/work-mac.jsonl`) | Open. `scripts/golden-effects.py merge` needs a capture from the work-Mac run (`tests/support/golden_effects.py`); no capture exists on this host, so the hand-edited digests stay until that run |
| B2 prose (`coordinator.md`, `lead.md`, `main-inbox/SKILL.md`) | Closed in fix-gaps. The re-pin is `python3 tests/vouch/rule_tiers.py rekey --yes` (two 1:1 pairs, S-LEAD-14 and P-26) plus a hand edit of the two changed `coordinator.md` units (S-COORDINATOR-16, S-COORDINATOR-19: the same rule text, new hash). `check` says every rule is labelled. The commit carries `Rekey: auto` and `Rekey: manual` |
| Rows ending in `-failed` trip watchdog failure alerts | Closed for B2 and B5: `gate-park-refused`, `gate-park-error`, `gate-park-usage`; `supersede-error`, `card-close-error`; `dup-check-error` (renamed in this stage from `dup-check-failed`). A test in `Close` checks B5's outcomes. B1 (`owner-lookup-error`) and B3 (`gate-ask-error`) must follow the same rule; neither is built |
| B3: a `returned` park branch | Open (B3). Amendment: the gate pass wakes `by` once for a `returned` park (same as a `due` park wakes `on`), then nothing until a new recommend or park. Test: a returned park is woken once, then sends nothing |
| Plan v5 outcome names ending in `-failed` (`owner-lookup-failed` B1, `gate-ask-failed` B3, `supersede-failed` and `card-close-failed` B5) | B5 part closed: its rows are `supersede-error` and `card-close-error`, checked by a test that no B5 outcome matches the watchdog's failure test. B1 and B3 part open. Amendment: use `owner-lookup-error`, `gate-ask-error`, `supersede-error`, `card-close-error`. `isWorkflowFailureOutcome` (`stewards.ts:1197`) matches only `-failed`, `publish-failed`, `refused-` and `threads-file-corrupt`, so `-error` rows do not trip alerts; a test must prove it |
| B1: per-call timeout on `open-items` | Closed in `1a72044f6` (60 s). Test: `test_gate_tracking.py` |
| B4: writer list | Open (B4). Found so far: the lead hand-up through `ledger open` (`canonical/instructions/profile-work.md:39`, `hooks/lead_turn_end.py:20-21`). Not enumerated: the `ledger ask` writers, and the live-host check (`ledger list asks --state open --json`, `ledger list workstreams --json`) has not run. `ledgerOpenOwnerRefs` stays until both are done |
| `gate-park --list` run title (neon) | Still not added (deferred). `open-items` entries carry the question (the ask title) and the key (which holds the run id); no run title field exists to print. Adding one needs a `t3 workflow show` per open gate, which fix-gaps did not add |
| Golden digest (`tests/golden-effects/work-mac.jsonl`) | B5 commit: the 75 `.chezmoiignore` digests are replaced with the sha256 of the new file (the digest is the file's bytes; the old one matches `HEAD~1`). Not a macOS capture run, so the work-Mac job still re-checks it. The `d5b9b631` hand-edit is not regenerated |
| `gate-recommend` tests migrated with a Test-edit trailer | Done: `test_gate_recommend.py` renamed to `test_gate_park.py` (commit trailer names both) |
| Measures counted into `fleet.jsonl` for each step's rows | Closed for B2 and B5 (fix-gaps): `workflow_rows_24h` on the `gate-measures` row. Open for B1, B3, B4 (not built) |
| Each PR states harness parity (Claude Code, Cursor, Pi) in one line | Closed in this stage: one line in the Measures section and in the commit message. Nothing is missing for the three |
| Golden digest for `.chezmoiignore` regenerated, not hand-edited | Unchanged in this stage: `.chezmoiignore` is not touched here, so no digest moves. The earlier hand-replaced digests stay until the work-Mac capture |

## B2 detail

- `dot_local/bin/executable_gate-park`: `gate-park <gate> --by <thread> --recommend TEXT`; `gate-park --list` prints each open gate's key, mover, question and age (no run title; see the findings table). `<gate>` is a key, or a bare name when one open gate has it (two: exit 2 `ambiguous`, candidates listed).
- Notice (`ask-owner.ts`): for an owner gate the Coordinator notice is one line. It keeps what it had (the title, links and choices, newlines flattened) and ends with `Add your recommendation: gate-park 'name' --by <you> --recommend '…' (if the name is ambiguous, take the key from gate-park --list).` The title stays because the watchdog-alert notice is the only place the Coordinator reads what an alert is about (`harness_lib.py:2232`). Agent and card gates keep the multi-line notice.
- `--by`: the Coordinator id (env `AGENT_COORDINATOR_THREAD_ID`, else `agent-ops/coordinator-thread-id`) always passes. Another thread must answer `t3 thread show <id> --messages 0 --json` and not be archived or deleted.
- Exits: 0 recorded; 2 refused (not an open gate, a decision card, ambiguous, archived thread); 1 could not check (open-items or `t3 thread show` failed); 64 usage (bad arguments, empty `--recommend` or `--by`, and parking flags, which do not exist yet).
- Rows (`workflows.jsonl`): `{id, duration_ms, utc, stage: "open-items", action, outcome, key, gate, run, ...}`, `action == outcome`, `key == gate`. Outcomes: `gate-recommended` (with `text`, `by`, `source: gate-park`), `gate-park-refused`, `gate-park-error`, `gate-park-usage`. Nothing is sent to any thread.
- `dot_local/bin/executable_gate-recommend`: a shim. It maps `--text` to `--recommend`, defaults `--by` to the Coordinator id, and returns gate-park's exit code.
- `open-items` (`executable_open-items`): `RECOMMEND_SOURCES` accepts `gate-park` and `gate-recommend`.
- `decision-open`: its refusal line now names `gate-park --recommend`. Its row is unchanged (the plan says so).
- Profiles: `.chezmoiignore` and `docs/profiles.md` list `gate-park`.
- Prose: done in fix-gaps (see the B2 prose row in the findings table).

## Measures and the way back

- Logged: `workflows.jsonl` rows above. `fleet-view --gate-measures` now reads them: the `gate-measures` row in `fleet.jsonl` has `workflow_rows_24h`, a count of each of these outcomes written in the 24 hours up to the scan (`gate-recommended`, `gate-park-refused`, `gate-park-error`, `gate-park-usage`, `dup-refused`, `dup-check-error`, `card-superseded`, `supersede-error`, `card-closed`, `card-close-none`, `card-close-error`, `card-close-usage`). A missing file counts zero; an unreadable one gives null and the row is `partial`. The text line `Gate and card rows in workflows.jsonl, last 24 h` prints the same counts.
- Measures that change course: any `dup-refused` after day 3 (`dup-refused` is written by `decision-open`, unchanged); any `gate-park-error` that is not a T3 outage.
- Way back for the fix-gaps change that adds `workflow_rows_24h` to `fleet-view`: `git revert <fix-gaps merge>`. Nothing else reads that field.
- Harness parity (fix-gaps): Claude Code, Cursor and Pi read the same CLIs and the same prose files, so nothing is missing for any of them. The same one line is in the commit message.
- Way back: `git revert <B2 merge>`. It also restores `gate-recommend` as the only tool. No watchdog restart and no switch to flip.
- Harness parity: `gate-park` is a plain CLI and the three prose files are shared, so Claude Code, Cursor and Pi read the same text. Nothing is missing for any of them.

## Principles (plan v5 numbering)

| # | Principle | Pass/Fail (this change) | Evidence |
|---|---|---|---|
| 1 | Composable components | Pass | `gate-park`, `open-items` readers and the shim are separate files |
| 2 | Kernel and adapters | Pass | `gate-park` is the one writer for recommendations; the shim is an adapter |
| 3 | Clean architecture | Partial | One row shape for gate rows; park state not built (B3) |
| 4 | YAGNI/KISS | Pass | `gate-recommend` folded into `gate-park`; no new state file |
| 5 | Written contracts | Pass | Exits and outcomes written in the file's docstring |
| 6 | Conformance suites | Pass | `tests/t3-workflows/test_gate_park.py` (24 cases), `test_open_items.py` |
| 7 | No cross-component imports | Pass | `gate-park` calls `open-items` and `t3` as commands |
| 8 | Judgment in agents, mechanism in code | Partial | Recommendation is code; the card close by prose is named and not built |
| 9 | Fix the cause | Partial | Recommendations are live rows; the parks and ledger dependency are B3 and B4 |
| 10 | Good enough for personal | N/A | Shared bar |
| 11 | Prior art | Pass | Reuses `open-items --json` and `t3 thread show` |
| 12 | Verified from outside | Partial | Tests use stub `t3`; no live probe yet |
| 13 | Resolve intent tensions | Pass | #1735, finished leads, `t3_feedback` and the notice are named above |
| 14 | Logs replay the experience | Pass | Every outcome is a row with `id` and `duration_ms` |
| 15 | Fast proof | Partial | Tests run in seconds; no live probe yet |
| 16 | Built to last | Pass | No `-failed` outcome; no step inserted before an old one; one revert |
