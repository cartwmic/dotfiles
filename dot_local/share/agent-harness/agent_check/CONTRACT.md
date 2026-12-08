# agent-check Contract (v1.3)

Standalone personal-only CLI (`~/.local/bin/agent-check`) and layered Python stdlib package (`~/.local/share/agent-harness/agent_check/`) for System One OpenRouter decision-model checks.

## Architecture (§2, §3, §7)
- `domain/models.py` — pure value types, approved model allowlist, built-in rule specs, and bench precision math. Zero I/O imports.
- `usecases/engine.py` — pure orchestration over `ClassifierPort`, `StatePort`, and `LogPort`. Zero I/O imports.
- `usecases/triage.py` — pure watchdog triage over `ClassifierPort` and `LogPort` (no `StatePort`: triage has no mode). Zero I/O imports.
- `usecases/churn.py` — pure churn judge over `ClassifierPort` and `LogPort` (its mode is read by the CLI and passed in). Zero I/O imports.
- `adapters/openrouter.py` — OpenRouter `/api/v1/systemone` HTTP client (`urllib.request`, 5 s default timeout) + 1Password key fallback, the error classifier (`TransientError`) and `RetryingClassifier`, the shared retry wrapper of `stop` and `bench`.
- `adapters/vouch.py` — `VouchCliVerifier`, the `VouchVerifierPort` adapter of the `unvouched-artifact` rule: runs the vouch rule's public command (`python3 hooks/shartifact_vouch.py state --path FILE | --artifact ID --budget S`, which prints `passed|draft|unvouched|unreadable`) as a child process and maps the word; it never imports the hooks module (design principles §7). `AGENT_CHECK_VOUCH_BIN` (default `~/.local/bin/vouch`) is passed to it as `SHARTIFACT_VOUCH_BIN`, and `AGENT_CHECK_VOUCH_STATE_CMD` replaces the command. A missing command, a timeout, a non-zero exit or any other word is `unreadable` (fail open). Personal only, like everything here; the work profile has no `shartifact_vouch.py`, so there it is always `unreadable`.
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
Three of the four stop rules and `intent-preservation` start in `once` mode (`unvouched-artifact` ships in `count`, see below): the first flagged reply or intent check of a turn is refused (exit 2) and the retry of that turn goes through (`let-through`). Each was graduated rule by rule (`default_mode=CheckMode.ONCE` on its `RuleSpec` in `domain/models.py`) after its gold set benched `ELIGIBLE` against the real model (2026-12-03: unverified-assertion, quantitative-show-work and unlinked-report precision 1.000 on 40y/40n; intent-preservation 0.961 precision, 98.0% recall on 50y/50n). The `RuleSpec` dataclass default stays `count`, so a new rule starts in shadow mode (logging, exit 0) until it earns its own line.
- `unverified-assertion` (playbook `752e92b4`)
- `quantitative-show-work` (playbook `8c62d5fa`)
- `unlinked-report` (playbook `bb26e236`). It is skipped on workflow threads (session id starts `workflow:`), because nobody reads those as a report: outcome `skipped-workflow`, exit 0, no classifier call. The other rules still run there.
- `unvouched-artifact` (playbook `7a6b8cfe`; `count` until it benches ELIGIBLE and `dotfiles#1324` passes its exit gate; details below)
- `intent-preservation` (playbook `cd5df9fd`, invoked via `agent-check intent`)
- `claim-check` (playbook `5e3b1a97`, invoked via `agent-check claim-check`; default mode `always`, because it only runs when called on purpose). It was `agent-check vouch` until F1.1; the name `vouch` now belongs to the standalone byte-bound 3-reader command (`dot_local/share/vouch/vouch/CONTRACT.md`). `claim-check` is one cheap classifier call and is never sign-off.

`claim-check` starts in `always`. `agent-check mode all <mode>` changes `claim-check` too, so after a kill-switch `agent-check mode claim-check always` restores it. A mode saved under the old name (`vouch`) still holds for `claim-check` until a mode is set under the new name; `agent-check mode vouch ...` is now an unknown rule (no alias), and `mode status` lists only `claim-check`.

Modes: `off` | `count` | `once` | `always`. One-command kill switch: `agent-check mode all off` or `agent-check mode <rule> off`.

**Rollback** of the graduation: one rule `agent-check mode intent-preservation count` (or any rule name); all of them `agent-check mode all count`, then `agent-check mode claim-check always` (because `all` also moves `claim-check`). **Re-graduate**: `agent-check mode all default`. A false-positive refusal from `intent-preservation` becomes a plan blocker in a `change` run (the owner can override it with a written reason) and stops a `merge-gate` merge (`plan-blocked`, no override), so roll that rule back first if refusals are often wrong.

`agent-check mode <rule>|all default` drops the saved mode (and one saved under a rule's old name, such as `vouch` for `claim-check`) so the built-in default applies again, and logs one `action: "mode"`, `outcome: "mode-reset"` row per rule with that default as its `mode`. A missing file or key is a no-op that still logs. `mode status` shows the mode in effect.

## `unvouched-artifact` (Stop rule, Lock 3 in a reply)
A sign-off document must not reach the owner unvouched, on a publish (the `shartifact-vouch` PreToolUse gate) or in a reply (this rule). The fast model answers one question: does this reply hand off a newly created plan, intent, audit, report or design doc to the owner for sign-off or review (short answers and routine code are no). The rule is then deterministic:
- **References.** `extract_artifact_refs(text, cwd)` (pure, `domain/models.py`) lists the `.md`/`.html` files the reply names (absolute, `~/`, `file://`, relative with a directory part, resolved against the hook payload's `cwd`) and the shartifacts links (`/view/<id>`, `/a/<id>`, `/preview/<id>`), after stripping backticks and trailing punctuation.
- **Verifier port.** `VouchVerifierPort` (`usecases/engine.py`): `verify_path(path, budget_s)` and `verify_artifact(id, budget_s)` return `VerifyResult` `passed | draft | unvouched | unreadable`. The engine does no I/O; `adapters/vouch.py` is the adapter, wired in `cli.py` for `stop` only. A file that does not exist is `unvouched`; `unreadable` is the verifier's own failure (no `vouch`, a timeout, a failed fetch).
- **Deadline.** Each call gets `min(5 s, time left)` of the run's one `--deadline` clock; with 0.05 s or less left the check fails open at once.
- **Outcomes** (`action: "stop"`, `rule: "unvouched-artifact"`): `pass` (classifier no), `pass-vouched` (every reference passed or is a draft), `refused` (a reference is unvouched), `no-path-refused` (the classifier said hand-off but the reply names nothing that can be checked: refused once, asking for the vouched file's path or a plain "this is a draft"), `let-through` (the retry in `once` mode), `counted` (`count` mode), `error-let-through` (the classifier failed), `verify-error-let-through` (the verifier failed).
- **A verifier error is not an outage.** `run_stop_check` ends the remaining Stop rules after `error-let-through`, which is meant for an OpenRouter outage. `verify-error-let-through` does not, so the other Stop rules still run.
- **Once mode.** The refusal message keeps the relay prefix `agent-check [unvouched-artifact / playbook:7a6b8cfe]` and says to run `vouch verify FILE` at level `sign-off` first. The retry of the turn goes through (`stop_hook_active` is `pass-retry` in `cli.py`), so this rule is the soft check; the hard gate is the PreToolUse publish guard (`hooks/shartifact_vouch_gate.py`).
- **Measures** (`~/.local/state/agent-ops/agent-check.jsonl`, `rule == "unvouched-artifact" and action == "stop"`): error rate `jq -s '[.[]|select(.rule=="unvouched-artifact" and .action=="stop")] | (map(select(.outcome=="error-let-through" or .outcome=="verify-error-let-through"))|length) / length' agent-check.jsonl` (course change at over 1%; read the verifier errors apart from the classifier's); false-block rate = `refused` + `no-path-refused` rows on replies that were not sign-off artifacts, divided by the non-artifact replies the rule saw (course change at over 10%; sample 20 blocked rows by hand using session id and time, since the log never holds text, and record each label in `~/.local/state/agent-ops/unvouched-artifact-review.jsonl` as `{"action_id", "label": "artifact"|"not-artifact"}` with the reply text recovered from the session transcript); `no-path-refused` is reported separately, as the likeliest false-block source.
- **Rollback.** `agent-check mode unvouched-artifact off`. **Graduation.** Ships in `count` (the `RuleSpec` default). Only a bench of `ELIGIBLE` (`>=40y/40n`, precision `>=0.90`) against the real model, and `dotfiles#1324` having passed its exit gate (the parent intent's own words, `/tmp/phase4-residuals-intent.md` line 47: "`>=90%` pass rate within 2 rounds and `<15 min` median runtime on real sign-off documents, logged in `~/.local/state/agent-ops/workflows.jsonl` and `~/.local/state/agent-ops/vouch.jsonl`"), flip `default_mode` to `ONCE` and move the two seat tags `S-COORDINATOR-11` and `S-LEAD-12` to `actual=3 should=3`. **Decision (2026-12-04, Michael, Phase 4 Intent `ca78dc4c37b773e42e416476`):** hold `count` and the two seat tags at `actual=4 should=3` (and `max_lag` at 35) until the `#1324` exit gate passes, even though the 40y/40n bench was ELIGIBLE (precision 1.000). The last `vouch-fast-smoke` run in `workflows.jsonl` ended `max-rounds`, so the gate is not met. The flip, the tags and `max_lag` go in one PR once it is.

## Claim check (`agent-check claim-check`)
`agent-check claim-check --claim-file <path> --evidence-file <path> [--model M] [--turn-key K] [--timeout S]` asks the System One model whether the cited evidence supports the claim. The model sees `CLAIM:\n<claim>\n\nEVIDENCE:\n<evidence>` (an empty evidence file is sent as `(none provided)`).
- Positive (`noul >= 0.5`) means the claim is **unsupported**: refuse, exit `2`, stderr names rule `claim-check`, playbook `5e3b1a97` and the off-switch; refusal also appended to `guard.jsonl`.
- Negative: prints `claim-check: pass`, exit `0`. Fail-open (missing key, timeout, HTTP error, bad JSON) logs `error-let-through`, exit `0`.
- An empty claim, an unreadable file or an unapproved model exits `2` as `invalid-arg`.
- Logs one `action: "claim-check"` row per call (§14 fields). Claim and evidence bodies are never logged.
- Kill switch: `agent-check mode claim-check off`. In `once` mode the refuse-once key defaults to a hash of claim + evidence, so a different claim still refuses.

## Watchdog triage (`agent-check triage`)
`agent-check triage [--model M] [--timeout S]` reads the watchdog's candidate summary as JSON on stdin and prints one JSON object on stdout:
`{"severity": "info"|"warn"|"critical", "summary": "<text>", "recommended_action": "ack"|"investigate"|"disable-all"|"upgrade-model"}`.
- Input: `{"agentCheckErrors": n, "workflowFailures": n, "crashedRuns": n, "traceErrors": n, "details": ["..."]}`; the four counts are non-negative integers; `planeSyncFailures`, `planeSyncStale`, `linksExpiring`, `missedWakes`, `stalledThreads`, `orphanSubagents`, `stewardFaults` and `churnAlerts` are optional non-negative integers (absent means 0; the watchdog sends them, and `details` names the source, link, workflow, thread, subagent, steward or churning workflow target); `details` is a list of strings. Anything else exits `2` as `invalid-arg`.
- The decision model answers yes/no questions only, so the verdict comes from up to three of them (is it critical, is it a real problem, is the decision model the cause, would switching the checks off stop the harm). `summary` is built from the counts alone, never written by the model. Secrets in `details` are scrubbed before they are sent.
- Worst case three questions of `--timeout` seconds each (default 5) plus the 2 s key lookup, which fits the watchdog's 30 s limit. Triage keeps its 5 s timeout and has no retry wrapper.
- **Fails closed:** a missing key, timeout, HTTP error or bad response prints nothing on stdout and exits `2`. It is not a rule, has no mode, and `agent-check mode all off` does not turn it off.
- Logs one `action: "triage"`, `rule: "watchdog-triage"` row per call (§14 fields); `outcome` is the severity, or `error`. Candidate bodies are never logged.

## Churn judge (`agent-check churn`)
`agent-check churn [--model M] [--timeout S]` says whether a plan, gap or review loop is making progress. It reads JSON on stdin and prints one JSON line, always exit `0` unless the input is bad:
`{"verdict": "progress"|"churn"|"uncertain", "summary": "<text>", "source": "hash"|"no-op"|"model"|"off"|"error"}`.
- Input: `{"kind": "plan"|"gaps"|"review", "rounds": [{"round": n, "findings": ["..."], "diff": "...", "diffStat": "..."}, ...]}`. Rounds are oldest first; the last is the current round. At least 2 rounds. Anything malformed (or one round) exits `2` as `invalid-arg`.
- Step 0, no model call, no key needed: whitespace is normalised. If the current round's findings (normalised, sorted, hashed) equal any earlier round's, the verdict is `churn`, source `hash`. Else an empty current diff is `churn`, source `no-op`. Both apply only while the current round still has findings (no findings left is not churn). This catches A -> B -> A over three rounds.
- Step 1: only after step 0 does not decide. The model sees the last 6 rounds, capped (40 findings of 400 chars, 6000 chars per diff, `diffStat` whole) and scrubbed of secrets. It answers up to three yes/no questions, in order: `repeat` (do the current findings substantially repeat an earlier round's), `oscillate` (does the current diff undo an earlier change), `fewer` (are fewer problems left, or the earlier ones resolved). `oscillate` yes is `churn` (the third question is then not asked). Otherwise: repeat yes, fewer no is `churn`; repeat yes, fewer yes is `progress`; repeat no, fewer yes is `progress`; repeat no, fewer no is `uncertain`. `summary` is fixed text, never written by the model.
- Model and key: the same `OpenRouterDecisionAdapter` and approved models as `triage` (default `liquid/d1.3-ultra`). The adapter, and so the 1Password key lookup, is created only when step 0 did not decide and the mode is not `off`.
- Fails soft: a classifier error, timeout or missing key is verdict `uncertain`, source `error`, exit `0`, log outcome `error`. It never blocks work.
- **Kill switch:** the judge is `churn-judge`. It is not in `ALL_RULES`, so `mode all`, bench and the stop hooks never touch it. `agent-check mode churn-judge off|count|once|always|default` sets it; the default is `always` (on) and only `off` changes anything. With `off` the CLI prints exactly `{"verdict":"uncertain","summary":"skipped-off","source":"off"}`, exits `0`, reads no stdin and builds no model adapter. `agent-check mode churn-judge` (no value) prints `churn-judge<TAB><mode>`. `mode status` prints a `churn-judge` line only when its mode is not the default, so the rule list stays as it was and an `off` is visible. Undo: `agent-check mode churn-judge default`.
- Logs one `action: "churn"`, `rule: "churn-judge"` row per call (§14 fields); `outcome` is the verdict, `error`, or `skipped-off`. Findings and diffs are never logged.

## Timeouts, retry and the deadline (`stop`, `bench`)
`agent-check stop` and `agent-check bench` share one wrapper (`RetryingClassifier`, `adapters/openrouter.py`). `triage`, `churn`, `intent` and `claim-check` do not use it: they keep a 5 s `--timeout` and no retry.
- `--timeout S` (default `8`): the HTTP timeout of one attempt. `--deadline S` (default `20`): one wall-clock limit for the whole run. For `stop` the clock starts as the first statement of `main()`, so the up-to-2 s 1Password key lookup counts. For `bench` each question has its own deadline.
- One retry, only for a transient failure: a read or connect timeout, a dropped or refused connection, a TLS fault, an incomplete body (`http.client.HTTPException`) or an HTTP 5xx. They are told apart by exception type (`isinstance`), never by message; `HTTPError` is checked before `URLError` because it subclasses it. A 4xx, bad JSON and a bad response shape are never retried.
- An attempt gets `min(--timeout, time left)`. With 0.05 s or less left nothing is tried (`deadline exhausted`); a retry needs more than 0.5 s left. When the tries run out the rule logs `error-let-through` and the run stops, as before (fail open, exit 0).
- Arithmetic every wrapper checks: the 20 s deadline plus a 3 s margin is below the Antigravity adapter's 25 s, the Pi extension's 25 s, the Cursor `stop` hook's 30 s and the 60 s hook timeouts of Codex and Antigravity. The Claude and Codex Stop commands pass no flag, so they get these defaults.
- Measures (`~/.local/state/agent-ops/agent-check.jsonl`, `action == "stop"`):
  - error rate: `jq -s '[.[]|select(.action=="stop")] | (map(select(.outcome=="error-let-through"))|length) / length' agent-check.jsonl`
  - the causes: `jq -r 'select(.action=="stop" and .outcome=="error-let-through") | .error' agent-check.jsonl | sort | uniq -c | sort -rn`
  - p99 latency: `jq -s '[.[]|select(.action=="stop")|.duration_ms]|sort|.[(length*0.99|floor)]' agent-check.jsonl`
  - Before (2214 stop rows since 2026-12-02): 9 transient errors (0.4%: 7 read timeouts, 1 TLS, 1 HTTP 503); p50 0.5 s, p95 1.6 s, p99 2.2 s.
  - Target: error rate at most 0.1% over 24 h, and no error row in a bench of the five gold sets. Between 0.1% and 2%: read the causes. Mostly timeouts: raise `STOP_TIMEOUT_S` (a constant in `adapters/openrouter.py`; the frozen Claude and Codex commands do not change). Mostly 5xx: provider side, note it. Above 2% in any 24 h: run the rollback in "Built-in Rules & Modes".

## Stop Hook & Exit Codes
- `0` — pass, `skipped-off`, `skipped-workflow` (`unlinked-report` on a `workflow:` session), `counted`, `let-through`, `pass-retry` (`stop_hook_active: true`), or `error-let-through` (fail-open on missing key, timeout, HTTP error, invalid JSON).
- `2` — refusal (or `NOT_ELIGIBLE` on `bench` / invalid arguments). Refusal stderr always names the rule, playbook ID, and off-switch (`C48=0`).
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

## Workflow client (`agent-check intent`)
`intent-check.ts` (beside this file) is the T3 workflows' client. It runs `agent-check intent --messages <owner intent> --diff-stat <delivered> [--asks <goal>] --turn-key <key>` through async `execFile` (T3 runs workflows on one Node event loop, so nothing here may block it), with a 30 s timeout and no `--model`. It never rejects: a missing binary, a timeout, an unreadable answer or `error-let-through` is outcome `error`. Outcomes: `passed` (`pass`, `skipped-off`), `warn` (`counted`, `let-through`), `blocked` (exit 2 naming `intent-preservation / playbook:`), `error`.
- `change.ts`: after `explore-and-plan`, when an Owner Intent exists, the journaled step `check-plan` compares it with the plan (and `check-plan-r<n>` compares each revised plan). The `check-plan` outcome word and its log row do not change. What the outcome does:
  - A refusal (`blocked`, and a once-mode `let-through` too) does not end the run. It is one plan blocker with the text "agent-check intent refused the plan: it may have dropped part of the Owner Intent" (a `let-through` is outcome `warn` as well, but it is counted once, as the refusal), and the plan reviewers run as for any other blocker. The planner gets the blocker in each revise round; a revised plan that passes the check clears it. A blocker still standing goes to the owner in the `plan-blockers` question: `override` (a written reason is required; it is logged in the `plan-gate` row and the change record) goes on; `stop`, no answer or no reason ends the run as `plan-failed`.
  - `warn` that is not a refusal (`counted`) is a plan blocker with its own text ("agent-check intent flagged a possible drop of the Owner Intent") and is also noted in the implement brief.
  - `error` (a timeout, no binary, an unreadable answer) is the only outcome let through with just a note in the implement brief; it is not a blocker.
  - Note in the implement brief when a refusal happened: "refused (...)" while it stands at the gate; "refused an earlier plan (...); a revised plan then passed the check" when the last check passed; and "...the revised plan's check then ended as <outcome>, not passed" when the last check did not pass.
  - The `plan-gate` rows (`passed`, `passed-after-revise`, `override`, `failed:<choice>`) carry `refused` (the refusal still stands at the gate) and `refusedEarlier` (some check refused the plan in this run), so overrides of refusals can be counted. Measure: retune or retire `intent-preservation` when 3 or more of the last 10 `plan-gate` rows with `refusedEarlier: true` are `override` rows with `refused: true`.
  - `CHANGE_AGENT_CHECK_BIN` overrides the binary (tests).
- `merge-gate.ts`: an optional `intentFile` in the payload. When given, the step `check-plan` compares it with the PR's file list (`gh pr view --json files`, as `path | +added -deleted` lines) before the merge. Only a refusal (`blocked`, and a once-mode `let-through` too) stops the merge, with `{merged: false, outcome: "plan-blocked", prUrl}`; every other outcome continues. `MERGE_GATE_AGENT_CHECK_BIN` overrides the binary.
- The turn key is per run (`change:<name>`, `merge-gate:<prUrl>`), because refuse-once is keyed on session, rule and turn key.
- Both log one row per check to `workflows.jsonl` (the stage log for change, `action: "check-plan"` for merge-gate): the outcome, a short detail and the duration. Never the owner's text.
- Renamed names (the plan-stage ids of `change` and the `merge-gate` action, rows before this change keep the old names, so query both): `explore-and-intent` -> `explore-and-plan`; `check-intent`, `check-intent-r<n>` -> `check-plan`, `check-plan-r<n>`; `intent-check-<reviewer>`, `intent-check`, `mark-intent-check-start`, `log-intent-check` -> `plan-check-<reviewer>`, `plan-check`, `mark-plan-check-start`, `log-plan-check`; `write-intent-artifact`, `intent-artifact` -> `write-plan-artifact`, `plan-artifact`; `intent-blockers` -> `plan-blockers`; `log-intent-gate*`, `log-intent-override`, `intent-gate` -> `log-plan-gate*`, `log-plan-override`, `plan-gate`; `approve-intent`, `intent-approval` -> `approve-plan`, `plan-approval`; `intent-blocked`, `intent-failed`, `intent-mismatch` -> `plan-blocked`, `plan-failed`, `plan-mismatch`.

## Removing a synthetic row (`scripts/strip-agent-check-row.py`)
The action log is append-only, so one test row left in it (the triage row `f19fbb6e6112`) skews every rate. `python3 scripts/strip-agent-check-row.py --id <action_id> [--log PATH] [--dry-run]` (repo-only, never deployed) refuses unless exactly one row matches, backs the log up to `agent-check.jsonl.bak-<utc>`, rewrites the other rows byte for byte, copies any row appended meanwhile, and swaps the file with `os.replace`. It records the removal in `<state>/agent-check-adapter.jsonl` (`adapter: "strip-agent-check-row"`, `action: "log-strip"`, `rows_before`, `rows_after`, `reason`), never in `agent-check.jsonl`, so the log's line count falls by exactly one. A row appended in the milliseconds between its last re-stat and the swap is lost (appenders do not lock; the backup holds it).

## Storage
`modes.json` is written atomically (temp file in the same directory, `chmod 0644`, `os.replace`), so a reader never sees a half-written file and a failed write leaves the old one and no temp file. `tests/agent-check` has a test that races a reader against 300 writes.

## Bench Promotion Gate
- Shipped gold sets, five: one per Stop rule (`gold/unverified-assertion.jsonl`, `gold/quantitative-show-work.jsonl`, `gold/unlinked-report.jsonl`, `gold/unvouched-artifact.jsonl`, each 40 positives and 40 negatives; `unvouched-artifact` benches the classifier stage only, the verifier is deterministic and has its own tests: the positives are the flagged case for that rule, unverified claims, a number with no working shown, a report with no link; the negatives are the same kind of text done properly) and `gold/intent-preservation.jsonl` (50 and 50, owner intent beside a delivery that dropped part of it or kept all of it). A test checks each file's schema, balance and duplicates and that `bench` reads it. Run `agent-check bench --rule <rule> --gold <path>`.
- Gold JSONL rows: `{"text": "...", "expected": true|false}`.
- Eligible iff `positives >= 40`, `negatives >= 40`, and `precision = tp / (tp + fp) >= 0.90`.
- Does not mutate modes unless `--promote` is passed (which promotes the rule to `once`).

## Logs (§14)
- Action log: `${AGENT_OPS_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-ops/agent-check.jsonl}`.
  Fields: `action_id`, `utc`, `action`, `rule`, `playbook_id`, `model`, `mode`, `outcome`, `confidence`, `duration_ms`, `input_tokens`, `output_tokens`, `cost_usd`, `session`, `error`. Never logs secrets or raw prompt/reply bodies.
- Unified refusal log: `${AGENT_HARNESS_GUARD_LOG:-${XDG_STATE_HOME:-~/.local/state}/agent-harness/guard.jsonl}` (matches `executable_agent-refuse` schema verbatim).
