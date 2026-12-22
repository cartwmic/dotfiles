# token-efficiency

Measures what the Claude Code agent fleet costs at list price, from the session logs in `~/.claude/projects`. Python 3, standard library only. Personal Linux only (`docs/profiles.md`).

```sh
session-cost                         # list-price $/day per seat: last 7 days next to the 7 days before
session-cost --days 3                # windows of 3 days
session-cost --refresh               # run collect.py first, so the last hour is in
session-cost --refresh --workers 8   # the scan uses 4 worker processes; N raises or lowers that
session-cost --since ISO --until ISO # one window, e.g. the published baseline below
session-cost workstreams --since 2026-11-21   # list-price spend per coordinator workstream (below)
```

"List price" is what the tokens would cost at public per-token rates (the table at the top of `analyze.py`). It is a weight for comparing seats and windows, not the subscription bill.

## Spend per workstream

`session-cost workstreams --since DATE [--until DATE]` prints, for every coordinator workstream, requests, input, output, cache-read and cache-write tokens and list-price dollars, by model, with each row's share of the total. `DATE` is a day (UTC midnight) or an ISO UTC time; `--until` defaults to now. It runs `collect.py` first (`--no-collect` skips that), so one run by hand or from any scheduler is enough: this is the way to get fresh numbers on the agent host pod, which has no systemd and so no timer. No model is called.

How a request gets its workstream: its transcript file belongs to a Claude session (a helper file belongs to its parent's session); T3's database says which thread owns that session; the nearest thread at or above it (lineage parent) that a ledger workstream names as its `pane` or `conversation` is the workstream. (The walk up the thread tree is `t3_lineage.py` in `share/workstream-rank`, which `workstream-rank` uses too.) A thread named by two workstreams shows under both names ("A / B"). Requests with no T3 thread, and threads with no workstream above them, have their own `(unmapped)` rows, each with its share and what is inside it (the project folder, or the root thread's title). Nothing is dropped: the rows add up to the `TOTAL`, which equals `session-cost --since X --until Y` over the same window.

- `--t3-db` and `--ledger` default to `~/.t3/userdata/statev2.sqlite` and `~/.local/share/coordinator/ledger.sqlite`. Both are opened read-only.
- Collection rebuilds `usage.sqlite` from the logs this host still has. On the agent host pod that is everything since the pod's first session (2026-11-21T14:06Z); older rows came from the omarchy desktop and live in that desktop's copy of the database.
- Threads that ran on another host are not in this host's T3 database and show as unmapped. Pi, Codex and advisor-tool calls are not counted.
- Every run appends one JSON line to `~/.local/state/token-efficiency/log.jsonl` (run id, window, outcome, seconds, sessions, requests, list $, unmapped share).

## Per-thread usage

`session-cost thread THREAD [--json]` prints the tokens and list-price cost of one T3 thread and its child threads. The `change` workflow calls it once for every agent stage (`--json`), and you can run it by hand on any thread id (a workflow step's `threadId`). It never runs the full-log `collect.py`; it reads T3's database (read-only) and the transcripts of that thread only.

How it finds the numbers: the thread's provider-thread rows in T3's database give the Claude session id (`nativeThreadRef.nativeId`, `driver` `claudeAgent`); `~/.claude/projects/*/<id>.jsonl` and `<id>/subagents/*.jsonl` hold the requests. Child threads (by `lineage.parentThreadId`) are followed. A child with no provider row is an Agent-tool helper: its transcript is already under the parent's `subagents/`, so it adds nothing and is not a gap. A message id seen in several files counts once (`collect.owners`, the same rule `collect.py` uses). Flags: `--t3-db`, `--projects-root`, `--state-dir` (where the action line goes), `--json` (without it, a short plain summary of the same numbers).

Output (`schema: 1`): `requests`, `models`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_5m_tokens`, `cache_write_1h_tokens`, `cost_usd` (the thread's own requests, as `session-cost` counts them), `advisor` (`requests`, tokens, `cost_usd`, `model`: advisor-tool calls, priced by `analyze.advisor_cost`), `cost_total_usd` (= `cost_usd` + advisor), `by_rate` (per `RATES` key: tokens and cost, so any row can be priced by hand: tokens x `analyze.RATES[rate_key]` / 1e6), `child_threads`, `subagent_files`, `files`, `skipped`, `incomplete` (true when `skipped` is not empty), `last_write_age_s`, `rates`.

Null results, never zero: when nothing can be read it prints `{"schema":1,"thread":...,"usage":null,"reason":R}` and exits 0, with R one of `provider-not-claude` (the thread ran on another driver, e.g. a Gemini reviewer; `skipped` names it), `no-thread`, `no-session-file` (no Claude transcript to read, including a thread with no provider row and no Claude descendant), `db-unreadable`. Exit 2 is a usage error; exit 1 an unexpected crash. A child on a non-Claude driver or with no transcript file puts `skipped` and `incomplete: true` on an otherwise good result.

Every call appends one line to `log.jsonl` (`action: "thread"`, thread, outcome, reason, seconds, requests, files, cost, skipped); the folder is made if it is missing.

`change` writes the result to `~/.local/state/agent-ops/workflows.jsonl`: one row per agent stage (`outcome: "usage"`, `stage` the agent step name, `t3_run` the T3 run id, the numbers above, `usage_reason` when null, `reader_ms`), and one `usage-total` row (`outcome: "total"`) per run that ends, with `stages`, `stages_null`, `stages_incomplete`, `null_reasons` and the sums; a completed run's change record has the same total as `usage`. Run names repeat; `t3_run` is the key. A cancelled run writes the stage rows but no total: `jq -s 'map(select(.workflow=="change" and .outcome=="usage" and .t3_run=="<id>")) | map(.cost_total_usd // 0) | add' ~/.local/state/agent-ops/workflows.jsonl`.

Checks (run after the first real `change` run, and again when in doubt):

- Count: the `usage` rows of a `t3_run` equal its agent steps: `sqlite3 -readonly ~/.t3/userdata/statev2.sqlite "select count(*) from workflow_steps where run_id='<t3_run>' and kind='agent'"`. The one explained difference: a plain `agent()` that failed and ended the run (no row for it, and no total); `status='failed'` in `workflow_steps` names it, and `session-cost thread <thread_id> --json` reads its spend by hand.
- Late growth: a few minutes after a run ended, re-run `session-cost thread <thread> --json` on every logged `thread` and compare `cost_usd` with the logged row. More than 2% growth means the transcript was not fully written when the stage ended.
- Nulls: more than 10% of Claude-seat `usage` rows null means fix the reader first. Gemini reviewer rows (`usage_reason: provider-not-claude`) are null by design and are counted apart.

## What runs when

- `session-cost.timer` (systemd user timer, daily at midnight PST = 08:00 UTC, `Persistent`) runs `session-cost.service`: `collect.py`, then `session_cost.py --snapshot`, then `steward-inputs-push`.
- `steward-inputs-push [--dry-run]` copies what the stewards on the agent host pod read from this desktop into `~/omarchy-state/` there: `usage.sqlite` and `log.jsonl` from this tool's state folder, the snapshots, and more. The list, the receipt and the rules are at the top of the command. A copy that fails is an ERROR in the journal and a row in `~/.local/state/agent-ops/steward-inputs-push.jsonl`; it does not fail the unit. A failed snapshot fails the unit and no copy runs. Copies that failed this month (UTC), dry runs left out: `jq -c --arg m "$(date -u +%Y-%m)" 'select((.ts | startswith($m)) and (.dry_run | not) and (.outcome == "failed" or .outcome == "unreachable"))' ~/.local/state/agent-ops/steward-inputs-push.jsonl`.
- Old data says so: `session-cost`, `session-cost --snapshot` and `session-cost workstreams` print a line starting `STALE:` when the newest request in `usage.sqlite` is 36 hours old or more. The age comes from the data, not the file's time, which a copy can change; a host that made no request for 36 hours prints it too. The table also has a `Newest request:` line, which the weekly token report reads.
- Each report, good or failed, adds a line to this host's `~/.local/state/token-efficiency/log.jsonl`, also when `--db` names another database or a time cannot be read. A `report` or `snapshot` line has `db`, `outcome`, `stale`, `error`, `asked` (the options given), `windows` (the times the numbers cover) and, for a snapshot, `output` (the file written). A `workstreams` line has `db`, `outcome`, `error` and the window asked for. When the line cannot be written, the command prints `ERROR: this run is not in the log: ...` and still gives its report.
- `collect.py` reads the logs (read-only) and rebuilds `~/.local/state/token-efficiency/usage.sqlite` (numbers only). It scans with 4 worker processes: the scan waits on the disk, so a pool as wide as the host slows everything else down. `--workers N` changes that (`collect.py`, `rereads.py` and `session_cost.py --refresh` all take it; below 1 is refused). Each run adds one JSON line to `log.jsonl` in the same folder (run id, workers, outcome, seconds, files, requests).
- `session_cost.py --snapshot` writes `~/.local/share/token-efficiency-snapshots/YYYY-MM-DD.json` (PST day). Snapshots are never deleted or rewritten except a rerun on the same day, which replaces that day's file. Each holds the two windows per seat and a per-day, per-seat table, so two dates compare with `jq` even after Claude Code prunes old logs.
- On the agent host pod there is no systemd user manager, so the timer and units are left out (`docs/container-mode.md`); the command and code folder are installed there. Its own `usage.sqlite` covers only the sessions that ran there; the desktop's is `~/omarchy-state/token-efficiency/usage.sqlite`, one copy a day, read with `session-cost --db`.
- The unit logs to the journal: `journalctl --user -u session-cost`. Run it now: `systemctl --user start session-cost.service`.

## Counting rules

- One API request is one assistant message id. Streaming writes several records per id (one per content block); the last wins. An id copied into another file (resumed or moved sessions) is counted once, in the file where it first appears.
- Token kinds stay apart: fresh input, cache write (1-hour and 5-minute), cache read, output. Each kind is priced at its list rate; Haiku has a short-context and a long-context rate (over 100K prompt tokens).
- Seat comes from the `Seat:` line of a session's first prompt, then from known brief openings. Agent-tool helpers with no seat line are "helper of <seat of their session>".
- Days are PST (UTC-8).
- `$/day` = a window's list $ divided by the days between its first and last request. That is the divisor `analyze.py` uses for "per day", so `session-cost --since ... --until ...` matches a published baseline.
- Advisor-tool calls sit outside the normal usage fields; `analyze.py` reports them in their own table and `session-cost` leaves them out. `session-cost thread` prices them apart (`advisor.cost_usd`, `analyze.advisor_cost`).
- A request's cache write is split into 1-hour and 5-minute parts. When the top-level split covers only part of the lump (the rest sits in a later `message` iteration), `collect.scan` takes the missing part from those iterations; a lump with no split at all goes to 1 hour when the request asked for it, else 5 minutes.

## Coverage

- Logs are complete from 2026-11-11 18:00Z (`COMPLETE_FROM` in `analyze.py`), when the fleet moved to this Linux machine. The first complete PST day is 2026-11-12. `session-cost` counts nothing before that and says so.
- Before that the fleet ran on the Mac. Only sessions that were moved over are here (roughly 40% of requests).
- Pi and Codex are outside `collect.py`.

## Full tables (`analyze.py`, `rereads.py`)

```sh
python3 collect.py                                   # logs -> ~/.local/state/token-efficiency/usage.sqlite
python3 analyze.py --since ISO --until ISO           # every table: by seat, model, day, prompt size, cache rewrites, tool results...
python3 analyze.py --since ISO --until ISO --json out.json > out.md
python3 rereads.py --json rereads.json > rereads.md  # cache read split by what is re-read, and avoidable re-reading
```

`baseline-linux-era.md` is the published baseline: 2026-11-11T18:00Z to 2026-11-13T01:14Z (31.1 hours, 1.30 days), made with `analyze.py --since 2026-11-11T18:00:00Z --until 2026-11-13T01:14:00Z`. Its "per day" figures are the window divided by 1.30, not calendar days. Compare a later run on whole PST days (`--since`/`--until` at 08:00Z) or on per-request figures (average prompt, cache read per request, median smallest prompt per seat).

- The tool-result, Bash, hook and repeat-read tables count whole transcript files of sessions active in the window. They shift when `collect.py` is re-run on sessions that are still going. The request-level tables do not.
- Tables that size text convert characters to tokens at a fixed ratio named in the table title. The true ratio measured on two real first requests was about 2.85 characters per token, so chars/4 figures understate by about 40%.
- `rereads.py` rebuilds what was in the prompt at each request and shares that request's real cache-read tokens over the pieces by size (text at 3 characters per token, model output at its real token count). Totals add up to the real cache read; shares inside a request are estimates. "Avoidable" rows are proxies (age in requests, size over 2K tokens, repeats, one-reply acknowledgements) and overlap.

## Tests

`tests/session-cost` (run: `python3 -m unittest discover -s tests/session-cost`) builds a small hand-written set of Claude Code logs, runs `collect.py` and `session-cost` on it and checks hand-computed dollars. `test_workstreams.py` adds a small T3 database and ledger and checks which workstream each session lands on; its red control runs the same check against the old rule (the workstream of the lineage root) and expects it to fail. `test_steward_inputs_push.py` runs the copy with the real rsync against a stand-in for kubectl that keeps the pod's side in a scratch folder.
