# T3 link renewal, the stewards on the pod, and parking coordinatord

Phase 4, Slice 2.3 and Slice 3 (steps 3.1 and 3.2). The shared stewards, the link renewal and the watchdog's new alerts all run as native T3 workflows
(`dot_t3/workflows/stewards.ts`), most of them on the agent host pod. The three `steward-retro` jobs run on omarchy since 2026-12-23, because the work and its logs are there. The coordinator's `schedules check` timer is retired. This page says what runs where, how a link is
renewed, how to park coordinatord, and what to watch.

## What runs where

| Schedule (`~/.config/agent-harness/schedule-approvals.yaml`) | When | Host | What it does |
|---|---|---|---|
| `steward-token-efficiency` | daily 08:00 PT | pod | weekly-limit warning from the `burn-daily` reading; when the limits hub does not answer it says the reading is missing |
| `steward-token-burn-rate` | every 30 min | pod | wakes the scout only when the burn-rate check finds a new gap |
| `steward-retro` | daily 17:30 (weekly retro Mondays) | omarchy | retro of recurring mistakes on this computer and on the linked ones of `look_back_computers` (below); reads `~/git/retro` |
| `steward-retro-mistakes-report` | Mondays 07:30 | omarchy | runs `mistakes-report` on this computer's logs, with a small table for each linked computer of `look_back_computers` (below); logs the page URL. No model but the helpers there |
| `steward-retro-intent-replay` | Mondays 08:00 | omarchy | check of the week's merged PRs against the approved requests they name: the newest 10 that name one |
| `steward-board-grooming` | daily 07:00 | pod | board hygiene |
| `steward-board-gaps` | every third day (fires daily 07:20) | pod | review gaps |
| `link-renew-daily` | daily 05:15 | pod | `t3-link-renew --json`: renews every link within 10 days of expiry. No model |
| `watchdog-hourly` | every 10 minutes (the name is from when it ran hourly) | omarchy and pod | scans for failures (see below) |

`steward-board-grooming` checks each issue's GitHub labels and does not list an issue labelled `parked`, or its Plane mirror, until the label is removed. The lead or Michael adds and removes the label.

Stewards that share a family share one T3 thread (`steward-board-grooming` family), so two turns never
run on one thread at once. Every other steward has its own.

A steward that has a model-free check runs it first (`precheck`): `burn-check.ts` from `~/.local/share/steward-checks/` (dotfiles deploys it; node runs it, read-only)
and `mistakes-report`. `steward-retro-intent-replay` picks the merged PRs and runs `review-intent` on each itself: when it can check none, no model starts and the coordinator is told. A "no" costs no model call. A check that cannot run logs `precheck-failed`, which the watchdog counts as a
failure. The one optional check (`burn-daily` on `steward-token-efficiency`) logs `precheck-unavailable`; the steward still runs, and says that the reading is missing.
The burn check reads the limits hub with the host-local file `~/.config/agent-harness/token-burn.json` (mode 0600, never in a repo: `limits_hub_url`, `limits_hub_key` as an `op://` reference, optional `burn_accounts`),
keeps its history under `~/.local/state/steward-checks/burn-rate/`, and adds one row per call to `~/.local/state/agent-ops/steward-checks.jsonl` (outcome, hub status, config source, never a key). The row's `run_id` is the
`run_id` on the steward's own rows in `workflows.jsonl`, so the two can be matched. Where the file is missing the check falls back, once, to the old coordinator config and copies it into place (marked `FALLBACK-REMOVE`).

Every steward task is read-only and tells the scout to run no `coordinator` or `ledger` command (those stop working once coordinatord is parked).

## Which computers the look-back jobs read

One setting: `look_back_computers` in `schedule-approvals.yaml`, read when a job starts. An empty list, or none, means only the computer the job runs on. A list with a mistake in it stops the job (`config-failed`) and is reported.
A computer that is linked and not listed is never read. To add one: its id from `t3 environment list`, a short name, a folder that exists there, and a `model` when it lacks the app of this machine's scout model.

For `steward-retro` and `steward-retro-mistakes-report` T3 starts one helper on each listed computer, side by side, for at most 10 minutes (`agent.try` with `environment`, the scout model). The helper saves and runs `count_days.py` (`~/.local/share/steward-checks/`, sent in
its brief because our files are older there or absent), hands back the counts with their check code, and, for `steward-retro` only, names at most 6 mistakes that repeat. It is told not to quote; no code checks that. `look-back.ts` (`workflow_clients/`) recomputes the check code: wrong numbers are not used.
Code writes the first line of the report: which computers were read, and which were not and why. While one was not read, or a log that exists could not be read, the run is a finding, whatever the model says. A log that does not exist there is only named. The Monday report proposes no removal of a check that stopped something on one of them in those 7 days, or while one was not read.

`steward-retro-intent-replay` starts no helper: GitHub has the pull requests from every computer. Its report starts with that, and its rows name this computer.

Measure: every row of these three jobs in `workflows.jsonl` has `read` and `not_read`, except when a run ends before it reads anything (switched off, not its day, or a list with a mistake). Two missed or failed runs in a week, or one computer in `not_read` three days in a row, change course. Way back: `look_back_computers: []` reads this computer only; a revert moves the jobs back.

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
`link-renew-daily` logs `link-renew-failed: config not found`, the watchdog alerts, and `coordinatord-keeper disable` refuses.

Not covered by the config, on purpose: the work Mac's link (the "AM" link). Pairing on the work Mac needs the owner's confirmation for that action; the watchdog still alerts on that link's expiry.

## What the watchdog now alerts on

Each of these is one message to the Coordinator thread, headed "this looks stuck". So is a check that does not work and a source that cannot be read, each once until it works again. Other failure counts are rows in `workflows.jsonl`.
The owner gets a card for a fault on main (a merge with no record, a red main, or a main that cannot be read), and when a message about stopped work could not be sent, or was sent twice and not seen in the thread.

All three run inside the 10-minute scan (`scanCandidates` in `watchdog-scan.ts`), count once per fault, and clear when it clears. State is in `~/.local/state/agent-ops/watchdog-alerted.json`.

- Plane sync: a source (`github`, `ticktick`) whose newest real attempt in `~/.local/state/agent-ops/plane-sync.jsonl` shows `consecutive_failures >= 2` (read directly; no copy), or a log
  whose newest row is older than 6 hours. Only on a host that runs the `plane-sync` timer (its approval row, today `omarchy`).
- T3 links: any link in `t3 environment list --json` within 5 days of `expiresAt`, whatever `t3-links.json` says. It runs on every host that runs the watchdog.
- T3's record: the check of what a thread may use (`caller_limits.py`) cannot read it (`record-read-failed`).
- Missed wakes: a schedule approved and enabled on this host with no `workflows.jsonl` row for longer than its period plus slack (daily: 26 h, `every`: 1.5 periods).

Measures and where they are logged: `workflows.jsonl` (every steward, link and watchdog row), `plane-sync.jsonl`, `t3-link-renew.jsonl`, `coordinatord-keeper.jsonl`, and the bridge's `/var/lib/bridge/bridge.jsonl`.
Course-change thresholds: a plane-sync source at 2 failures in a row, any missed steward wake, any forward failure or dropped #homelab reply.

## Parking coordinatord: `coordinatord-keeper` (pod only)

`coordinatord-keeper disable --reason TEXT`, `enable`, `status [--json]`. State is on the pod's persistent volume, in `~/.local/state/coordinatord-keeper/`:

- `disabled` — the marker, what we want: JSON `{"at", "by", "reason"}`. The keeper writes and removes it.
- `parked` — the acknowledgement, what is true: written by the coordinatord container's supervisor **after the daemon has exited**, removed **before** it starts the daemon again. The keeper never writes it.

`disable` succeeds only with the marker set, `parked` present and nothing answering on `127.0.0.1:8400`; otherwise it exits 1 (`UNCONFIRMED`) and the marker stays. `enable` removes the marker, then waits for
the acknowledgement to go and the port to answer. `status` shows both files and the port.

**Ordering rule.** `disable` refuses (exit 2) until `t3-link-renew --force` has renewed every link in `t3-links.json` since that file last changed (a `renewed` row with `forced: true` per link). There is no override. Run it
once per link, check `t3-link-renew --check`, then park.

**Companion change (cartwmic-homelab-v2, not in this repo).** The coordinatord container's `deployment.yaml` must run a supervisor that follows the contract above: start the daemon only when
`$HOME/.local/state/coordinatord-keeper/disabled` is absent; when the marker appears, stop the daemon, wait for the process to exit, then write `parked`; when the marker goes, remove `parked`, then start the daemon.
The container and the t3 container must share `$HOME` (the persistent volume). The watchdog's missed-wake check and the keeper's `status` are the proof the contract holds after rollout.

Rollback for the whole slice: `coordinatord-keeper enable`; revert the PR and run `dotfiles-apply`.

## What the retirement dropped

- `schedules-check.timer` and its service are gone (`91_retire_schedules_check_timer.sh` removes them where they are still installed). Its `coordinator schedules check` has nothing left to check: every approved schedule is a T3 workflow or a systemd timer on the approvals file, and the watchdog's missed-wake rule reads that file.
- The T3 pin check (`t3_pin_check.py --notify`) ran as that unit's `ExecStopPost`. It has no scheduler now; run `t3_pin_check.py` by hand after a `t3 update`. A scheduled replacement is a follow-up.
