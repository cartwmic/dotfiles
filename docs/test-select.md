# test-select: row shapes and switch-off

> **Status: live for dotfiles runs.** `dot_t3/workflows/change.ts` runs the `test-select` step on dotfiles runs (remote `cartwmic/dotfiles`). Other repos get no step and no row. Each change run gets one test turn (`scripts/test-changed --plain`, then `--commands`, or the full check) and one row. Fix turns re-select on the whole diff (`--plain <baseSha>` before each fix brief): a refusal there means the full check. Assess turns do not re-select: an assess turn is read-only (plan mode, "do not edit files and do not commit") and runs no tests, so it gets no list. The approved plan also named assess re-selection; this run leaves it out, because nothing an assess turn does can run a suite. The full check is one command, word for word: `kgate --cpu 4 --mem 4Gi --mem-limit 6Gi --wait 1800 -- scripts/ci-linux.sh` (docs/kgate.md lines 77-80; `ci-linux.sh` shards inside the pod). The builder does not choose its form.

Dotfiles change runs (`dot_t3/workflows/change.ts`) run only the suites `scripts/test-changed --plain` selects, or the full check (`scripts/ci-linux.sh`, on kgate) when it refuses. This page is the contract for the log rows the run writes and reads. Owner intent: selective tests, approved 2026-12-12 (design card `selective-tests-design-20261211`, page v6).

## Rows

All rows go to `~/.local/state/agent-ops/workflows.jsonl`.

### `test-select` (one row per change run that reaches selection)

Written by `change.ts` once, after the builder's test turn. It holds the decision and the timing together.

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
| `seconds` | wall-clock time around the builder's test turn (the turn that runs the list or the full check), measured after selection, so it does not include `select_seconds` |
| `full_baseline_seconds` | median `seconds` of the last 3 earlier `test-select` rows with `outcome` `full` or `off`; `"unknown"` when there are none |
| `selected_head` | the commit the list was made for |
| `head` | `HEAD` after the test turn (a fix the turn commits makes this differ from `selected_head`) |

**Why the turn is the `fix` stage limit, stated:** the intent bans a new stage limit, and no `test-run` key exists; the test turn uses the `fix` limit.

**Deviation from intent item 5, stated:** intent item 5 names one row with `seconds` and `full_baseline_seconds`. This is that one row. Nothing else is written for timing.

**Known gap, stated:** a test turn that times out (the `fix` stage limit, 30 min) or errors never reaches the row write, because no step runs after an agent turn fails. Such a run has no `test-select` row. The existing timeout path handles the run. The report cannot count it. This is the owner's single-row decision; a second row would fix it and is not in this run.

**Replay (changes nothing in the repo; logs each run):** `scripts/test-select-replay -n N` replays the plain selection on the last N commits of origin/main, with and without the docs rule, and prints the docs-only commits and a grep of tests/. It counts commits, not list calls, so it is approximate beside the 40.4% baseline (list calls). Each run appends one JSON line to `$XDG_STATE_HOME/test-select/replays.jsonl` (when, the origin/main commit, the counts with and without the docs rule, seconds).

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

## Switch-off numbers

Read them with `scripts/test-select-report` (read-only; it prints both numbers, or `unknown`). It reads `workflows.jsonl` and the plain-mode refusal rate from `runs.jsonl`.

- **Coupling misses:** 2 or more `select-miss` rows with `proven: true` in any 20 consecutive `selective` changes: switch off. A miss counts against the selection of its run whose `selected_head` or `head` is its `selective_head` (the newest selection of that run when it names none); run names can repeat, so the name alone never spreads one miss over several selections.
- **Saving:** median saving over the last 20 `test-select` rows under 60 s: switch off. Refusals count as negative. The report subtracts as exact decimals, so a saving of exactly 60 s is not below 60.

## Ways back

- `CHANGE_TEST_SELECT=off` (from PR 2 on): the step runs the full check every time and logs `outcome: off`.
- Revert PR 2, the one that wires the step in. PR 1 is inert tools and needs no way back.

## Not in this doc

- The full-suite-per-PR rule (playbook fab9b713) is unchanged.
- `loop-engine`, agent-kit, coordinator and homelab-v2 are not in scope; selection is dotfiles-only.

## Replay of the docs rule (read with `scripts/test-select-replay -n 344`)

Run on the last 344 non-merge commits of main before this change. It counts commits, not list calls, so it does not compare directly with the 40.4% baseline (139 of 344 list calls in `runs.jsonl`).

- With the docs rule, 209 of 344 commits refuse (60.8%): 128 `shared`, 49 `only-full`, 32 `unmapped`. Without the rule the counts are the same.
- Of the 11 commits that touched `docs/plans/` or `tests/README.md`, none changes result with the rule: 2 already select, 6 are refused as `shared`, 3 as `unmapped`. The rule loosens nothing in this history and, in it, newly selects nothing. It stays because a mixed change with these files now selects the code suite instead of refusing `unmapped`.
- The grep of tests for reads of the two paths (every file type) names only the tests of this selector, the replay and `tests/deriving-readable-docs/test_uncited.py`.
- The rule is exact: `docs/plans/` as a prefix, `tests/README.md` as the whole path. a backup copy of the README (the name with `.bak` added) is an unknown file and refuses `unmapped`. A test that wrote that name out would count as its reader, so the test builds it from parts.
