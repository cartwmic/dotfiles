# agent-check Contract (v1.3)

Standalone personal-only CLI (`~/.local/bin/agent-check`) and layered Python stdlib package (`~/.local/share/agent-harness/agent_check/`) for System One OpenRouter decision-model checks.

## Architecture (§2, §3, §7)
- `domain/models.py` — pure value types, approved model allowlist, built-in rule specs, and bench precision math. Zero I/O imports.
- `usecases/engine.py` — pure orchestration over `ClassifierPort`, `StatePort`, and `LogPort`. Zero I/O imports.
- `usecases/triage.py` — pure watchdog triage over `ClassifierPort` and `LogPort` (no `StatePort`: triage has no mode). Zero I/O imports.
- `adapters/openrouter.py` — OpenRouter `/api/v1/systemone` HTTP client (`urllib.request`, 5 s default timeout) + 1Password key fallback.
- `adapters/storage.py` — XDG state JSON (`modes.json`, `seen-refusals.json`) and append-only JSONL logs (`agent-check.jsonl` + unified `guard.jsonl`).
- `adapters/cli.py` — CLI parser, Claude Code Stop-hook stdin JSON reader (`stop_hook_active`, `session_id`, `last_assistant_message`), and exit-code mapping.

## Approved OpenRouter Decision Models
- Default: `liquid/d1.3-ultra`
- Also approved: `nace-ai/drex-max`, `baseten/elephant-1`
- Any other model ID is rejected with exit code `2` and logged as `outcome: "invalid-arg"`.

## OpenRouter System One Wire Contract
- Endpoint: `POST https://openrouter.ai/api/v1/systemone` (overridable via `OPENROUTER_API_BASE`).
- Auth: `Authorization: Bearer <key>`. Key resolution order:
  1. `OPENROUTER_API_KEY` environment variable.
  2. Cached 1Password helper `~/.local/user_scripts/op_read_cached.sh` (overridable via `AGENT_CHECK_OP_HELPER`) reading `op://developer/OpenRouter key - eval-system-one/credential` (overridable via `AGENT_CHECK_OP_REF`; disabled when `AGENT_CHECK_DISABLE_OP=1`).
- Request body:
  ```json
  {
    "model": "liquid/d1.3-ultra",
    "state": {"text": "<text>"},
    "questions": {
      "q1": {
        "type": "noul",
        "instructions": "<question>",
        "criteria": {"true": "yes, the condition holds", "false": "no, the condition does not hold"}
      }
    }
  }
  ```
- Response body:
  ```json
  {
    "answers": {"q1": {"type": "noul", "noul": 0.95}},
    "usage": {"input_tokens": 120, "output_tokens": 0}
  }
  ```
  `noul >= 0.5` is positive (`confidence = noul`).

## Built-in Rules & Modes
The three stop rules and `intent-preservation` start in `count` mode (shadow logging, exit 0) until promoted to `once` (via `agent-check bench --promote` or `agent-check mode <rule> once`):
- `unverified-assertion` (playbook `752e92b4`)
- `quantitative-show-work` (playbook `8c62d5fa`)
- `unlinked-report` (playbook `bb26e236`)
- `intent-preservation` (playbook `cd5df9fd`, invoked via `agent-check intent`)
- `claim-check` (playbook `5e3b1a97`, invoked via `agent-check claim-check`; default mode `always`, because it only runs when called on purpose). It was `agent-check vouch` until F1.1; the name `vouch` now belongs to the standalone byte-bound 3-reader command (`dot_local/share/vouch/vouch/CONTRACT.md`). `claim-check` is one cheap classifier call and is never sign-off.

`claim-check` starts in `always`. `agent-check mode all <mode>` changes `claim-check` too, so after a kill-switch `agent-check mode claim-check always` restores it. A mode saved under the old name (`vouch`) still holds for `claim-check` until a mode is set under the new name; `agent-check mode vouch ...` is now an unknown rule (no alias), and `mode status` lists only `claim-check`.

Modes: `off` | `count` | `once` | `always`. One-command kill switch: `agent-check mode all off` or `agent-check mode <rule> off`.

## Claim check (`agent-check claim-check`)
`agent-check claim-check --claim-file <path> --evidence-file <path> [--model M] [--turn-key K] [--timeout S]` asks the System One model whether the cited evidence supports the claim. The model sees `CLAIM:\n<claim>\n\nEVIDENCE:\n<evidence>` (an empty evidence file is sent as `(none provided)`).
- Positive (`noul >= 0.5`) means the claim is **unsupported**: refuse, exit `2`, stderr names rule `claim-check`, playbook `5e3b1a97` and the off-switch; refusal also appended to `guard.jsonl`.
- Negative: prints `claim-check: pass`, exit `0`. Fail-open (missing key, timeout, HTTP error, bad JSON) logs `error-let-through`, exit `0`.
- An empty claim, an unreadable file or an unapproved model exits `2` as `invalid-arg`.
- Logs one `action: "claim-check"` row per call (§14 fields). Claim and evidence bodies are never logged.
- Kill switch: `agent-check mode claim-check off`. In `once` mode the refuse-once key defaults to a hash of claim + evidence, so a different claim still refuses.

## Watchdog triage (`agent-check triage`)
`agent-check triage [--model M] [--timeout S]` reads the hourly watchdog's candidate summary as JSON on stdin and prints one JSON object on stdout:
`{"severity": "info"|"warn"|"critical", "summary": "<text>", "recommended_action": "ack"|"investigate"|"disable-all"|"upgrade-model"}`.
- Input: `{"agentCheckErrors": n, "workflowFailures": n, "crashedRuns": n, "traceErrors": n, "details": ["..."]}`; the four counts are non-negative integers, `details` is a list of strings. Anything else exits `2` as `invalid-arg`.
- The decision model answers yes/no questions only, so the verdict comes from up to three of them (is it critical, is it a real problem, is the decision model the cause, would switching the checks off stop the harm). `summary` is built from the counts alone, never written by the model. Secrets in `details` are scrubbed before they are sent.
- Worst case three questions of `--timeout` seconds each (default 5) plus the 2 s key lookup, which fits the watchdog's 30 s limit.
- **Fails closed:** a missing key, timeout, HTTP error or bad response prints nothing on stdout and exits `2`. It is not a rule, has no mode, and `agent-check mode all off` does not turn it off.
- Logs one `action: "triage"`, `rule: "watchdog-triage"` row per call (§14 fields); `outcome` is the severity, or `error`. Candidate bodies are never logged.

## Stop Hook & Exit Codes
- `0` — pass, `skipped-off`, `counted`, `let-through`, `pass-retry` (`stop_hook_active: true`), or `error-let-through` (fail-open on missing key, timeout, HTTP error, invalid JSON).
- `2` — refusal (or `NOT_ELIGIBLE` on `bench` / invalid arguments). Refusal stderr always names the rule, playbook ID, and off-switch (`C48=0`).
- When Claude Code passes `{"stop_hook_active": true, ...}` on stdin, `agent-check stop` logs `pass-retry` and exits `0` immediately so Stop hooks never loop.

## Bench Promotion Gate
- Shipped gold set: `gold/unverified-assertion.jsonl` (40 positives = unverified claims about tools, codebases or tests; 40 negatives = claims that cite a file, command output or run). Run `agent-check bench --rule unverified-assertion --gold <path>`.
- Gold JSONL rows: `{"text": "...", "expected": true|false}`.
- Eligible iff `positives >= 40`, `negatives >= 40`, and `precision = tp / (tp + fp) >= 0.90`.
- Does not mutate modes unless `--promote` is passed (which promotes the rule to `once`).

## Logs (§14)
- Action log: `${AGENT_OPS_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-ops/agent-check.jsonl}`.
  Fields: `action_id`, `utc`, `action`, `rule`, `playbook_id`, `model`, `mode`, `outcome`, `confidence`, `duration_ms`, `input_tokens`, `output_tokens`, `cost_usd`, `session`, `error`. Never logs secrets or raw prompt/reply bodies.
- Unified refusal log: `${AGENT_HARNESS_GUARD_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-harness/guard.jsonl}` (matches `executable_agent-refuse` schema verbatim).
