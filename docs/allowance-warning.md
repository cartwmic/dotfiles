# allowance-warning

Messages when a weekly or monthly allowance that T3 shows (Claude, Codex, Antigravity, Cursor) is used too fast or too slowly, or runs out. The watchdog on omarchy reads the numbers with every run, every ten minutes. No model runs.

The Coordinator gets a message when the pace of an allowance

- is too fast: it would run out before its reset,
- is too slow: at least 10% would be left over at the reset, or
- is back in its range.

It says the pace, the allowed pace (what is left, spread evenly until the reset) and how many points an hour to shift. There is one message for each change, not one every ten minutes. When the reset comes while an allowance is outside its range, the Coordinator hears that it is over. Main hears nothing about the pace; the Coordinator passes on what shifting could not solve.

Main and the Coordinator both get one message until the reset when an allowance has less than 10% left with more than a day to go, and one when it is used up. Five-hour allowances give none. Warnings use no free reset. Automatic job starts use the same readings.

## A reset that comes earlier than the account shows

Write it, and the percent to keep until then, into `expected.json`; the key is `codex`, `claudeAgent` or `antigravity`. Warnings and starts count to this time after setting the stated share aside. If the date passes without a measured renewal, they return to the provider’s date and keep that share until the account renews. A measured refill after the file was saved cancels the target and reserve, even before the expected time. Rewriting the file sets a new baseline for every entry. A date outside the current week has no effect. The low balance notice keeps the account’s own date. A file that cannot be read is said on the log row (`expectedResets`).

```sh
echo '{"codex":{"resetsAt":"2026-12-27T00:00:00Z","keep":10}}' > ~/.local/state/steward-checks/allowances/expected.json
```

## Starting leads and test players

Jobs due today or overdue come first by earliest deadline, then board order decides. The picker suggests pausing the lowest-ranked running job on an account that is spending too fast and the highest paused job to bring back when there is room. The coordinator decides whether to move it. The picker changes no running chat.

Measured spending by leads, helpers and test players determines how much can run until renewal. When room opens, a paused job ahead of the first new job gets it first. Record an allowance pause with the account and its actual renewal time, for example `Waits for: renewal: model allowance, until 2027-01-01T12:00:00Z`. For a place behind another job, use `Waits for: a place, until WORK-2` with the key of the running job. A job waiting for room in Todo stays in the start queue. A started job waiting for room joins the return queue. Outside waits for a decision, delivery, observation date or dependency stay out of the queue. Once a dependency finishes, the answer arrives or the date passes, the picker checks the job again. If the picker cannot find an open lead, check the last assignment first. Resume that thread if possible. For a fresh start, confirm that no lead is active, return the item to Todo with `plane-item transition ITEM --state Todo` and check its rank. When it is first, use `lead-next --start ITEM BRIEF_FILE`. The fresh spending check chooses the account. If a particular account is required, leave the job paused. The picker shows how many board items are running, paused and finished.

The release build uses `blood/lead-next`. Install the checked picker with the matching download pins for all three platforms. After installation, verify that `lead-next --help` lists both `--start` and `--player` before using these commands.

Use direct starts where the shell cannot find the installed picker or the machine has no local allowance readings. The personal coordinator runs this on its own machine. The work profile has separate accounts and no coordinator. Run `lead-next` for the next ready item. Save its brief in a file. For a player include how to play and where to report the result. The first line can name the seat. The picker adds the selected model and board item.

```sh
lead-next --start "$item" "$brief"
lead-next --player "$item" "$brief"
```

The estimate shows usable weekly points, hours until renewal and the cost per active hour of a lead or a test player. These are alternative uses of the same allowance. Start one at a time and check again. The count also allows for the shorter session and earlier commitments. Each additional lead must have room for its reviewers. Test players do not reserve reviews. A short job can fit even if its hourly rate would be too high to sustain until renewal.

Each start reads the board before checking room. A lead still spending on a turn or assigned to another running job counts even when one job is paused. The picker discounts finished work and quiet leads whose jobs are all paused for room. It still reserves work for open jobs between turns, including waits for builds or reviews. When the latest readings are flat, it includes the preceding rise in usage. A flat reading alone does not show that spending stopped.

A confirmed lead start moves the item to In Progress and records the assigned thread. A player leaves the board alone. If the board update fails, record the assignment using the returned thread before starting more work.

Each call checks the board and both limits, records the quote before asking T3 to start and returns the thread id. The start command ranks the board again using only accounts that can afford the job. If it names another item, leave the first one waiting and use the named item’s own brief. If no account fits, the work stays on the board. An interrupted start keeps its reservation. Check the thread before retrying. The existing hook redirects top-level briefs whose first line explicitly names a lead or player, plus delegated players. Delegated helpers and shell commands stay direct. An older picker without start commands leaves direct starts available. Other delegates still spend allowance. Keep immediate requests and personal chats direct.

The scheduled check alone saves job costs. Launches consult the latest reading without charging it again. The provider reports a total. Split changes by active turn time, including other jobs in the total. Estimate each role from finished examples on that account. For the first example, use the duration of that role elsewhere at the receiving account’s measured cost per hour. If no player has run anywhere in the retained history, quote a full lead. If no complete leads remain either, use the mean active time of 91 completed leads from December 23–26, rounded to 62 minutes. Without a local price, wait. For each quiet job waiting on a build or review, project its observed share of time active until each window renews. Reserve up to the average active time of a whole job at the account’s measured price. This allows for repeated returns without treating a long wait as another full week of work. Both windows must cover background use, running work and the job. A single job can spend faster than the weekly pace. Before the next start, wait for a newer reading and enough spare pace to cover the previous job’s cost since it started. Use the estimate until the meter gives a complete, positive charge for that finished job. Then use that charge, even if it exceeds the estimate. Recalculate at each reading and clear that wait at renewal. When the meter stays flat, carry the work forward until the next increase. Google’s two pairs of windows are independent. When Google shows a full session without a reset time, budget five hours of use. A partly used session without a reset time must wait for a fresh reading. Until paired readings show the conversion, use the observed weekly points per session point from December 26 for Google Claude (47.22 / 94.45) and the earlier Gemini log (18 / 78.32). If Claude Code or Codex reports a five-hour window before a measured conversion exists, budget five hours of an evenly spent week for a full window, scaled by the share left. This estimate can delay a larger job or overstate a smaller allowance. The first paired change replaces it.

Read `job-pace` rows in `~/.local/state/agent-ops/workflows.jsonl`. Compare starts, waits, account pace, and points estimated outside the picker over the week against the prior week. The reading includes chats and helpers. Count starts by creation date. A moved job has a separate cost on each account. A gap at renewal makes the cost partial and excludes it from whole-job estimates. Avoid adding consecutive snapshots together. Correct estimates when waiting loses usable time or accepted work runs out early. To return to direct starts, run `touch ~/.local/state/steward-checks/allowances/manual`. Remove that file to resume automatic starts.

The log includes measured accounts even outside the rotation. With no saved rotation, both pickers use the current lead and reviewers and fill in missing Google plans from the installed seat defaults. This also works after undoing a seat change. Neither picker edits the table or its backup. An explicit rotation takes precedence. Neon leads always use high effort. Test players keep their configured effort.

## The range and the window

Claude and Codex give whole points, so a change of 5 points can be anything from 4 to 6. A pace is outside only when that whole span is outside the range. It is measured over the time that the allowed pace takes for some points:

| Look | Window | At 3.4 points an hour allowed | At 0.6 | Outside |
|---|---|---|---|---|
| "too fast" | 4 points, 45 minutes to 12 hours | a little over an hour | about 7 hours | above 1.4 times the allowed pace |
| "too slow" | 12 points, at most 24 hours | about 3.5 hours | about 20 hours | below 0.8 times |

A jump counts at once, whatever the windows say: 5 points or more within about half an hour, when that is above 1.4 times the allowed pace even with one point less for rounding. A week starts at nothing used seven days before its reset, so its first hours are judged too: on 26 December Claude went from 4% to 10% in the first 50 minutes of its week, and these rules tell it at the reading of minute 39. At the start of a week "too slow" needs at least the short window. It is not judged over the short window later on: there a normal pause looks slow. The pace is back only when the pace over the short window reaches the allowed pace itself; at the edge of the range whole points would send it to and fro. A return can therefore take some hours, and a shift that ends just below the allowed pace, with about 5% left over, may get none before the reset. A steep rise from a slow pace can pass through "back" before it is "too fast". Played through for a whole week, every steady pace from 0.3 to 1 point an hour on Claude gives one message at most.

What that means for Claude (played through with whole points): 3 points an hour after an even start is told after about an hour, 1 point an hour after 6, and 0.4 an hour, which leaves a third of the week, after about 7 hours at the start of a week and 15 after an even start. A pace only a little too high (0.7 an hour, empty a day early) is told days before the reset, not at once: as the allowance empties, less is allowed, and the miss grows into the edge of the range. T3's token cost would be finer, but it is per day and only for this computer.

These numbers come from a replay of the kept readings of 23 to 26 December 2026 for Claude, Codex and Antigravity. The readings were hourly; for "every 10 min" the steps between them were filled in evenly, so that row is an estimate.

| Rule | Readings | Messages | To Main | Gone within an hour |
|---|---|---|---|---|
| as above (chosen) | hourly | 21 | 0 | 0 |
| as above (chosen) | every 10 min | 29 | 0 | 3 |
| 2 points, 0.75 to 1.25 | every 10 min | 48 | 13 | 4 |
| always the last hour, 0.75 to 1.25 | every 10 min | 49 | 24 | 2 |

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

The pace for the range needs half an hour of readings since the last reset, the one for picking work an hour. To see the latest pace and headroom, run `fleet-view --allowances`.

## How it works

- `workflow_clients/allowance-warning.ts` is the part in the watchdog: with every run, only on omarchy, it runs the check, sends each message to the threads it is for, and remembers what was sent (`allowances` in `watchdog-alerted.json`; a partial failure retries only the missed thread ten minutes later). It also runs `wakeOnSlotOpen`: when a lead thread (`Seat: Lead%`) settles or a provider's weekly headroom flips from non-positive to positive on an hourly look, it calls `~/.local/share/blood/bin/lead-next --json` (built from `blood/lead-next` by `scripts/blood.py`) and sends one deduplicated wake to the Coordinator (`STEWARD_WATCHDOG_SLOT_WAKE=0` turns only the wake off; `lead-next.jsonl` logs every picker run, and `action: "slot-open"` rows in `workflows.jsonl` log every wake, hourly look, and error, while quiet no-edge scans stay silent). A failure is a log row and never a fault of the watchdog.
- `steward-checks/allowance-check.ts` reads `t3 usage limits` and keeps the readings in `~/.local/state/steward-checks/allowances/history.jsonl` (14 days, no account names). `allowances.ts` holds the rules (`rangeOf` the range). `perHour`, which `lead-next` and the stewards use to pick a model, is the shorter pace over the newest same-reset reading at least 1.5 hours old (capped at 6 hours, falling back to oldest >= 1 hour old after a reset, tolerating sub-1-point reading dips). Each run logs `range` (side, pace and window), `driver`, hashed `key`, `perHour`, `mayUsePerHour`, `headroomPerHour`, `basisHours`, and the 5-hour `sessionLeft`/`sessionResetsAt` into `workflows.jsonl`, and `fleet-view --allowances` prints the last reading.
- T3 refreshes its numbers only while somebody has it open. For Claude and Codex, a T3 copy older than 10 minutes asks our own account hub first, falling back to T3 (up to two hours old) if the hub does not answer. A repeated `checkedAt` under two hours stays visible with its age and is never stored again or counted as a new point for the pace; a reading older than two hours, from before its reset, or older than a reading already recorded is `not known`.
- A reset can come early, when a free one is used. The used share falls, and that starts a new period: no pace across the fall, and the next warning comes again.
- Each message ends with the mark every watchdog message has. A message that could not be sent is tried again ten minutes later, with the numbers of then.

## What gets worse

While omarchy is off, or T3 there is stopped, there is no warning at all.

## What to watch

`~/.local/state/agent-ops/workflows.jsonl`, rows with the action `allowances`: one every ten minutes with every reading, its age and source, the pace, and the text of each message. Outcomes: `ok`, `warned`, `not-sent`, `unavailable`, `off`. The sends are the rows with the action `watchdog-delivery` and the kind `allowance`.

```sh
# every change: from and to which side, and the minutes from the start of the window that shows it to the message, so at most that long it was outside unheard (for "in": how long it was outside; under 60 counts as a false message, unless `reset` is true). `retry` is a message sent again, with the minutes since the first try
jq -c 'select(.action=="allowances") | .utc as $utc | .paceChanges[]? | {$utc} + .' ~/.local/state/agent-ops/workflows.jsonl
# what was left at each reset
jq -c 'select(.action=="allowances") | .ended[]?' ~/.local/state/agent-ops/workflows.jsonl
```

Change course when a jump to twice the allowed pace takes more than one short window to be told, when a weekly allowance runs out without a message before it, or when it resets with enough left for a job that was waiting, without a message before it. Both are harm: a stopped week cannot be resumed, and paid allowance left at the reset is lost. A false message costs a few seconds of reading, so no share of false messages is a reason on its own; read why each was false and fix that.
