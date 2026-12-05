# The repair, and the writer's checklist

## Writer's checklist: before handing the report to any checker

Each item below is a fault that earlier audits had repaired after a check found it. Run them before round 1.

1. Run `check_coverage.py` with the register, the verdicts, the report and the slices; it exits 0. No count appears anywhere that the script did not print.
2. State the counting rule for each count before counting (what is one obligation, one promise, one part, where the window starts). A rule chosen after the count is the commonest cause of a recount.
3. Live state: reread each pull request, page, comment and work item the report says is not done. Anything changed since you last read it is no longer what the report says. State the time read in `Live state read at:`.
4. For each item "that needs the owner": could an agent do it? If so it is for the audited agent's list, not the owner's.
5. For each `DROPPED`: was it parked, narrowed or decided by the owner? Was it already told to them, or not yet due?
6. A description of a state is not a promise. A choice the owner made and was followed is `DONE`.
7. A quoted time, number or name: open the source and compare it character by character (a six that is a five; a time from the wrong line).
8. Verbs: do not say "rewrote" for "fixed four wording points", "happened at" for "was not shown to have happened". Say what the evidence shows and no more.
9. The evidence for a `DONE` is a live read made in this audit, not the audited agent's own account.
10. `UNVERIFIED` rows: each says why it could not be read. The share of `UNVERIFIED` is in the log; over a fifth means the probes are not running.

## Repair brief

A fresh agent, who wrote neither the report nor its checks, repairs a report after checks failed it. Give it: the audit folder, each failing check's repair list, and this:

> Apply every repair in all the lists, to `VERDICTS.tsv` and `OBLIGATIONS.tsv` first (every count comes from them), then `REPORT.md`. Before applying a repair that changes a verdict or a count, open the evidence it cites yourself; where it does not hold, do not apply it and say why. Where two checks disagree, settle it on the evidence, say how, and give one verdict per row. Close any recall gap a check names by extracting from the sources it did not sample, and probing the new rows. Run `check_coverage.py` after every change; no count is typed. Keep the old version in `rN/`. Write `REPAIR-N.md`: each repair applied exactly (old string asserted to occur once before it is written), each not applied with why, and the script output. Do not touch a file no repair names: a file that was not changed keeps the checks it already passed.

Keep a second repair narrow: only the change, by script where it can be, with the old string asserted once.

## When the audited agent applies the repair

The agent that is the subject of the audit does not repair it unseen. If it applies a repair, say so in `REPAIR-N.md` and tell the next reader: that reader checks the repair harder, comparing each changed line to what the check asked for, and reads whether anything not asked for was changed.
