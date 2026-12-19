---
name: auditing-obligations
description: Use when someone asks whether what was intended, asked, decided or promised actually happened, for a closeout audit of a change or a stretch of work, a periodic gap audit of a lead's or coordinator's session, or before a hand-over. Takes any mix of an approved intent or spec, a shartifacts page and its comments, GitHub or Plane work items, and session records (Claude Code, Codex, Pi, Cursor, Antigravity); lists every explicit and implicit intent, idea, ask, decision, promise and expectation with the target to check; shards them by target for cheap read-only workers that read the live state of every one; and has scripts check that none was dropped and the counts are right, before a vouched report is published. Not for reviewing a pull request (reviewing-prs) or retro-ing one failure (correcting-repeated-mistakes).
---

# Auditing obligations

An audit asks one question of every obligation: is it true in the world now? Scripts do the deterministic work (adapt the inputs, merge and number the register, split it by target, count and cross-check). Cheap read-only workers read live state. You, the auditing agent, extract the quiet parts, open the evidence and judge. Two independent readers return findings to you. Correct the report and resubmit it before publishing. You write only in the output folder `OUT`. A closeout's claim that a thing is done is itself an obligation to check, never evidence.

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
| Mechanical checks and two read-only judges | [references/checks.md](references/checks.md), [references/repair.md](references/repair.md) |
| `vouch verify` passes at sign-off before anything is published | [scripts/check_coverage.py](scripts/check_coverage.py), [references/checks.md](references/checks.md) |

## Steps

1. **Save and adapt the inputs.** Save each input as [references/inputs.md](references/inputs.md) says. For a session record run `cut_window.py RECORD OUT/cut-N --hours 24` (or `--from ISO --to ISO`, `--whole-session`; add `--t3-thread ID` for a session that ran in a T3 thread, so turns are told apart by who wrote them; one record, one folder). Then `adapt_inputs.py OUT --intent F --shartifact F --workitem F --transcript OUT/cut-N` with any mix. Read `OUT/SOURCES.tsv` against what you gave it, and `REFUSED.tsv` of any cut.
2. **Extract.** One worker per file of `OUT/sources/` ([references/workers.md](references/workers.md), "Extract"), each writing `OUT/extract/NAME.tsv`. Then `merge_obligations.py OUT/extract/*.tsv --out OUT/OBLIGATIONS.tsv`. Read the register once yourself for what a cheap reader misses: a condition inside a sentence, a "for now", an offer never taken up. State the counting rules ([references/obligations.md](references/obligations.md)) before you count.
3. **Shard.** `shard_obligations.py OUT/OBLIGATIONS.tsv --out OUT/shards --max-rows 20`. Rows that share a `target` stay in one slice; no two slices share one.
4. **Probe.** One read-only worker per slice ([references/workers.md](references/workers.md), "Probe"), each writing `OUT/verdicts/shard-NNN.tsv`. Every row gets a live read or `UNVERIFIED`. Concatenate under one header into `OUT/VERDICTS.tsv`. Open the evidence for every row you would call anything but `DONE`, and a sample of the `DONE` rows.
5. **Report.** Write `OUT/REPORT.md` ([references/obligations.md](references/obligations.md), "The report"). Run `check_coverage.py OUT/OBLIGATIONS.tsv OUT/VERDICTS.tsv --report OUT/REPORT.md --shards OUT/shards` until it exits 0. Work through the writer's checklist in [references/repair.md](references/repair.md).
6. **Check the report.** On `axon-work-computer`, use the coverage check from step 5 and the [two review questions](references/checks.md) locally. Return findings in the work session, label them unvouched and skip step 7. The CLI, T3 workflow and publisher are personal only. On `personal`, run `vouch check OUT/REPORT.md --sources OUT/OBLIGATIONS.tsv OUT/VERDICTS.tsv --json`. Cite both inputs and account for each additional source. Submit the report to the `vouch` workflow with the same inventory and the original request ([references/checks.md](references/checks.md)). Resolve all findings together and resubmit. Readers never edit the report.
7. **Hand back on personal.** Require `sign_off: true` from `vouch verify --json OUT/REPORT.md`. Run `check_coverage.py OUT/OBLIGATIONS.tsv OUT/VERDICTS.tsv --report OUT/REPORT.md --shards OUT/shards --vouch-verify OUT/REPORT.md --helpers N --rounds N --started ISO`. After it exits 0 and logs the audit, run `shartifact-publish --title "..." --sign-off OUT/REPORT.md`. Give the owner the link; give the audited agent the list of `PARTIAL`, `DROPPED` and `UNVERIFIED` rows to act on.

**Measure and change of course.** Every script run, and every audit, leaves one JSON line in `~/.local/state/auditing-obligations/log.jsonl` (total, a count per verdict, silent drops, unverified share, helpers, rounds, wall minutes). Change course when the `UNVERIFIED` share is over 0.2 in two audits in a row (the probe workers are not reading live state: fix the `check` column or the worker brief), or when a report needs more than two rounds of checks (add the missed item to the writer's checklist). **Way back:** revert the pull request that added this skill (the skill it replaced is in git history).

## Standing audits

A daily audit of the owner's threads, pages and work items keeps one ledger between runs. [scripts/standing.py](scripts/standing.py) does the mechanical part and no judging: `inputs` (the window and the threads, and the steward's model-free check: `"wake": false` when nothing is new, due or unacknowledged), `carry`, `settle`, `ack`, `close ID --why TEXT [--false] [--miss]`. Per run: `inputs`, then steps 1 to 5 above with `OUT/carry.tsv` merged into the register by `merge_obligations.py`, then `settle --out OUT`.

- **Window.** Half-open `[start, end)`. `end` is 24 hours before the run, so every ask has had a day to be done. `start` is the last settled `end`. Every window time is `YYYY-MM-DDTHH:MM:SS.000Z`, like T3's own, so text order is time order and no message is read twice or skipped. The window moves only when `settle` succeeds; a refused settle leaves the ledger and the window as they were.
- **Ledger** `standing/open.tsv` (under the skill's state folder; first line `# window_end=… run_id=… settled_at=…`, so the pointer and the rows commit in one rename). Columns: `id`, `state`, `first_seen`, `last_sent`, `resends`, `pending`, `noticed`, `thread`, the register columns (`source`, `ref`, `time`, `type`, `kind`, `words`, `target`, `check`), `verdict`, `evidence`, `why`. States: `new` (only in `NEW.tsv`), `open`, `tracked` (the probe said `GATED`: silent until it changes), `done` (dropped at settle), `declined`, `false`. Ids are `F<YYYYMMDD>-<n>`.
- **Fold.** A restated ask folds into an existing row only when its `target` text is the same bytes. No fuzzy matching and no keyword rules; extract workers get `OPEN-TARGETS.tsv` and reuse the exact text.
- **Only changes are sent** (`NEW.tsv`): a first-sight finding, a changed verdict, and an `open` finding nobody acted on at 3 and 7 days (`first_seen` is the one clock; a missed day sends once, never twice). A finding sent and not acknowledged (`ack`) goes out again as `redeliver`.
- **Already noticed.** A thread the stuck-thread detector reported (a `watchdog-quiet` row with a `handoff` verdict and a sent notice) holds its finding (`noticed=1`) until its first re-send step.
- **Settle** refuses (exit 1) on a missing verdict, a verdict for an unknown id, a register that leaves out an `open` or `tracked` row (merge `carry.tsv`), a missing `standing-window.json`, or a run folder older than the ledger. A finding closed between `carry` and `settle` stays closed and is not sent. Twice is the same as once: the second call prints `already settled`.
- **Source to thread.** A register `source` may be a `SOURCES.tsv` file (`sources/…`, `<OUT>/sources/…` or its bare name) or an origin. An unknown or ambiguous one maps to no thread and is counted as `unmapped`.
- **Findings go out unvouched** (no vouch step), to the Coordinator only: unvouched leads, check live state before acting.
- **Log** (`log.jsonl`): `standing-settle`, `standing-settle-repeat`, `standing-ack`, `standing-close` (`why`, `false`, `miss`) and `standing-cost`.
- **Way back:** set `enabled: false` on the `steward-obligations` row of the schedule approvals file.
