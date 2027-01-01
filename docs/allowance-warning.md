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
- Each assigned chat gets its rank from its job in Plane ([plane-order.md](plane-order.md)). Ranks by hand (`pace-check mark`) hold only while `plane-order` is off.
- Marking changes priority only. Equal ranks keep their queue order. Use `pace-check hold THREAD` to keep one chat waiting through new messages. Use `pace-check release THREAD` to lift a manual hold. If the chat has saved work, the hold clears when its hook accepts that work.
- A local plan stop saves holds before interrupting active turns. Queued turns reach the hook so it can save their messages. If the shell reports “chats not stopped”, check the connection and retry. Check `pace-check list --json` for manual holds in `held_threads` and chats caught by a stop in `stopped_threads`. `paused` lists each chat that may not go on, with every reason: `by hand`, `plan stopped` or `room`. A chat can have the reason `plan stopped` although `stopped_plans` no longer lists its plan: on a desktop linked to an agent host, the chats left after a release stay reserved, and each needs `pace-check release-next PLAN` on the desktop. A chat with the reason `room` needs no release. A desktop with agent-host following enabled also sends its stop to that host. Before saving a stop, the command checks that Main and the Coordinator are distinct, active chats. If either check fails, correct the setting named in the error before retrying. The command skips both chats and the caller. It stops background waits it can match to the plan. If it cannot check them all, it reports incomplete cleanup. Waits outside managed scopes can continue. Programs running separately outside T3 can continue. Check them separately before relying on the stop.
- Turning pacing off leaves manual holds and plan stops in force. Message wording never overrides a hold. To give urgent instructions, clear the applicable stops first and then lift the manual hold. Check `pace-check list --json`. Once the chat is absent from `held_threads`, `stopped_threads` and the chat records in `held`, send instructions in the chat. Only ordinary pacing holds on an open plan support `pace-check release THREAD --message "instructions"`.
- A plan stop keeps holding every chat in its `threads` list even if that chat later moves to another plan, until `pace-check release-next` clears that stop. Read `stopped_plans` in `pace-check list --json`. Run `pace-check release-next PLAN` for each stop that covers the chat. Include its current plan if stopped and any other stopped plan whose `threads` list includes the chat. Each command clears one stop and may start a different chat first. On an agent host that the desktop also stopped, it only clears the host's stop (see below). The highest-ranked eligible chat goes first. “No eligible chat” can mean that saved orders are waiting under a manual hold or another stop, or that a release is in progress. Check the list again. Manual holds remain until you release the named chat.
- When a plan is over pace, the lowest-ranked active chat on that plan is held before its next turn; nothing running is cut and queued messages are saved atomically in arrival order. A ticket's pass lets its assigned lead run over pace. High priority alone gives no pass. When a lead uses its pass with no lower-ranked chat active, the Coordinator gets a notice.
- On the 10-minute watchdog scan, `pace-check tick` skips manual holds and stopped plans and releases eligible chats in reverse order (highest rank first) once held at least 30 minutes and under pace, coalescing held messages with sender and `held_since` over `t3 thread send <thread> -` stdin.
- Not covered: standalone hook-less Claude runs (`agent-cases` and `cluster-builder`, ~0.5 agent-hours/day).
- If the queue is unreadable, Main and the Coordinator remain available. Other chats wait even with pacing off. The hook names the file and alerts the Coordinator once. The Coordinator can run `pace-check repair` to restore `~/.local/state/pace-check/queue.json` from the adjacent `queue.json.backup`, then `pace-check list --json` to check holds. If the backup was stale, compare the restored orders with the chat history before resuming. If both copies are damaged, keep chats held until a known good copy is available. A backup warning means the main file was saved. Do not resend that message. If a release or send fails, check the chat history and its queued messages in T3, then check the saved orders in `pace-check list --json`. A release can fail while the original orders are still saved. Do not send those orders again. Resend a new message only after confirming it is missing from all three places. If the queue is busy, wait for it to unlock before checking. Check `~/.local/state/pace-check/log.jsonl` for errors.
- One-command off switch and rollback: run `pace-check off` first (creates `~/.config/agent-harness/pace-check.off` and releases at most one highest-ranked eligible chat per unstopped plan, skipping manual holds). The watchdog continues releasing one eligible chat per plan every ten minutes while off. `pace-check on` re-enables holding without touching saved messages. To stop a plan and hold new starts on this host, run `pace-check stop <plan>`; to resume with one chat, run `pace-check release-next <plan>`.

## Stopping work on the linked agent host

Run `pace-check stop PLAN` on the desktop. Use `codex`, `claude`, `gemini` or `"antigravity/Claude and GPT"`. The `gemini` plan covers Gemini runs in Antigravity. Claude and GPT runs in Antigravity share the separate quoted plan. Check `agent_host` in `pace-check list --json`. If it says `disabled`, the stop applies locally only. Check `~/.config/agent-harness/agent-host-follow` on the desktop. The setting `agentHostSync.follow` in `.chezmoidata.toml` controls both settings updates and stop delivery. Restore it through the normal settings install and check that the file reads `on`. Otherwise the desktop saves the stop before sending its revision and plan names to the linked agent host. The host checks its identity before applying a stop. On both machines the stop blocks new turns even with pacing off and includes nested helpers using another plan. The stop follows T3's subagent parent links. A pacing exemption for a helper does not exempt it from a stop. The agent host keeps its own stops separate.

Run `pace-check list` on the desktop. If it says `agent-host: holds unconfirmed`, work may still be running there. The next tick retries the latest stop. Check the connection and the next confirmation before relying on it. An older request cannot undo a newer one.

Run `pace-check release-next PLAN` on the desktop to resume one eligible chat. The lowest rank number across the two machines wins. Unranked chats count as rank 999999. A tie goes to the desktop. Other queued chats on that plan wait for another explicit release. The host can also have its own stop on the same plan. Each stop needs its own release. Run `pace-check release-next PLAN` on the host first. That clears only the host's stop and sends nothing. Then run it on the desktop, which chooses the one chat to resume. If you released on the desktop first, that release skipped the host's chats and may already have resumed a desktop chat. To start no further chat, do nothing more: both computers keep the waiting chats. To resume one more, check what is already running, release on the host, which sends nothing, and then release on the desktop again. While the host's own stop stands, every desktop release skips the host's chats. Once it is cleared, the desktop picks the highest-ranked chat on either computer. If a turn is still queued on the host, that plan stays stopped there until the turn reaches its saving hook and the desktop retries. The `held_threads` list names manual holds. The `held` records contain saved messages. Run `pace-check release THREAD` on the computer holding the chat. If there are messages, the manual hold clears only once the hook accepts them.

If the desktop shows `release unconfirmed`, do not send the message yourself. The next tick checks the same request. A stop on a different plan can advance the stop revision while the pending release keeps its original revision. Look up the original `release-next` request by plan and thread. Finish that request before resuming a different plan or switching off following. If following is already off with a release pending, restore it to finish the request. The host records its choice before sending and returns the saved answer on a retry. If confirmation still fails, compare the same revision in these records. Look for `revision=N` in the pace log's `detail` and the matching `revision` in the transport log. Even after a lost reply, send a new message only if the original is absent from the chat history, T3's queued messages and the saved orders in `pace-check list --json`.

- On the desktop, `pace-check list --json` gives `agent_host`, `revision` and `confirmed_revision`. The last number identifies the last stop list acknowledged by the host. When both numbers are equal and `agent_host` says `confirmed`, the host has the latest stop and found no matching T3 turn still running at the moment it answered. For a stop the host checks for surviving T3 turns before acknowledging. This number cannot confirm a release choice or show what is running now. Check `release-next` and `sync-holds` in `~/.local/state/pace-check/log.jsonl` and `pace` and `choose-release` in the transport log `~/.local/state/agent-ops/agent-host-sync.jsonl`.
- On the host, check `receive-holds` and `choose-release` in `~/.local/state/pace-check/log.jsonl`. A nonempty thread on the choice names the remote winner. An empty thread on a confirmed choice leaves selection to the desktop. Check the desktop release record for its choice. To see current work, check each computer’s running chats in T3. T3 cannot account for unrelated programs or helpers without parent links. Confirm outstanding releases before reverting the software.

To find a request on the desktop, substitute the plan name below. Read the last requested revision and its later outcomes. The request names the local candidate, which can be empty. A confirmed remote choice names the actual winner.

```sh
jq -c 'select(.action == "release-next" and .plan == "codex") | [.utc,.thread,.detail,.outcome]' ~/.local/state/pace-check/log.jsonl
```

## Reviewer picker

`steward-checks/allowance-check.ts --review` (`job-pace.ts` / `job-dispatch.ts`) chooses two or three reviewer families. A family marked `sustainable: false` is refused whenever another allowed pair fits.

## Switches

```sh
# switch off turn-start pacing and release at most one eligible chat per plan
pace-check off

# switch off watchdog allowance checks and pace-check tick
echo STEWARD_WATCHDOG_ALLOWANCES=0 >> ~/.config/agent-harness/watchdog.env
```
