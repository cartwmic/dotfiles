# Obligation kernel

A pure library (`kernel.ts`) and a command-line entry (`cli.ts`) that decide whether a contract's rows are proven by evidence.

## Callers

- No workflow writes the open-item store. The Watchdog runs `obl open --json` to list open items. On personal installs the change workflow launches `proof_receipt.py`, which sends `proof_run.py` to the isolated worker. The shared `suite-receipt` command is unchanged.
- The `obl` command runs the installed `cli.ts` with Node. The merge gate does not yet evaluate the full obligation set.
- `record.ts` builds `contract.json`, `evidence.json`, `target.json` and `owner-answers.json` from one change record. It evaluates the installed suite applicability policy from `../workflow_clients/suite-proof.ts` against `repoSlug(origin)` and `git diff --name-only --no-renames -z <baseSha>^{commit} <prHead>^{commit}`: when required, the `suite` row is included (and missing/invalid evidence prints `HINT suite: run <command>` to stderr); when omitted, the `suite` row is left out (never manufactured) while any claimed `suiteProof` is still validated and refused if invalid. Unreadable repo, diff or policy exits 1 (`BLOCKED repo-unknown`, `suite-diff-unreadable`, `suite-policy-invalid`). Every call appends one JSON line to `$XDG_STATE_HOME/agent-harness/obl-record.jsonl` (else `~/.local/state/agent-harness/obl-record.jsonl`) with `utc`, `action_id`, `run_id`, `record`, `pr_head`, `repo`, `base`, `tree`, `bar`, `mode`, `suite_policy` (`{ result, suite, command, reason }`), `exit`, `outcome`, `cause`, `duration_ms`, `rows`, `notes` and `owner_ref`.
- The shared container checks in `validate.ts` are run by the CLI before any evaluation. Nothing else imports them yet.
- Install: personal profile only. The root `.chezmoiignore` block "The obligation kernel" and the `docs/profiles.md` row gate the folder and the command. `chezmoi managed` lists both on personal and neither on axon-work-computer.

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

Owner rows go through one interface, `OwnerSource.verify`. Without `--owner-answers`, the adapter is `ownerNone()`, which answers `unavailable`, so no owner row can hold and no replay asserts an owner pass. With `--owner-answers FILE` (see "Owner answers" below), `owner-answers.ts` decides each row.

## Owner answers (`--owner-answers`)

`evaluate`, `amend`, `chain` and `waive` take `--owner-answers <file>`. The file is written by `owner-answers` (`dot_local/bin/executable_owner-answers`, personal profile only), which copies fields from T3's store read-only and decides nothing. `owner-answers.ts` is the adapter and the only place that decides. `cli.ts` loads it lazily, only when the flag is passed. Without the flag nothing changes.

File schema 1, exactly as the intent gives it:

```
{"schema":1,"answers":[{"ref":"t3:<runId>:<stepName>","choice":"approve","openedAt":"<utc>","answeredAt":"<utc>",
  "answeredBy":"<name>","session":{"id":"<id>","deviceType":"mobile|desktop|<other>"} | null,
  "ownerMessage":{"id":"<id>","createdBy":"user|agent","creationSource":"mobile|web|mcp|server","createdAt":"<utc>","text":"<text>"} | null}]}
```

An owner row holds if and only if `choice` is `approve` and one of these is true:

1. **He answered the card himself.** `session` is present and `deviceType` is `mobile` or `desktop`.
2. **He typed it in chat and Main relayed it.** `ownerMessage` is present, `createdBy` is `user`, `creationSource` is `mobile` or `web`, `createdAt` is after `openedAt` and before `answeredAt`, and the text contains "approve" (any case).

Any other row is unverified, and the kernel reports `missing/owner-unverified`. Also unverified: an answer with `answeredBy` null (a pending-request answer records no actor and never counts, whatever else it carries); a row with a missing, wrong-typed or invalid time (only that row; the file still loads); and a repeated `ref`. Times compare as UTC instants, so `...18.123Z` sorts before `...18.5Z`. A file that is missing, not JSON, not schema 1, or has no `answers` list is a bad input (exit 2, `BAD-INPUT owner-answers-<reason>`). If the adapter cannot be loaded, the command exits 3 `EXECUTION-FAILURE owner-adapter-load`. An agent answer carries no session (0 of 1,200 in the store, 2026-12-16), and `createdBy=user` alone is not enough: 18 agent-written questions carry it with `creationSource=server`.

Waiver answers (verified only when a `(row, head)` binding is supplied) follow stricter rules while preserving ordinary `approve` behavior (including direct mobile/desktop session approval and multiple `approve` cards sharing one `ownerMessage.id`):

- `choice` must be `waive` or `override`.
- `ownerMessage` must be present (session-only waivers are always unverified) with `createdBy: "user"`, `creationSource` in `mobile|web`, `createdAt` strictly between `openedAt` and `answeredAt`, and its exact `ownerMessage.id` passed via `--owner-message` (card-reference-only lookups fail).
- `ownerMessage.text` (trimmed outer whitespace, optional single trailing period) must be the exact whole-message command `waive <row> on <head>` or `override <row> on <head>` with case-sensitive `row` and `head` (rejecting extra prose, questions, negations, and extra targets). Optional explicit `row`/`head` fields on the answer row must match when present.
- Any duplicate `ref` or `ownerMessage.id` across `answers` (including malformed rows) poisons waiver verification for that entry.

The exporter (`owner-answers --store <statev2.sqlite> --out <file> [--since <utc>] [--ref <ref> ...]`) opens the store with `mode=ro` only. Exit 0 written, 1 store unreadable or its tables missing, 64 usage. Each call appends one JSON line to `OWNER_ANSWERS_LOG` (default `~/.local/state/agent-harness/owner-answers.jsonl`): `id`, `utc`, `action`, `duration_ms`, `outcome`, `rows`. Set `OWNER_ANSWERS_LOG` to a scratch path for hand proofs.

`decision-answer send --owner-message <id>` puts the id of Michael's chat message into the answer as `ownerMessage`. T3 keeps the extra key with the answer. The first live Main relay that carries an id shows it in the store; until then this is read from T3's code, not seen on a live relay. Tamper-evident records are the planned later step. They are not tamper-proof: an agent with the owner's credentials could write a matching record.

## Replay r6 is tuned

Guard-log rows hold no session id. The r6 replay shows that a denial happened in a window, not which session caused it. Session attribution is a later step.

## Rulings

A ruling is an operational decision recorded once, for example "the #6299 revert is final". It is stored in the contract's `rulings` list (`Ruling` in `kernel.ts`: `id`, `text`, `text_sha256`, `scope: "decision"`, `by`, `created_at`, optional `reason` and `ref`). A ruling adds no row, so it cannot change a verdict on its own. `record.ts` always writes `rulings: []` to `contract.json`, and copies any `rulings` from the change record through `addRuling()`. A bad entry or a `decision-scope` collision stops the record before anything is written.

Authority (`cli.ts`, `authorizeRuling`), checked from the environment of the call:

- **Pinned Main thread:** `T3CODE_THREAD_ID` equals the id in `$XDG_STATE_HOME/agent-ops/main-thread-id`, or the canonical Main id when that file does not exist. The recorded `by` is `main:<id>`.
- **Michael, direct shell:** no `T3CODE_THREAD_ID` and no agent-session marker (Claude Code, Codex, Pi, Antigravity, T3 or seat variables). The recorded `by` is `michael`.
- **Always refused:** worker seats (`COORDINATOR_SEAT` or `T3_SEAT` not `main`), any other T3 thread, and any non-T3 agent session. A ruling never uses the `createdBy=user` owner proof, so `owner-answers.ts` is not loaded for it.

`kernel.ts` refuses, with `reason=decision-scope`, any `scope: "decision"` row, delta or ruling that would remove or weaken an `owner` or `standing` row, or reuse one's id. The check runs before the owner check, so a verified owner does not lift it.

## Waivers

A waiver (`Waiver` in `kernel.ts`: `row`, `head`, `reason`, `followup`, `owner_ref`, `author`, `utc`) is a Tier 1 (Michael-only) override pinned to one named row and one commit `head`. `obl waive` requires `--reason` (nonempty) and `--followup` (checked purely by shape in `kernel.ts`: a GitHub issue URL `https://github.com/<owner>/<repo>/issues/<n>` or Plane key `<KEY>-<n>`, with no network call) as separate CLI fields, plus a verified Michael `ownerMessage` named by `--owner-message` inside `--owner-answers`.

Off-limits rails are always refused with `reason=off-limits` in `addWaiver()`/`obl waive` and never waived in `evaluate()`:

- Leaked secret rails (`leaked-secret`, `secret-leak`, `secret`/`secrets` rail patterns)
- Store corruption (`store-corrupt` / `store_corrupt`)
- Signed/watched-file immutability rails (`signed-file`, `signed-input`, `signed-mutation`, `in-place-mutation`, `mutate-signed` rail patterns, plus structurally any `observe` row with non-empty `proof.watched` or any `watched-path-changed` item)

During `evaluate()`, a valid waiver holds only that one named `(row, head)` when re-verified against the `owner` source; other rows and other heads remain enforced.

## Command line

```
cli.ts evaluate --contract C.json --evidence E.json --target T.json [--owner-answers A.json]
cli.ts freeze   --contract C.json --sentences S.json
cli.ts amend    --contract C.json --deltas D.json [--owner-answers A.json]
cli.ts chain    --contract C.json --digest <freeze sha256> --records R.json [--owner-answers A.json]
cli.ts ruling add --contract C.json --id <id> --text <text> [--reason <text>] [--ref <ref>] [--out <file>]
cli.ts waive    --contract C.json --row <row> --head <sha> --reason <text> --followup <ref> [--owner-answers A.json] [--owner-message <id>] [--out <file>]
cli.ts store init                  # first install only: creates the open-item store
cli.ts store append < event.json   # one workflow transition on stdin
cli.ts open --json                 # lists open items from the store
cli.ts render-context --intent I.md [--intent-label <text>] [--rulings R.json] [--waivers W.json] [--head <sha>]  # prompt context
```

`ruling add` rewrites the contract in place (or to `--out`) with the new ruling appended. It exits 0 with `ACCEPTED ruling=<id> digest=<sha>`, 1 with `REFUSED ruling=<id> reason=<reason>` (not authorized, decision-scope, duplicate-ruling, untyped-rewrite), or 2 for bad input. Every call writes one `obl.jsonl` row with `cmd: "ruling"`.

`waive` rewrites the contract in place (or to `--out`) with the new waiver appended. It exits 0 with `ACCEPTED waive row=<row> head=<head> digest=<sha>`, 1 with `REFUSED waive row=<row> reason=<reason>` (`not-owner`, `off-limits`, `bad-followup`, `duplicate-waiver`, `untyped-rewrite`), or 2 for bad input. Every call writes one `obl.jsonl` row with `cmd: "waive"`.

## Context renderer (`render-context`)

`cli.ts render-context` prints the markdown block that builder, check-in and reviewer prompts carry: Owner Intent first, then rulings, then waivers. It reads only the files it is given. It does not check who wrote a ruling or waiver; the caller passes only ones it has verified.

- `--intent <file>` (required) is printed exactly as the file gives it. Nothing is trimmed. A blank file prints `## Owner Intent` and `(no Owner Intent given)`. `--intent-label` replaces the default label `verbatim — takes precedence`.
- `--rulings <file>` accepts the `rulings` array from a contract written by `ruling add`. The renderer reads `{ id?, text, by?, created_at? }`. `text` must be a nonempty string. Rulings print as a list under `## Rulings`.
- `--waivers <file>` is a JSON array of `{ row, head, reason, followup, author?, utc? }`. `row`, `head`, `reason` and `followup` must be nonempty strings. Waivers print under `## Waivers`, each with its pinned `head`.
- `--head <sha>` keeps only the waivers whose `head` is that commit. Without it, every waiver prints.
- A line break inside a ruling or waiver field becomes a space, so a field cannot start a new heading.
- Exit 0 prints the block. Exit 2 prints `BAD-INPUT <detail>` for an unknown flag, a missing `--intent`, an unreadable file, bad JSON or a bad field. Exit 3 prints `EXECUTION-FAILURE mode-unknown` for a bad `OBLIGATIONS_MODE`, before any file is read.
- The log row has `cmd` `render-context`, `verdict` `rendered` and `outcome` `pass`, plus `head` (from `--head`), `rulings` and `waivers_rendered` (the counts printed).

## Open items and first install

- The store is `$XDG_STATE_HOME/agent-harness/obl-items.jsonl` (else `~/.local/state/agent-harness/obl-items.jsonl`). Each line is one JSON record with `id`, `event` (`open`, `progress`, `waiting`, `waiver-attempted` or `terminal`) and `utc`, plus any of `title`, `owner_thread`, `tasks`, `waiting_on`, `next_check_by`, `plane_item`. The CLI folds the records by `id`.
- `store init` is the only action that creates the store. It writes a marker `obl-items.installed` first, then the empty store, both at mode 0600 and created exclusively. It refuses when either file exists (`REFUSED store-init reason=already-installed`, exit 1). Nothing overwrites or truncates the store.
- `open --json` prints one line: `{"ok":true,"read_at":"<UTC>","items":[...]}`. Terminal items are left out. An item with an attempted waiver has `"state":"waived"` only while it is open. An empty store is a valid empty list.
- A missing store is exit 3 `store-missing`, whether or not the marker exists. An unreadable file is exit 3 `store-unreadable`. A line that is not a JSON object with a nonempty string `id`, a string `utc` and a known `event` is exit 3 `store-corrupt line=<n>`. None of these prints an empty list.
- `store append` is the only writer. It locks the existing file with util-linux `flock` at `/usr/bin/flock` on Linux, and with Python 3 elsewhere or where that `flock` is absent before locking. Reads take a shared lock and appends an exclusive lock. It checks the full history plus the proposed event, appends one line and syncs it before releasing the lock. A timeout or failed lock gives `store-lock` and is never retried. A failed append gives `store-write`. On an execution failure, inspect the history before retrying. A failed measure write can follow a successful append.
- The first event must be `open` with all six fields listed above. Use UTC timestamps ending in Z. A wait requires a description, a person or thread, a reference or null and a future deadline. Progress can replace the task list and clears any wait and deadline. A waiver attempt remains visible until terminal. No event can follow terminal. An invalid new event fails with exit 2 before writing. An invalid stored event fails with exit 3 and its line number.

- `chain` replays a typed amendment chain with `verifyAmendChain`. It prints `ACCEPTED chain records=<n> digest=<sha256>` or `REFUSED chain index=<i> reason=<reason>`, where the reason is `frozen-digest-mismatch`, `prev-digest-mismatch`, `digest-mismatch`, `malformed-record` or an amend refusal such as `proof-downgrade`. A record missing a string field or with a non-object `delta` is bad input.
- `OBLIGATIONS_MODE` is `enforce` when unset and `report` when set to `report`. Any other value, even empty, prints `EXECUTION-FAILURE mode-unknown` and exits 3 before any input is read. The exit codes do not depend on the mode. The workflows decide what a refusal does; the CLI only records the mode.

- `REFUSED row=<id> causes=<cause>[/<detail>],...` and `VIOLATED row=<id>` for each unproven or violated row.
- `VERDICT holds|unproven|violated` is the last line of `evaluate`.
- Freeze prints `FROZEN <sha256>` or `REFUSED freeze uncovered=<n>`. Amend prints `ACCEPTED delta=<i>` or `REFUSED delta=<i> reason=<reason>`. Each delta names its `author`. The library can return dropped row ids for an untyped rewrite. The CLI prints only the refusal reason. Weakening a standing proof by changing its kind, lowering quorum, dropping coverage or a watched entry, adding an allowed skip or enabling `legacy_review_ok` gives `proof-downgrade` unless the owner is verified.
- Malformed requests print `BAD-INPUT <detail>` with `no-file`, `unknown-cmd` or `bad-args`, or `BAD-INPUT field=<name> reason=<why>` for a container that fails `validate.ts`. The checks: schema 1, a list of objects in `not_rows`, a nonempty list of rows with nonempty unique string ids and proof objects, and when present `covers`, `watched` and `allowed_skips` as lists and `min_producers` as an integer. A target needs string `head` and `author`; any supplied `tree` or `base` must be strings and `lines` must be an object of numbers. Evidence must be a list of objects. Deltas must be a list. Bad input is refused before any evaluation and changes nothing.
- A citation that is not an object, has no string `file` naming an own entry of `lines`, or has a line that is not an integer in range refuses its row with `invalid-citation`. It does not stop the command.

## Per-call store operation (test harness only)

`storeCall({ argv, stdin, env, home, cwd })` is exported from `cli.ts` for the test harness. It runs the same flow as the command line for `store` and `open` only: the same checks, the same real `flock` process, the same log row. Each call takes its inputs as arguments. It reads and changes no process state, and it returns `{ code, stdout, stderr, lock }`, with `stderr` always empty. `home` and `cwd` must be absolute, and an argument or path error throws before anything runs or logs. Production always runs the real command. Importing `cli.ts` runs nothing; only the entry point runs the command.

Exit 0 means the contract holds or the operation succeeded. Exit 1 means a row is unproven or violated, or a freeze or amendment was refused. Exit 2 means bad input. Exit 3 means an execution failure, printed as `EXECUTION-FAILURE <name>`: `mode-unknown`, `log-write` (the log cannot be written), a store reason (`store-missing`, `store-unreadable`, `store-corrupt line=<n>`, `store-init-failed`), or `exception` for any other error. `store init` on an existing store is a refusal (exit 1), not a failure.
Each log line carries `outcome`: `pass`, `refused`, `bad-input` or `execution-failure`, matching the exit code.
Each call appends one JSON line to `$OBL_LOG`, falling back to `$XDG_STATE_HOME/agent-harness/obl.jsonl` and then `~/.local/state/agent-harness/obl.jsonl`. Each line has `utc`, `run_id`, `action_id` and `stage` (from `OBL_RUN_ID`, `OBL_ACTION_ID` and `OBL_STAGE`), `cmd`, `head`, `tree` and `base` (evaluate only), `contract_sha256`, `verdict`, `outcome`, `mode`, `rows_refused` (evaluate only), `unmet`, `reused`, `skips`, `crashed`, `round` (from `OBL_ROUND`), `duration_ms` and `first_useful_proof_ms`. Unavailable fields are `null`, including reuse, skips and time to first useful proof. Those require evidence from the runner or the workflow. Only an unexpected exception sets `crashed` to true. For valid requests, `contract_sha256` and the digest printed by `FROZEN` both hash the parsed input contract serialized with `JSON.stringify` using SHA-256. Bad input leaves the digest null.

## Modes and rollback

Before the first `obl open --json` call (the Watchdog makes one), run `~/.local/bin/obl store init` once, then check `~/.local/bin/obl open --json`. If a store or installation marker already exists, inspect it before proceeding. Never initialize from a workflow or recreate a missing store to make a check pass.
To roll back, revert the workflow callers before removing their installed tools. Preserve the store, its installation marker and the evidence logs.
