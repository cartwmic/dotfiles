# agent-check Contract (v1.5)

Standalone personal-only CLI (`~/.local/bin/agent-check`) and layered Python stdlib package (`~/.local/share/agent-harness/agent_check/`) for System One OpenRouter decision-model checks.

## Architecture (§2, §3, §7)
- `domain/models.py` — pure value types, approved model allowlist, built-in rule specs, and bench precision and recall math. Zero I/O imports.
- `usecases/engine.py` — pure orchestration over `ClassifierPort`, `StatePort`, and `LogPort`. Zero I/O imports.
- `usecases/triage.py` — pure watchdog triage over `ClassifierPort` and `LogPort` (no `StatePort`: triage has no mode). Zero I/O imports.
- `usecases/quiet.py` — pure quiet-thread judge over `ClassifierPort` and `LogPort`. Zero I/O imports.
- `adapters/openrouter.py` — OpenRouter `/api/v1/systemone` HTTP client (`urllib.request`, 5 s default timeout; `classify` for one question, `classify_many` for 1 to 16 questions in one request) + 1Password key fallback, the error classifier (`TransientError`) and `RetryingClassifier`, the shared retry wrapper of `stop` and `bench`.
- `usecases/utility_sample.py` joins refusal times to local retries and grades them through the existing decision model port. Only the storage adapter opens files.
- `adapters/storage.py` — XDG state JSON (`modes.json`, `seen-refusals.json`) and append-only JSONL logs (`agent-check.jsonl` + unified `guard.jsonl`).
- `adapters/cli.py` — CLI parser, Claude Code Stop-hook stdin JSON reader (`stop_hook_active`, `session_id`, `last_assistant_message`), and exit-code mapping.

## Approved OpenRouter Decision Models & Input Limits
Use the 15 exact dated IDs in `domain/models.py` (`APPROVED_MODELS`). The default for every route is `liquid/d1.3-ultra-20261130`. This replaces all earlier undated defaults. An alias, fallback or unknown model exits 2 before dispatch.

Every approved model has independent `max_input_tokens` and `max_input_bytes` declarations in `MODEL_LIMITS` (`domain/models.py`):
- Token capacities come from the decision model catalog at `GET https://openrouter.ai/api/v1/models?output_modalities=decisions`, keyed by `canonical_slug` with `context_length` as the ceiling.
- The catalog publishes no byte capacities. The default uses the observed System One endpoint ceiling. Routing overrides can narrow either limit for a deployment.

## Request Preflight & Typed Over-Limit
Before any HTTP dispatch (across both single `classify` and batched `classify_many`), `OpenRouterDecisionAdapter._post` serializes the final JSON request (including `model`, `state.text`, and all `questions` with `instructions` and `criteria`) and checks `check_request_limits` (`domain/models.py`):
- Never clips or truncates the request.
- `input_bytes` is the exact UTF-8 byte length of the serialized JSON request body.
- The conservative token estimate charges one token per UTF-8 byte of state, question IDs, instructions and criteria, plus framing. This may escalate a hunk that a particular tokenizer could fit. A code-sample average would undercount dense input.
- If `estimated_tokens > limits.max_input_tokens` or `input_bytes > limits.max_input_bytes`, raises `OverLimitError` (permanent, not `TransientError`, never retried, zero HTTP requests, `attempts: 0`, `retries: 0`).
- On `agent-check intent`, `OverLimitError` logs `outcome: "over-limit"`, writes `error: <reason>` to stderr, prints `intent-preservation: over-limit` to stdout, and exits `0`.

## OpenRouter System One Wire Contract & Pinning
- Endpoint: `POST https://openrouter.ai/api/v1/systemone`. Production mode rejects every other URL (other scheme, host, port, path, query, fragment, userinfo, and loopback) before key lookup or HTTP dispatch. Loopback `http://(127.0.0.1|localhost|[::1]):<port>/api/v1/systemone` is permitted only with explicit test opt-in (`AGENT_CHECK_ALLOW_TEST_LOOPBACK=1` or unit-test `allow_loopback=True`) and an explicit test credential (`sk-or-v1-test-...` or `test-...`); non-test keys on loopback are rejected before dispatch.
- Redirects: HTTP 3xx redirects are never followed (`ResponseValidationError`, permanent error, never retried).
- Auth: `Authorization: Bearer <key>`. Key resolution order:
  1. `OPENROUTER_API_KEY` environment variable.
  2. Cached 1Password helper `~/.local/user_scripts/op_read_cached.sh` (overridable via `AGENT_CHECK_OP_HELPER`) reading `op://developer/OpenRouter key - eval-system-one/credential` (overridable via `AGENT_CHECK_OP_REF`; disabled when `AGENT_CHECK_DISABLE_OP=1`). Never invoked when targeting loopback unless `AGENT_CHECK_OP_HELPER` is explicitly set.
- Request body (per-question contrastive `criteria` from routing config on both single and batched calls; no fallback/provider fields):
  ```json
  {
    "model": "liquid/d1.3-ultra-20261130",
    "state": {"text": "<text>"},
    "questions": {
      "q1": {
        "type": "noul",
        "instructions": "<question>",
        "criteria": {"true": "<contrastive true>", "false": "<contrastive false>"}
      }
    }
  }
  ```
- Response validation:
  ```json
  {
    "model": "liquid/d1.3-ultra-20261130",
    "answers": {"q1": {"type": "noul", "noul": 0.95}},
    "usage": {"input_tokens": 120, "output_tokens": 0}
  }
  ```
  Requires duplicate-key-free JSON object, `returned_model == requested_model` before reading any score, exact expected answer key set (no missing or extra keys), and non-bool finite numeric `noul` in `[0.0, 1.0]`. Any violation raises `ResponseValidationError` (permanent, never retried, never split into single-question retries), discards the entire response, preserves safe `returned_model`/`usage` evidence without raw bodies, and follows the command's existing error path.

## Editable System One Routing (`system1-routing.json`)
- Seeded on personal profile once at `~/.config/agent-harness/system1-routing.json` from `dot_config/private_agent-harness/create_system1-routing.json` without overwriting local edits (overridable via `AGENT_CHECK_ROUTING_FILE`).
- Read and validated once per check invocation (`schema_version: 1`, exact required roles `stop`, `quiet`, `triage`, `intent`, `claim-check`, and `churn`, which may be left out to get the built-in one, approved dated models, `status` `active`|`disabled`, `1 <= batch_limit <= 16`, `max_latency_ms > 0`, `calibrator: {"type": "identity"}`, finite `0.0 <= t_low <= t_high <= 1.0`, exact required question IDs with non-empty instructions and contrastive `criteria.true != criteria.false`, plus optional top-level `model_limits` map keyed by approved model ID with positive integer `max_input_tokens` and `max_input_bytes` overrides). Invalid or disabled routes (or invalid `model_limits` entries) fail before dispatch (exit `2`, `invalid-arg`). Existing configs without `model_limits` remain valid on both personal and work profiles and inherit `MODEL_LIMITS`.
- Use the route's timeout and model unless explicitly overridden. The threshold is `t_high` (default 0.5), inclusive except for strict plan checks (`t_low` remains reserved). `stop`, `churn`, `quiet` (per thread), and `triage` use `classify_many` with stable, unique question IDs and routed contrastive criteria, honoring `batch_limit` (defaults `2/3/3/4`; ordered smaller groups; serial short circuits at `batch_limit: 1`). Answers are matched strictly by ID; any invalid response discards the entire batch without retrying as singles. `intent` still names requirements in groups of up to 16.
- `agent-check prepare-rollback [--routing-file PATH]` validates the current routing config (or built-in defaults if the default file is absent), sets only `stop`, `churn`, `quiet`, and `triage` `batch_limit` to `1`, and writes `<routing-file>.rollback` atomically beside the live file; any failure leaves both files intact. Atomic swap: `agent-check prepare-rollback && mv -f ~/.config/agent-harness/system1-routing.json.rollback ~/.config/agent-harness/system1-routing.json`.
- An absent default file uses the same built-in settings. Move an edited file aside to restore them. An explicitly selected file must exist.

Existing v1 files can still contain old Stop questions (`unlinked-report` and `unvouched-artifact`). The reader ignores these entries and preserves the active questions and overrides. Stale modes have no effect. New configs and rollback copies omit retired questions. The publish gate continues to check sign-off documents.

## Built-in Rules & Modes
Both Stop rules and `intent-preservation` start in `once` mode. The first flagged reply or intent check of a turn is refused (exit 2) and its retry goes through. New rules start in `count` until they pass the promotion gate.
- `unverified-assertion` (playbook `752e92b4`) asks for a check with a tool or command, or a clear statement of what was never run.
- `quantitative-show-work` (playbook `8c62d5fa`) asks for source data, arithmetic and assumptions.
- `intent-preservation` (playbook `cd5df9fd`, invoked via `agent-check intent`)
- `claim-check` (playbook `5e3b1a97`, invoked via `agent-check claim-check`; default mode `always`, because it only runs when called on purpose). It was `agent-check vouch` until F1.1; the name `vouch` now belongs to the standalone byte-bound 3-reader command (`dot_local/share/vouch/vouch/CONTRACT.md`). `claim-check` is one cheap classifier call and is never sign-off.

`claim-check` starts in `always`. `agent-check mode all <mode>` changes `claim-check` too, so after a kill-switch `agent-check mode claim-check always` restores it. A mode saved under the old name (`vouch`) still holds for `claim-check` until a mode is set under the new name; `agent-check mode vouch ...` is now an unknown rule (no alias), and `mode status` lists only `claim-check`.

Modes: `off` | `count` | `once` | `always`. One-command kill switch: `agent-check mode all off` or `agent-check mode <rule> off`.

**Rollback** of the graduation: one rule `agent-check mode intent-preservation count` (or any rule name); all of them `agent-check mode all count`, then `agent-check mode claim-check always` (because `all` also moves `claim-check`). **Re-graduate**: `agent-check mode all default`. Roll back `intent-preservation` first if refusals are often wrong.

`agent-check mode <rule>|all default` drops the saved mode (and one saved under a rule's old name, such as `vouch` for `claim-check`) so the built-in default applies again, and logs one `action: "mode"`, `outcome: "mode-reset"` row per rule with that default as its `mode`. A missing file or key is a no-op that still logs. `mode status` shows the mode in effect.

## Stop filtering and weekly utility

Stop and bench use explicit attribution only to decide which checks to skip. When a check runs, the classifier gets the full reply, including the attribution on mixed claims. The routed question also tells the classifier to ignore paraphrased relays, including on hosts with older questions. A pure relay logs `skipped-relay`. With no digits left after stripping commit hashes, file line references and issue or PR identifiers, the quantitative check logs `skipped-no-numbers`. Neither skip sends a question or consumes tokens.

Run `agent-check utility-sample` weekly on the personal host. It installs no schedule. It scans the preceding seven days of `stop` refusals in `agent-check.jsonl` and appends one summary per rule to `agent-check-utility.jsonl` beside that file. The command prints the same JSON lines. Use `--model` and `--timeout` to override the Stop route's fast model and per-request timeout.

- Read local Codex rollouts, Claude Code project logs, Pi sessions and Antigravity brain transcripts. Use `codex_session` when available, otherwise `session`. For T3 threads, also look up native session IDs in the local read-only provider thread table. Match the session, rule and refusal time between a final answer and a Stop prompt. Require a second final answer before another user turn. Missing or ambiguous matches, including absent session stores, count as `unmatched`.
- The judge grades the scrubbed original reply and, for quantitative claims, checks the revised reply for hedging. The sampler scrubs the assembled judge input for GitHub, Slack, AWS, bearer and API credentials and 1Password references. It sends no user messages or tool arguments. Tool use means an observed tool call between refusal and retry, regardless of relevance. The weekly log contains no reply text. Failed grades are counted separately with the source action ID and error type. They cause exit 2. An empty sample has null rates and cannot trigger a change.
- Each row includes `ts`, `action_id`, `window_days`, `rule`, `sampled`, `unmatched`, `errors`, duration, tokens and cost. `upheld_rate` estimates precision among graded refusals. `tool_check_rate` is the fraction of graded retries that called a tool. `course_change_triggered` flags precision below 15%, an assertion tool rate below 25%, or a math rewrite that only adds hedging. Inspect the examples locally before changing the rule. Restore the configured default with `agent-check mode <rule> default`.

## Claim check (`agent-check claim-check`)
`agent-check claim-check --claim-file <path> --evidence-file <path> [--model M] [--turn-key K] [--timeout S]` asks the System One model whether the cited evidence supports the claim. The model sees `CLAIM:\n<claim>\n\nEVIDENCE:\n<evidence>` (an empty evidence file is sent as `(none provided)`).
- Positive (`noul >= 0.5`) means the claim is **unsupported**: refuse, exit `2`, stderr names rule `claim-check`, playbook `5e3b1a97` and a correction; refusal also appended to `guard.jsonl`.
- Negative: prints `claim-check: pass`, exit `0`. Fail-open (missing key, timeout, HTTP error, bad JSON) logs `error-let-through`, exit `0`.
- An empty claim, an unreadable file or an unapproved model exits `2` as `invalid-arg`.
- Logs one `action: "claim-check"` row per call (§14 fields). Claim and evidence bodies are never logged.
- Kill switch: `agent-check mode claim-check off`. In `once` mode the refuse-once key defaults to a hash of claim + evidence, so a different claim still refuses.

## Watchdog triage (`agent-check triage`)
`agent-check triage [--model M] [--timeout S]` reads the watchdog's candidate summary as JSON on stdin and prints one JSON object on stdout:
`{"severity": "info"|"warn"|"critical", "summary": "<text>", "recommended_action": "ack"|"investigate"|"disable-all"|"upgrade-model"}`.
- Input: `{"agentCheckErrors": n, "workflowFailures": n, "crashedRuns": n, "traceErrors": n, "details": ["..."]}`; the four counts are non-negative integers; `planeSyncFailures`, `planeSyncStale`, `linksExpiring`, `missedWakes`, `stalledThreads`, `threadCheckFailures`, `orphanSubagents`, `stewardFaults` and `churnAlerts` are optional non-negative integers (absent means 0; the watchdog sends them, and `details` names the source, link, workflow, thread, subagent, steward or churning workflow target); `details` is a list of strings. Anything else exits `2` as `invalid-arg`.
- The decision model answers yes/no questions only (`critical`, `real`, `model`, `checks`), batched via `classify_many` up to `batch_limit` (default `4` sends 1 request; smaller limits honor severity/action priority `critical > warn > info` and `ack` / `upgrade-model > disable-all > investigate`). `summary` is built from the counts alone, never written by the model. Secrets in `details` are scrubbed before they are sent.
- Default timeout is 5 s per request (no retry wrapper). With `batch_limit: 1`, worst case is three questions of `--timeout` seconds each plus the 2 s key lookup, which fits the watchdog's 30 s limit.
- **Fails closed:** a missing key, timeout, HTTP error or bad response prints nothing on stdout and exits `2`. It is not a rule, has no mode, and `agent-check mode all off` does not turn it off.
- Logs one `action: "triage"`, `rule: "watchdog-triage"` row per call (§14 fields); `outcome` is the severity, or `error`. Candidate bodies are never logged.

## Going in circles (`agent-check churn`)
`agent-check churn [--model M] [--timeout S]` says whether a review and its rechecks make progress. It prints `{"verdict": "progress"|"churn"|"uncertain", "summary": "<text>"}`.
- Input on stdin: `{"rounds": [{"findings": ["..."], "diff": "...", "diffStat": "..."}, ...]}`, at least two rounds, oldest first. `diff` is the change since the round before.
- Code decides first. No findings, or fewer than in any round before, is `progress`. The same findings as any earlier round, or two rounds in a row without a new lowest number of findings is `churn`. These need no key and no model.
- Otherwise the model answers `repeat` and `oscillate` over the last 6 rounds, each cut to 40 findings and 6,000 characters of diff. A yes to either is `churn`; two noes are `uncertain`.
- A model failure is `uncertain` with exit `0`. Bad input or a disabled route exits `2`.
- It only informs. The review workflow (`dot_t3/workflows/review.ts`) tells the lead and logs the verdict, and the watchdog flags it to the Coordinator. Neither stops a review or a merge.
- Off switch: `"status": "disabled"` on the `churn` role in the routing file.
- Logs one `action: "churn"` row per call. Findings and diffs are never logged.

## Quiet-thread judge (`agent-check quiet`)
`agent-check quiet [--model M] [--timeout S]` judges threads that ended their turn and have been quiet a while. The watchdog's collector (`dot_t3/workflows/stewards.ts`) picks the threads with SQL; this command only judges them. It reads JSON on stdin and prints one JSON line.
- Input: `{"threads": [{"threadId", "messageId", "step", "title", "seat", "quietMinutes", "lastRun", "openPrs": [{"repo", "number", "watched"}], "pendingAsk", "scheduledTask", "lastMessageFrom", "agentText", "inboundFrom", "inboundText"}]}`. At most 20 threads. `lastMessageFrom` is `agent`, `owner`, `other-agent` or `unknown`; `inboundFrom` is `owner`, `other-agent`, `unknown` or `none` (an inbound message has role `user`, so `agent` is rejected). The author kind comes from the message's `role` and `createdBy`: `assistant` is `agent`; `user` with `createdBy` `agent` is `other-agent`, with `user` is `owner`, anything else is `unknown`.
- Output: `{"verdicts": [{"threadId", "messageId", "step", "verdict"}], "errors": [{"threadId", "messageId", "step"}]}`. `verdict` is `done`, `waiting`, `handoff` or `unclear`. `errors` lists only threads whose own model call failed. A thread never attempted (the batch stopped, or there was no key) is in neither list. The output carries ids and the fixed verdict word only, never text.
- Questions, asked per thread (never mixing texts across threads) via `classify_many` honoring `batch_limit` (default `3` sends 1 request per thread; limits `2` and `1` short-circuit on `done` or `not wait`) (frozen; copied from the experiment that tuned them, so a poor result is reported, not tuned away): 1. `done`: does the agent's last message say its work is finished or handed over, nothing left to wait for or do? Yes: `done`. 2. `wait`: does it say it is waiting for, or holding until, something or someone else? No: `unclear`. 3. `handoff`: is the thing it waits for a reply, go-ahead, result or lifted hold from another agent or thread, rather than from the owner or from a timer, job or check it set up? Yes: `handoff`; no: `waiting`.
- What the model sees: a facts block (title, seat, quiet minutes, last run, open pull requests and whether T3 watches them, pending ask, scheduled task, who wrote the last message), the agent's last message, and the last message sent to the thread, whoever wrote it (the owner included). Each text is scrubbed of secrets by `scrub_secrets` first, then cut to 1,500 characters (the first 400 and the last 1,100). The title is scrubbed too. Message text is never logged and never printed.
- Exit `0` unless the input is bad (not JSON, a wrong field, more than 20 threads): exit `2`, with the field name and thread index and never a value; the input is not echoed.
- Fails soft, no retry: a thread whose call fails gets one `action: "quiet"` log row with outcome `error` (not one per question) and is listed in `errors`. After two threads in a row fail, the batch stops: a failure that hits two in a row is systemic (key, rate limit, outage), and the rest are in neither list. With no `OPENROUTER_API_KEY` the CLI builds the adapter, finds its key empty and raises once: one `error` row for the run, `{"verdicts":[],"errors":[]}`, exit `0`, no thread attempted.
- Logs one `action: "quiet"`, `rule: "quiet-judge"` row per attempted thread, with the thread id in `session`, tokens and cost (§14 fields). Outcome is the verdict or `error`.
- No kill switch of its own: the watchdog's `STEWARD_WATCHDOG_QUIET=0` stops it being called.
- Gold file `gold/quiet-threads.jsonl` is not `bench`-compatible: its rows hold ids, a hand label and a short note, never text, so they are scored by `scripts/quiet-bench.py gold`, which reads the texts from the T3 database read-only.

## Timeouts, retry and the deadline (`stop`, `bench`)
`agent-check stop` and `agent-check bench` share one wrapper (`RetryingClassifier`, `adapters/openrouter.py`, supporting both `classify` and `classify_many` and tracking `last_attempts` alongside `last_retries`). `triage`, `quiet`, `intent` and `claim-check` do not use it: they keep a 5 s `--timeout` and no retry. A plan `intent` check makes up to four calls, each with that `--timeout`: see "Plan intent check".
- `--timeout S` (default `8`): the HTTP timeout of one attempt. `--deadline S` (default `20`): one wall-clock limit for the whole run. For `stop` the clock starts as the first statement of `main()`, so the up-to-2 s 1Password key lookup counts. For `bench` each question has its own deadline.
- One retry, only for a transient failure: a read or connect timeout, a dropped or refused connection, a TLS fault, an incomplete body (`http.client.HTTPException`) or an HTTP 5xx. They are told apart by exception type (`isinstance`), never by message; `HTTPError` is checked before `URLError` because it subclasses it. A 4xx, bad JSON and a bad response shape are never retried.
- An attempt gets `min(--timeout, time left)`. With 0.05 s or less left nothing is tried (`deadline exhausted`); a retry needs more than 0.5 s left. When the tries run out the rule logs `error-let-through` and the run stops, as before (fail open, exit 0).
- Arithmetic every wrapper checks: the 20 s deadline plus a 3 s margin is below the Antigravity adapter's 25 s, the Pi extension's 25 s, the Cursor `stop` hook's 30 s and the 60 s hook timeouts of Codex and Antigravity. The Claude and Codex Stop commands pass no flag, so they get these defaults.
- Measures (`~/.local/state/agent-ops/agent-check.jsonl`, `action == "stop"`):
  - error rate: `jq -s '[.[]|select(.action=="stop")] | (map(select(.outcome=="error-let-through"))|length) / length' agent-check.jsonl`
  - the causes: `jq -r 'select(.action=="stop" and .outcome=="error-let-through") | .error' agent-check.jsonl | sort | uniq -c | sort -rn`
  - p99 latency: `jq -s '[.[]|select(.action=="stop")|.duration_ms]|sort|.[(length*0.99|floor)]' agent-check.jsonl`
  - Before (2214 stop rows since 2026-12-02): 9 transient errors (0.4%: 7 read timeouts, 1 TLS, 1 HTTP 503); p50 0.5 s, p95 1.6 s, p99 2.2 s.
  - Target: error rate at most 0.1% over 24 h, and no error row in a bench of the three benchmark gold sets. Between 0.1% and 2%: read the causes. Mostly timeouts: raise `STOP_TIMEOUT_S` (a constant in `adapters/openrouter.py`; the frozen Claude and Codex commands do not change). Mostly 5xx: provider side, note it. Above 2% in any 24 h: run the rollback in "Built-in Rules & Modes".

## Stop Hook & Exit Codes
- `0` — pass, `skipped-off`, `skipped-relay`, `skipped-no-numbers`, `counted`, `let-through`, `pass-retry` (`stop_hook_active: true`), or `error-let-through` (fail-open on missing key, timeout, HTTP error, invalid JSON).
- `2` — refusal (or `NOT_ELIGIBLE` on `bench` / invalid arguments). Refusal stderr always names the rule, playbook ID, and the correction to make.
- When Claude Code passes `{"stop_hook_active": true, ...}` on stdin, `agent-check stop` logs `pass-retry` and exits `0` immediately so Stop hooks never loop.

## Harness wiring (personal profile only)
Each harness that has a turn-end hook runs `agent-check stop` at the end of a turn and relays a refusal (exit 2) as "keep going" once. The CLI owns the kill switches and modes; no adapter knows them. Every adapter fails open, and every adapter marks the turn that follows its own refusal as `stop_hook_active: true`, so a refusal comes once per turn.

| Harness | Where it runs | How the reply text arrives | "Keep going" | Status |
|---|---|---|---|---|
| Claude Code | `Stop` hook in `settings.json` | stdin `last_assistant_message` | exit 2, stderr | in use before F1.4 |
| Pi | `.pi/agent/extensions/agent-check/index.ts`, on `agent_end` | the last assistant message of the run | `pi.sendUserMessage(..., {deliverAs: "followUp"})`, at most one per user turn | wired; two tests run the real CLI against a stub model server; not observed in a live Pi session |
| Codex | `Stop` group in `~/.codex/hooks.json` (`dot_codex/modify_hooks.json.tmpl`, second stage, personal only) running `.chezmoitemplates/codex_agent_check_stop_command` | stdin `last_assistant_message`, `stop_hook_active` (Claude-shaped) | exit 2 | wired; real `codex app-server hooks/list` lists the hook as event `stop` and `codex_trust_stop_hook.py` trusts it (observed); a real Codex turn firing it was not run |
| Antigravity (agy 1.5) | `agent-check-stop` entry in `~/.gemini/config/hooks.json` running `hooks/antigravity_agent_check.py` | **none in the payload**: the adapter reads the last `MODEL` / `PLANNER_RESPONSE` step of the file named by `transcriptPath` | stdout `{"decision":"continue","reason":...}` | wired and observed end to end: a real `agy -p` turn, a stand-in `agent-check` that refuses once, the reply was re-asked once and the second stop was sent with `stop_hook_active: true` |
| Cursor | `afterAgentResponse` and `stop` entries in `~/.cursor/hooks.json` (`dot_cursor/modify_hooks.json.tmpl`, personal-only stage), both running `hooks/cursor_agent_check.py` | `afterAgentResponse` has the text (`text`, `conversation_id`, `generation_id`): the first hook saves it under `<state>/cursor-reply/`; `stop` (`status`, `loop_count`, the same two ids) reads it | `stop` answers `{"followup_message": ...}`, which Cursor queues as the next prompt | wired and tested (relay tests, four-harness parity tests against the real CLI); the payload shapes are read from the installed bundle, not observed: one logged-in `cursor-agent` turn is still needed (dotfiles#1334) |

Real gaps, kept visible:
- **Antigravity: `continuationActive` is false on a continued stop** (observed: three Stop payloads of one turn read `executionNum` 0, 1, 2 and `continuationActive` false, false, false, though agy's own docs say it turns true). The adapter treats `executionNum > 0` as active as well. Observed: `executionNum` is 0 on the first Stop of every user turn (three turns of one conversation read 0, 0, 0) and 0 after a turn that ran a shell command, so it does not reset-leak into later turns. Without that, the first test run looped until agy's own limit. The reply text is read from a file, so a transcript that is missing or unreadable means nothing is checked. A Stop with `terminationReason` other than `NO_TOOL_CALL` (error, cancel, limit) is not checked.
- **Cursor: two hooks relay one reply, and it has not been seen in a live turn.** `afterAgentResponse` cannot block and `stop` has no text, so `hooks/cursor_agent_check.py after-response` saves `text` (atomic write, mode 0600, `<state>/cursor-reply/<conversation_id>--<generation_id>.txt`, files older than a day pruned) and `stop` reads it and runs `agent-check stop --deadline 20` with `session_id` = the conversation, `turn_id` = the generation and `stop_hook_active` false. Read from the installed bundle (cursor-agent 2026.12.02): both hooks get the same `generation_id` for one turn; Cursor does not wait for `afterAgentResponse`, so `stop` polls up to 3 s for the file; a hook entry takes `timeout` in seconds (ours: 10 and 30). `stop` is cheap on the turns that need no check: a `status` other than `completed` is logged `not-completed` and answered `{}` at once; `loop_count > 0` runs `agent-check` with `stop_hook_active: true` (it logs `pass-retry`) with no wait. A refusal is exit 2 **and** a stderr line starting `agent-check [<rule> / playbook:`; any other exit 2 (an old binary that rejects `--deadline` prints usage) or non-zero exit is a miss `bad-exit`, never a follow-up. It fails open: one JSON object, exit 0. Every miss is one line in `<state>/agent-check-adapter.jsonl` (`adapter: "cursor"`, `event`, `conversation_id`, `reason` of `no-reply-file`, `generation-mismatch` (a reply file exists for the conversation under another generation id: the ids do not line up), `not-completed`, `bad-json`, `subprocess-timeout`, `bad-exit`, `internal-error`); never the reply. Measures: misses above 10% of Cursor `stop` events in any 24 h (`no-reply-file` + `subprocess-timeout` + `generation-mismatch`), or one owner-reported false-positive refusal, means rollback: `agent-check mode all count` (the relay keeps running and never blocks); to remove the hooks, revert the commit. Not done: one logged-in `cursor-agent` turn to see both payloads and that `followup_message` re-asks (`cursor-agent` is installed here but not logged in).
- **Codex: the hook needs trust.** A new or changed hook is skipped silently until it is trusted, so `run_after_90_codex_hook_trust.sh.tmpl` trusts it on every full apply, with a separate personal-only script (`dot_local/user_scripts/executable_codex_trust_stop_hook.py`, which imports the shared `codex_trust_hooks.py` unchanged) run after the guard's, so a Stop-hook failure can never leave the pattern-kill guard untrusted (a scoped `chezmoi apply <path>` runs no scripts: run `~/.local/user_scripts/codex_trust_hooks.py` and `~/.local/user_scripts/codex_trust_stop_hook.py` by hand, each with its `--command`).
- **Pi, Codex and Cursor payload shapes marked "not observed" are inferred from the installed binary or the extension API, not seen in a live turn.**

The Pi extension logs a hook that could not run (missing binary, timeout, odd exit) as one row in `<state>/agent-check-adapter.jsonl` (`ts`, `adapter: "pi-extension"`, `session`, `outcome: "allowed"`, `cause`, `reason`, `duration_ms`), and shows a warning when a UI is attached. It never throws into the session.

## Change simplicity check (`agent-check pragmatism`)

Pass JSON on stdin with `intent` (bar and owner request) and `summary` (cumulative Git file statistics). The default decision model reads both with the installed design principles. Exit 0 prints `clear` or `reassess`. Check duration, score, tokens and cost in `agent-check.jsonl`.

## Spotter hunk intent check (`agent-check intent --kind spotter`)
Accepts the same input flags as `--kind delivered` (`--messages`, optional `--asks`, `--diff-stat`, `--model`, `--turn-key`, `--timeout`) and uses the `intent` route's model, threshold (`>= t_high`), and rule mode without requiring a new routing question key.
- State text: `OWNER MESSAGES:\n<owner>\n\nASKS / INTENT CHECKLIST:\n<asks>\n\nCHANGED HUNK (partial view of the diff):\n<hunk>`.
- Question: `Does this changed hunk give concrete evidence of violating or dropping an owner requirement? Do not treat absence from this partial view as a violation.` with contrastive `criteria` in `domain/models.py`.
- Logs `kind: "spotter"` on `agent-check.jsonl` rows. On preflight breach, prints `intent-preservation: over-limit` to stdout and exits `0` with zero HTTP requests so the caller can shrink to atomic or escalate.

## Plan intent check (`agent-check intent --kind plan`)
The `change` workflow once handed a *plan* to `intent` as "DELIVERED DIFF STAT" under the delivered-work question, so good plans scored 0.52-0.72 against a `>= 0.5` line and were refused (4 of 8 re-land runs). The classifier returns one probability and no text, so a refusal named nothing. Audit: shartifacts `855f5300e7cfe581449dbf53`. Approved 2026-12-08.
- `--kind delivered` (the default) is unchanged: `OWNER MESSAGES` / `ASKS / INTENT CHECKLIST` / `DELIVERED DIFF STAT`, `INTENT_RULE.question`, a refusal at `>= 0.5`, log rows without the new keys.
- `--kind plan`: the text is `OWNER INTENT:\n<owner>\n\nBRIEF / ASKS:\n<asks>\n\nPLAN (a proposal; nothing is built yet):\n<plan>`, exactly as given (no strip, no added newline: scores sit near the line, so whitespace can flip them). The question is `INTENT_PLAN_QUESTION` (`domain/models.py`): a plan is a proposal, a rule about how the work is done counts only if the plan breaks it, a routine step left unstated is not left out. The plan is refused only when the score is **strictly above 0.5** (six logged refusals sat at exactly 0.5; `classify()`'s own `>= 0.5` is untouched). The `intent-preservation` mode applies as before (`off`, `count`, `once`, `always`).
- **Naming.** When the plan gate fires in a mode other than `off` (a once-mode repeat that is let through is not named), the owner intent and asks are split into requirements (each line, and each sentence of a line, of 25 or more characters, bullets stripped, duplicates dropped, the first 40), one yes/no question per requirement is sent in batches of 16 (`classify_many`, one request per batch, at most 3), and the top scorer is named. A refusal prints two lines on stderr: the usual one (with `[requirement 7/18 (0.97)]` added, which also goes to `guard.jsonl`), then `refused requirement 7/18 (0.97) "<first 120 characters, whitespace collapsed>"`. Any failing batch means no name at all and the verdict stands (exit 2, one line); the tokens and cost of the batches that finished are still added to the row. Naming never changes a verdict.
- **Latency.** One bound: `--timeout` (default 5 s) per call, no retry wrapper on `intent`. Worst case 2 s key lookup + 5 s gate + 3 batches x 5 s = 22 s, inside the TS client's 30 s. A timeout in naming only drops the name.
- **Logs.** `agent-check.jsonl` rows of a plan check carry `kind: "plan"` (every outcome: pass, error, skipped-off, let-through, counted, refused) and, when a requirement was named, `requirement_index` and `requirement_score`. Never the text. The text appears only on stderr, in the journaled `check-plan` step result, and in the `plan-blockers` ask (see the workflow client).
- **Known miss: a silent omission.** The one silent-omission case the audit tested (S4: a real plan with its profile-check paragraph cut, no sentence saying so) scored 0.11 and is **missed** by the gate and by every variant tried; the old check scored it no differently from an approved plan. The plan reviewers that run after the check must catch such cases. The silent-omission rows of the gold set are in the recall number above for this reason.
- **Way back.** `agent-check mode intent-preservation count` (logs and names, never blocks) or `off`; code: `git revert`. **Measure.** `agent-check.jsonl` `intent` rows with `kind: "plan"` (`confidence`, `requirement_index`, `requirement_score`) and the `check-plan` rows of `workflows.jsonl`; a person marks each named refusal right or wrong. **Course change.** More than 1 wrong refusal in the first 20 `change` plan checks, or any true drop that passes the gate and is only caught at the build stage: set the mode to `count` and rework.

## Storage
`modes.json` is written atomically (temp file in the same directory, `chmod 0644`, `os.replace`), so a reader never sees a half-written file and a failed write leaves the old one and no temp file. `tests/agent-check` has a test that races a reader against 300 writes.

## Bench Promotion Gate
- Each Stop rule ships a balanced gold set (40 positive and 40 negative examples). The intent set has 50 of each. Run `agent-check bench --rule <rule> --gold <path>`.
- Gold JSONL rows: `{"text": "...", "expected": true|false}`.
- For every new bench, eligible iff `positives >= 40`, `negatives >= 40`, `precision = tp / (tp + fp) >= 0.90` and `recall = tp / positives >= 0.90`.
- Does not mutate modes unless `--promote` is passed (which promotes the rule to `once`).

## Logs (§14)
- Action log: `${AGENT_OPS_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-ops/agent-check.jsonl}`.
  Fields: `action_id`, `utc`, `action`, `rule`, `playbook_id`, `model`, `mode`, `outcome`, `confidence`, `duration_ms`, `input_tokens`, `output_tokens`, `cost_usd`, `session`, `error`. Rows of `plan` or `spotter` `intent` checks and plan `bench` also carry `kind: "plan"|"spotter"`; a plan row that named a requirement carries `requirement_index` (1-based) and `requirement_score`. These keys are written only when set. Never logs secrets or raw prompt/reply bodies, and never a requirement's text.
- The log records `invocation_id` (linking all rows from one `stop`, `quiet`, or `triage` invocation), `attempts`, `retries`, and safe returned model IDs alongside the requested model. In a batched Stop invocation, the first active row of each batch carries the batch's `attempts`, `retries`, HTTP `duration_ms`, tokens, and cost; subsequent active rows in that batch record `attempts: 0`, `retries: 0`, zero tokens/cost, and `duration_ms: 0` while retaining `invocation_id` and safe `returned_model` / `returned_model_omitted`. Skipped Stop rows record `invocation_id`, `attempts: 0`, `retries: 0`, `duration_ms: 0`, and zero tokens/cost. `prepare-rollback` logs `outcome: "prepared"` (or `"invalid-arg"` / `"error"`). Unsafe names are withheld with `returned_model_omitted: true`. Missing or mismatched identities invalidate the response.
- HTTP 429 diagnostic (delivered `intent` only): the error row and the message stay `openrouter HTTP 429`. The CLI prints one more stderr line, `rate-limit: {...}`, with `status`, `provider_name`, `provider_code`, `error_type`, `limit_source` (only from the fixed lists in `adapters/openrouter.py`), the `ratelimit_*` numbers, `retry_after_s` or `retry_after_utc`, and `omitted` (field names only, for present values that did not pass). Missing fields are absent, not guessed. Lists widen only by a reviewed change made in `adapters/openrouter.py`; the TS client checks shape only. The line reaches only the workflow client; it is never in a public message.
- Unified refusal log: `${AGENT_HARNESS_GUARD_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-harness/guard.jsonl}` (matches `executable_agent-refuse` schema verbatim).
