# Gate mover, run B: plan and what this change builds

Bar: cartwmic/dotfiles = shared. Approved plan: `coordinator-workspace/reliability-build/gate-mover-plan-v5.md` (Michael approved it). Umbrella: cartwmic/dotfiles#1753.

## What this change builds

**B2 only**: `gate-park`, the old `gate-recommend` as a shim, the one-line notice text is NOT done (see below), prose. Steps B1, B3, B4 and B5 are not started: the 30-minute stage could not fit five steps, and B2 is the step with no `stewards.ts`, `ask-owner.ts` or `stalled-items.ts` change, so applying it needs no watchdog restart and no lead warning.

## What already exists on main (checked at 4e7b7d26d)

| Plan step | On main already | Still to build |
|---|---|---|
| B1 tracking | Nothing (no `track-gates`, no `open-items.json` gate items) | All of B1 |
| B2 `gate-park`, `--recommend` | `gate-recommend` (owner gates only, `--text`, `--by`) | Done here: `gate-park --recommend`, `--list`, the shim, agent gates allowed; `open-items` reads `gate-park` rows |
| B2 one-line notice (`askNoticeText` + `mover`) | `askNoticeText` in `ask-owner.ts:280-287` | Not done: needs a mover lookup in `askOwner`, a TypeScript change; the notice stays as it is |
| B2 prose | `coordinator.md`, `lead.md`, `main-inbox/SKILL.md` name `gate-recommend` | Not changed. The rule-tier sidecar (`seats/rule-tiers.json`, S-LEAD-14, S-COORDINATOR-16) and P-26 (read by `test_decision.py`) hash these lines; editing them failed 37 tests. Needs a sidecar re-pin in the same change. `gate-recommend` still works |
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
| B5: no rule for cards with no or empty `item` | Open (B5). Rule: supersede and `decision-close` act only on a non-empty `item` that matches exactly; missing and empty never match. Test: two open cards with no item, a third opened, nothing withdrawn |
| B4: every writer of ledger owner-waits | Open (B4). Must name each writer and show each is gate- or card-backed, or retire it |
| `STEWARD_WATCHDOG_GATES` default unstated | Stated above; test is part of B3 |
| Rows ending in `-failed` trip watchdog failure alerts | Closed for B2: the new outcomes are `gate-park-refused`, `gate-park-error`, `gate-park-usage`. The old `gate-recommend-failed` is gone. B1, B3, B5 must avoid `-failed` too |
| B3: a `returned` park branch | Open (B3) |
| B1: per-call timeout on `open-items` | Open (B1). B2's `open-items` call has a 60 s timeout |
| `gate-recommend` tests migrated with a Test-edit trailer | Done: `test_gate_recommend.py` renamed to `test_gate_park.py` (commit trailer names both) |

## B2 detail

- `dot_local/bin/executable_gate-park`: `gate-park <gate> --by <thread> --recommend TEXT`; `gate-park --list`. `<gate>` is a key, or a bare name when one open gate has it (two: exit 2 `ambiguous`, candidates listed).
- `--by`: the Coordinator id (env `AGENT_COORDINATOR_THREAD_ID`, else `agent-ops/coordinator-thread-id`) always passes. Another thread must answer `t3 thread show <id> --messages 0 --json` and not be archived or deleted.
- Exits: 0 recorded; 2 refused (not an open gate, a decision card, ambiguous, archived thread); 1 could not check (open-items or `t3 thread show` failed); 64 usage (bad arguments, empty `--recommend` or `--by`, and parking flags, which do not exist yet).
- Rows (`workflows.jsonl`): `{id, duration_ms, utc, stage: "open-items", action, outcome, key, gate, run, ...}`, `action == outcome`, `key == gate`. Outcomes: `gate-recommended` (with `text`, `by`, `source: gate-park`), `gate-park-refused`, `gate-park-error`, `gate-park-usage`. Nothing is sent to any thread.
- `dot_local/bin/executable_gate-recommend`: a shim. It maps `--text` to `--recommend`, defaults `--by` to the Coordinator id, and returns gate-park's exit code.
- `open-items` (`executable_open-items`): `RECOMMEND_SOURCES` accepts `gate-park` and `gate-recommend`.
- `decision-open`: its refusal line now names `gate-park --recommend`. Its row is unchanged (the plan says so).
- Profiles: `.chezmoiignore` and `docs/profiles.md` list `gate-park`.
- Prose: deferred (see the B2 prose row above); no seat file changed.

## Measures and the way back

- Logged: `workflows.jsonl` rows above. Counted by `fleet-view --gate-measures` once that reads these outcomes (not wired in this change; the rows are written now).
- Measures that change course: any `dup-refused` after day 3 (`dup-refused` is written by `decision-open`, unchanged); any `gate-park-error` that is not a T3 outage.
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
