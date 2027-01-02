# How Plane sets the order of work

One ticket is one job. Each chat works on one ticket at a time. Several chats can work on it at once. Change the priority in Plane to move them together. Urgent comes first, then High, Medium, Low and finally jobs without a priority. The change takes effect at the next turn after a successful read. It never interrupts a turn. If you change your mind before the read, set the priority again in Plane. The next read uses the latest priority recorded in Plane. Equal ranks keep queue order.

The timer runs every minute. It checks assignments even when nothing changed on the board. It checks priority history after a board change and at least every ten minutes. If Plane or a history cannot be read, the previous order stays in force. Date waits and new assignments take effect on a successful read. Before a new chat has a saved rank, ordinary pacing lets it run even over pace. Manual holds and plan stops still apply. The last-place rule for unranked chats concerns release from a queue. After 30 minutes without a successful read the Coordinator gets a warning.

## Which job a chat works on

The starter records the ticket and the chat it launched. For other chats, put `Job: KEY` in the opening brief. Use the spelling on the ticket. For example, `work-007` and `WORK-7` both mean `WORK-7`. The starter writes the launch ticket into the brief. For a chat started elsewhere, only the first Job line in the opening header counts. If the saved launch and opening Job line name different tickets, the reader leaves the chat unassigned until an explicit handover. A helper without its own assignment follows the current job of the chat that started it, including a job identified by a single lead note. When that chat moves, the helper moves too. Give the helper its own `Job: KEY` to keep it on a separate job. An explicit clear stops inheritance.

To move a chat, the assigning lead or Coordinator sends it a message with `Job: KEY` on the first line. Use the actual ticket key. Send `Job: none` to clear it. A mention, a program's footer or a wake leaves the assignment alone. A chat with no open ticket shows as **no job** in `plane-order show`, goes last and has no pass. The Coordinator gets one line per missing chat. The reader alerts again only if the chat gets an assignment and later loses it. A scheduled reminder in an existing chat does not trigger a missing assignment alert. A settled chat keeps its place while its ticket is open. A settled chat with no ticket is not reported until it runs again.

Use `Given to: THREAD` on the ticket to name its lead. `plane-item` refuses a `Given to:` line that does not carry a full chat identifier (`mcp:...`, `thread:...` or a UUID). For a chat with no launch, opening, inherited or handover assignment, the reader uses the latest `Given to:` line on each open ticket. Exactly one ticket must name that chat by its full identifier. With zero or several matches, the reader reports the chat as unassigned. A later note replaces the previous lead, and a saved entry for a chat that does not exist in T3 is dropped on the next read. Mentions elsewhere do not count. An explicit `Job: none` keeps the chat unassigned until another handover. Send the handover before starting work on another ticket. The owner can let that job go over pace with the label `May pass the pace`. Only the chat assigned to that ticket and named as its lead gets the pass. If the two records disagree during handover, nobody gets that ticket's pass on the next read.

Helpers, reviewers and test players in separate top-level chats share the priority and use ordinary room. They can run together or be held separately. Native subagents are exempt from ordinary pacing and do not receive the ticket's pass. For a test player, follow the launch conditions in the lead guide.

A separate wait suspends the pass and puts the job last. Record `Waits for: REASON, until ITEM` on the ticket. A date or dependency wait ends when the date arrives or the dependency finishes. For an overnight result, name the ticket that will finish when the result arrives. If the wait has no date or ticket, the lead must replace the wait with a new `Given to:` note when the result arrives. The Coordinator removes the pass label once the owner can use the delivered change. The next successful read removes the pass.

A manual hold belongs to one chat. Whoever placed it can run `pace-check release THREAD`. Releasing one chat leaves other holds in place. Turning pacing off leaves manual holds and plan stops in force. See [turn-start pacing](allowance-warning.md#turn-start-pacing-pace-check).

## Whose priority counts

Agents use their own account. When an agent changes a priority the owner set, the reader uses the owner's choice and attempts to restore it in Plane. On success it leaves a comment and tells the chat that made the change when the call can be identified. If the write fails, the reader retries every minute on its own per-ticket 30-minute timer (independent of board-read outages, label writes and progress failures), and each ticket that stays unrestored for 30 minutes triggers an urgent warning to the Coordinator naming it. History before the separate agent account on 30 December 2026 at 17:48 UTC is excluded.

For a request in chat, use `plane-item priority ITEM --set high --said t3:THREAD/MESSAGE`. Main checks what the owner asked for and shows the change where the owner sees it so a wrong one is undone with one word. The command checks only message metadata — never reading chat words or preceding turns: `--said` must be one exact `t3:THREAD/MESSAGE` pointer, that message must exist in T3 and be from the owner, and its send time must not be older than the owner's latest priority choice. If the message is missing or not the owner's, that relay is refused and the order stays as it is. The note records the message send time (and board-page choices record their send time too), so a delayed relay or delayed board submission cannot beat a newer choice. Each verified relay is recorded locally by digest (no sign-in names or message text), so deleting a chat or rotating the voice-assistant sign-in later never undoes a verified choice. Sign-in identifiers are masked before writing to the command log. `plane-item comment` refuses standalone priority notes. In history, new priority notes are accepted from that durable record or verified against T3 metadata (a missing or non-owner message is ignored without stopping `plane-order`, while an unreadable T3 store fails history so the previous order stays in force); older historical notes remain readable. A cleared priority counts as the owner's choice too: the job stays last until the owner chooses again. Ask the Coordinator before changing it. A ticket that never had a priority holds no choice. To put a job below Medium, choose Low.

## What the board shows

Each minute the reader labels the open tickets. Agents and people do not set these by hand, because the next read puts them right.

- **Working now**: one of its chats has a turn, a `kgate` test run or an installation running, or its change is in review or landing. Waiting loops do not count; a scheduled turn in an assigned job's chat does (real work can start from a scheduled wake), while a scheduled reminder in an unassigned chat does not trigger a missing-assignment alert. A review counts for the ticket of its change, also when the chat has moved on.
- **Paused**: nothing runs, and its lead is held by the pace, by hand or by a stopped plan. Without a lead, its other chats count. The ticket names each hold. Plain **Paused** stands in for a hold whose label does not exist in Plane yet:
  - **Paused until there is room**: the pace holds it until its plan has room.
  - **Paused by hand**: somebody held this chat.
  - **Paused: plan stopped**: a stop of a whole plan holds it, or that stop has ended and left this chat waiting for its own release.

  Several holds can apply at once, and the ticket stays paused until the last one is gone. A lack of room shows only once no other hold is left. Before you release anything, look at `pace-check list --json` and follow [allowance-warning.md](allowance-warning.md).
- **Waiting**: nothing runs, and the ticket has a `Waits for:` note that has not ended, also when the note names room on a plan. The note says what ends it. A ticket that waits for the owner counts too.
- **Not started**: it has no lead and no other chat, and the ticket is in the backlog or still to do.

Each started job also shows how far it is. Started means that it has a lead or another chat, or that the ticket is In Progress. The program sets the step from records, so it can be too low, and in doubt it is. It reads pull requests from both GitHub and the home Gitea server. Step 5 is only as good as the lead's closing records. In use means installed, where a change has to be installed. Work without a pull request, such as a keyboard release, is not counted (so a started job with no pull request stays at step 1 or 2).

- **Step 1: just started**: no request for a change is written yet.
- **Step 2: building**: a request is written, and no change has been reviewed yet.
- **Step 3: in review or going live**: a change is in review, or merged and not known to be in use.
- **Step 4: part live**: at least one change is in use, or even all of them, but something that step 5 needs is missing.
- **Step 5: only the last check left**: every known change is in use, each request of the ticket has a closing record that names nothing open, and the job waits only for a count. A request that was declined or replaced counts too: without its closing record the job stays at step 4.

If the records of one or some jobs cannot be read while the order and other jobs are current, their steps stay as they were, the error names those jobs, and each job that stays unreadable for 30 minutes triggers one routine note to the Coordinator (until it recovers) instead of an urgent whole-board alarm. That recovery (and any new per-job failure timer) is saved as soon as the progress read succeeds, before activity labels are written, so a failed label write does not hide a recovery. If the whole progress read fails (or no started job could be read), all existing steps stay as they were and after 30 minutes the Coordinator gets an urgent warning. A step does not change the order yet: among equal priorities the one who waited longer still goes first.

A ticket can be paused and waiting at once, and then it shows both labels. Both must end before it goes on. When the wait ends, the holds still apply.

A ticket without a label has an idle chat, or it was started and has no chat now. A closed ticket has none. The reader writes at most 20 labels a minute, working jobs first, and always after the order. If labels cannot be written for 30 minutes, the Coordinator gets a warning. The order goes on. A label that does not exist in Plane is named in the log. Its tickets lose the label that no longer holds and get no new one, except that plain **Paused** stands in for a missing pause label. The agents' account cannot create labels.

## Check or stop the reader

Run `plane-order show` for the current order and last successful read. Automatic switching comes later. The order alone does not start a job or lift a hold. Calling a review final gives it no special protection.

Run `plane-order off` to keep the last order and allow manual ranks again. Run `plane-order on` to resume. The timer writes the order to `~/.local/state/pace-check/ranks.json`. Match the action id in `~/.local/state/plane-order/log.jsonl` to `reader_run` in `~/.local/state/agent-harness/plane-item.jsonl` to see assignments, priority changes and failures.
