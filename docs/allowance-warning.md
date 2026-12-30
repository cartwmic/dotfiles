# allowance-warning and pace-check

## Allowance warnings

The watchdog on omarchy reads weekly and monthly allowances from T3 (with account-hub refresh for Claude and Codex copies older than 10 minutes) every ten minutes and records readings in `~/.local/state/steward-checks/allowances/history.jsonl` (14 days, hashed account keys only).

Main and the Coordinator both get one message per reset period when an allowance drops below 10% with more than a day to go, and one when it is used up. Five-hour allowances give none. Existing Coordinator pace-range warnings and ready-board slot-open wakes stay active alongside turn-start pacing.

The allowance view and warnings show the change since the oldest reading 30 to 60 minutes before the latest one in the same reset period. Claude and Codex report whole points, so zero means the meter did not move. Without a matching reading the recent pace is unknown. Job headroom still uses the job picker’s average. Warning timing and advice still follow the separate trend shown in the warning.

### Announced earlier resets

The ten-minute check reads [Reset Beacon](https://resetbeacon.com/api/history) and [Codex Resets](https://codex-resets.com) in parallel. The newest clear scheduled reset for everyone wins. A promise to reset “tomorrow” without an hour means the end of the next Pacific day. A hand entry takes priority. It reads the Pacific time from the full post, including a deadline in the next sentence. It ignores hints, unclear times, and expired posts, and keeps the last valid date in `~/.local/state/steward-checks/allowances/announced.json` through outages. Both `allowance-check` and `pace-check` read `announced.json` with a 10% reserve until a measured refill cancels it.

A manual entry takes priority. Write it, and the share to keep until then, into `~/.local/state/steward-checks/allowances/expected.json` (keys `codex`, `claudeAgent`, `antigravity`). If the date passes without a measured renewal, the reserve stays until the provider's own reset. A measured refill cancels the entry.

```sh
echo '{"codex":{"resetsAt":"2026-12-27T00:00:00Z","keep":10}}' > ~/.local/state/steward-checks/allowances/expected.json
```

## Turn-start pacing (`pace-check`)

`blood/pace-check` is the single pace check behind the three personal-profile turn-start hooks:

- Claude Code: `UserPromptSubmit` (`dot_claude/modify_settings.json.tmpl`)
- Codex: `UserPromptSubmit` (`dot_codex/modify_hooks.json.tmpl`, trusted via `run_after_90_codex_hook_trust.sh.tmpl`)
- Antigravity: `PreInvocation` at `invocationNum == 0` (`dot_gemini/config/modify_hooks.json.tmpl`)

At each turn start, `pace-check` compares the plan's short-window (2-hour) agent-hour rate against the sustainable rate `(effective_left * 0.90) / hours_to_reset` (reserving 10% for reviews, recomputed at every turn so resets and fast hours self-correct).

- Never held: Main, the Coordinator, Homelab and `Homelab Lead:*`, scheduled jobs (`workflow:*` and scheduled task continuations), subagents (`thread:subagent:*`), one-shot `claude -p` helpers, and any answer from the owner on a card.
- Every lead gets its rank from the Coordinator (`pace-check mark <thread> --rank <N> [--top]`, or at start via `lead-next --start ITEM BRIEF_FILE --rank N [--top]`). Unranked leads pass and are listed to the Coordinator once.
- When a plan is over pace, the lowest-ranked active chat on that plan is held before its next turn; nothing running is cut and queued messages are saved atomically in arrival order (failing open if the queue cannot be read or written). If only top-ranked work remains active over pace, nothing is held and the Coordinator gets one line.
- On the 10-minute watchdog scan, `pace-check tick` releases held chats in reverse order (highest rank first) once held at least 30 minutes and under pace, coalescing held messages with sender and `held_since` over `t3 thread send <thread> -` stdin.
- Not covered: standalone hook-less Claude runs (`agent-cases` and `cluster-builder`, ~0.5 agent-hours/day).
- Fail-open: any error or missing file logs a row to `~/.local/state/pace-check/log.jsonl` and lets the turn pass.
- One-command off switch and rollback: run `pace-check off` first (creates `~/.config/agent-harness/pace-check.off` and releases at most one highest-ranked held chat per unstopped plan instead of flushing every held chat at once; the 10-minute watchdog tick continues releasing one at a time while off). `pace-check on` re-enables holding without touching saved messages. To stop a plan and hold new starts on this host, run `pace-check stop <plan>`; to resume with one chat, run `pace-check release-next <plan>`.

## Stopping work on the linked agent host

An explicit stop still blocks new turns when ordinary pacing is off. The desktop saves its stopped plans under the existing queue lock. After releasing the lock, it sends only a revision number and the plan names over the settings connection. The agent host saves these separately from its own stops. A repeat of the same revision must agree exactly. An older revision cannot reinstate a released stop or cancel a newer one.

The reply names the receiving environment and repeats the saved revision and plans. Only the matching linked environment can be interrupted. If delivery or interruption fails, the stop reports partial completion. Treat work on that machine as possibly running. The existing desktop tick retries an unconfirmed snapshot, including an empty list after a release. A receipt confirms the hold only. It does not show that running jobs have ended.

Use `pace-check list --json` to see the active stops. Release a desktop stop on the desktop with `pace-check release-next PLAN`. A separate local stop on the host survives that release. For delivery failures compare the `sync-holds` entry in the desktop's `~/.local/state/pace-check/log.jsonl` with the `pace` entry in `~/.local/state/agent-ops/agent-host-sync.jsonl` and the host's `receive-holds` entry. Confirm outstanding releases before reverting the software.

## Reviewer picker

`steward-checks/allowance-check.ts --review` (`job-pace.ts` / `job-dispatch.ts`) chooses two or three reviewer families. A family marked `sustainable: false` is refused whenever another allowed pair fits.

## Switches

```sh
# switch off turn-start pacing and flush held chats
pace-check off

# switch off watchdog allowance checks and pace-check tick
echo STEWARD_WATCHDOG_ALLOWANCES=0 >> ~/.config/agent-harness/watchdog.env
```
