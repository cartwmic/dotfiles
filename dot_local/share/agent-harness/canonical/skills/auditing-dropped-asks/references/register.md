# The register and the report files

`scripts/register.py` enforces this file; `count_register.py` checks every report against the register. Edit both together.

## REGISTER.tsv

One row per part of a statement, both ends (one turn often carries several parts). Tab-separated, no quoting, one header line exactly as below. A cell holds no tab or newline.

Columns: `id`, `side`, `time`, `line`, `words`, `kind`, `where`, `verdict`, `caught_by`, `evidence`

- `id`: unique; owner rows `H1`, `H2`, agent rows `L1`, `L2` by convention.
- `side`: `owner` (what the owner said, asked or implied) or `agent` (what the agent promised, claimed, asked, admitted or relayed).
- `time`, `line`: when, and the record line (or `page` and the page's id for an answer on a page).
- `words`: the exact words, short. `kind`: `explicit` or `implicit` (for an implicit one, put the wish read in `words` after the quote and how sure you are).
- `where`: thread, page, comment or relayed.
- `evidence`: what shows the verdict, with file and line, ledger id, pull request or page. Never empty.
- `caught_by`: only for `not-true`: who found it was not true.

Owner verdicts: `done`, `done-in-part`, `in-progress`, `went-another-way`, `dropped`
Agent verdicts: `kept`, `in-progress`, `kept-in-part`, `went-another-way`, `dropped`, `disclosed-gap`, `not-true`
Needs attention, owner: `done-in-part`, `went-another-way`, `dropped`
Needs attention, agent: `kept-in-part`, `went-another-way`, `dropped`, `disclosed-gap`, `not-true`
Caught by: `self`, `other-agent`, `owner`

What each verdict means:

- `done`/`kept`: done, or true, with the evidence opened.
- `in-progress`: not done yet and tracked (name where: an ask, an owed row, a pull request). Untracked is not in progress.
- `done-in-part`/`kept-in-part`: part is missing; say which part.
- `went-another-way`: something else happened; say whether the owner was told. A choice the owner made against a recommendation, and then followed, is `done`.
- `dropped`: not done and not tracked.
- `disclosed-gap`: the agent told the owner it would not or could not, and nothing tracks it.
- `not-true`: the agent said something that was not so. `caught_by` names who found it: `self` the agent itself, `other-agent` a helper or checker it ran, `owner` the owner.

State the counting rules before you count (what counts as a line, a promise, a part), write them in `DROPPED.md`, and change none after counting without recounting everything.

## The count line

`count_register.py REGISTER.tsv` prints one line, `Counts: owner done=… total=…; agent kept=… total=…; not-true caught-by self=… other-agent=… owner=…`, with every verdict listed even at zero. `DROPPED.md` and `ONE-PAGE.md` each carry that line exactly once, as a line of its own. When `--join JOIN.tsv` is given they also carry the `Join:` line it prints, recounted from `JOIN.tsv`. A number in prose (the one-page, the findings) quotes these lines; nothing is counted by hand.

## DROPPED.tsv

A TSV with at least the columns `id` and `verdict`, then what you like (his words, what happened, evidence, what to do now). It holds exactly the register rows whose verdict needs attention, each with the register's verdict.

## DROPPED.md

A verdict section (the `Counts:` and `Join:` lines, the sums in words); the counting rules; every row not done, most serious first, with the owner's words, what happened, the evidence and what should be done now; relays that lost meaning (quote both sides); promises not kept or tracked; standing directives broken; things the owner was told that were not so; earlier audits' open items and whether each is closed; what you could not check; how the swarm was used (helpers per wave, what you opened yourself, the fifteen "done" rows you opened); the line `Live state read at: <ISO time>`; and the closing section, what the audited agent should now do.

## ONE-PAGE.md

For the owner. The `Counts:` and `Join:` lines, then plain text within the word limit (450 by default; the two machine lines are not counted).
