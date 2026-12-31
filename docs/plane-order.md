# plane-order: the priority in Plane orders the agent jobs

The priority field in Plane is the only order. Urgent goes first, then High, Medium, Low, and jobs without a priority last. `lead-next` starts new jobs in this order. `pace-check` uses it to decide which chats wait when a plan is over its pace.

`plane-order run` starts every minute (`plane-order.timer`). It checks when the board last changed. After a change, or when ten minutes have passed without one, it reads priority changes and writes `~/.local/state/pace-check/ranks.json`, the file `pace-check` reads. While it runs, nobody writes ranks by hand: the next run would replace them.

- Only the most recent `Given to:` chat receives a ticket’s priority. Earlier chats on the same ticket do not automatically follow it. A previously ranked chat that loses its last job goes last. A `Job:` line alone does not assign priority.
- A chat with several jobs takes the highest priority among those that are not paused. When one of them moves, the chat gets one message with the new order; one that did not arrive is sent again a minute later.
- For the running order, a wait ends when its date arrives or its dependency finishes. A chat whose jobs all still have a separate wait goes last.
- A new chat keeps the place it was started with until a job on the board has it as its lead, for a day at most. A test player has no job of its own, so it keeps the priority its job had at the start. After that, and as soon as its last job is finished, a chat goes last.
- The label `May pass the pace` marks a job the owner let past the pace. The pace holds chats and not jobs, so it counts only while nothing but marked jobs stands first in the chat: with an ordinary job in front or beside it the chat waits like any other. It ends when the job is closed or paused. The Coordinator takes it off when the job is live. `lead-next --start ... --top` does the same for the first ten minutes of a new chat.
- Priority changes the order only. A running turn is never cut off.
- The reader protects an owner’s choice of Urgent, High, Medium or Low. Clearing the priority ends that protection. If an agent then sets Low, Low stays. Agents must still respect the clear. The agent command `plane-item add` defaults to Low. Agents write to Plane with an account of their own, so its history shows who changed what. When an agent changes a protected priority, the next run puts the owner's back, leaves a comment on the job, and tells the chat whose call it was, if T3's calls of that minute show one. The order uses the protected value. It looks at every job changed since the last good check, so a change that came and went within the minute, while the program was off or while Plane was away is put back too. What was set before the agents had their account (30 December 2026, 17:48 UTC) counts for nobody.
- When the owner asks for another priority in a chat: `plane-item priority ITEM --set high --said MESSAGE`. The reader trusts this reference without checking its contents. Use the owner's own `t3:THREAD/MESSAGE` only after checking that the message names the ticket and priority or answers a question about both. If unclear, leave it alone and ask through the Coordinator. A choice on the board page counts as the owner's too, also when the job had that priority already.
- When Plane cannot be read, the last order stays in force. The Coordinator is told once after 30 minutes, also when only the history of a job cannot be read. The next scheduled run retries. New priorities and corrections wait for a good read.

## Activity labels are off

The scheduled reader skips activity and writes no labels. Use the latest handoff and the running chat to check work. The Coordinator assigns a lead with a `Given to: THREAD` comment. Raising priority alone does not start a job or release a hold. Whoever ordered a manual hold lifts it with `pace-check release THREAD`. See [turn-start pacing](allowance-warning.md#turn-start-pacing-pace-check) for stopped plans.

## Interrupted priority reads

The reader saves only priority events for a retry. Each private file contains a version fingerprint, event times, priority values and whether the account was the owner's or an agent's. The reader keeps comments and handoff text in memory only. When the existing handoff record is missing or outdated, it fetches the comments again.

The next read checks the ticket version and agent accounts. It fetches recent changes within the two-minute overlap again, along with any history whose last event disagreed with the ticket. If the temporary files cannot be saved, the read continues and the next retry has more work to do. The reader clears the files after a complete read.

Commands: `plane-order show` prints the order and when Plane was last read.

To stop automatic ordering, run `plane-order off`. The last order stays in force and `pace-check mark` gives ranks by hand again. Run `plane-order on` to resume.

On rollback, once the reader has stopped, remove any interrupted read with `find "${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness/plane-priority-history" -maxdepth 1 -type f -delete`.

Log: one JSON line per run in `~/.local/state/plane-order/log.jsonl`, with the jobs that moved, proposed activity changes and failures. For scheduled reads, `outcome` is `written` after publishing ranks, `unchanged` when no refresh was due and `kept` on a read error. Check `error` and `failed` for details. The `activity_scan` field reads `skipped` when no scan ran, `attempted` when the scan failed and `completed` when it finished. With `completed`, an empty `activity` list means no label changes were needed. Match its action id to `reader_run` in `~/.local/state/agent-harness/plane-item.jsonl` for history counts, reused histories, actual writes and unmatched chats.
