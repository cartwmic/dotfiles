# The three checks

After the writer has run the checklist in `repair.md` and `count_register.py` exits 0, three fresh agents each check one thing. Each has seen none of the work, wrote none of the report, and changes nothing but its own check files in `OUT/checks/`. A reader that wrote the report cannot be its reader: `check_verdict.py --writer` refuses a reader whose `reader:` line is the same text as the writer's name, so give the writer and each reader one name each (the thread's title) and use it in both places.

Give each checker: the audit folder (`REGISTER.tsv`, `DROPPED.md`, `DROPPED.tsv`, `ONE-PAGE.md`, `gather/`, the chunks and their `INDEX.tsv`), the owner's request, "What dropped means" from `audit-brief.md`, the evidence places, the shell rules, and its one check. Run `count_register.py` first; it must exit 0. Each check may start read-only helpers for wide reading (at most eight); a helper's word never settles a verdict: open the thing yourself.

## recall: did the audit miss anything?

Take a sample the auditor did not choose (at least a third of the user chunks and a third of the lead chunks, spread across the window, including the first, the last and the largest; list them), have helpers extract from each, open at least four chunks whole yourself, and compare with the register: a statement with no row is a miss. Also read the owner's answers on pages in the window. Then the other kind of miss: open the evidence of at least twenty rows called done or kept, weighted to those whose evidence is only the audited agent's own record. Look hardest for quiet things: a condition inside a sentence, a question that is a preference, a "for now", an offer never mentioned again, a question put in plain text with no page, a promise to tell another agent. FAIL if a miss would add a dropped or half-done item or change a count.

## precision: which findings do not stand?

For every row not done, open the evidence and the owner's exact words and read when they said them. A finding fails if the thing was done, tracked, decided by the owner, parked as they chose, already told to them in the window, not yet due, a description and not a promise, or overstated ("rewrote" for "fixed four wording points"). Check that each "not true" row is shown untrue, that each attention item in the one-page truly needs the owner and not an agent, and that live state has not moved since `Live state read at:`. FAIL if a finding does not stand.

## facts: which particulars are wrong?

Check every number, name, time, line citation, count and quoted word in `ONE-PAGE.md` and `DROPPED.md` against its source. Rerun the scripts; recount by the rule the report states. FAIL if any particular is wrong.

## What each checker writes

1. `OUT/checks/<check>-r<N>.md`: what it did (sampled, opened, counts), then **Repairs**: a numbered list, most serious first, each with the exact words to change (old, new) or the row to add or remove, and the evidence; then what it could not check.
2. One verdict file per report file, `OUT/checks/VERDICT-<check>-<FILE>.md`, with these four lines first and nothing above them:

```
check: recall
file-sha256: <sha256sum of the report file as read, taken before starting and again at the end; if they differ, stop and say so>
reader: <seat and title of the thread>
verdict: PASS or FAIL
```

then one paragraph of reason. PASS means the file can go to the owner as it is for this check: no repair changes a count, a verdict, a fact or what the owner would do. A FAIL with a clear repair list is a good result; do not pass a file to be kind.

## Rounds

- Round 1: the three checks each read the whole report.
- Round 2, after the repair: the three read the whole repaired report again.
- From round 3: each new reader reads only the change (the diff between the versions), plus the rows and files the change touches. When the change is small (a handful of lines), one reader makes all three checks.
- Keep every version in `OUT/rN/`. Every round's repairs name which finding each fixes.
- After a repair, record the new bytes with `vouch add` and run the checks again with `vouch run`; a record counts only for the exact bytes it was made for.
- More than two rounds means the writer's checklist missed something. Add it to `repair.md` and log the audit.
