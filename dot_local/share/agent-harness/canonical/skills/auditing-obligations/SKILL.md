---
name: auditing-obligations
description: Use when someone asks whether what was intended, asked, decided or promised actually happened, for a closeout audit of a change or a stretch of work, a periodic gap audit of a lead's or coordinator's session, or before a hand-over. Takes any mix of an approved intent or spec, a shartifacts page and its comments, GitHub or Plane work items, and session records (Claude Code, Codex, Pi, Cursor, Antigravity); lists every explicit and implicit intent, idea, ask, decision, promise and expectation with the target to check; shards them by target for cheap read-only workers that read the live state of every one; and has scripts check that none was dropped and the counts are right, before a vouched report is published. Not for reviewing a pull request (reviewing-prs) or retro-ing one failure (correcting-repeated-mistakes).
---

# Auditing obligations

An audit asks one question of every obligation: is it true in the world now? Scripts do the deterministic work (adapt the inputs, merge and number the register, split it by target, count and cross-check). Cheap read-only workers read live state. You, the auditing agent, extract the quiet parts, open the evidence and judge. Fresh agents check the report; another agent repairs it; `vouch` records it; `shartifact-publish --sign-off` publishes it. You write only in the output folder `OUT`. A closeout's claim that a thing is done is itself an obligation to check, never evidence.

**Inputs:** any mix of the kinds in [references/inputs.md](references/inputs.md), and an output folder `OUT`. Run scripts as `python3 -I <skill>/scripts/<name>.py --help`.

## What the owner required (each is a script check or a step below)

| Guarantee | Carried by |
|---|---|
| Any mix of inputs: intent files, pages and comments, work items, session records | [scripts/adapt_inputs.py](scripts/adapt_inputs.py), [references/inputs.md](references/inputs.md) |
| Session records of five harnesses, no ledger needed | [scripts/cut_window.py](scripts/cut_window.py), [references/sources.md](references/sources.md) |
| Every explicit and implicit obligation, with an open-ended target, in one register | [references/obligations.md](references/obligations.md), [scripts/merge_obligations.py](scripts/merge_obligations.py) |
| Disjoint slices by shared target for cheap read-only workers | [scripts/shard_obligations.py](scripts/shard_obligations.py), [references/workers.md](references/workers.md) |
| `DONE` needs a live read; unchecked is `UNVERIFIED`; a closeout is never proof | [references/workers.md](references/workers.md), [scripts/check_coverage.py](scripts/check_coverage.py) |
| Every id in the report with a verdict, zero silent drops, counts made by script, each audit logged | [scripts/check_coverage.py](scripts/check_coverage.py) |
| Three fresh checks, a repair by another agent, then checks again | [references/checks.md](references/checks.md), [references/repair.md](references/repair.md) |
| `vouch verify` passes at sign-off before anything is published | [scripts/check_verdict.py](scripts/check_verdict.py), step 7 |

## Steps

1. **Save and adapt the inputs.** Save each input as [references/inputs.md](references/inputs.md) says. For a session record run `cut_window.py RECORD OUT/cut-N --hours 24` (or `--from ISO --to ISO`, `--whole-session`; add `--t3-thread ID` for a session that ran in a T3 thread, so turns are told apart by who wrote them; one record, one folder). Then `adapt_inputs.py OUT --intent F --shartifact F --workitem F --transcript OUT/cut-N` with any mix. Read `OUT/SOURCES.tsv` against what you gave it, and `REFUSED.tsv` of any cut.
2. **Extract.** One worker per file of `OUT/sources/` ([references/workers.md](references/workers.md), "Extract"), each writing `OUT/extract/NAME.tsv`. Then `merge_obligations.py OUT/extract/*.tsv --out OUT/OBLIGATIONS.tsv`. Read the register once yourself for what a cheap reader misses: a condition inside a sentence, a "for now", an offer never taken up. State the counting rules ([references/obligations.md](references/obligations.md)) before you count.
3. **Shard.** `shard_obligations.py OUT/OBLIGATIONS.tsv --out OUT/shards --max-rows 20`. Rows that share a `target` stay in one slice; no two slices share one.
4. **Probe.** One read-only worker per slice ([references/workers.md](references/workers.md), "Probe"), each writing `OUT/verdicts/shard-NNN.tsv`. Every row gets a live read or `UNVERIFIED`. Concatenate under one header into `OUT/VERDICTS.tsv`. Open the evidence for every row you would call anything but `DONE`, and a sample of the `DONE` rows.
5. **Report.** Write `OUT/REPORT.md` ([references/obligations.md](references/obligations.md), "The report"). Run `check_coverage.py OUT/OBLIGATIONS.tsv OUT/VERDICTS.tsv --report OUT/REPORT.md --shards OUT/shards` until it exits 0. Work through the writer's checklist in [references/repair.md](references/repair.md).
6. **Record and check.** `vouch add OUT/REPORT.md --by WRITER --level sign-off` with no checks recorded. Fresh readers make the three checks ([references/checks.md](references/checks.md)); each writes a verdict file; record it with `vouch run recall OUT/REPORT.md --by READER -- python3 -I <skill>/scripts/check_verdict.py recall {file} VERDICT-recall.md --writer WRITER`. READER must be someone who recorded none of these bytes: `vouch run` refuses a name that wrote the file (and the repairer who adds repaired bytes is their writer). A failing check goes to a repair by another agent, then fresh checks again. The vouch workflow adds `--report <the reader's report> --gate severity`: readers tag each repair item `[MATERIAL]` or `[TRIVIAL]`, a check fails only on a MATERIAL or untagged item, and TRIVIAL ones are printed as `residual:` lines on the record (default `--gate all` keeps the old rule).
7. **Hand back.** Only when `vouch verify` passes: `check_coverage.py OUT/OBLIGATIONS.tsv OUT/VERDICTS.tsv --report OUT/REPORT.md --shards OUT/shards --vouch-verify OUT/REPORT.md --helpers N --rounds N --started ISO` exits 0 and logs the audit, then `shartifact-publish --title "..." --sign-off OUT/REPORT.md`. Give the owner the link; give the audited agent the list of `PARTIAL`, `DROPPED` and `UNVERIFIED` rows to act on.

**Measure and change of course.** Every script run, and every audit, leaves one JSON line in `~/.local/state/auditing-obligations/log.jsonl` (total, a count per verdict, silent drops, unverified share, helpers, rounds, wall minutes). Change course when the `UNVERIFIED` share is over 0.2 in two audits in a row (the probe workers are not reading live state: fix the `check` column or the worker brief), or when a report needs more than two rounds of checks (add the missed item to the writer's checklist). **Way back:** revert the pull request that added this skill (the skill it replaced is in git history).
