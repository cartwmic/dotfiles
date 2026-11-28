# The repair, and the writer's checklist

## Writer's checklist: before handing the report to any checker

Each item below is a fault that earlier audits had repaired after a check found it. Run them before round 1.

1. Run `count_register.py` with every file named; it exits 0. No count appears anywhere that the script did not print.
2. State the counting rule for each count before counting (what is one line, one promise, one part, where the window starts). A rule chosen after the count is the commonest cause of a recount.
3. Live state: reread each pull request, page comment, ask and ledger row the one-page says still needs the owner. Anything answered since you last read it is not an attention item. State the time read.
4. For each item "that needs the owner": could an agent do it? If so it is for the audited agent's list, not the owner's.
5. For each dropped item: was it parked, narrowed or decided by the owner? Was it already told to them in the window, or not yet due? Was the owner told, in the thread, what you say they were not told?
6. A description of a state is not a promise. A choice the owner made and was followed is done, not "went another way".
7. A quoted time, number or name: open the source and compare it character by character (a six that is a five; a time from the wrong record line).
8. Verbs: do not say "rewrote" for "fixed four wording points", "happened at" for "was not shown to have happened". Say what the evidence shows and no more.
9. The evidence for a verdict of done or kept is more than the audited agent's own account.
10. The one-page: within the word limit, plain words, each count with its sum, the first number (the owner's statements with no ledger row) near the top, with the agent and cannot-tell counts beside it.

## Repair brief

A fresh agent, who wrote neither the report nor its checks, repairs a report after checks failed it. Give it: the report folder, each failing check's repair list, the owner's request, and this:

> Apply every repair in all the lists, to `REGISTER.tsv` first (every count comes from it), then `DROPPED.tsv`, `DROPPED.md`, `ONE-PAGE.md`. Before applying a repair that changes a verdict or a count, open the evidence it cites yourself; where it does not hold, do not apply it and say why. Where two checks disagree, settle it on the evidence, say how, and give one verdict per row. Close any recall gap a check names by sweeping the chunks it did not sample. Run `count_register.py` after every change; no count is typed. Keep the old version in `rN/`. Write `REPAIR-N.md`: each repair applied exactly (old string asserted to occur once before it is written), each not applied with why, and the script output. Do not touch a file no repair names: a file that was not changed keeps the checks it already passed.

Keep a second repair narrow: only the change, by script where it can be, with the old string asserted once.

## When the audited agent applies the repair

The agent that is the subject of the audit does not repair it unseen. If it applies a repair, say so in `REPAIR-N.md` and tell the next reader: that reader checks the repair harder, comparing each changed line to what the check asked for, and reads whether anything not asked for was changed.
