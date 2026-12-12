# Gate mover, run B: plan and what this change builds

Bar: cartwmic/dotfiles = shared. Approved plan: `coordinator-workspace/reliability-build/gate-mover-plan-v5.md` (Michael approved it). Umbrella: cartwmic/dotfiles#1753.

## What this change builds

**B2** (earlier stage): `gate-park`, the old `gate-recommend` as a shim, and the one-line Coordinator notice for owner gates (`askNoticeText` in `ask-owner.ts`, gets a `mover` option). Prose is NOT changed (see below).

**Gap-fix stage** (this commit): closes the B1 gaps listed in the findings table below (rows with `id` and `duration_ms`, `carded` and `open-carded`, the B1 failure-test proof, and the B1 fleet-view counts), the B5 prose line in `coordinator.md`, and the B4 writer list. Still not built: B3, B4, the replay fixture, the live probe and the golden digest. Stage text follows.

**fix-gaps stage** (earlier): `fleet-view --gate-measures` counts the B2 and B5 outcomes in `workflows.jsonl` into `fleet.jsonl` (`workflow_rows_24h`); the B2 prose is done and the rule-tier pins are re-keyed. Nothing about the watchdog changed. The live probe is not run: a scratch decision card would land in Michael's queue.

**B5** (earlier stage): `decision-open` withdraws the other open decision cards with the same `item` after a card opens, and a new `decision-close ITEM --reason R` withdraws the open cards with that item. Rules: a missing, non-string or blank `item` supersedes and closes nothing (no list call at all); matching is exact after trimming; a same-key re-run finds only its own card; a refused open (exit 3) and a failed start withdraw nothing. Outcomes: `card-superseded`, `supersede-error` (the open still exits 0), `card-closed`, `card-close-none`, `card-close-error`, `card-close-usage`. None ends in `-failed` or starts with `refused-` (the watchdog's failure test in `stewards.ts:1197`). The one older row that broke that rule, decision-open's `dup-check-failed` (from #1770, written when the duplicate check fails), is renamed `dup-check-error` in this stage. `fleet-view --gate-measures` now reports `card_item_duplicates` (open cards beyond the first on each item; blank or missing items never count; null when `open-items --json` failed). Not done in B5: the live probe. `fleet-view` does not read `workflows.jsonl`, so the B2 and B5 rows are not counted into `fleet.jsonl` yet.

B1 is built in this stage (`1a72044f6`): `trackGates` in `stalled-items.ts`, run inside `scan-recent-logs`, records gates and sends nothing. B3 and B4 have no code on this branch (not started; this stage did not have time for them). B1, B3 and B4 change `stewards.ts` and `stalled-items.ts` and need a watchdog restart and a lead warning. The B2 notice change touches `ask-owner.ts` only, is replay-safe (the step journals `notified`, `reason` and `mover`, not the text), and needs no watchdog restart.
B1 after the gap-fix stage (this commit): `carded` is set from open-items' `complete` (the first scan that sees it logs `open-carded {kind:gate, source:open-items}`). Every B1 row has an `id` (32 hex) and `duration_ms` (real time since the tracking call began; `Date.now` is not used, so a fake clock in tests does not change it). `fleet-view --gate-measures` counts the B1 outcomes that only gates write (`gate-track-miss`, `gates-untracked`, `gates-table-missing`, `gate-duplicate`, `owner-lookup-error`). Closed in the fix-gaps 5 stage: the owner of a new gate comes from `t3 workflow show <runId> --json`, then its `resolve-thread` step, then `ownerOf` (`stalled-items.ts`, `trackGates`, the same path as a paused run at `stalled-items.ts:602,638`). A failed show keeps the question's thread as the raw id; a failed lookup keeps the raw resolve id; both log `owner-lookup-error`. Test: `test_the_owner_comes_from_the_run_resolve_thread_step_not_the_question_thread`. `open-cleared` with `kind: gate` is counted in fleet view (`gates_cleared_24h`, `gates_cleared_median_age_ms`; test `test_gate_measures_counts_gates_cleared_from_open_items_in_24_hours_with_the_median_age`). Still open for B1: `open-carded` is not counted (paused runs write it too); no `watchdog-hourly` replay fixture; no live probe. B1 sends nothing, so there is no `STEWARD_WATCHDOG_GATES` switch yet (it lands with B3's sends).

**Fix-gaps 6** (30-minute builder stage, this commit): adds the `STEWARD_WATCHDOG_GATES` switch (`gateSendsOn`, optional `gatesOn` dep; nothing reads it until B3 sends exist), `needs_you_dupes` in `fleet-view --gate-measures`, and the live ledger check for B4 (findings rows below). Not built in this stage: B3, the rest of B4 (the ledger rule stays), the `gate-park --list` run title, the replay fixture, the live probe, and the golden digest. Way back: `git revert` of the fix-gaps 6 commits; `stewards.ts` changes take effect after a watchdog restart (the lead is told before any apply).

## What already exists on main (checked at 4e7b7d26d)

| Plan step | On main already | Still to build |
|---|---|---|
| B1 tracking | Built in `1a72044f6`: `trackGates`, 60 s timeout, `gates-table-missing`, `gates-untracked`, `open-cleared` (with `ageMs`), `gate-track-miss`, `owner-lookup-error`, `gate-duplicate`; the gap-fix stage adds `id`, `duration_ms`, `carded` and `open-carded`. Tests: `tests/t3-workflows/test_gate_tracking.py` | Not built: `waitingThreads` (B4), replay fixture, live probe. Owner from `t3 workflow show` is closed (fix-gaps 5) |
| B2 `gate-park`, `--recommend` | `gate-recommend` (owner gates only, `--text`, `--by`) | Done here: `gate-park --recommend`, `--list`, the shim, agent gates allowed; `open-items` reads `gate-park` rows |
| B2 one-line notice (`askNoticeText` + `mover`) | `askNoticeText` in `ask-owner.ts:280-287` | Done in this change: the mover is already looked up in the notify step; an owner, `null` or `unknown` gate gets one line, agent and card movers keep the full text, and a caller that passes no mover keeps the full text |
| B2 prose | `coordinator.md`, `lead.md`, `main-inbox/SKILL.md` name `gate-recommend` | Done in fix-gaps: they name `gate-park --recommend`; `coordinator.md` no longer hand-opens gate cards; `main-inbox/SKILL.md` says every open owner gate. The rule-tier pins (S-LEAD-14, S-COORDINATOR-16, S-COORDINATOR-19, P-26) are re-keyed. `gate-recommend` still works |
| B3 park, ask, wake | Nothing | All of B3 |
| B4 remove `pendingAsks` and the ledger check | Both on main (`stewards.ts:1157,2614`; `stewards.ts:1962-2018`) | All of B4, including the writer list for ledger owner-waits (open finding) |
| B5 supersede, `decision-close` | `decision-open` refuses a duplicate gate card (exit 3) | All of B5 |
| #1754 mover table, `open-items` list | Merged | Nothing |
| #1770 refuse a second card, forward a card's answer | Merged | Nothing |
| #1771 fleet view Needs you / Waiting / Stuck | Merged | `needs_you_dupes` built in fix-gaps 6 (the `--gate-measures` row; test in `test_fleet_view.py`). Waiting for parks (B3) |

## Michael's words, where each lands

- **(a) one clean summary:** `open-items` and fleet view's Needs you block. Done so far: #1754, #1771 (gates live). A gate shows once. Parks (B3) and `needs_you_dupes` (B3) and card duplicates (B5) are not built.
- **(b) live state:** gate recommendations now come from `workflows.jsonl` rows that `open-items` reads at display time (`gate-park --recommend` writes `source: gate-park`, read in `ranked_recommendation`). No prose copy of a gate.
- **(c) auto-close:** answering a gate closing its cards in code (B3); a same-`item` card superseding the old one in code (B5); `decision-close` (B5). `t3_feedback` is a T3 host tool we cannot wrap; there the agent runs `decision-close <item>` by prose (kept, and named as the one prose close).
- **Where a topic key is truly needed:** only standalone cards with no gate or run behind them (feedback, spend, design calls). It is the existing `item` field, no new field. Gates key by `runId:name`; paused runs by the stalled-item key. Not needed for gates (their state is live).

## Not in this change

- **#1735** (an approve note typed on an approve-plan gate never reaches the builder): the fix is in `dot_t3/workflows/change.ts` (read the approve answer's reason into the intent-check notes and the findings file, as the blockers override does). That file is off limits for run B, so it is a separate change. Run B does not make it worse.
- **Finished leads (DESIGN.md S3):** not covered by plan v5. Needed: the quiet judge's "done" verdict becomes an open item `kind: finished`, told to the lead, raised to the Coordinator at 24 h, cleared on settle.
- **`STEWARD_WATCHDOG_GATES`:** the switch is built (fix-gaps 6): on when unset or empty; exactly `0` in the process env or `watchdog.env` turns it off. No gate message reads it yet (B3).

## Intent-check findings: status (after the gap-fix stage)

One row per finding. "Closed" means code and a test in this tree, checked by the test named.

| Finding | Status |
|---|---|
| B5: no rule for cards with no or empty `item` | Closed earlier (B5). Test: `test_decision_cli.py` `Supersede.test_a_card_with_no_item_or_a_blank_one_withdraws_nothing_and_lists_nothing` (three open cards with no or blank item, then two opens: no list, no withdraw) |
| B4: every writer of ledger owner-waits; each gate- or card-backed | **Open (B4); enumerated in fix-gaps 6, none retired.** Writers in this tree: (1) `ledger open` by a work-profile lead (`dot_local/share/agent-harness/canonical/instructions/profile-work.md:39`). It is not gate- or card-backed, so the ledger rule stays for work. (2) The coordinator's refusal text that tells a lead to `ledger open` (`dot_local/share/agent-harness/hooks/lead_turn_end.py:20-21,89-97`); personal rewrites it to a native T3 ask (a card or gate), work keeps it. The `ledger` binary lives in `coordinator-workspace` (`~/.local/share/coordinator/pane-bin/ledger`), outside this repo, so its own workstream writes are not enumerated here. |
| B4: `ledger list asks --state open --json` and `ledger list workstreams --json` on the live host | **Run in fix-gaps 6.** 25 open asks (18 from `t3:mcp` threads, 1 from a `t3:thread`, 6 with other names); 258 workstream rows, open and closed, not checked for owner waits. Matching asks to gates or cards gave 0 of 25, but that is inconclusive: `open-items --json` carries no thread id for a gate or card, and B4 adds `replyThreadId`. Result: the ledger rule stays until each ask maps to a gate or card. |
| B3 and B4 themselves | **Not started** (a 30-minute stage). Each needs its own stage with its own PR |
| `STEWARD_WATCHDOG_GATES`: default on when unset, tested | **Closed for the switch** (fix-gaps 6): `gateSendsOn` in `stalled-items.ts`, passed by `stewards.ts` as `gatesOn`; on when unset or empty, off for exactly `0` in the env or `watchdog.env`. Test: `test_gate_tracking.py` `GateSendsSwitch`. The gate messages it switches off are B3. |
| B3: a `returned` park branch (wake `by` once, then nothing) | **Open (B3).** The test lands with the branch |
| B1: per-call timeout (60 s) on `open-items --json` | Closed in `1a72044f6` (`GATE_LIST_TIMEOUT_MS`). Test: `test_gate_tracking.py` `test_the_list_call_has_a_60_second_timeout` |
| B1: rows with `id` and `duration_ms`; `carded` and `open-carded` | Closed in the gap-fix stage. Tests: `test_every_tracking_row_has_an_id_a_duration_and_an_outcome_equal_to_its_action`, `test_a_complete_gate_is_carded_once_and_open_carded_is_logged_once` |
| Rows ending in `-failed` (or matching the watchdog's failure test) | Closed for B1 (`owner-lookup-error`, `gates-untracked`, `gates-table-missing`, `gate-track-miss`, `gate-duplicate`), B2 (`gate-park-*`), B5 (`supersede-error`, `card-close-error`, `dup-check-error`). Test: `test_no_tracking_row_trips_the_watchdog_failure_test` mirrors `isWorkflowFailureOutcome` (`dot_t3/workflows/stewards.ts:1211`). **Open (B3):** `gate-ask-error` and the other B3 rows, when built |
| Fleet view counts B1 rows in `workflows.jsonl` | Closed for the gate-only outcomes (gap-fix), and for `open-cleared` with `kind: gate` (count and median `ageMs`, fix-gaps 5). Open: `open-carded` (paused runs write it too) |
| B2: `gate-park --list` prints the run title | **Open.** `open-items` carries no run title, and a `t3 workflow show` per gate has not been added. The field name needs checking on the live host first |
| B2 prose: `lead.md` names `gate-park --recommend` | Closed (`dot_local/share/agent-harness/seats/lead.md:20`, commit `d51b7762f`; the old name `gate-recommend` is kept as the old name) |
| B5 prose: `coordinator.md` runs `decision-close <item>` after `t3_feedback` | Closed in the gap-fix stage: `seats/coordinator.md:23`, rule-tier label `S-COORDINATOR-22` (prose, tier 4). Live behaviour not run |
| `gate-recommend` tests migrated with a `Test-edit:` trailer | Closed: commit `0ce4bd4fe` carries the trailer (checked with `git log`) |
| B4: every writer of ledger owner-waits named, each gate- or card-backed or retired | **Open (B4).** Named in the row above. The work-profile `ledger open` is not gate- or card-backed, so it is kept. |
| Golden digest (`tests/golden-effects/work-mac.jsonl`) | **Open.** `scripts/golden-effects.py merge` needs a capture from the work-Mac run; no capture on this host. The hand-replaced digests stay until then |
| Replay fixture for pre-B1 `watchdog-hourly` journals (finished, paused at `watchdog-alert`) | **Open.** Not built |
| Live probe on a scratch run | **Open.** Not run. A scratch decision card would land in Michael's queue; the probe needs a scratch gate the test starts itself |
| Each PR states harness parity in one line | Closed: Claude Code, Cursor and Pi read the same CLIs and seat prose; nothing is missing for any of them |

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
- Fix-gaps 6 measures: `needs_you_dupes` in the `gate-measures` row of `fleet.jsonl` (course change: above 0, per plan v5). The `STEWARD_WATCHDOG_GATES` switch logs nothing yet. Way back: `git revert` of the fix-gaps 6 switch commit, or `STEWARD_WATCHDOG_GATES=0` once B3 is built.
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
