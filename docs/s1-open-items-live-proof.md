# S1 open items: live proof runbook

The lead runs this by hand after the S1 change is merged and applied. It proves, on the real `watchdog-hourly`, that a paused run reaches its lead at first sight, at the 1 h and 4 h steps, and again when its pause count rises, and that it clears.

It stops before the 12 h card. No live card reaches Michael from this runbook. Where each part is proved:

- **Outside proof on live T3, test copy, shortened clock** (the lead's record, `docs/s1-open-items-outside-proof/`): the probe pauses; first sight, the 1 h and 4 h steps, a pause rise, and the clear all reach the scratch threads. The clock is a stand-in. The record's 12 h card is a stand-in too: no `decision` run was started.
- **Logic of the card:** `tests/t3-workflows/test_watchdog_open_items.py` runs the card's scenarios with stand-in `t3` binaries. It is not a proof against real T3.
- **Not yet proved against real T3:** the 12 h card shown in `decision-answer list`, with the second and third scans leaving one card. That needs an isolated `t3 serve` run and is open.
- **The real watchdog:** the steps below, after the deploy. They stop before the 12 h card.

## Before you start

- Tell the Coordinator first. Send one short message to its thread: a live probe `s1-live-probe-*` is running, one 4 h message will arrive in its thread (the 1 h message goes to the lead thread only), and it should not act on it.
- Applying the change restarts the watchdog. `budget-steward`'s host is down about 2 minutes on a restart. Tell the lead before `dotfiles-apply`.
- You need one scratch lead thread, `<scratch-lead>`, in `personal hq`.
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

- Any `open-cleared` with `ageMs` over 43,200,000 (12 h) and `carded: false`. That is a bug in the 12 h card path. Stop and fix it before the next scan.

## The way back

Add this line to `~/.config/agent-harness/watchdog.env`: `STEWARD_WATCHDOG_OPEN=0`. The next scan stops every message and card. The list and the log keep running.
