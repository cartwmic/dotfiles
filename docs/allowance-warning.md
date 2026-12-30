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

- Exempt from ordinary pacing: Main, the Coordinator, Homelab and `Homelab Lead:*`, scheduled jobs (`workflow:*` and scheduled task continuations), subagents (`thread:subagent:*`), one-shot `claude -p` helpers, and any answer from the owner on a card.
- Every lead gets its rank from the Coordinator (`pace-check mark <thread> --rank <N> [--top]`, or at start via `lead-next --start ITEM BRIEF_FILE --rank N [--top]`). Unranked leads pass and are listed to the Coordinator once.
- Marking changes priority only. Equal ranks favor the latest mark. Use `pace-check hold THREAD` to keep one chat waiting through new messages. Use `pace-check release THREAD --message "instructions"` to send the saved messages and the note together.
- A local plan stop saves holds before interrupting active turns. Queued turns reach the hook so it can save their messages. If the shell reports “chats not stopped”, check the connection and retry. Check `pace-check list --json` for manual holds in `held_threads` and chats caught by a stop in `stopped_threads`. Stop affects this computer only. On Linux and macOS, stop checks local processes for chat tags. “Asked to stop” means exit is unconfirmed. Check each listed process with `ps -p PID` and wait for it to exit before resuming work. A signal alone does not count as a stop.
- Turning pacing off leaves manual holds and plan stops in force. Message wording never overrides a hold. To give one chat urgent instructions while its plan stays stopped, run `pace-check release THREAD --message "instructions"`. This sends that chat its saved work and instructions in one turn. Until the receiving hook accepts the delivery, the manual hold and saved orders remain. If the send failed, repeat the named command with the same instructions. The new delivery replaces the earlier attempt. After a crash, check the hook log for `pass-release` and the chat for receipt before retrying. New messages still wait. No other chat starts. Automatic checks skip stopped plans and manually held chats, even with pacing off. This also works if the chat moved plans and its old plan still holds it.
- To resume a whole plan, run `pace-check release-next PLAN` for each applicable stop in `pace-check list --json` under `stopped_plans`. Each command clears one stop and may start a different chat first. The highest-ranked eligible chat goes first. Manual holds remain until you release the named chat.
- When a plan is over pace, the lowest-ranked active chat on that plan is held before its next turn; nothing running is cut and queued messages are saved atomically in arrival order. If only top-ranked work remains active over pace, nothing is held and the Coordinator gets one line.
- On the 10-minute watchdog scan, `pace-check tick` releases held chats in reverse order (highest rank first) once held at least 30 minutes and under pace, coalescing held messages with sender and `held_since` over `t3 thread send <thread> -` stdin.
- Not covered: standalone hook-less Claude runs (`agent-cases` and `cluster-builder`, ~0.5 agent-hours/day).
- If the queue is unreadable, Main and the Coordinator remain available. Other chats wait even with pacing off. The hook names the file and alerts the Coordinator once. The Coordinator can run `pace-check repair` to restore `~/.local/state/pace-check/queue.json` from the adjacent `queue.json.backup`, then `pace-check list --json` to check holds. If both copies are damaged, keep chats held until a known good copy is available. A backup warning means the main file was saved. Do not resend that message. Resend any message the hook reported as unsaved. Check `~/.local/state/pace-check/log.jsonl` for errors.
- One-command off switch and rollback: run `pace-check off` first (creates `~/.config/agent-harness/pace-check.off` and releases at most one highest-ranked held chat per unstopped plan instead of flushing every held chat at once; the 10-minute watchdog tick continues releasing one at a time while off). `pace-check on` re-enables holding without touching saved messages. To stop a plan and hold new starts on this host, run `pace-check stop <plan>`; to resume with one chat, run `pace-check release-next <plan>`.

## Reviewer picker

`steward-checks/allowance-check.ts --review` (`job-pace.ts` / `job-dispatch.ts`) chooses two or three reviewer families. A family marked `sustainable: false` is refused whenever another allowed pair fits.

## Switches

```sh
# switch off turn-start pacing and release at most one eligible chat per plan
pace-check off

# switch off watchdog allowance checks and pace-check tick
echo STEWARD_WATCHDOG_ALLOWANCES=0 >> ~/.config/agent-harness/watchdog.env
```
