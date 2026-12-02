# agent-check Contract (v1.1)

Standalone personal-only CLI (`~/.local/bin/agent-check`) and layered Python stdlib package (`~/.local/share/agent-harness/agent_check/`) for System One OpenRouter decision-model checks.

## Architecture (§2, §3, §7)
- `domain/models.py` — pure value types, approved model allowlist, built-in rule specs, and bench precision math. Zero I/O imports.
- `usecases/engine.py` — pure orchestration over `ClassifierPort`, `StatePort`, and `LogPort`. Zero I/O imports.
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
        "type": "bool",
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
All rules start in `count` mode (shadow logging, exit 0) until promoted to `once` (via `agent-check bench --promote` or `agent-check mode <rule> once`):
- `unverified-assertion` (playbook `752e92b4`)
- `quantitative-show-work` (playbook `8c62d5fa`)
- `unlinked-report` (playbook `bb26e236`)
- `intent-preservation` (playbook `cd5df9fd`, invoked via `agent-check intent`)

Modes: `off` | `count` | `once` | `always`. One-command kill switch: `agent-check mode all off` or `agent-check mode <rule> off`.

## Stop Hook & Exit Codes
- `0` — pass, `skipped-off`, `counted`, `let-through`, `pass-retry` (`stop_hook_active: true`), or `error-let-through` (fail-open on missing key, timeout, HTTP error, invalid JSON).
- `2` — refusal (or `NOT_ELIGIBLE` on `bench` / invalid arguments). Refusal stderr always names the rule, playbook ID, and off-switch (`C48=0`).
- When Claude Code passes `{"stop_hook_active": true, ...}` on stdin, `agent-check stop` logs `pass-retry` and exits `0` immediately so Stop hooks never loop.

## Bench Promotion Gate
- Gold JSONL rows: `{"text": "...", "expected": true|false}`.
- Eligible iff `positives >= 40`, `negatives >= 40`, and `precision = tp / (tp + fp) >= 0.90`.
- Does not mutate modes unless `--promote` is passed (which promotes the rule to `once`).

## Logs (§14)
- Action log: `${AGENT_OPS_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-ops/agent-check.jsonl}`.
  Fields: `action_id`, `utc`, `action`, `rule`, `playbook_id`, `model`, `mode`, `outcome`, `confidence`, `duration_ms`, `input_tokens`, `output_tokens`, `cost_usd`, `session`, `error`. Never logs secrets or raw prompt/reply bodies.
- Unified refusal log: `${AGENT_HARNESS_GUARD_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-harness/guard.jsonl}` (matches `executable_agent-refuse` schema verbatim).
