---
name: auditing-dropped-asks
description: Use when an owner asks what was dropped, forgotten or left half done in an agent session or a stretch of days, for a periodic gap audit of a lead's or coordinator's session, or before a hand-over. Audits one session record (Claude Code, Codex, Pi, Cursor or Antigravity) on both ends (what the owner said, asked or implied; what the agent promised, claimed or told them) with scripts that cut the record, tie the owner's statements to the coordinator's ledger, and count and cross-check the report, and with briefs for cheap reader agents, three fresh checks (recall, precision, facts) and a repair. Not for reviewing a pull request (reviewing-prs) or retro-ing one failure (correcting-repeated-mistakes).
---

# Auditing dropped asks

A session is too long for one agent to read. Scripts do the deterministic work (cut the record, join to the ledger, count, cross-check, tie a verdict to the bytes it read). Cheap read-only helpers gather. You, the auditing agent, cluster, open the evidence and judge. Fresh agents check the report; another agent repairs it; `vouch` records it. Nothing here changes the repository, the ledger or any page: you write only in the output folder.

**Inputs:** the session record path, the window (`--from`/`--to`, `--hours N` or `--whole-session`), the workstream name, an output folder `OUT`. The scripts are in `scripts/` (run `python3 -I <skill>/scripts/<name>.py --help`).

**Sources.** Five kinds of record are read, each by one small reader: Claude Code (`~/.claude/projects/<folder>/<session>.jsonl`), Codex (`~/.codex/sessions/.../rollout-*.jsonl`), Pi (`~/.pi/agent/sessions/--<path>--/*.jsonl`), Cursor (`~/.cursor/projects/<folder>/agent-transcripts/<id>/<id>.jsonl`) and Antigravity (`<data folder>/brain/<id>/.system_generated/logs/transcript.jsonl`). Point `cut_window.py` at the file; it finds the kind itself (`--kind` overrides), and refuses a file of no known kind with exit 2 and the list. Only Claude Code was proven on a real session; the other four were proven on fixtures written from documentation or source, so read `REFUSED.tsv` after the first cut of one. Where each record lives, its format version, what each reader was proven on, and why T3's own record is not used are in [references/sources.md](references/sources.md). Gather helpers: use the `reader` helper type where the harness has it, else its cheapest read-only agent. The ledger join needs the coordinator's `ledger` command; on a machine without it, say so in the report.

## What the owner required (each is a script check or a step below)

| Guarantee | Carried by |
|---|---|
| Ledger first: the first number is how many of his statements have no ledger row | [scripts/ledger_join.py](scripts/ledger_join.py), step 2 |
| Both ends: what he said, asked or implied, and what the agent promised, claimed, asked or admitted | [references/audit-brief.md](references/audit-brief.md) |
| No single agent reads everything: a script cuts, cheap readers gather one chunk each | [scripts/cut_window.py](scripts/cut_window.py), [references/gather.md](references/gather.md) |
| Helpers are read-only, call nothing that asks the user, and a "found nothing" never settles a verdict | [references/gather.md](references/gather.md) |
| Counts come from the register by script; every file agrees with the script | [scripts/count_register.py](scripts/count_register.py), [references/register.md](references/register.md) |
| Live state is stated with the time it was read; a later change is listed apart | [references/register.md](references/register.md) |
| Three fresh checks, a repair by another agent, then checks again, to convergence | [references/checks.md](references/checks.md), [references/repair.md](references/repair.md) |
| `vouch` records the report; the owner sees it only when `vouch verify` passes | [scripts/check_verdict.py](scripts/check_verdict.py), [scripts/log_audit.py](scripts/log_audit.py) |
| The audited agent does not repair its own audit unseen; a reader checks that repair harder | [references/repair.md](references/repair.md) |
| A one-page for the owner, the findings, the register, and what the audited agent should now do | [references/audit-brief.md](references/audit-brief.md), [references/register.md](references/register.md) |

## Steps

1. **Cut.** `cut_window.py RECORD OUT/chunks --hours 24` (or `--from ISO --to ISO`; a time with no zone is UTC; the window includes its start and excludes its end). It prints the resolved window, the kind it found and the counts, with the number of refused lines (named in `REFUSED.tsv`). A Cursor record in the common shape has no times: use `--whole-session`, whose headings say `no time`. A resumed session or a helper's side record is a separate file: cut each with its own run into its own folder (`OUT/chunks-2`). Fix a wrong split of owner and agent turns with `--agent-prefix REGEX` and cut again into the same folder: the new cut replaces the earlier one there.
2. **Ledger first.** `ledger_join.py dump OUT/ledger`, then `ledger_join.py join --statements OUT/chunks/STATEMENTS.jsonl --ledger-dir OUT/ledger --out OUT`. Add statements made elsewhere (answers on pages) as another JSON-lines file of the same shape. The printed `Join:` line is the first number to report: statements with no ledger row, out of those that could be joined (and how many were too short). Pull request notes cannot be listed from the ledger and are not joined. Read the unlinked statements first.
3. **Gather.** Follow [references/gather.md](references/gather.md): one helper per chunk file, every chunk, saved to `OUT/gather/` before the next wave.
4. **Register.** Merge the gathered rows into `OUT/REGISTER.tsv` (columns and verdicts in [references/register.md](references/register.md)). Then the evidence wave and your judgment, as in [references/audit-brief.md](references/audit-brief.md). Read the evidence for every row you would call anything but done.
5. **Reports.** Write `DROPPED.md`, `DROPPED.tsv` and `ONE-PAGE.md`. Run `count_register.py OUT/REGISTER.tsv --table OUT/DROPPED.tsv --report OUT/DROPPED.md --one-page OUT/ONE-PAGE.md --join OUT/JOIN.tsv` until it exits 0. Work through the writer's checklist in [references/repair.md](references/repair.md) before handing over.
6. **Record and check.** `vouch add FILE --by WRITER --level sign-off` for the report and the one-page, with no checks recorded. Fresh readers make the three checks ([references/checks.md](references/checks.md)); each writes a verdict file; record it with `vouch run recall FILE --by READER -- python3 -I scripts/check_verdict.py recall {file} VERDICT --writer WRITER`. A failing check goes to a repair by another agent ([references/repair.md](references/repair.md)), then fresh checks again. `vouch` is on the search path or at `~/.local/share/agent-kit/node_modules/@cartwmic/agent-kit/dist/vouch/cli.js` (run with `node`). `vouch` has no command that records a reader's judgment yet; `check_verdict.py` is that command until it does.
7. **Hand back.** Only when `vouch verify` passes for both files: `log_audit.py --register OUT/REGISTER.tsv --join OUT/JOIN.tsv --window OUT/chunks/WINDOW.json --helpers N --rounds N --started ISO --report OUT/DROPPED.md OUT/ONE-PAGE.md`. It appends the audit's line to `~/.local/state/auditing-dropped-asks/log.jsonl` (window, statements on each side, statements with no ledger row, helpers, rounds, wall time). Give the owner the one-page; give the audited agent the list of what to do now.

**Change of course:** more than two rounds of checks on a report means the writer's checklist ([references/repair.md](references/repair.md)) is missing something: add it. **Way back:** revert the pull request that added this skill.
