# T3 link renewal and the stewards on the pod

Phase 4, Slice 2.3 and Slice 3 (steps 3.1 and 3.2). The shared stewards, the link renewal and the watchdog's new alerts all run as native T3 workflows
(`dot_t3/workflows/stewards.ts`), most of them on the agent host pod. The three `steward-retro` jobs run on omarchy since 2026-12-23, because the work and its logs are there. The coordinator's `schedules check` timer is retired. This page says what runs where, how a link is
renewed, and what to watch.

## What runs where

| Schedule (`~/.config/agent-harness/schedule-approvals.yaml`) | When | Host | What it does |
|---|---|---|---|
| `steward-token-efficiency` | daily 08:00 PT | pod | weekly-limit warning from the `burn-daily` reading; when the limits hub does not answer it says the reading is missing. Off: [allowance-warning](./allowance-warning.md) took over |
| `steward-token-burn-rate` | every 30 min | pod | wakes the scout only when the burn-rate check finds a new gap. Off, as above |
| `steward-retro` | daily 17:30 (weekly retro Mondays) | omarchy | retro of recurring mistakes on this computer and on the linked ones of `look_back_computers` (below); reads `~/git/retro` |
| `steward-retro-mistakes-report` | daily 07:30 | omarchy | runs `mistakes-report` on this computer's logs, with a small table for each linked computer of `look_back_computers` (below); logs the page URL. It tells the Coordinator only what changed since the day before. No model but the helpers there |
| `steward-retro-intent-replay` | Mondays 08:00 | omarchy | check of the week's merged PRs against the approved requests they name: the newest 10 that name one |
| `steward-board-grooming` | daily 07:00 | pod | board hygiene |
| `steward-board-gaps` | every third day (fires daily 07:20) | pod | review gaps |
| `link-renew-daily` | daily 05:15 | pod | `t3-link-renew --json`: renews every link within 10 days of expiry. No model |
| `watchdog-hourly` | every 10 minutes (the name is from when it ran hourly) | omarchy and pod | scans for failures (see below) |

`steward-board-grooming` checks each issue's GitHub labels and does not list an issue labelled `parked`, or its Plane mirror, until the label is removed. The lead or Michael adds and removes the label.
Both board stewards leave out the open issues and pull requests of a repository that GitHub reports as archived, and the open Plane items that mirror them. Merged pull requests and closed items still count, from every repository.

Stewards that share a family share one T3 thread (`steward-board-grooming` family), so two turns never
run on one thread at once. Every other steward has its own.

A steward that has a model-free check runs it first (`precheck`): `burn-check.ts` from `~/.local/share/steward-checks/` (dotfiles deploys it; node runs it, read-only)
and `mistakes-report`. `steward-retro-intent-replay` picks the merged PRs and runs `review-intent` on each itself: when it can check none, no model starts and the coordinator is told. A "no" costs no model call. A check that cannot run logs `precheck-failed`, which the watchdog counts as a
failure. The one optional check (`burn-daily` on `steward-token-efficiency`) logs `precheck-unavailable`; the steward still runs, and says that the reading is missing.
The burn check reads the limits hub with the host-local file `~/.config/agent-harness/token-burn.json` (mode 0600, never in a repo: `limits_hub_url`, `limits_hub_key` as an `op://` reference, optional `burn_accounts`),
keeps its history under `~/.local/state/steward-checks/burn-rate/`, and adds one row per call to `~/.local/state/agent-ops/steward-checks.jsonl` (outcome, hub status, config source, never a key). The row's `run_id` is the
`run_id` on the steward's own rows in `workflows.jsonl`, so the two can be matched. Where the file is missing the check falls back, once, to the old coordinator config and copies it into place (marked `FALLBACK-REMOVE`).

Every steward task is read-only and tells the scout to run no `coordinator` or `ledger` command (the coordinator repository is retired).

## Which computers the look-back jobs read

One setting: `look_back_computers` in `schedule-approvals.yaml`, read when a job starts. An empty list, or none, means only the computer the job runs on. A list with a mistake in it stops the job (`config-failed`) and is reported.
A computer that is linked and not listed is never read. To add one: its id from `t3 environment list`, a short name, a folder that exists there, and a `model` when it lacks the app of this machine's scout model.

For `steward-retro` and `steward-retro-mistakes-report` T3 starts one helper on each listed computer, side by side, for at most 10 minutes (`agent.try` with `environment`, the scout model). The helper saves and runs `count_days.py` (`~/.local/share/steward-checks/`, sent in
its brief because our files are older there or absent), hands back the counts with their check code, and, for `steward-retro` only, names at most 6 mistakes that repeat. It is told not to quote; no code checks that. `look-back.ts` (`workflow_clients/`) recomputes the check code: wrong numbers are not used.
Code writes the first line of the report: which computers were read, and which were not and why. While one was not read, or a log that exists could not be read, the run is a finding, whatever the model says. A log that does not exist there is only named. The page of repeated failures proposes no removal of a check that stopped something on one of them in those 7 days, or while one was not read.

`steward-retro-intent-replay` starts no helper: GitHub has the pull requests from every computer. Its report starts with that line, the model is told to start its page with it, and its rows name this computer.

Measure: every row of these three jobs in `workflows.jsonl` has `read` and `not_read`, except when a run ends before it reads anything (switched off, not its day, or a list with a mistake). Read every missed or failed run, and every computer in `not_read`, for its reason the same day: a look costs a lead a few minutes, while a computer left unread drops its mistakes from the reports, and the owner sees that only when a known mistake comes back. Change course when a computer stays unread for a reason the repair did not reach; no count of days says more. Way back: `look_back_computers: []` reads this computer only; to move the jobs back, revert #2391 first and then #2346.

## Renewing links: `t3-link-renew`

`~/.local/bin/t3-link-renew [--check] [--force] [--link NAME] [--json]`. A link lives 30 days. For each link whose `expiresAt` is within 10 days (or unknown, or
with `--force`) it runs what the coordinator's `renew.ts` ran: `t3 pair` on the pairing side, `t3 environment link <url> --pairing-code <code> --access full-access`
on the holder side, then reads `t3 environment list --json` again. It is a success only if `expiresAt` moved later. Pairing codes are replaced by `[hidden]` in
everything it prints or logs. Old pairing sessions are never revoked.

Config, host-local and not in this repo: `~/.config/agent-harness/t3-links.json`:

```json
{"links": [
  {"environment": "<environment id>", "link_url": "<url the holder links to>",
   "holder": "pod", "host_exec": [], "holder_exec": [],
   "host_timeout_ms": 60000}
]}
```

`host_exec` is the command prefix that reaches the pairing side (`["ssh", "omarchy"]`, empty for this machine); `holder_exec` reaches the machine that holds the link.
Links are unique on (environment, holder). Each run appends rows to `~/.local/state/agent-ops/t3-link-renew.jsonl` (`link`, `outcome`, `forced`, `expires_at`).
`link-renew-daily` logs `link-renewed:<link>`, `link-not-due` or `link-renew-failed` per link in `workflows.jsonl`.

Seeding `t3-links.json` on the pod is a one-time runtime step after the merge (it holds link URLs, which are not committed). Until it exists,
`link-renew-daily` logs `link-renew-failed: config not found` and the watchdog alerts.

Not covered by the config, on purpose: the work Mac's link (the "AM" link). Pairing on the work Mac needs the owner's confirmation for that action; the watchdog still alerts on that link's expiry.

## What the watchdog now alerts on

The watchdog tells the Coordinator thread and never asks: it opens no card. Everything one scan finds is one message: the first line says what is wrong, the second what it needs, and every other line follows whole.
It names a fault on main (a merge with no record, a red main, or a main that cannot be read), each point below, a check that does not work, a source that cannot be read, and a notice nobody got. Each is told once until it clears. Other failure counts are rows in `workflows.jsonl`.
A message that was not sent goes out at the next scan, ten minutes later, after a restart too.

All of them run inside the 10-minute scan (`scanCandidates` in `watchdog-scan.ts`), count once per fault, and clear when it clears. State is in `~/.local/state/agent-ops/watchdog-alerted.json`.

- Agent memory limit (omarchy only, `AGENT-506`): reads `high <N>` from `app-t3code.slice`'s cgroup `memory.events`, logs `memoryLimitHits` and `memoryLimitStreak` on each `watchdog-scan` row, and alerts the Coordinator once when three consecutive scans exceed `1,000` (missing readings reset the baseline). It also reads `oom_kill <N>` there: each scan that finds a higher number tells the Coordinator how many of the agents' processes Linux ended at the ceiling and logs `memoryEnded`. And it says once when a memory guarantee is set but the kernel option it needs (`memory_recursiveprot`) is gone from the mount.
- Plane sync: a source (`github`, `ticktick`) whose newest real attempt in `~/.local/state/agent-ops/plane-sync.jsonl` shows `consecutive_failures >= 2` (read directly; no copy), or a log
  whose newest row is older than 6 hours. Only on a host that runs the `plane-sync` timer (its approval row, today `omarchy`).
- T3 links: any link in `t3 environment list --json` within 5 days of `expiresAt`, whatever `t3-links.json` says. It runs on every host that runs the watchdog.
- T3's record: the check of what a thread may use (`caller_limits.py`) cannot read it (`record-read-failed`).
- Missed wakes: a schedule approved and enabled on this host that shows no sign of life. A daily one is missed 40 minutes after its time when it has no `workflows.jsonl` row and T3 lists no run that
  its schedule started since then (one started by hand counts only through its row), so it is told within the hour. (With T3's list unreadable: 26 h after its last row.) An `every` one is missed 1.5 periods after its last row.
- The page of repeated failures: on the host of `steward-retro-mistakes-report`, also while its schedule is switched off, no page for more than 2 days (and three hours, for a page that is being made). A false alarm costs one message; a miss hides repeated failures for days. A day on which the page could not be made is only logged. The message has the date of the last page.
  The pages are the published runs in the report's own record (`~/.local/state/mistakes-report/runs.jsonl`), so one made by hand counts and a try-out does not. On a computer that has made none, the two days start when the watchdog first looks. The gap is told once, and again only after a page came in between. The scan row counts it as `mistakesPageStale`.

Measures and where they are logged: `workflows.jsonl` (every steward, link and watchdog row), `plane-sync.jsonl`, `t3-link-renew.jsonl`, and the bridge's `/var/lib/bridge/bridge.jsonl`.
Course-change thresholds: a plane-sync source at 2 failures in a row, any missed steward wake, any forward failure or dropped #homelab reply.

## What the retirement dropped

- `schedules-check.timer` and its service are gone (`91_retire_schedules_check_timer.sh` removes them where they are still installed). Its `coordinator schedules check` has nothing left to check: every approved schedule is a T3 workflow or a systemd timer on the approvals file, and the watchdog's missed-wake rule reads that file.
- The check that compared pinned T3 versions ran as that unit's `ExecStopPost`. It is gone: no T3 version is pinned in this repo any more (container-mode.md, "T3 version").
