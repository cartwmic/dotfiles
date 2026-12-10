# S1 open items: outside proof on live T3 (test copy, shortened clock)

This is the proof the change asked for before merge. It ran `stalled-items.ts` from this branch (head `f4ce897ce6d5`) against real T3 with a real paused probe run. The live check that the deployed `watchdog-hourly` loads this code is a separate step after the deploy (see `docs/s1-open-items-live-proof.md`).

## What was real, what was a stand-in

Real:
- The branch's own `stalled-items.ts` (read from the commit with `git show`, not edited).
- The `t3` command line: `t3 workflow list --json`, `show`, `resume`, `cancel`, and `t3 thread send` to two scratch threads.
- The `probe-pause` workflow (`tests/t3-workflows/probe_pause.ts`) running on live T3, paused by its always-failing step.
- Message delivery: both scratch threads logged the messages as received.

Stand-ins:
- The clock. Each scan passed `now` = start time plus an offset (1 h 05 min, 4 h 05 min, and so on), so a 12 h ladder ran in minutes.
- State and log files: a scratch directory, not `~/.local/state/agent-ops`.
- The paused list: the real `t3 workflow list --json` output, filtered to the probe run only, so other runs were not touched.
- The decision start: no `decision` run was started and no card reached anyone. The driver recorded the start call and showed the card in a stand-in questions list.

Scratch threads (archived afterwards): lead `mcp:launch:6d3d71e42c8ee744294a9a3e9304f6087c6ad64e2b1001ba51db9ebfa5f53ec1`, Coordinator `mcp:launch:342294b58309d61ca8fbe89891e8dcb6cd0977037ebe8546471ed57035a038e4`. Probe run `1da85e9f3f06f2ccf5ab4f22da8f2d7b`.

## The six observations

1. The probe paused on live T3 (pauses 1). Scan 1 told the lead at first sight, in the same scan: run, step `always-fail`, attempts 1, the error line, and the resume and cancel commands. Rows `open-seen` (ageMs 0) and `open-told` (reason `first-sight`).
2. Clock +1 h 05 min: the 1 h reminder went to the lead only (`open-told`, step `1h`).
3. Clock +4 h 05 min: the 4 h reminder went to the lead and the Coordinator thread. The Coordinator copy carries the item key.
4. The probe was resumed and T3 showed it paused again with pauses 2. Clock +4 h 10 min: the lead was told at once ("paused again (pause 2)", attempts 2). `firstSeen` did not change.
5. Clock +12 h 05 min: exactly one card start, key `stalled-<item key>`, not urgent, with the item set and the lead as reply thread (stand-in, no real run). Row `open-carded`. Scans at +12 h 15 min and +12 h 25 min sent nothing and started no second card.
6. The probe was cancelled and T3 showed it cancelled. The next scan removed the item from `open-items.json` and logged `open-cleared` (reason `run-ended`, ageMs 45,000,000, carded true).

## Files

- `driver.mjs`: the driver. Usage: `node --experimental-strip-types driver.mjs <scratch dir> <clock offset ms> <probe run id> <lead thread> <coordinator thread>`. The scratch dir holds a copy of `stalled-items.ts` and a `base` file with the start time in ms.
- `scans.txt`: the output of all eight scans.
- `workflows.jsonl`: the log rows the scans wrote (`open-seen`, `open-told`, `open-carded`, `open-cleared`).

## Not shown here

- A real decision card. By decision, no live card is started from a proof.
- The deployed watchdog loading this code. That is checked after the deploy.
