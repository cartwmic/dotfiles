# `agent-check` Contract

**Contract version:** 1

`agent-check` is a standalone, zero-dependency Python CLI (`~/.local/bin/agent-check`, library under `~/.local/share/agent-harness/agent_check/`) that runs System One OpenRouter decision-model checks (`stop`, `intent`, `bench`) with per-rule mode switches (`mode`), refuse-once behavior, fail-open safety, and structured JSONL action logs.

## Architecture (§2, §3, §7)

- `domain/` — Pure types, approved models, rule registry, and gold-set precision math. Imports only Python typing/dataclasses/enum. Zero I/O.
- `usecases/` — Orchestration against Protocol ports (`ClassifierPort`, `StatePort`, `LogPort`). Zero HTTP, filesystem, or CLI imports.
- `adapters/` — OpenRouter HTTP client (`urllib.request`), JSON/JSONL file storage, and CLI entrypoint.

## Approved Decision Models (`D7132` / `#5074`)

- `liquid/d1.3-ultra` (default)
- `nace-ai/drex-max`
- `baseten/elephant-1`

Unapproved models are refused with exit code `2` before any network call.

## Modes (`CF-5`)

Every rule defaults to `count` until explicitly promoted:
- `off` — Check skipped; logged as `skipped-off`. Exit `0`.
- `count` — Decision model runs; positive hits log `counted` and exit `0` (never blocks).
- `once` — First positive hit per `(session_id, rule, turn_key)` refuses with exit `2` (naming the playbook rule) and writes to both `agent-check.jsonl` and `guard.jsonl`. Second hit for the same key lets through with exit `0` and logs `let-through` (`CF-4`).
- `always` — Every positive hit refuses with exit `2`.

One-command off switch: `agent-check mode <rule|all> off`. Inspection: `agent-check mode status`.

## Exit Codes & Fail-Open Policy

- `0` — Pass, `skipped-off`, `counted`, `let-through`, or `error-let-through` (fail-open on missing `OPENROUTER_API_KEY`, network error, HTTP 4xx/5xx, timeout >5s, or malformed JSON).
- `2` — Rule refusal (or invalid CLI invocation / unapproved model). Every rule refusal prints `agent-check [<rule> / playbook:<playbook_id>]: <reason>` on stderr (`C48 = 0`).

## Gold-Set Bench Gate (`CF-18`)

`agent-check bench --rule <rule> --gold <gold.jsonl> [--promote]` evaluates a JSONL file of `{"text": "...", "expected": true|false}`.
- Requires `>= 40` positive (`expected: true`) AND `>= 40` negative (`expected: false`) examples, AND `precision >= 0.90`.
- Prints `ELIGIBLE` or `NOT_ELIGIBLE` with exact counts and precision. Never mutates mode state unless `--promote` is explicitly passed AND the rule is `ELIGIBLE`.

## Logs (§14)

- Action log: `${AGENT_OPS_LOG:-~/.local/state/agent-ops/agent-check.jsonl}` — one JSON line per action:
  `{"action_id", "utc", "action", "rule", "playbook_id", "model", "mode", "outcome", "confidence", "duration_ms", "session", "error"}`
- Refusal log: `${AGENT_HARNESS_GUARD_LOG:-~/.local/state/agent-harness/guard.jsonl}` — every refusal also appends one line in `agent-refuse` shape (`ts`, `action: "refuse"`, `rule`, `tool: "agent-check"`, `cwd: null`, `matched: null`, `reason`, `exit: 2`, `session`).
- Secrets and raw prompt/reply bodies are never written to logs.
