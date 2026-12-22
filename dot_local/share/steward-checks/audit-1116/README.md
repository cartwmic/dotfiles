# Token audit scripts (audit-1116)

Four pieces that measure where tokens, cost and time went over a window of agent work. They run by hand on the desktop: the weekly steward `steward-retro-token-audit` runs on the agent host, which has no copy of what they read, and uses `session-cost` instead. They only read: transcripts under `~/.claude/projects`, the T3 database `~/.t3/userdata/statev2.sqlite` and the review logs under `~/.local/share/agent-traces/emitted/review`. They depend on nothing in the coordinator checkout.

A thread's seat (lead, builder, reviewer, planner) comes from one rule, shared with the daily check of dropped asks: `thread_seats.py` in the auditing-obligations skill. `lead_rule.py` loads it, and every script stops if it is missing.

Run each script as `python3 <path>` (no `chmod` needed). Python 3 standard library only.

## Output

Every piece writes to its own folder under one root. The root is `$AUDIT_OUT`, or `~/.local/state/steward-checks/audit-1116` when that is unset. `--out DIR` overrides one piece. Nothing is written next to the scripts.

| Piece | Output folder |
|---|---|
| A, spend map | `$AUDIT_OUT/spend-map` |
| B, rework | `$AUDIT_OUT/rework` |
| C, time | `$AUDIT_OUT/time-map` |
| D, instructions (all four D scripts) | `$AUDIT_OUT/instructions` |

## Window

`--start` and `--end` are ISO times in UTC, for example `2026-12-01T00:00:00Z`. For the weekly run, pass the 7 days ending now. Run the same scripts again for the 7 days before that to get a "before".

`AUDIT_COMPLETE_FROM` (an ISO time, optional) starts the "complete" window, for a span where older transcripts are only partly on this machine. Unset, the "complete" window is the whole window and the two agree.

Two optional name settings keep a private name out of the scripts: `AUDIT_OWNER_NAME` is the owner's first name as it appears in transcript text. Unset, the rules that look for it are skipped.

## Run order

1. `A-spend-map/spend_map.py --start S --end E` writes `requests.jsonl.gz`, `requests.sqlite`, `tables.md`, `queries.md` and `summary.json`. It also scans from the baseline window start (2026-11-11), so it reads every transcript since then.
2. `B-rework/rework_run.py --start S --end E` runs `rework_scan.py` (a slow single pass over the transcripts, kept in `scan.sqlite` and skipped when the window is unchanged; `--rescan` forces it), then `rework_analysis.py`. `--limit-files N` scans only N files.
3. `C-time/time_map.py --start S --end E` calls `t3_snapshot.py` and `scan_transcripts.py`, then asks `gh` for merged PRs. `--fresh` redoes the cached stages.
4. `D-instructions/instruction_load.py --start S --end E`, then, from the folder it wrote:
   - `D-instructions/session_start_cost.py`
   - `D-instructions/fixed_cost_from_requests.py` (reads `requests.jsonl.gz` from step 1)
   - `D-instructions/compliance_grep.py --start S --end E`

`session_start_cost.py` and `fixed_cost_from_requests.py` take their window from `summary.json` in the D folder unless `--start`/`--end` are given.

## Not here

The Nov-16 report's hand checks, its cross-piece scripts and its published results stay in the old workspace. A step that needed the coordinator (the ledger, the playbook command, the agent-kit tags) is gone, and so is its output.
