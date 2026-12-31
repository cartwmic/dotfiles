# plane-order: the priority in Plane orders the agent jobs

The priority field in Plane is the only order. Urgent goes first, then High, Medium, Low, and jobs without a priority last. `lead-next` starts new jobs in this order. `pace-check` uses it to decide which chats wait when a plan is over its pace.

`plane-order run` starts every minute (`plane-order.timer`). It reads current activity and checks when the board last changed. After a change, or when ten minutes have passed without one, it reads priority changes and writes `~/.local/state/pace-check/ranks.json`, the file `pace-check` reads. While it runs, nobody writes ranks by hand: the next run would replace them.

- A chat with several jobs takes the highest priority among those that are not paused. When one of them moves, the chat gets one message with the new order; one that did not arrive is sent again a minute later.
- For the running order, a wait ends when its date arrives or its dependency finishes. A chat whose jobs all still have a separate wait goes last.
- A new chat keeps the place it was started with until a job on the board has it as its lead, for a day at most. A test player has no job of its own, so it keeps the priority its job had at the start. After that, and as soon as its last job is finished, a chat goes last.
- The label `May pass the pace` marks a job the owner let past the pace. The pace holds chats and not jobs, so it counts only while nothing but marked jobs stands first in the chat: with an ordinary job in front or beside it the chat waits like any other. It ends when the job is closed or paused. The Coordinator takes it off when the job is live. `lead-next --start ... --top` does the same for the first ten minutes of a new chat.
- Priority changes the order only. A running turn is never cut off.
- Only the owner changes a priority the owner set. Clearing a priority explicitly keeps the job at the lowest rank until the owner changes it. A ticket created directly in Plane with no priority sorts last, but an agent can assign it a priority. The agent command `plane-item add` defaults to Low. Agents write to Plane with an account of their own, so its history shows who changed what. When an agent changes such a priority, the next run puts the owner's back, leaves a comment on the job, and tells the chat whose call it was, if T3's calls of that minute show one. The order never uses the agent's value. It looks at every job changed since the last good check, so a change that came and went within the minute, while the program was off or while Plane was away is put back too. What was set before the agents had their account (30 December 2026, 17:48 UTC) counts for nobody.
- When the owner asks for another priority in a chat: `plane-item priority ITEM --set high --said MESSAGE`. That counts as the owner's own. A choice on the board page counts as the owner's too, also when the job had that priority already.
- When Plane cannot be read, the last order stays in force. The Coordinator is told once after 30 minutes, also when only the history of a job cannot be read. New priorities and corrections wait for a good read.

## What the board shows

Each pass updates up to 15 labels, starting with working, paused and cleared labels. The next pass reads the board again and recalculates what remains. A large change can take several passes to display.

The reader saves each completed ticket history and handoff in a private local cache. It checks the ticket version and agent accounts again on retry. It reads recent changes again during the two-minute overlap so late history entries can arrive. It publishes the order only after all required histories are available. The timer can skip activity while retaining priority reads with `PLANE_ORDER_ACTIVITY=0`.

A ticket is one job. It can have several chats. Beside its priority and any `May pass the pace` label, look for the first of these that applies.

- **Working now** means a turn, test, review or installation linked to the job is running. A quiet chat alone does not count. Work without a known job stays unmarked. The Coordinator gets one list of chats that need a link.
- **Paused** means the pace check holds the chat. Ordinary holds return in priority order when eligible and under pace. Manual holds and stopped plans need someone to release them.
- **Waiting** means the latest handoff says `Waits for:`. Open the ticket for the reason. The label stays until the note changes, even after the wait ends.
- **Not started** means Todo or Backlog with no assigned chat. Other tickets have no activity label.

The Coordinator links a lead with a `Given to: THREAD` comment. A lead records `Waits for: REASON, until ITEM` on the ticket and replaces it with a new `Given to:` note on resuming. A running turn can also name its ticket on its `Job:` line. A test without a recorded link stays unmarked. Whoever ordered a manual hold lifts it with `pace-check release THREAD`. See [turn-start pacing](allowance-warning.md#turn-start-pacing-pace-check) for stopped plans.

Raise the priority in Plane to move a job up in the order. This does not yet start it, end a hold or reserve a place. Progress steps and automatic switching come later.

If a source cannot be read, the previous view stays. A refused write can leave some labels stale until the next successful run. The local connector and timer share a lock. Plane replaces all labels at once, so a simultaneous edit in the web interface can still conflict.

Commands: `plane-order show` prints the order and when Plane was last read.

Undo: `plane-order off`. Label updates stop. The last order stays in force and `pace-check mark` gives ranks by hand again. `plane-order on` goes back.

Log: one JSON line per run in `~/.local/state/plane-order/log.jsonl`, with the jobs that moved, proposed activity changes and failures. The `activity_scan` field reads `skipped` when no scan ran, `attempted` when the scan failed and `completed` when it finished. With `completed`, an empty `activity` list means no label changes were needed. Match its action id to `reader_run` in `~/.local/state/agent-harness/plane-item.jsonl` for history counts, reused histories, actual writes, deferred labels and unmatched chats.
