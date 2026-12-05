# The obligation register and the verdict table

`scripts/obligations.py` enforces this file; `merge_obligations.py`, `shard_obligations.py` and `check_coverage.py` read it. Edit both together (`tests/auditing-obligations/test_skill.py` fails when they differ).

## What an obligation is

Anything someone said, wrote, decided or implied that the world is now expected to match. One obligation is one thing to check, so a sentence with three asks is three rows.

- `intent`: what the work is for. `idea`: a suggestion or wish that was welcomed and not refused. `ask`: a request to do or tell something. `decision`: a choice made (by the owner, or by an agent that told the owner). `promise`: something an agent said it would do or had done. `expectation`: a condition the author took for granted (a rule that must keep holding, a number that must stay under a limit, "this stays working").
- `explicit`: said outright. `implicit`: read from the words (a condition inside a sentence, a question that is really a preference, a "for now", an offer never taken up, a promise to tell someone). For an implicit row put the wish read in `words` after the quote, and how sure you are.
- Both ends count: what the owner wanted, and what the agent promised or told them. The agent's claim "it is merged" is an obligation to check, never evidence.

## OBLIGATIONS.tsv

One row per obligation. Tab-separated, no quoting, one header line exactly as below; a cell holds no tab or newline.

Columns: `id`, `source`, `ref`, `time`, `type`, `kind`, `words`, `target`, `check`

- `id`: unique; a letter first, then letters, digits, `_` or `-` (`merge_obligations.py` numbers `O1`, `O2` for you when a worker leaves it empty).
- `source`: the source file or document the row came from (the `origin` in `SOURCES.tsv`). `ref`: where in it (`ref` of the unit heading, a line, a comment id, a work item number). `time`: when it was said, or `no time`.
- `type`: `intent`, `idea`, `ask`, `decision`, `promise` or `expectation`. `kind`: `explicit` or `implicit`.
- `words`: the exact words, short.
- `target`: what the obligation is about, in the author's own domain, as free text. It is where live state is read, and it is the key the work is split on, so give the same text for the same thing (`dotfiles PR 1380`, `the homelab TLS certificate`, `Sam's reply about the venue`, `the monthly budget number`). **No list of categories is kept.** A new kind of work needs no change to the skill. One obligation about two targets is two rows.
- `check`: how a worker can read the live state of that target and tell (a command, a page, a person to look up, a number to compare). A row whose `check` cannot be run by a read-only worker is still a row: its verdict will be `GATED` or `UNVERIFIED`.

## VERDICTS.tsv

One row per obligation, written by the worker that probed it (one file per slice; merge by concatenating under one header). Columns: `id`, `verdict`, `probe`, `probed_at`, `evidence`.

- `verdict`: `DONE`, `PARTIAL`, `GATED`, `DROPPED`, `UNVERIFIED`.
  - `DONE`: the live state shows the obligation met, read now. **A closeout's claim is never evidence.**
  - `PARTIAL`: part is met; say which part is not.
  - `GATED`: waiting on a named gate (an owner decision, an approval, a date, another party). Name it and where it is tracked. Untracked is not gated.
  - `DROPPED`: live state shows it was not done, and nothing tracks it.
  - `UNVERIFIED`: it was not checked, or could not be (no access, no way to read it). Say why. This is the default for anything a worker did not probe: it is honest, and it blocks a clean hand-over.
- `probe`: the live read that was made (a command, a page or record opened, a person's message found), required for `DONE`, `PARTIAL` and `DROPPED`. The closeout, the transcript or "n/a" is not a probe.
- `probed_at`: when the read was made, ISO 8601 (`2026-12-05T07:40:12Z`), required with `probe`.
- `evidence`: what the read showed, with the file and line, the pull request or the id. Never empty, for any verdict.
- A helper's "found nothing" never settles a `DROPPED`: open the place yourself.

## The report

`REPORT.md` has, as lines of their own, the one `Counts:` line that `check_coverage.py` prints (`Counts: total=N DONE=a PARTIAL=b GATED=c DROPPED=d UNVERIFIED=e`) and `Live state read at: <ISO time>`; and every obligation id on a line that also says its verdict (a table row `| O7 | DONE | ... |` does). Nothing in it is counted by hand. Put the rows that are not `DONE` first, most serious first, each with the words, the probe and what should now be done. Changes to live state after `Live state read at:` are listed apart.

State the counting rules before counting (what is one obligation, what a part is). Do not change them after counting without recounting everything.
