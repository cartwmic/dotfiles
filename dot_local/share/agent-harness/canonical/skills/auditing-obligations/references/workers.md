# Worker prompts

Three kinds of worker, all read-only, all started with the cheapest agent that can read (Claude Code: `subagent_type: reader` for files, `general-purpose` with `model: haiku` where a command must run; the `scout` seat, Haiku 5.5 xhigh). Every prompt starts with the seat line (`Seat: scout, <model>.`) and the shell rules. A worker writes only the one file it is told to, calls no tool that asks the user anything, and changes nothing it reads. At most ten at once; save each worker's file before the next wave. A reading helper has no file-writing, T3, Plane or memory tools: write your one file with the shell, and read a T3 thread with `t3 thread show`. A row that only Plane or memory can prove is `UNVERIFIED`; the auditing agent opens it.

## Extract (one worker per `sources/*.md` file)

> Read <file> whole. Find every obligation in it, explicit and implicit (see references/obligations.md: intent, idea, ask, decision, promise, expectation), from every speaker. Write rows to <OUT/extract/NAME.tsv> with the header of OBLIGATIONS.tsv and an empty `id`. One row per thing to check; a sentence with three asks is three rows. `words` is the exact quote. `target` is what it is about, in the words the author would use, the same text each time for the same thing. `check` is how live state can be read to tell. Do not judge whether it is done. Do not skip a quiet part: a condition inside a sentence, a question that is a preference, a "for now", an offer never taken up, a promise to tell someone. An agent's claim that something is done is a promise to check, never a fact.

Then `merge_obligations.py OUT/extract/*.tsv --out OUT/OBLIGATIONS.tsv`.

## Probe (one worker per `shard-NNN.tsv`)

> Read <shard file>: each row is an obligation; all rows share a target, or a few targets, so read each target once. For **every** row, read the live state now, using its `check`, and write a row to <OUT/verdicts/shard-NNN.tsv> with the header `id verdict probe probed_at evidence`. Never trust a closeout, a report or the transcript: they are the claim, not the proof. `DONE` only when the live read shows the obligation met, and `probe` names the read and `probed_at` is its time. If you did not or could not read it, write `UNVERIFIED` and say why; do not guess. Name the gate for `GATED`. Every id in the shard gets exactly one row; a row you leave out is a silent drop and the coverage check fails the audit.

The probe worker may run read-only commands (`git`, `gh pr view`, `curl` a GET, `kubectl get`, a file read). It may not write, merge, comment, restart or publish anything, and may not call a tool that asks the user. An obligation it cannot read with read-only means is `UNVERIFIED`.

## Evidence batch (for you, the auditing agent)

A worker's `DROPPED` or `UNVERIFIED` on a row that matters is opened by you before it stands. A worker's `DONE` whose probe is thin (a single `ls`, a title match) is opened for a sample: at least fifteen `DONE` rows, weighted to targets with few probes.
