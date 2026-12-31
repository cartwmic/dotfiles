# plane-order: the priority in Plane orders the agent jobs

The priority field in Plane is the only order. Urgent goes first, then High, Medium, Low, and jobs without a priority last. `lead-next` starts new jobs in this order. `pace-check` uses it to decide which chats wait when a plan is over its pace.

`plane-order run` starts every minute (`plane-order.timer`). It asks Plane when anything changed last. After a change to the board or to the work recorded on this computer, or when ten minutes have passed without one, it reads the whole board and writes `~/.local/state/pace-check/ranks.json`, the file `pace-check` reads. While it runs, nobody writes ranks by hand: the next run would replace them.

## Reading the board

Show labels on the work items. Filter by **Working now** to see the jobs with a running turn, review, test or installation. The pass label distinguishes exceptions to the pace. **Paused until room opens** means the job can return when the pace permits. **Waiting** means a quiet job or a recorded wait. Open the ticket for the handoff. **Not started** means there is no lead or work record.

The five steps show the most advanced evidence available on each ticket. A lead assignment starts the first step. A build brief or tests show building. A review or delivery shows the third step. A scoped installation counts only for the requested merge. Other projects show part live when a covered line cites a completed installation observation for the merged or reviewed version. The last step reads **Nearly done, keeps its place**. It requires the reviewed change to have cleared checks for every remaining line of the open requests. A failed installation, a reported miss (a ticket comment starting with `Missed:`), a new review or outstanding work removes the mark. A fresh check can restore it. A merge by itself does not prove installation. The mark will govern automatic switches in the next change.

The same state can appear on several jobs in a chat, but a turn tagged with one job counts only for that job. Background tests and installations use the ticket named in the turn that launched them. An untagged continuation follows the last ticket named in that chat. If there is no such ticket and several assignments, the reader records the ambiguity in the board command log. A second chat takes the same rank while its turn or background work runs. Only the assigned lead receives its pass. Among jobs at the same priority, the later step goes first. Missing or conflicting steps give no advantage.

## Updating the order

- A chat with several jobs takes the highest priority among those that are not paused. When one of them moves, the chat gets one message with the new order; one that did not arrive is sent again a minute later.
- A paused job stays paused whatever its priority. A wait whose day has come, or whose item is finished, is over. A chat whose jobs are all paused goes last.
- A new chat keeps the place it was started with until a job on the board has it as its lead, for a day at most. A test player has no job of its own, so it keeps the priority its job had at the start. After that, and as soon as its last job is finished, a chat goes last.
- The label `May pass the pace` marks a job the owner let past the pace. The pace holds chats and not jobs, so it counts only while nothing but marked jobs stands first in the chat: with an ordinary job in front or beside it the chat waits like any other. It ends when the job is closed or paused. The Coordinator takes it off when the job is live. `lead-next --start ... --top` does the same for the first ten minutes of a new chat.
- Priority changes the order only. A running turn is never cut off.
- Only the owner changes a priority the owner set. Agents write to Plane with an account of their own, so its history shows who changed what. When an agent changes such a priority, the next run puts the owner's back, leaves a comment on the job, and tells the chat whose call it was, if T3's calls of that minute show one. The order never uses the agent's value. It looks at every job changed since the last good check, so a change that came and went within the minute, while the program was off or while Plane was away is put back too. What was set before the agents had their account (30 December 2026, 17:48 UTC) counts for nobody.
- When the owner asks for another priority in a chat: `plane-item priority ITEM --set high --said MESSAGE`. That counts as the owner's own. A choice on the board page counts as the owner's too, also when the job had that priority already.
- When Plane cannot be read, the last order stays in force. The Coordinator is told once after 30 minutes, also when only the history of a job cannot be read. Until then nothing is lost, because the order holds.

Commands: `plane-order show` prints the order and when Plane was last read.

Undo: `plane-order off`. The last order stays in force and `pace-check mark` gives ranks by hand again. `plane-order on` goes back.

Log: one JSON line per run in `~/.local/state/plane-order/log.jsonl`, with the jobs that moved and why a run failed.


The board reader joins the running turns and workflows, active cluster jobs, held chats, reviews, merges and installation receipts. It writes only changes to progress and activity labels. A failed write leaves the priority order in force and triggers another read. Look for `cards` and `failed` in the run log and `changed` or `work_error` in the board command log. If local work records are unavailable the last labels remain visible and priority updates continue.
