# How Plane sets the order of work

One ticket is one job. Each chat works on one ticket at a time. Several chats can work on it at once. Change the priority in Plane to move them together. Urgent comes first, then High, Medium, Low and finally jobs without a priority. The change takes effect at the next turn after a successful read. It never interrupts a turn. If you change your mind before the read, set the priority again in Plane. The latest owner choice wins, using the original message time for a relayed choice. Equal ranks keep queue order.

The timer runs every minute. It checks assignments even when nothing changed on the board. It checks priority history after a board change and at least every ten minutes. If Plane or a history cannot be read, the previous order stays in force. Date waits and new assignments take effect on a successful read. Before a new chat has a saved rank, ordinary pacing lets it run even over pace. Manual holds and plan stops still apply. The last-place rule for unranked chats concerns release from a queue. After 30 minutes of incomplete updates the Coordinator gets a warning.

## Which job a chat works on

The starter records the ticket and the chat it launched. For other chats, put `Job: KEY` in the opening brief. Only the first such line in the opening header counts. A child without a job of its own inherits its parent's job at creation. Moving the parent later leaves the child where it was.

To move a chat, the assigning lead or Coordinator sends it a message with `Job: KEY` on the first line. Use the actual ticket key. Send `Job: none` to clear it. A mention, a program's footer or a wake leaves the assignment alone. A chat with no open ticket shows as **no job** in `plane-order show`, goes last and has no pass. The Coordinator gets a list of chats to assign.

Use `Given to: THREAD` on the ticket to name its lead. This note alone cannot move a chat. Send the handover before starting work on another ticket. The owner can let that job go over pace with the label `May pass the pace`. Only the chat assigned to that ticket and named as its lead gets the pass. If the two records disagree during handover, nobody gets that ticket's pass on the next read.

Helpers, reviewers and test players in separate top-level chats share the priority and use ordinary room. They can run together or be held separately. Native subagents are exempt from ordinary pacing and do not receive the ticket's pass. For a test player, follow the launch conditions in the lead guide.

A separate wait suspends the pass and puts the job last. Record `Waits for: REASON, until ITEM` on the ticket. A date or dependency wait ends when the date arrives or the dependency finishes. For an overnight result, name the ticket that will finish when the result arrives. If the wait has no date or ticket, the lead must replace the wait with a new `Given to:` note when the result arrives. The Coordinator removes the pass label once the owner can use the delivered change. The next successful read removes the pass.

A manual hold belongs to one chat. Whoever placed it can run `pace-check release THREAD`. Releasing one chat leaves other holds in place. Turning pacing off leaves manual holds and plan stops in force. See [turn-start pacing](allowance-warning.md#turn-start-pacing-pace-check).

## Whose priority counts

Agents use their own account. When an agent changes a priority the owner set, the reader uses the owner's choice, restores it in Plane and leaves a comment. It tells the chat that made the change when the call can be identified. An explicit clear counts. A blank starting value does not. Low is the creation default. Leave an owner's clear alone. Earlier history, before the separate agent account on 30 December 2026 at 17:48 UTC, is excluded.

For a request in chat, use `plane-item priority ITEM --set high --said t3:THREAD/MESSAGE`. Cite one original chat message. Use an exact instruction such as “Set WORK-1 to high”, “Raise WORK-1 to high”, “Lower WORK-1 to low” or “Clear the priority of WORK-1”. A “yes” to “Should I set WORK-1 to high?” also works. Use `--set none` for a clear. A summary or outside reference cannot verify a choice. If the command cannot verify it, leave the priority alone and ask Main through the Coordinator. A board page choice also counts.

## Check or stop the reader

Run `plane-order show` for the current order and last successful read. Automatic activity labels stay paused until the separate activity update. Progress and automatic switching come later. The order alone does not start a job, lift a hold or show progress. Calling a review final gives it no special protection.

Run `plane-order off` to keep the last order and allow manual ranks again. Run `plane-order on` to resume. The timer writes the order to `~/.local/state/pace-check/ranks.json`. Match the action id in `~/.local/state/plane-order/log.jsonl` to `reader_run` in `~/.local/state/agent-harness/plane-item.jsonl` to see assignments, priority changes and failures.
