# Coverage (step 7b of SKILL.md, and step 13)

Recall is: of the facts a newcomer must know, how many the guide states. Precision is the checkers' job (steps 8 to 12). This file adds the recall side. The lister makes one list of facts; every grade in the run uses that same list, so the figures compare. Keep the run's files in the work folder: `facts.txt`, `grades-<label>.md`, and what `coverage.py` writes (`coverage-<label>.json`, `coverage-<label>.todo.md`, one row in `coverage.md`). A label already recorded is refused.

`<facts>` and `<grades>` below are `facts.txt` and `grades-<label>.md` in the work folder. Labels: `first` (step 7b) and `final` (step 13, which grades and adds nothing).

## Grade a guide

1. Once per run: one fresh Opus lister session, briefed with `references/coverage-lister.md`, the repo path and the work folder. It sees the repo and not the guide. It writes `facts.txt`. `python3 -I <skill>/scripts/coverage.py --facts facts.txt <repo>` stops on a malformed row, a repeated id or a row whose cited line the repo lacks: send the file back to the lister before any grader starts.
2. One fresh Opus grader session for each grade, briefed with `references/coverage-grader.md`, `facts.txt`, `GUIDE.md` and the repo. It writes `grades-<label>.md`. A grader is never the lister, and never a writer of the guide.
3. `python3 -I <skill>/scripts/coverage.py <facts> <grades> GUIDE.md <repo> --label <label> --budget <coverage budget> --part1-budget <Part 1 budget> --work <work>`. The budgets are the step 4 values. It counts COVERED, PARTIAL and MISSING (a quote not in the guide counts MISSING), routes each fact to an appendix section and writes the to-do.

## Routing and the to-do

A PARTIAL fact goes to the appendix line its grader quoted, and the writer edits that line in place. When several lines hold the quote, `coverage.py` picks the one citing the fact's file, then the longest, then the first in the guide; a quote in no appendix line routes the fact as a MISSING new line, though it still counts as PARTIAL. A MISSING fact goes to the appendix section that cites its file most (ties go to the lower number), and its new line goes after the section line that cites the nearest line of that file. `coverage.py` picks that anchor and the to-do names it. A fact whose file no section cites goes to the More surfaces section, or to a new `A<last+1>` section when step 5b was skipped; the to-do marks that section `new`. The to-do has, for each section, a `Budget:` line (25 words a kept fact), a `Files:` line, a blank line, then the rows. Core facts are kept first; facts past the budget go under `Over budget (not added)`. Part 1 gets the core facts its room allows, each at most 18 words; the rest are marked `appendix only`.

## Appendix writers (one per to-do section)

The lead copies the section's to-do rows, its `Budget:` line and its `Files:` line (with the blank line after it) into a brief. Each row names its anchor: `edit [A4.3f9a]` (replace that line), `after [A4.1c2d]` (new line after it) or `at end`; the brief copies the rows with their anchors. The brief is a section writer's brief (`references/drafting.md`), with the current `A<n>.md` attached so a PARTIAL row can keep its `[A<n>.xxxx]` id. Run `lint_brief.py` on the brief before the writer starts. A new More surfaces section, when the to-do marks it `new`, is written by one fresh Opus writer with the Gap writer rules of drafting.md. Its heading is `## A<n> More surfaces`; the `(new)` on the to-do heading is a mark for the lead and is not copied into the heading.

The writer works in its own folder, `<work>/cov-A<n>/`, so its files never overwrite another writer's. It writes `cov-A<n>.md`, which starts with the heading `## A<n> <title>` copied from `A<n>.md`, through Stages 0 to 3 of drafting.md, in this order. A coverage writer adds no `###` headings (this overrides drafting.md Stage 2 rule 12 for coverage writers only): the merge refuses one.

1. Draft the lines, by each row's anchor. An `edit [id]` row (a PARTIAL fact): copy the old line from `A<n>.md` with its id and edit it. An `after [id]` or `at end` row (a MISSING fact, which includes a PARTIAL fact the to-do lists as MISSING because its quote is in no appendix line): a new line with no id, and on the line before it the marker `#### @after <anchor>` with the row's anchor id (`#### @end` for a row marked `at end`). One marker covers one new line; the marker is a heading, so `stamp.py` never gives it an id and the checks count it as no word.
2. Stamp before the audit: `python3 -I <skill>/scripts/stamp.py --avoid <work>/A<n>.md cov-A<n>.md`. New lines get ids that differ from every id in `A<n>.md`; PARTIAL lines keep theirs. Every line has an id when Stage 3 runs.
3. Stage 3 as drafting.md says: `check_citations.py cov-A<n>.md <repo> --guards > <work>/cov-A<n>/guards.md`, mark every guard with an id from the cov file (a rate-limit or refusal exit is stated, never `not relevant`), audit, then `check_citations.py cov-A<n>.md <repo> --max-words <Budget> --max-sentence-words 18 --audit <work>/cov-A<n>/audit.md` until it passes.
4. Merge: `python3 -I <skill>/scripts/coverage.py --merge <work>/A<n>.md cov-A<n>.md --todo <work>/coverage-<label>.json --repo <repo>`. Each edit line replaces its anchor line; each new line goes directly after its anchor (`@end` lines at the end of the section); the markers and the copied heading are removed; ids do not change, so the guard marks stay true. A refusal (exit 1) leaves `A<n>.md` byte-identical: send its reason back to the writer, who fixes `cov-A<n>.md` and reruns steps 2 and 3.
5. Check: `stamp.py <work>/A<n>.md` reports 0 lines stamped.

Then run `assemble.py <work> <repo> --index`.

## Part 1

One fresh Opus front writer, briefed as the front writer of drafting.md, gets the appendix sentences (every `A<n>.md`, the new coverage lines included) and the index, plus the current `part1.md` (which it edits) and the to-do's Part 1 list. It does not open the code. For each tag it reads the tag's whole subsection and keeps its precedence and exceptions. For each listed core fact it adds one sentence of at most 18 words to `part1.md`, tagged to its new appendix line. Then rerun `assemble.py`, then `python3 -I <skill>/scripts/lint_main.py GUIDE.md <repo> --surfaces surfaces.json --max-words <Part 1 budget>`. A FAIL goes back to that writer once; a sentence that still fails is dropped, and its fact stays in the appendix. No other Part 1 sentence is shortened to make room.

## Then

Steps 8 to 12 check the coverage lines like any other line: `check_citations.py`, the checkers and their fix rounds, the score, the reader check and the final re-check. No coverage line is added after step 8 starts.

## Final grade (step 13)

Grade the shipped guide the same way, with label `final`, a fresh grader and the same budgets. It adds nothing; report its coverage line.

No security, privacy or threat language: the lister, the writers and the grader are told so in their briefs.
