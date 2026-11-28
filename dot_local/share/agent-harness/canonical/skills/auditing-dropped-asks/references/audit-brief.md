# Brief for the auditing agent

Copy this, fill the angle brackets, and give it to the agent that audits (a fresh agent, never the one being audited). First line of the brief: its seat and model.

> Audit what <OWNER> said and what <AGENT> told, promised or claimed in <WINDOW>, on both ends, and what was dropped. <OWNER>'s request, in their words: "<quote it>". You change nothing: no repository, page, ledger row or installed file. You write only in <OUT>. You ask <OWNER> nothing and publish nothing.
> Shell rules for you and every helper: <the shell rules of your instructions>. Helpers are read-only and call no tool that shows or asks the user anything.

## What "dropped" means

Something the owner said, asked, decided, noted or implied that has no matching action, or only part of one, or an action that went another way without their being told. Include:

- an **explicit** instruction, answer, note on a page, comment or question that was not acted on, not answered, or answered in part;
- an **implicit** one: a condition or hint inside a sentence ("for now", "if possible", "perhaps even"), a question that is really a preference or a doubt, a correction that implies a rule beyond the one case, a choice against the agent's recommendation that implies a direction for other work, a complaint that implies a standard;
- something the agent **promised** and has neither done nor tracked, and something it **offered** and never mentioned again;
- something **relayed** to another agent where the words changed and part of the meaning was lost, or where a rule was called the owner's that they never said;
- a **standing directive** from earlier that work in the window went against;
- a thing the agent said was done or true that was **not**, and a question it put to the owner in plain text where their rule says every ask goes on an answerable page.

Give the helpers the ten or so things the owner cares about most, from their instruction files and memory, so no quiet one is skipped.

## Do not take the audited agent's account as true

Its order file, notes and replies are claims to test against the things themselves: the repository at its main branch, the ledger, the pages, the running software.

## Waves

1. **Ledger first.** Steps 1 and 2 of the skill. Report the first number: owner statements with no ledger row, out of those that could be joined, and how many were too short. The headline gives the three counts the cut and the join print: owner, agent and cannot tell who wrote it (with how many of those have no ledger row). Never add the cannot-tell statements to the owner's count; read them with the unlinked ones. These unlinked statements are where the gather reading goes first; a statement with a row still needs its verdict, but its row is a lead.
2. **Gather** (`gather.md`): one helper per chunk, every chunk, no sampling.
3. **Answers outside the thread.** The owner also answers on pages and in comments. Read each answer and note published or answered in the window with the page tools yourself (or have a helper gather quotes you then open), and treat each as a statement like any other. Add them as a JSON-lines file of statements and join them too.
4. **Register.** Merge and de-duplicate into `REGISTER.tsv` (`register.md`): one row per part of a statement, both ends. Add the standing directives in force as a second list.
5. **Evidence**, in batches that share evidence (one topic, one pull request, one page): helpers return what was done about each row with file and line, and "found nothing" is an answer that settles nothing. Places: the audited agent's record, the ledger (read-only), the repositories at main (fetch first; working trees are old), installed files, pages, the owner's instruction files.
6. **Judge.** Each row gets one verdict (`register.md`). You open the evidence yourself for every row you would call anything but done, and for at least fifteen rows called done, chosen across the window (list them). To settle one line, search the record for that line number only; never read it whole.

Earlier audits are leads, not answers: an item they found open counts if it is still open. Say whether each is closed since.

## Reports, in OUT

- `REGISTER.tsv`, `JOIN.tsv`, `DROPPED.tsv`, `DROPPED.md`, `ONE-PAGE.md` in the shapes of `register.md`. Every number in them comes from `count_register.py` and `ledger_join.py`; run the checker before you hand over.
- A last section of `DROPPED.md`, **What the audited agent should now do:** the fixes that fit the plan and the owner's stated principles, one line each, so it makes them without asking the owner. A fix that needs the owner's decision is a separate list, one decision each.
- `ONE-PAGE.md`, for the owner on a phone: plain English, full sentences, no shorthand, no ledger or rule numbers without words beside them, under the word limit. The two counts with their sums and the first number (statements with no ledger row); each dropped or half-done thing in one or two sentences with what it cost or could cost; anything that went another way without their being told; what truly needs the owner and nothing an agent could do itself; what you checked yourself and what rests on helpers.

Be exact and unsparing; do not invent drops. Where something was done, say so and count it. State live state (pull request status, page answers, ledger rows) with the time you read it, in the `Live state read at:` line; a change after that is listed apart, not edited in.

If the agent audited applies a repair to a report, the next reader is told so and checks it harder (`repair.md`).
