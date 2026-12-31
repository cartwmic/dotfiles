# plane-order: the priority in Plane orders the agent jobs

The priority field in Plane is the only order. Urgent goes first, then High, Medium, Low, and jobs without a priority last. `lead-next` starts new jobs in this order. `pace-check` uses it to decide which chats wait when a plan is over its pace.

`plane-order run` starts every minute (`plane-order.timer`). It asks Plane when anything changed last. After a change to the board or to the work recorded on this computer, or when ten minutes have passed without one, it reads the whole board and writes `~/.local/state/pace-check/ranks.json`, the file `pace-check` reads. While it runs, nobody writes ranks by hand: the next run would replace them.

## Reading the board

To move a job up, raise its priority in Plane. The next successful board read updates the order. Allow a few minutes for the read and the next turn. Raising a priority does not start a swap yet, interrupt a turn, end a deliberate pause or grant extra room. If the job is waiting, open it and check the latest handoff for what must happen first.

Show labels on work items and filter by **Working now**. A turn, review, test or installation counts even while the lead is quiet. **May pass the pace** identifies an exception the owner approved.

- **Paused until room opens** means the job can return when the pace permits.
- **Waiting** covers a quiet lead and a recorded wait. Open the ticket to distinguish them. A wait for an answer, date or another job lasts until that condition is met.
- **Not started** means there is no lead or work record.

| Label | What the reader found |
|---|---|
| Step 1: just started | A lead or running turn |
| Step 2: building | A build brief or running test |
| Step 3: in review or going live | Review or delivery work |
| Step 4: part live | An installation record for a merged change |
| Step 5: only the last check left | Review and checks passed for every remaining line of the open requests |

The highest supported step wins. For dotfiles, installing selected files counts only for the requested merge. Other projects use an installation observation for the reviewed or merged version on a covered line.

Step 5 adds **Nearly done, keeps its place**. A failed installation, a ticket comment starting with `Missed:`, a new review or outstanding work removes the mark. A fresh check can restore it. The mark will govern automatic switches in the next change.

A turn counts for the ticket named in that chat. An untagged continuation follows the last ticket named there. Background work uses the ticket at launch. If several jobs share the chat and none was named, the board command records the ambiguity under `unlinked`. Another chat working on that ticket takes its rank while active. Only the assigned lead receives its pass.

Among equal priorities the later step goes first. Missing or conflicting steps give no advantage. If the steps also match, the picker prefers the older ticket, then the ticket key. Running chats share the same rank.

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

`plane-order off` stops board label updates and automatic ordering. The last order stays in force and `pace-check mark` gives ranks by hand again. `plane-order on` resumes both updates.

Each run writes one JSON line in `~/.local/state/plane-order/log.jsonl`, with the jobs that moved and why a run failed.

The board reader joins the running turns and workflows, active cluster jobs, held chats, reviews, merges and installation receipts. It writes only changes to progress and activity labels. A failed write leaves the priority order in force and triggers another read. Look for `cards` and `failed` in the run log and `changed` or `work_error` in `~/.local/state/agent-harness/plane-item.jsonl`. Match its `reader_run` to the order log’s `action_id`. If local work records are unavailable the last labels remain visible and priority updates continue.
