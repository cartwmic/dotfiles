# Provenance: watchdog replay driver

## What this folder holds

- `run.sh`: the replay driver. Use `bash tests/replays/obl-open/run.sh --ref HEAD` in an isolated Linux environment. Use `--ref main` with the verified baseline available locally for the comparison. On the earlier main without Main routing, the driver runs the recorded failure, missed handoff and six triage comparisons. It reports unsupported branch-only rows as failures. HEAD runs every journey. Parallelism defaults to half the CPU allocation in `CI_PAR_JOBS` or four elsewhere. When setup succeeds, every result prints `PASS` or `FAIL <row> <reason>`. Setup errors and failed journeys return a nonzero exit code.
- `fixtures/r1-plan-failures.jsonl`: historical, sanitized. The 27 plan-failed stops in the hour from 2026-12-12 18:51:45 to 19:51:45 UTC, with the item each run belongs to (14 items), plus one pre-window pair at 18:44:17 UTC. Four recorded plan-gate passes from the same hour retain only the time, workflow, stage, outcome and an alias for each run. The gate rows had no item field. Run and item ids are placeholders (`run-NN`, `item-NN`). Free-text detail is dropped.
- `fixtures/d1-recorded-scans.jsonl`: historical, sanitized. Three recorded watchdog scans (2026-12-13 17:50, 18:40 and 19:40 UTC) with their verdict rows, and the change failure rows in each scan's 12-minute window. Only the keys the scan reads are kept.
- Constructed inputs: the L1, W1, L4 and L8 journeys construct their inputs in the replay helpers. They are labelled constructed, and there is no fixture file for them. The December 13 stop times are the real ones (Cursor 17:03:13 UTC, Pi 17:07:52 UTC). The follow-up starts at 20:38:32 UTC for Pi and 20:38:36 UTC for Cursor are recorded times. The activity rows, items, owners and task links are constructed. Both items stay open at the 20:40 scan.

The fixtures were made by a local script that is not committed. It kept only the keys listed above, replaced ids with placeholders and dropped detail text. The PRIVACY row checks the driver, helpers, fixtures and this document against the driver commit, including during the comparison with main. It scans them for home directories and account paths, UUID shapes, MCP prefixes and line references, and for this run's private identifiers.

## Runtime and setup

- The T3 runtime is the pinned version in `.chezmoidata.toml` at the ref under test. The replay caches the release archive by SHA-256. The driver downloads it only on a cache miss and verifies the archive before every extraction. A mismatch stops the run.
- The scratch home has `workflowsEnabled` set, plus a scratch-only schedule approval for `watchdog-hourly`. The manual workflow checks this approval even with the timer removed.
- Each independent journey runs in a fresh home with its own loopback server, port, recipients and state. Only dependent scans in a journey share state. The first manual scan proves registration. The pinned CLI starts runs and answers their cards. Each journey uses a temporary read-only session on that same server for workflow status and question reads, then revokes it. The driver waits for server readiness before the first CLI call and removes its home after stopping the server.
- Workflow files are staged from the ref under test with `git archive`. Two manual runs in the previous replay each captured an extra scan. The driver now verifies the staged source byte for byte, removes only the ten-minute trigger from the disposable watchdog copy and checks the result. Manual runs use the original workflow body and approval, with exactly one scan per run. This replay does not exercise the scheduled trigger. No installed workflow or schedule changes.
- Scratch threads: the driver creates a Coordinator and a Main thread through the scratch server's WebSocket, with an offline model, and checks both are empty. No model is called.
- Before each manual start the driver captures the workflow and paused-run lists from that scratch server through the same interface the CLI uses. It reads the empty environment link list once per home. The scan reads those snapshots through its file inputs. Thread delivery and read-back use the pinned CLI.
- Triage, ledger, open-items, obl and agent-check use controlled inputs. General thread, cluster and churn checks are off. The long-card scan turns on quiet handoffs. It uses 20 offline threads with real messages and 15 constructed open pull requests apiece in the disposable database. A controlled judge returns handoff for each thread. Node’s SQLite writes the constructed pull request metadata. The watchdog reads it with the SQLite command. This scan adds one constructed paused run to the empty paused list and supplies its failed step. The quiet, paused-run and card notices all go to the scratch Coordinator.

## Rows

| Row | What it checks | Input |
|---|---|---|
| setup-sha256, setup-stage, setup-server, setup-workflow-registered, scratch-threads | Runtime, staging, server and a manual run | Real |
| main-drift | The Main id in `stewards.ts` equals the one in `decision.ts` | Real |
| structural-delivery | Two `sendToThread(` calls remain; the steward reply goes through `deliverNotice`; the watchdog card passes `notify: false` | Real (code shape) |
| fixtures-present | Fixture counts: 27 stops in the named hour, 28 in all, 14 items, four distinct passes after revision, 6 recorded scan rows | Historical |
| R1-R2 | The recorded stops must flag exactly the 12 repeatedly failing items out of 14. The four recorded passes run alongside the split and hold controls | Historical |
| R3 | Two seeded items: late progress from an older run does not clear; latest-run progress does | Constructed |
| B1-card | The watchdog card notice is sent on the scratch server | Real |
| B1-main-receipt | The Main escalation is sent once and read back in the scratch Main thread by its anchor (scratch-remapped destination). An earlier scratch message anchors this read. B1-empty checks an empty thread separately | Real (scratch-remapped destination) |
| ledger-obl-missing | Absent obl and ledger sources read as missing, with no alert | Real |
| L1 | Pi and Cursor flagged at 17:40 despite owner activity, no duplicate at 17:50, both flags cleared at 20:40 after work resumed | Recorded stop and start times, constructed activity and items |
| W1 | A waiver attempt is refused on each scan; the second scan sends no watchdog-alert card | Constructed |
| L5 | An item whose task logged activity 5 minutes ago is read and not flagged | Constructed |
| L4 | A named hold is quiet until its deadline, then flagged; the 24-hour cap applies; an unnamed hold is flagged | Constructed |
| L8 | A failing obl source produces a named error and an alert card. The saved detail and card are checked on the failed command | Constructed |
| B1-receipts | The card notice is read back in its saved Coordinator thread | Real |
| PRIVACY | Public replay files hold no private identifiers, paths, UUID shapes, MCP prefixes or line references | Real (checked files) |
| D1 | Three recorded verdicts and their failures, each with and without one idle item. The scan fields stay out of triage input. The earlier two-item liveness check also runs. | Historical failures and verdicts, constructed idle items and summaries |
| D1-routine | The routine half of each recorded window still ends `info-logged` | Historical failures and verdicts |
| L1-ledger, L2-L3 | Both ledger flags retain their evidence hashes and destination. An unchanged scan stays quiet. One escalation covers both items. Changed evidence sends one notice. Activity and completion clear the flags with both rows retained | Constructed |
| L6-L9, L7 | Active work, owner waits and a closed ask with and without later progress | Constructed |
| L8-ledger | Missing, invalid and failed sources. With repeats off, a malformed gate map and an invalid ledger response must each produce a named error | Constructed |
| R4-R5, R6-R9 | Gates, holds, escalation, source failures and the repeat switch | Constructed |
| B1-send | The 20-thread quiet handoff and the 1.1 MB card summary survive in full in the saved files. The open-item callback also sends its notice. The sent notice includes the marker and path within 8,000 characters. | Constructed summary, scratch delivery |
| B1-empty, B1-wrong-thread, B1-faults, B1-retry | Empty threads, wrong destinations, failed reads and sends, and a single retry at the saved destination | Scratch delivery with controlled faults |
| false-alert | Daily measures and follow-through | Constructed |

## Current limits

- The earlier replay omitted the four recorded passes after revision. Their plan-gate events replace the four constructed controls in R4-R5. They have no item or matching failure. The replay shifts their timestamps together. It can show that these rows raised no alert, but cannot show that a pass cleared an earlier failure. R3 and R6 check progress separately with constructed item histories.
- R6-R9 checks the fifth repeat at ten minutes, while the last failure also counts as a routine candidate. The following scan checks that the escalation is not repeated once the failure leaves the routine window.
- Each historical triage run starts without earlier suppression state. The driver checks every failure in the recorded window and reports both counts. The first two windows contain three failures each and one historical candidate each. The third has four of each. The recorded severity and action are replayed. The summaries are constructed. No model runs.
- The streaming case supplies an active assistant reply on the first read. The expanded history, send and read-back use the scratch server. An absent run identifier on the fallback cannot establish a stable boundary.
- The closed wait uses an ask. It does not exercise every dependency type. The steward reply has structural coverage only. The installed schedule and live delivery require separate observation.
- A missing card marker is simulated only on multi-message reads. The second-failure control hides only the exact repeat marker on its own read. It then requires the separate card to confirm against the real thread. The retry must take its boundary from a real message on the unmodified one-message lookup.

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

## Later historical results

These observations describe the named revisions. Later revisions added the missing paths and isolated manual runs from the timer.

- Branch, `--ref HEAD` at `b37f69603`, UTC 2026-12-14 11:19 to 11:29: TOTALS pass=26 fail=9, exit 1. Newly passing: L7 (historical: this run used the invented `dependency` field, since replaced with a closed ask). Lost: B1-receipts (see below). Still passing: every other row listed for `35217afd1`, unchanged in behaviour.
- Failing by design, because a sub-check is not built: L6-L9 (open gate), R4-R5 (unsupported holds, split items), R6-R9 (five-item escalation, log-error checks, off switch), B1-faults (five of seven faults), B1-retry (second-failure case), false-alert (no stewards writes or daily measure).
- Failing on a driver defect, at that revision: B1-receipts counts every `readback-failed` row after its seed, and the new rows that run earlier add some (count 7); B1-wrong-thread (the card notice itself carries the marker, so the Coordinator read-back confirms the real send and the probe premise does not hold); B1-empty (three Main deliveries were still pending before the switch, and the escalation's anchor was not empty).
- R6-R9 also failed one sub-check: a second Main escalation named the repeat item after the first.
- Rows that did not settle: none.

- At `3c274ed0d` on 2026-12-14 the replay passed 30 groups and failed five. The failures were R6-R9, B1-faults, B1-wrong-thread, B1-retry and false-alert. The closed-ask case and Main receipt passed. Two manual runs captured an extra scan.
- At `92bc609a4` on 2026-12-14 the replay passed 34 groups. R6-R9 failed because the fifth item's second failure was five minutes old at the second scan. It still counted as a routine failure. The next revision delayed the scan. The parallel replay restores the ten-minute cadence and requires both the routine detail and the escalation.

- On 2026-12-14 the serial run at `ad98575cb` was cancelled after 20 groups passed. Cleanup was confirmed. There is no complete result for that revision.
- On 2026-12-14 the first parallel attempt at `eb8fddc41` started 127 manual runs in 41 homes. After about 15 minutes the privacy check stopped on this document and no group verdicts were reported. The two initial comparisons stopped before any baseline behaviour was observed. The first expected a different checkout branch and the second expected a Main destination in the old watchdog.
- On 2026-12-14 at `af7035d29` one project failed to register. Only five of the six triage comparisons ran. This incomplete baseline does not establish all three misses.
- On 2026-12-14 at `bf9506983`, all eight comparisons on main reproduced the expected behaviour. The branch completed in 205 seconds with 32 passes and three failures. The old SQLite library could not update the scratch metadata, blocking B1-send and L8. Hiding a repeat notice on every read also hid the boundary of a separate card, failing B1-retry.
