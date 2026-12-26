# allowance-warning

Warnings in Main and the Coordinator before a weekly or monthly allowance that T3 shows (Claude, Codex, Antigravity, Cursor) runs out. The watchdog on omarchy reads the numbers once an hour. No model runs.

You get a message when an allowance

- would run out before its reset at its recent pace (newest same-reset reading at least 1.5 hours old within the last 6 hours, falling back to oldest at least 1 hour old right after a reset), naming both the current hourly burn rate and the allowed hourly rate (`uses X points an hour, may use Y`), or
- has less than 10% left with more than a day to go, or
- is used up.

There is at most one pace warning, one below-10% warning, and one used-up warning per allowance until its reset, so an early busy spell cannot hide a later below-10% shortage. Five-hour allowances give none. It only warns: it stops no work and uses no free reset.

## Switches

The two switches are not linked: they are on two computers. Turning the new warning off does not bring the old checks back. To go back, run both.

```sh
# on omarchy: the new warning off (=1 is on again; the last line in the file counts)
echo STEWARD_WATCHDOG_ALLOWANCES=0 >> ~/.config/agent-harness/watchdog.env

# on the agent host: the two old Claude checks, off since this warning took over, on again (the half-hourly one and the one at 08:00)
sed -i -E '/^  steward-token-(burn-rate|efficiency):/,/enabled:/s/enabled: false/enabled: true/' ~/.config/agent-harness/schedule-approvals.yaml
```

Both work at the next run, with no restart. The agent host takes the approvals file from this repo at each start, so also revert the commit that set the two rows to `false`.

## Check that it works

```sh
# one message in Main, marked TEST; use a new key each time
t3 workflow start watchdog-hourly --key allowance-test-1 --input '{"allowanceTest":true}'

# the newest pace it worked out for Claude from real readings (nothing printed: none yet)
jq -c 'select(.action=="allowances") | .utc as $utc | .allowances[]? | select((.name|startswith("Claude")) and .perDay!=null) | {$utc,name,left,perDay,runsOutAt,resetsAt}' ~/.local/state/agent-ops/workflows.jsonl | tail -n 1
```

Switch the old checks off only after both show something. A pace needs at least 1 hour of readings since the last reset (targeting ~1.5–2 hours once two hourly scans exist), so until then only the "less than 10%" and "used up" messages can come. To inspect the latest hourly burn rates and headroom on demand (`% left / hours to reset - pts/h used`), run `fleet-view --allowances`.

## How it works

- `workflow_clients/allowance-warning.ts` is the part in the watchdog: once an hour, only on omarchy, it runs the check, sends to Main and the Coordinator, and remembers what was sent (`allowances` in `watchdog-alerted.json`; a partial failure retries only the missed thread an hour later). Every ten minutes it also runs `wakeOnSlotOpen`: when a lead thread (`Seat: Lead%`) settles or a provider's weekly headroom flips from non-positive to positive on an hourly scan, it calls `~/.local/share/blood/bin/lead-next --json` (built from `blood/lead-next` by `scripts/blood.py`) and sends one deduplicated wake to the Coordinator (`STEWARD_WATCHDOG_SLOT_WAKE=0` turns only the wake off; `lead-next.jsonl` logs every picker run, and `action: "slot-open"` rows in `workflows.jsonl` log every wake, hourly check, and error, while quiet no-edge scans stay silent). A failure is a log row and never a fault of the watchdog.
- `steward-checks/allowance-check.ts` reads `t3 usage limits` and keeps the readings in `~/.local/state/steward-checks/allowances/history.jsonl` (14 days, no account names). `allowances.ts` holds the rules; the pace is the one of the old check (`burn-rate.ts`) over the newest same-reset reading at least 1.5 hours old (capped at 6 hours, falling back to oldest >= 1 hour old after a reset, tolerating sub-1-point reading dips). Each run logs `driver`, hashed `key`, `perHour`, `mayUsePerHour`, `headroomPerHour`, `basisHours`, and the 5-hour `sessionLeft`/`sessionResetsAt` into `workflows.jsonl`, and `fleet-view --allowances` prints the last reading.
- T3 refreshes its numbers only while somebody has it open. For Claude and Codex, a T3 copy older than 10 minutes asks our own account hub first, falling back to T3 (up to two hours old) if the hub does not answer. A repeated `checkedAt` under two hours stays visible with its age and is never stored again or counted as a new point for the pace; a reading older than two hours, from before its reset, or older than a reading already recorded is `not known`.
- A reset can come early, when a free one is used. The used share falls, and that starts a new period: no pace across the fall, and the next warning comes again.
- Each message ends with the mark every watchdog message has. A message that could not be sent is tried again an hour later.

## What gets worse

While omarchy is off, or T3 there is stopped, there is no warning at all.

## What to watch

`~/.local/state/agent-ops/workflows.jsonl`, rows with the action `allowances`: one an hour with every reading, its age and source, the pace, and the text of each warning. Outcomes: `ok`, `warned`, `not-sent`, `unavailable`, `off`. The sends are the rows with the action `watchdog-delivery` and the kind `allowance`.

Change course when a warning is wrong more than once in two weeks, or when an allowance runs out without one.
