# S1 open items: live proof runbook

The lead runs this by hand after the S1 change is merged and applied. It proves, on the real `watchdog-hourly`, that a paused run reaches its lead at first sight, at the 1 h and 4 h steps, and again when its pause count rises, and that it clears.

It stops before the 12 h step. From there the Coordinator is asked to decide: resume or cancel. No card opens. Where each part is proved:

- **The 12 h card, which was removed on 24 December 2026, on real T3 (isolated `t3 serve`, code `8dfc35071`):** `docs/s1-open-items-outside-proof/README.md`. The real `decision` workflow opened one card at 12 h 5 min; `decision-answer list` showed it; two more scans left it at one; the card's key, its `item` field and the item's clear all went through real T3. No live card was started.
- **Arrival at real threads, on live T3 (test copy, shortened clock):** the same record's earlier run at `f4ce897`, in commit `4e7c3e9f0`. First sight, the 1 h and 4 h steps, a pause rise and the clear reached scratch threads. That run predates the thread-title change in `4e7c3e9f`. The isolated server has no threads, so the change to thread delivery is not proved on real T3 at `8dfc35071`. The steps below prove it.
- **Logic:** `tests/t3-workflows/test_watchdog_open_items.py` runs the scenarios with stand-in `t3` binaries. It is not a proof against real T3.
- **The real watchdog:** the steps below, after the deploy. They stop before the 12 h step.

## Before you start

- Tell the Coordinator first. Send one short message to its thread: a live probe `s1-live-probe-*` is running, one 4 h message will arrive in its thread (the 1 h message goes to the lead thread only), and it should not act on it.
- Applying the change restarts the watchdog. `budget-steward`'s host is down about 2 minutes on a restart. Tell the lead before `dotfiles-apply`.
- You need one scratch lead thread, `<scratch-lead>`, in `personal hq`.
- T3 retries a paused run on its own. On the isolated server the probe was retried 5 minutes after its pause, then the gap was 20 minutes (`docs/s1-open-items-outside-proof/README.md`, finding 2). So the probe can pause again, and the lead's thread can get a "paused again" message, before step 5. Before you read step 5 as your resume, check the probe's `pauses` and `updatedAt`.
- You need one temporary copy of the probe: `~/.t3/workflows/probe_pause.ts`, from `tests/t3-workflows/probe_pause.ts`. Remove it at the end.
- Back-dating `~/.local/state/agent-ops/open-items.json` must not race a scan. Before each edit, check that `t3 workflow list --status running --json` shows no running `watchdog-hourly` and that `~/.local/state/agent-ops/open-items.lock` is absent. Read `updatedAt`. Write the edited file through a temp file and a rename, only if `updatedAt` has not changed. Trigger the next scan straight after.

## Steps

1. Start the probe: `t3 workflow start probe-pause --key s1-live-probe-$(date +%s) --json --input '{"notifyThreadId":"<scratch-lead>"}'`. Confirm `t3 workflow list --status paused --json` shows it paused. Note its run id as `<probe-run-id>`.
2. Trigger `t3 workflow start watchdog-hourly --key s1-live-scan-1 --json --input '{}'` and wait for it with `t3 workflow show <scan-run-id> --json`. Check that the first-sight message arrived in `<scratch-lead>` (`t3 thread show <scratch-lead> --messages 5 --json`), that the item is in `open-items.json`, and that `open-seen` and `open-told` rows are in `workflows.jsonl`.
3. Back-date the item's `firstSeen` by 1 h 05 min. Trigger `s1-live-scan-2`. Check that the 1 h message arrived in `<scratch-lead>` and nowhere else.
4. Back-date `firstSeen` by 4 h 05 min. Trigger `s1-live-scan-3`. Check that the 4 h message arrived in `<scratch-lead>` and in the Coordinator thread, and that the Coordinator copy carries `"item":"<item key>"`.
5. Resume the probe: `t3 workflow resume <probe-run-id>`. It pauses again with a higher pause count. Trigger `s1-live-scan-4`. Check that `<scratch-lead>` was told it paused again and that `firstSeen` did not change.
6. Cancel the probe: `t3 workflow cancel <probe-run-id>`. Trigger `s1-live-scan-5`. Check that the item is gone from `open-items.json` and that an `open-cleared` row is in `workflows.jsonl` with its `ageMs`.
7. Clean up: `rm -f ~/.t3/workflows/probe_pause.ts`, and settle `<scratch-lead>`.

## Measures to read

Every row is in `~/.local/state/agent-ops/workflows.jsonl`, with `workflow: "watchdog-hourly"` and `stage: "open-items"`.

- `open-seen`: first sight, with `ageMs` 0.
- `open-told`: `step`, `to`, `reason`, `ageMs`, `delivered`.
- `open-carded`: none expected in this run.
- `open-cleared`: `reason`, `ageMs`, `carded`.

## The number that changes course

- Any `open-cleared` with `ageMs` over 43,200,000 (12 h) and no earlier `open-told` row with `step: 12h` for its item. The Coordinator was not asked to decide. Stop and fix it before the next scan.

## The way back

Add this line to `~/.config/agent-harness/watchdog.env`: `STEWARD_WATCHDOG_OPEN=0`. The next scan stops every message. The list and the log keep running.
