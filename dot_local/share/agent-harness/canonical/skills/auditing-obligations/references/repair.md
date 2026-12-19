# Writer checklist and resubmission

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

## When a check fails

The author reads both sets of findings. Resolve conflicts against evidence, update the register and verdicts first, then regenerate counts and correct the report. Recheck coverage and resubmit the same report with the original request and evidence inventory. Surface any unresolved disagreement to the lead. Readers never change the document.
