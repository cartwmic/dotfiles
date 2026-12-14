# Obligation kernel

A pure library (`kernel.ts`) and a command-line entry (`cli.ts`) that decide whether a contract's rows are proven by evidence. Nothing calls it yet. It is not deployed or wired into the change or merge gates.

## Verdicts

- `holds`: every row has enough independent, ok evidence.
- `unproven`: a row lacks valid evidence (missing, skipped, errored, stale-tree, moved-base, truncated, invalid-citation, author-produced or watched-path-changed).
- `violated`: a judge recorded a `fail` verdict.

`evaluate()` is the only place that builds `holds`. Every other path returns `unproven` or `violated`.

## Causes

Each evidence item stops at the first failing check, in this order:

1. `author-produced`: the producer is missing, not a string, empty, or the target author. An empty or missing producer counts here because evidence that names no producer cannot be shown to be anyone's but the author's.
2. `errored`: status is `degraded` or `error`, or the exit code is not 0.
3. `missing/no-command`: a static or observe item has no command.
4. `truncated`: the command was cut or the record is incomplete.
5. `missing/no-tree`, or `missing/no-head` for a judge item.
6. `stale-tree`: a recorded tree or head differs from the target.
7. `moved-base`: a recorded base differs from the target base.
8. `missing/no-exit`, then `missing/no-skip-count`.
9. `skipped`: the skip ids must be one per skipped test, distinct, nonempty strings, and all in the row's `allowed_skips`. A zero count with ids, or ids that are not a list, is refused too. A missing list with a zero count is valid.
10. `missing/not-covered`: a required path is not in `covered`.
11. `missing/no-digest`, then `watched-path-changed` for an observe item.
12. Judge items: `missing/no-verdict`, `violated` on `fail`, `missing/unknown-field` for any other verdict, then `invalid-citation`.
13. Owner items: `missing/owner-<answer>` unless the owner source verifies the reference.
14. Last: `missing/unknown-kind`, `missing/kind-mismatch`, then `missing/unknown-field` for a field outside the item's kind.

A row with no items is `missing/no-evidence`. A row with too few distinct ok producers is `missing/too-few-producers`.

## Owner rows

Owner rows go through one interface, `OwnerSource.verify`. The only adapter, `ownerNone()`, answers `unavailable`, so no owner row can hold and no replay asserts an owner pass. Tamper-evident records are the planned later step. They are not tamper-proof: an agent with the owner's credentials could write a matching record.

## Replay r6 is tuned

Guard-log rows hold no session id. The r6 replay shows that a denial happened in a window, not which session caused it. Session attribution is a later step.

## Command line

```
cli.ts evaluate --contract C.json --evidence E.json --target T.json
cli.ts freeze   --contract C.json --sentences S.json
cli.ts amend    --contract C.json --deltas D.json
```

- `REFUSED row=<id> causes=<cause>[/<detail>],...` and `VIOLATED row=<id>` for each unproven or violated row.
- `VERDICT holds|unproven|violated` is the last line of `evaluate`.
- `FROZEN <sha256>` or `REFUSED freeze uncovered=<n>` for freeze; `ACCEPTED delta=<i>` or `REFUSED delta=<i> reason=<reason>` for amend. Each delta names its `author`; an untyped rewrite is refused. `amend()` in the library also returns a detail when one exists (for example, the dropped row ids); the CLI prints only the reason. An edit that weakens a standing row's proof (kind, lower quorum, a dropped covers or watched entry, an added allowed skip, or `legacy_review_ok` turned on) is `proof-downgrade` unless the owner is verified.
- `BAD-INPUT <detail>` for `bad-json`, `no-file`, `unknown-cmd`, `bad-args` or `log-write`. Malformed input shape also gives `bad-json`: a contract without `schema` 1, a `not_rows` list that is missing or holds an item that is not an object, a `rows` list that is empty or holds a row without a string `id` or an object `proof`, a row proof whose `covers`, `watched` or `allowed_skips` is present but not a list, or whose `min_producers` is present but not an integer, a target without string `head` or `author`, or with a `tree` or `base` that is present but not a string, evidence that is not a list of objects, or `sentences` or `deltas` that is not a list. Other field types inside a row or an evidence item are not bad input; `evaluate` refuses them with a named cause.

Exit codes: 0 holds or accepted; 1 evidence refused (unproven, violated, or a refused freeze or amendment); 2 malformed input, which is any `BAD-INPUT` line, including a log that cannot be written (it prints only `BAD-INPUT log-write`).
Digest: `FROZEN` and each `contract_sha256` in a measure are one value, the SHA-256 of the contract after parsing and `JSON.stringify` (file whitespace is not part of it; key order is kept as written). Each call appends one JSON line to `$OBL_LOG`, else `$XDG_STATE_HOME/agent-harness/obl.jsonl`, else `~/.local/state/agent-harness/obl.jsonl`.

## Way back

Nothing is deployed or wired, so `git revert` of the merge commit removes every effect.
