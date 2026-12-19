# Historical test selection records

The change workflow has retired. These fields describe its old logs. For local suite selection use `scripts/test-changed --plain` or `--commands`.

## Rows

All rows go to `~/.local/state/agent-ops/workflows.jsonl`.

### `test-select` (one row per change run that reaches selection)

The workflow recorded the decision and timing after the builder’s test turn.

| field | meaning |
|---|---|
| `utc`, `workflow` (`change`), `run`, `stage` (`test-select`) | as every row |
| `outcome` | `selective` (only the listed suites ran), `full` (the full check ran: refused, errored, or selector missing) or `off` (`CHANGE_TEST_SELECT=off`) |
| `mode` | `on` or `off` |
| `selected` | suite folders that ran (`[]` when `full` or `off`) |
| `commands` | the `folder<TAB>command` pairs the builder was given, in order |
| `refused` | `true` or `false` |
| `reason` | `null`, `shared`, `unmapped`, `only-full`, `empty`, `error` or `missing-script` |
| `reason_paths` | the changed paths that caused the refusal (`[]` when not refused) |
| `skipped_slow` | slow folders named and not run |
| `slow_kept` | slow folders kept because skipping would leave nothing |
| `unmeasured` | folders with no seconds row (they run and are named) |
| `select_seconds` | time the selector took |
| `seconds` | wall-clock time around the builder's test turn (the turn that runs the list or the full check) |
| `full_baseline_seconds` | median `seconds` of the last 3 earlier `test-select` rows with `outcome` `full` or `off`; `"unknown"` when there are none |
| `selected_head` | the commit the list was made for |
| `head` | `HEAD` after the test turn (a fix the turn commits makes this differ from `selected_head`) |

**Deviation from intent item 5, stated:** intent item 5 names one row with `seconds` and `full_baseline_seconds`. This is that one row. Nothing else is written for timing.

**Known gap, stated:** a test turn that times out (the 1,800 s `test-run` limit) or errors never reaches the row write, because no step runs after an agent turn fails. Such a run has no `test-select` row. The existing timeout path handles the run. The report cannot count it. This is the owner's single-row decision; a second row would fix it and is not in this run.

**Saving per row** (read by the report, not written):
- `selective`: `full_baseline_seconds - seconds`.
- `full`: `min(0, full_baseline_seconds - seconds) - select_seconds` (always negative).
- `off` and `unknown` baselines: left out of the saving.

### `select-miss` (written by the triage agent, not by code)

A triage agent appends this row when a full run fails on something the selective run passed. No script writes it in this run: the owner dropped the miss writer. `proven` is that agent's verdict.

```json
{"utc": "...", "workflow": "change", "run": "<run id>", "stage": "select-miss",
 "outcome": "proven" | "dismissed", "selective_head": "<sha>", "full_head": "<sha>",
 "failing_suite": "tests/<folder>", "failing_test": "<name or unknown>",
 "proven": true | false, "verdict_by": "<who>", "note": "<why>"}
```

`proven` is the verdict; `outcome` mirrors it (`proven` when true, `dismissed` when false).
