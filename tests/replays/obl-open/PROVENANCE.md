# Provenance: watchdog replay driver

## What this folder holds

- `run.sh`: the replay driver. It runs on a clean kgate pod with `--ref <base or HEAD>`. Every row prints `PASS` or `FAIL <row> <reason>`. Exit 0 only when every row passes.
- `fixtures/r1-plan-failures.jsonl`: historical, sanitized. The 27 plan-failed stops in the six hours from 2026-12-12 18:51:45 to 19:51:45 UTC, with the item each run belongs to (14 items), plus one pre-window pair at 18:44:17 UTC. Run and item ids are placeholders (`run-NN`, `item-NN`). Free-text detail is dropped.
- `fixtures/d1-recorded-scans.jsonl`: historical, sanitized. Three recorded watchdog scans (2026-12-13 17:50, 18:40 and 19:40 UTC) with their verdict rows, and the change failure rows in each scan's 12-minute window. Only the keys the scan reads are kept.
- Constructed inputs: the L1, W1, L4, L8 and D1-routine rows build their inputs inside `run.sh`. They are labelled constructed, and there is no fixture file for them. The December 13 stop times are the real ones (Cursor 17:03:13 UTC, Pi 17:07:52 UTC). The items, owners and task links are constructed.

The fixtures were made by a local script that is not committed. It kept only the keys listed above, replaced ids with placeholders and dropped detail text. The PRIVACY row checks the public files for home and user paths, UUID shapes, MCP prefixes and line references, and for this run's private identifiers.

## Runtime and setup

- The T3 runtime is the pinned version in `.chezmoidata.toml` at the ref under test. The driver checks its SHA-256 before extraction and stops on a mismatch.
- The scratch home has `workflowsEnabled` set, plus a scratch-only schedule approval for `watchdog-hourly`.
- The driver starts a loopback server on a free port and waits for its readiness line before the first CLI call.
- Workflow files are staged from the ref under test with `git archive`. Two manual runs in the previous replay each captured an extra scan. The driver now verifies the staged source byte for byte, removes only the ten-minute trigger from the disposable watchdog copy and checks the result. Manual runs use the original workflow body and approval, with exactly one scan per run. This replay does not exercise the scheduled trigger. No installed workflow or schedule changes.
- Scratch threads: the driver creates a Coordinator and a Main thread through the scratch server's WebSocket, with an offline model, and checks both are empty. No model is called.
- Stubs replace every outside tool the scan calls (triage, ledger, open-items, obl, agent-check). Each stub's output is set by the driver for one tick.

## Rows

| Row | What it checks | Input |
|---|---|---|
| setup-sha256, setup-stage, setup-server, setup-workflow-registered, scratch-threads | Runtime, staging, server and a manual run | Real |
| main-drift | The Main id in `stewards.ts` equals the one in `decision.ts` | Real |
| structural-delivery | Two `sendToThread(` calls remain; the steward reply goes through `deliverNotice`; the watchdog card passes `notify: false` | Real (code shape) |
| fixtures-present | Fixture counts: 27 stops in the named hour, 28 in all, 14 items, 6 recorded scan rows | Historical |
| R1-R2 | Recorded stops seeded into the scratch log; one real scan flags 12 of 14 items | Historical |
| R3 | Two seeded items: late progress from an older run does not clear; latest-run progress does | Constructed |
| B1-card | The watchdog card notice is sent on the scratch server | Real |
| B1-main-receipt | The Main escalation is sent once and read back in the scratch Main thread by its anchor (scratch-remapped destination). Main was not empty before the send, so the empty boundary is not observed here | Real (scratch-remapped destination) |
| ledger-obl-missing | Absent obl and ledger sources read as missing, with no alert | Real |
| L1 | Pi and Cursor flagged at the December 13 stop times; the owner thread is not counted | Constructed |
| W1 | A waiver attempt is refused on each scan; the second scan sends no watchdog-alert card | Constructed |
| L5 | An item whose task logged activity 5 minutes ago is read and not flagged | Constructed |
| L4 | A named hold is quiet until its deadline, then flagged; the 24-hour cap applies; an unnamed hold is flagged | Constructed |
| L8 | A failing obl source gives a named source error and an alert card, and the tick is not quiet | Constructed |
| B1-receipts | The card notice is read back in its saved Coordinator thread | Real |
| PRIVACY | Public replay files hold no private identifiers, paths, UUID shapes, MCP prefixes or line references | Real (checked files) |
| D1 | Triage does not downgrade a liveness flag | Constructed |
| D1-routine | A routine failure alone still ends `info-logged` | Constructed |

Rows not yet built print `FAIL <row> not built`. They are listed so the gap stays visible: L2-L3, L6-L9 (open asks, open gates, running turns, blocked waits), L7 (cleared dependency), B1-send, B1-empty, B1-wrong-thread, B1-faults, B1-retry, R4-R5, R6-R9, false-alert.

## Results

Results are recorded below, one line per run: the ref, the UTC date, the driver's commit, and the totals.

- Branch, `--ref HEAD` at `63b35f065`, UTC 2026-12-14 10:25 to 10:29: TOTALS pass=24 fail=11, exit 1. L8 failed once (sourceErrors=0). `B1-main-receipt` passed. Failing: the 10 "not built" rows.
- Branch, `--ref HEAD` at `63b35f065`, rerun UTC 2026-12-14 10:29 to 10:33: TOTALS pass=25 fail=10, exit 1. L8 and L8-ledger passed. `B1-main-receipt` passed. Failing: the 10 "not built" rows (L6-L9, L7, B1-send, B1-empty, B1-wrong-thread, B1-faults, B1-retry, R4-R5, R6-R9, false-alert).
- Branch, `--ref HEAD` at `35217afd1`, UTC 2026-12-14 10:44 to 10:48: TOTALS pass=26 fail=9, exit 1. Newly passing: B1-send (constructed 138,000-character card summary, sent body at most 8,000 characters with its marker and a full-detail file), L5 and L8 and L8-ledger (rows sliced by log offset, each run waited to settle), D1-routine (reads its tick slice, no sleep). Failing: the 9 "not built" rows (L6-L9, L7, B1-empty, B1-wrong-thread, B1-faults, B1-retry, R4-R5, R6-R9, false-alert).
- Branch, `--ref HEAD` at `5b8d7fbca`, UTC 2026-12-14 10:04 to 10:07: TOTALS pass=24 fail=10, exit 1. Newly passing: L1-ledger, L2-L3 (constructed ledger rows, real field shape). Still passing: every row listed for `a08766ecb`. Failing: the 10 "not built" rows (L6-L9, L7, B1-send, B1-empty, B1-wrong-thread, B1-faults, B1-retry, R4-R5, R6-R9, false-alert).
- Branch, `--ref HEAD` at `a08766ecb`, UTC 2026-12-14 09:47 to 09:50: TOTALS pass=22 fail=11, exit 1. Passing: setup-sha256, setup-stage, setup-server, setup-workflow-registered, scratch-threads, main-drift, structural-delivery, fixtures-present, R1-R2, R3, B1-card, ledger-obl-missing, L1, W1, L4, L5, L8, L8-ledger, B1-receipts, D1, D1-routine, PRIVACY. Failing: the 11 "not built" rows (L2-L3, L6-L9, L7, B1-send, B1-empty, B1-wrong-thread, B1-faults, B1-retry, R4-R5, R6-R9, false-alert).
- Main, `--ref main`, UTC 2026-12-14 09:31 (driver at `2bf744224`): TOTALS pass=8 fail=25, exit 1. Every behaviour row fails on main.
- Earlier branch runs: `71e1b0fcd` gave pass=19 fail=12 (W1 failed on the second scan's card). `cbfd59a0e` failed B1-card, D1 and L8: the new repeat count was not returned from the scan step, so the card guard always passed. That is fixed at `b538b1e00`, which gave pass=19 fail=13 (W1 and L8 failed).

Each result is for the code head named above. The driver commit that ran it is the same head.

## Known limits

- Ledger rows (`L1-ledger`) use constructed rows with the real field names (`status`, `closed_at`, `parked_at`, `parked_why`, `unparked_at`, `pane`, `conversation`). `state` is free text and is not read. A row with no thread ref is flagged, not dropped. A parked row is quiet for 24 hours from `parked_at` only when `parked_why` is set.
- `L2-L3` checks one card at 17:40, none at 17:50, one Main escalation at +2 hours and none after, and `cleared` logged. The Main send goes through the scratch Main remap (`t3-shim`), and `B1-main-receipt` checks its read-back by anchor. Escalation is not yet per item at five or more flags.
- `t3-shim` is scratch only. It sits on `ASK_OWNER_T3_BIN` and `WATCHDOG_T3_BIN` in the scratch server's environment. It swaps the public Main id for the scratch Main thread on sends and reads, and passes every other argument to the pinned binary. Fault injection (send-fail, read-fail, read-garbage, read-truncate, pre-send-read-fail) is not built yet, so B1-send, B1-wrong-thread, B1-faults and B1-retry stay open.
- `notifyFailures` counts the not-sent `watchdog-delivery` rows in the scan window, and a failed send writes that row at once. No send-fail fault exists yet, so this is not exercised by a row.
- Still open from the approved plan: the empty-boundary confirm for Main and for the Coordinator (`B1-empty`), which needs a freshly created empty thread pair at the start of its journey; the same-receipt check of saved marker, destination and attempt; the per-source `ledger` and `obl` status fields for I1 (the scan row does not yet report each one separately); the fault rows; and the rest of the not-built list.
- L8 failed once on `63b35f065` (sourceErrors read 0) and passed on the rerun at the same head. The scratch server's own 10-minute `watchdog-hourly` schedule can write a scan in the same window; the L8 check reads only its own tick's slice, so the race is not closed.
- The L2-L3 rows do not check read-back of these notices. Read-back rows are still not built (B1).
- `R1-R2` reads the recorded stops only. The four runs that passed after a revision are not in the fixture, so the rule's silence on them is not checked.
- `D1` replays the liveness case and the routine case. The ledger rows in `L1-ledger` add a flag from the ledger source. The three recorded verdicts (rows 32959->32960, 32840->32841, 32877->32881) are not replayed yet. The fixture `d1-recorded-scans.jsonl` is not replayed through triage.
- W1 passes on `a08766ecb`. The earlier failure came from the saved repeat map, which the scan did not read back (fixed), and from a driver wait that stopped before the card was sent (fixed: a tick settles on its own watchdog-alert question).
- L8 passes on `a08766ecb`. A scheduled run in the same window can write its own scan; the L8 check reads only its own tick's slice.
- The card guard now counts only new or changed repeat flags. A standing repeat flag no longer raises a card on each scan.
- `noticeCut` is logged on the scan row. It counts notices cut before that row; the card and open-items notices are sent later and are not counted there.
- `B1-send` covers one card send with a constructed over-cap body. The send-fail, read fault, wrong-thread, retry and empty-boundary journeys are not built, so B1 is open.
- The I1 live installation check is run by the Trust lead after the approved apply. This driver does not run it.

## Rows built in this change (constructed inputs, not yet run)

Every input below is constructed and labelled as such. The historical fixtures (`r1-plan-failures.jsonl`, `d1-recorded-scans.jsonl`) are unchanged.

- `L6-L9`: canned thread states for the scratch ids (a running turn, a pending background task, a blocked wait, a pending request, a long wait with no recent events, and an idle control), and an open ask read through the scratch ledger stub. The open-gate sub-check is not built, so the row fails.
- `L7` uses the recorded wait format. Three items reference a constructed ask closed two hours earlier. One has no follow-through, one has later activity and one has a refused waiver. The fourth names an unknown ask and must raise a source error. All four have future deadlines. The earlier workstream fixture used an unsupported field.
- `R4-R5`: constructed runs, and a constructed open-items gate on the latest run of one item. Unsupported holds and split items are not built, so the row fails.
- `R6-R9`: constructed runs. The two-hour escalation runs on the scratch clock seam (`WATCHDOG_NOW`). The five-item escalation, the loud log-error checks and the off switch are not built, so the row fails.
- The corrected-destination replay presents a constructed active assistant reply on the initial one-message read. The expanded user history, send and later receipt use the real scratch thread. This checks the boundary choice without a live model.
- `B1-faults`: a refused send and a failed read, through the scratch fault file. Read-truncate, read-garbage, pre-send read, thread-state and thread-gone faults are not built, so the row fails.
- `B1-wrong-thread`, `B1-retry`, `B1-empty`: real sends and read-backs on the scratch server. A marker posted into the other scratch thread must not confirm at the saved destination. The empty boundary switches the scratch Main remap to an empty thread, after a check that no Main delivery is pending. The second-failure case of `B1-retry` is not built, so that row fails.
- `false-alert`: not built. Fails on the stated gap (no false-alert writes and no daily measure in `stewards.ts`).

Result lines for this head are added after its one journey run.

## Result of the one journey on the head above

- Branch, `--ref HEAD` at `b37f69603`, UTC 2026-12-14 11:19 to 11:29: TOTALS pass=26 fail=9, exit 1. Newly passing: L7 (historical: this run used the invented `dependency` field, now replaced; see the L7 bullet above). Lost: B1-receipts (see below). Still passing: every other row listed for `35217afd1`, unchanged in behaviour.
- Failing by design, because a sub-check is not built: L6-L9 (open gate), R4-R5 (unsupported holds, split items), R6-R9 (five-item escalation, log-error checks, off switch), B1-faults (five of seven faults), B1-retry (second-failure case), false-alert (no stewards writes or daily measure).
- Failing on a driver defect, not yet fixed: B1-receipts counts every `readback-failed` row after its seed, and the new rows that run earlier add some (count 7); B1-wrong-thread (the card notice itself carries the marker, so the Coordinator read-back confirms the real send and the probe premise does not hold); B1-empty (three Main deliveries were still pending before the switch, and the escalation's anchor was not empty).
- R6-R9 also failed one sub-check: a second Main escalation named the repeat item after the first.
- Rows that did not settle: none.
