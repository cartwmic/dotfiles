# S1 open items: proof on an isolated T3 server (code 8dfc35071)

This record proves the 12 h card on real T3, and the clear, the lock and the parsers, at code commit `8dfc35071`. It replaces the earlier stand-in record (commit `4e7c3e9f0`). That run used a fake clock driver and a fake card start, and it ran before the last two review fixes.

The proof ran on a `t3 serve` started for this proof only: its own data directory, on 127.0.0.1:47391. Nothing reached the live T3 server (see "Live server" below).

## What was real

- `t3 serve` (0.1.16-nightly.20261208.5905) with `workflowsEnabled: true`.
- Three workflows copied into the isolated data directory: `probe_pause.ts`, `decision.ts` and `stewards.ts`, all as they are at `8dfc35071`. The shared `agent-harness` folder is a symlink to the same commit.
- `watchdog-hourly` ran as a real T3 run, one per scan, started with `t3 workflow start`. Its `process-open-items` step ran on each scan.
- Every `t3` call went through a wrapper that sets `T3CODE_HOME` to the isolated directory. `watchdog.env` turned off the thread, Kubernetes, churn and quiet checks. `schedule-approvals.yaml` approved `watchdog-hourly` only.
- Real output: the probe paused, `workflow list --status paused --json`, `workflow show`, `resume`, `cancel`, `workflow questions --kind decision --json`, `workflow start decision`, `decision-answer list`, and the errors from `thread show` and `thread send` on a missing thread.

## What was a stand-in

- **The clock.** Scans ran at real time. Before scans 2, 3 and 4, `firstSeen` in the isolated `open-items.json` was moved back 65, 245 and 725 minutes. The edit ran only with no watchdog run active and no lock, and it re-checked `updatedAt`. The live runbook does the same.
- **Threads.** The isolated server has no thread. `thread start` refuses a project with no model selection, and it refuses any provider that is not set up there. Setting one up would start a model turn, so it was not done. The lead and Coordinator were placeholder ids, `s1-fake-lead-thread` and `s1-fake-coordinator-thread`. T3 reports the lead as "no longer available", so the owner falls back to the Coordinator, and the send to the Coordinator placeholder fails with T3's own error.
  **So arrival at a real thread is not proved at this commit.** The title lookup is checked against the live Coordinator thread instead (see "Thread fields").

## The scans

| Scan | Clock | Result |
|---|---|---|
| 1 | real | `open-seen`. First sight tried the Coordinator placeholder: `open-told`, `delivery-error`, "Thread s1-fake-coordinator-thread was not found." |
| 2 | back 65 min | `open-told`, step `1h`, `delivery-error` (same reason). |
| 3 | back 245 min | `open-told`, step `4h`, `delivery-error` (same reason). |
| 4 | back 725 min | `open-carded`, `source: ladder`, `cardKey: stalled-<item key>`, `ageMs` 43,501,696. The step returned `tracked 1, carded 1`. |
| 5 | none | No message, no second card. `decision-answer list`: one card. |
| 6 | none | Same: one card, no message. |
| 7 | none, probe resumed by hand while the card was open (pauses 2) | `open-told`, `outcome: suppressed`, `reason: suppressed-card-open-pause-rise`, `delivered: false`. No message. One card. `firstSeen` unchanged. |
| 8 | none, probe cancelled | `open-cleared`, `reason: run-ended`, `ageMs` 43,583,329, `carded: true`. The items file is empty. |
| overlap | two `watchdog-hourly` starts, back to back | Both `running` at 07:57:19. One scan wrote `open-lock-busy` (`skipped-concurrent`) at 07:57:20. The lock file was gone afterwards. |

`scans.txt` has the steps of each scan and every open-items row. `workflows.jsonl` has the eight open-items rows from the isolated log.

## The card

- `workflow questions --kind decision --json` returned one card, saved as `questions-after-scan-4.json`. Its `request.data` holds `key` (`stalled-<item key>`, with the colon in the item key), `item` (the item key), `urgent: false`, and the choices `resume`, `cancel` and `other`.
- `parseDecisionCards` on that output found the item.
- The same card was started again by hand with `workflow start decision --key stalled-<item key>`. T3 returned the same run (`ac28d218…`, status `waiting`). There was still one decision run afterwards, so T3 opened no second card. `classifyDecisionStart` accepted that real output.
- `card-text.txt` has the card as `decision-answer list` shows it. It says what is stopped, since when, how long, how many times it paused, and what the ladder has told so far. This time that was zero, because the sends failed.
- The card cancelled by hand at the end. `decision-answer list` then said "Nothing is open."

## Thread fields

`t3 thread show <id> --messages 0 --json` was run on the live Coordinator thread. It was a read only. The fields the owner lookup reads are there: `thread.title` (a string), `settled`, `settledAt`, `archived`, `archivedAt`. `deletedAt` is absent when unset, and the lookup treats absent as not deleted.

Missing threads gave these real errors:

- `thread show` on a missing id: exit 1, stderr "Thread <id> is no longer available." This matches the "gone" test in `ownerOf`.
- `thread send` to a missing id: exit 1, "Thread <id> was not found." The failed send is logged with that text.

## Live server

The live `workflow list --json` returned 500 runs before the proof and 500 after. One run was new, and it was the live watchdog's own scheduled tick. No probe, decision or message from this proof reached the live server.

## Findings for the Coordinator

1. **A card stays open after its item clears.** Scan 8 cleared the item, and the card stayed open until it was cancelled by hand. The design says nothing about closing it. Whether the watchdog should withdraw the card when its item clears changes what Michael sees, so this is for the Coordinator to decide. Nothing was built for it here.
2. **T3 retries a paused run on its own.** A paused run gets `resumesAt`. Probe 2 paused at 07:58:04 with `resumesAt` 08:03:04. Nobody touched it. At 08:03:12 T3 ran it again, it failed again, and `pauses` went from 1 to 2. Its next `resumesAt` was 08:23:12, so the gap grew from 5 min to 20 min. Under the design, each rise is a "paused again" message to the owner, so a run that keeps failing sends about one message per retry until the card at 12 h. Watch: `open-told` rows with `reason: pause-count-rose` per run.
3. **Thread delivery is not proved at this commit.** The lead's post-deploy run in `docs/s1-open-items-live-proof.md` proves it.

## Files

- `README.md`: this record.
- `scans.txt`: each scan's steps, then the open-items rows.
- `workflows.jsonl`: the open-items rows from the isolated log.
- `questions-after-scan-4.json`: the real `workflow questions --kind decision --json` output with the card.
- `card-text.txt`: the `decision-answer list` output after scans 4 to 8, and after the card was cancelled.

The earlier stand-in driver (`driver.mjs`) is removed. It is in commit `4e7c3e9f0`.
