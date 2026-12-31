# plane-order: the priority in Plane orders the agent jobs

The priority field in Plane is the only order. Urgent goes first, then High, Medium, Low, and jobs without a priority last. `lead-next` starts new jobs in this order. `pace-check` uses it to decide which chats wait when a plan is over its pace.

`plane-order run` starts every minute (`plane-order.timer`). It checks when the board last changed. After a change, or when ten minutes have passed without one, it checks priority changes. Every run applies current waits and releases to the last checked priorities and saves any change to `~/.local/state/pace-check/ranks.json`, the file `pace-check` reads. While it runs, nobody writes ranks by hand: the next run would replace them.

- The latest `Given to:` assignment and running chats linked to the same ticket share its priority. For a held helper, the reader checks its own assignment and the job its parent had when it created the helper. The last observed link stays in effect during the hold unless the helper moves to another ticket. A previous lead does not keep the priority once it stops working on the ticket. A chat that loses its last job goes last.
- A chat with several jobs takes the highest priority among those that are not paused. When one of them moves, the chat gets one message with the new order; one that did not arrive is sent again a minute later.
- For the running order, a wait ends when its date arrives or its dependency finishes. A chat whose jobs all still have a separate wait goes last.
- A new chat keeps the place it was started with until a job on the board has it as its lead, for a day at most. A test player has no job of its own, so it keeps the priority its job had at the start. After that, and as soon as its last job is finished, a chat goes last.
- The label `May pass the pace` marks a job the owner let past the pace. The pace holds chats and not jobs, so it counts only while nothing but marked jobs stands first in the chat: with an ordinary job in front or beside it the chat waits like any other. It ends when the job is closed or paused. The Coordinator takes it off when the job is live. `lead-next --start ... --top` does the same for the first ten minutes of a new chat.
- Priority changes the order only. A running turn is never cut off.
- The reader protects the owner’s priority, including a deliberate clear. A blank priority when a ticket is created is not a choice. The agent command `plane-item add` defaults to Low. Agents write to Plane with an account of their own, so its history shows who changed what. When an agent changes a protected priority, the next run puts the owner's back, leaves a comment on the job, and tells the chat whose call it was, if T3's calls of that minute show one. The order uses the protected value. It looks at every job changed since the last good check, so a change that came and went within the minute, while the program was off or while Plane was away is put back too. What was set before the agents had their account (30 December 2026, 17:48 UTC) counts for nobody.
- When the owner asks for another priority in a chat: `plane-item priority ITEM --set high --said MESSAGE`. Use the owner's own `t3:THREAD/MESSAGE`. The time of the original request determines its order, so repeating it cannot undo a later choice in Plane. A correction needs a recorded owner choice. The reader checks the author and exact instruction, such as “Set WORK-1 to high”, or a yes to a question such as “Should I set WORK-1 to high?” If the wording or source cannot be verified, keep the priority and ask Main through the Coordinator. A choice on the board page counts as the owner's too, also when the job had that priority already.
- When Plane cannot be read, the last order stays in force. The Coordinator is told once after 30 minutes, also when only the history of a job cannot be read. The next scheduled run retries. New priorities and corrections wait for a good read.

## Activity on the ticket

Each run checks activity even when the board has not changed. A live chat turn, review, test or installation linked to the job shows **Working now**. A quiet chat alone does not count. The reader gives the dated assignments from open tickets to `task-cost --board-turns` so it can match chats and helpers without another board scan. For a test or installation without a uniquely assigned chat, set `PLANE_JOB` to the open ticket for that command, for example `PLANE_JOB=AGENT-123 kgate test tests/plane-page`. The reader checks the ticket against the open board. Dry runs and requests for a wake do not count as installations. Unmatched work is reported to the Coordinator for linking.

**Paused** means work is on hold. One comment explains whether it returns automatically when room opens, needs someone to release the job or plan, or needs both releases. The reader changes the comment only when the reason changes and removes it on release. Whoever ordered a manual hold lifts it with `pace-check release THREAD`. See [turn-start pacing](allowance-warning.md#turn-start-pacing-pace-check) for stopped plans.

**Waiting** points to an outstanding request or the latest wait on the ticket. An answered card, a finished dependency or a date that has arrived ends that wait. **Not started** marks unassigned work in the backlog or to-do list. Jobs entering or leaving **Working now** go first when several labels need updating. A failed label write is retried on the next read. It does not undo an order that was already saved.

## Interrupted priority reads

The reader saves only priority events for a retry. Each private file contains a version fingerprint, event times, priority values and whether the account was the owner's or an agent's. The reader keeps comments and handoff text in memory only. When the existing handoff record is missing or outdated, it fetches the comments again.

The next read checks the ticket version and agent accounts. It fetches recent changes within the two-minute overlap again, along with any history whose last event disagreed with the ticket. If the temporary files cannot be saved, the read continues and the next retry has more work to do. The reader clears the files after a complete read.

Commands: `plane-order show` prints the order and when Plane was last read.

To stop automatic ordering, run `plane-order off`. The last order stays in force and `pace-check mark` gives ranks by hand again. Run `plane-order on` to resume.

Before rolling back, run `plane-order off`. It also clears saved retry histories without contacting Plane. If cleanup fails, ordering stays off. Correct the reported problem and repeat the command.

Log: one JSON line per run in `~/.local/state/plane-order/log.jsonl`, with the jobs that moved, proposed activity changes and pause checks and failures. For scheduled reads, `outcome` is `written` after publishing ranks, `unchanged` when no refresh was due `kept` on a read error and `partial` when activity updates failed. Check `error` and `failed` for details. The `activity_scan` field reads `skipped` when no scan ran, `attempted` when the scan failed and `completed` when it finished. With `completed`, an empty `activity` list means no label changes were needed. Match its action id to `reader_run` in `~/.local/state/agent-harness/plane-item.jsonl` for history counts, reused histories, actual writes and unmatched chats.
