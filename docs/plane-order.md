# plane-order: the priority in Plane orders the agent jobs

The priority field in Plane is the only order. Urgent goes first, then High, Medium, Low, and jobs without a priority last. `lead-next` starts new jobs in this order. `pace-check` uses it to decide which chats wait when a plan is over its pace.

`plane-order run` starts every minute (`plane-order.timer`). It asks Plane when anything changed last. After a change to the board or local activity, or when ten minutes have passed without one, it reads the whole board and writes `~/.local/state/pace-check/ranks.json`, the file `pace-check` reads. While it runs, nobody writes ranks by hand: the next run would replace them.

- A chat with several jobs takes the highest priority among those that are not paused. When one of them moves, the chat gets one message with the new order; one that did not arrive is sent again a minute later.
- A paused job stays paused whatever its priority. A wait whose day has come, or whose item is finished, is over. A chat whose jobs are all paused goes last.
- A new chat keeps the place it was started with until a job on the board has it as its lead, for a day at most. A second chat follows the job while its turn, test, installation or held message identifies it. It gets no pass from that link. After that, and as soon as its last job is finished, a chat goes last.
- The label `May pass the pace` marks a job the owner let past the pace. The pace holds chats and not jobs, so it counts only while nothing but marked jobs stands first in the chat: with an ordinary job in front or beside it the chat waits like any other. It ends when the job is closed or paused. The Coordinator takes it off when the job is live. `lead-next --start ... --top` does the same for the first ten minutes of a new chat.
- Priority changes the order only. A running turn is never cut off.
- Only the owner changes a priority the owner set. Agents write to Plane with an account of their own, so its history shows who changed what. When an agent changes such a priority, the next run puts the owner's back, leaves a comment on the job, and tells the chat whose call it was, if T3's calls of that minute show one. The order never uses the agent's value. It looks at every job changed since the last good check, so a change that came and went within the minute, while the program was off or while Plane was away is put back too. What was set before the agents had their account (30 December 2026, 17:48 UTC) counts for nobody.
- When the owner asks for another priority in a chat: `plane-item priority ITEM --set high --said MESSAGE`. That counts as the owner's own. A choice on the board page counts as the owner's too, also when the job had that priority already.
- When Plane cannot be read, the last order stays in force. The Coordinator is told once after 30 minutes, also when only the history of a job cannot be read. Until then nothing is lost, because the order holds.

## Reading the board

To move a job up, raise its priority on the ticket. This changes the running order within minutes. It does not yet start a quiet job or make a lower job give up its place automatically.

- **Working now** means a turn, cluster test, review, landing or installation is running. Several chats can count toward one ticket. A quiet chat alone does not count.
- **Paused until room opens** means the pace is holding work. **Waiting** means there is a separate pause. Open the ticket for its last recorded reason.
- **Next** shows the latest selection by the job picker. **Not started** marks backlog or unstarted work without a recorded start.
- **Step 1** shows a chat assignment or turn. **Step 2** shows a linked open change or running test. **Step 3** shows an active review or delivery. A job can return to an earlier step. None of these steps guarantees a place.

The reader matches each dispatch and held message to its chat and time, then reads the same turn assignments as `task-cost --turns`. It leaves unknown activity blank. The order log lists proposed labels. Match its action id to `reader_run` in `~/.local/state/agent-harness/plane-item.jsonl` for changed tickets, unmatched turns and failures.

Commands: `plane-order show` prints the order and when Plane was last read.

Undo: `plane-order off`. The last order stays in force and `pace-check mark` gives ranks by hand again. `plane-order on` goes back.

Log: one JSON line per run in `~/.local/state/plane-order/log.jsonl`, with the jobs that moved and why a run failed.
