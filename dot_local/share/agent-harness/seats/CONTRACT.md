# Seat policy contract (version 2)

`seats.json` is the one place that says what each agent seat is. It is harness-neutral: the policy is written once, in plain fields. Each harness has a cell for each policy item in `conformance`, and a per-harness mapping hangs off the neutral fields. Per-harness files are projections of it: change the data, not a projection.

## Schema

- `policy_items`: the policy items every harness has a cell for: `tool_classes`, `mcp_scope`, `skills`, `compaction_window`, `advisor`, `effort`.
- `harnesses`: one entry per harness id (`claude`, `antigravity`, `pi`, `codex`, `cursor`) with `effort_option`, the name of the harness's effort option (`effort`, `thought_level`, `thinking`). `codex` and `cursor` are `null`: their effort option is not probed yet.
- `conformance`: the matrix. For each harness, each policy item has a cell: `{"state": "supported"}`, `{"state": "todo"}`, or `{"state": "limit", "doc": "<path>", "test": "<path>"}`. A `limit` names a doc and a test that exist in the repo. Every non-Claude cell starts `todo`; the adapter run for that harness flips it.
- `tool_classes`: neutral tool classes (`artifact`, `unused_orchestration`, `user_question`, `file_write`, ...), each with a `description` and `harnesses.claude`, the Claude Code tool names it covers.
- `mcp_scopes`: neutral MCP scopes (`standard`, `computer`, `memory-only`, `none`), each with `servers` and `harnesses.claude.file` (the Claude Code MCP file).
- `models`: a catalog keyed by name (`opus-medium`, `sonnet-high`, `haiku-xhigh`, `gemini-neon-high`, ...). Each entry has `label`, `harness` (where the model runs), `model` (the id that harness takes), `effort` (`low`, `medium`, `high` or `xhigh`), `instance` (an `antigravity` model only: the T3 Antigravity instance it runs under), and `pi.providers` (the Pi provider per side, `personal` and/or `work`) when Pi can reach the model. The harness's effort option name comes from `harnesses`.
- `pi`: what the Pi adapter renders. `defaultModel` (a catalog key), `subagentModel` (per side; the work side is machine data, `work-glm/<workGlmModelId>`, and stays in the template) and `thinkingLevels` (an ordered list of catalog keys per side: the order is the order of the file).
- `seats`: one entry per seat.
  - `playbook`: a file in this folder, or `none: <reason>`.
  - `capability`: `read-only`, `worker`, `lead`, `coordinator` or `chat`.
  - `model`: a catalog key, or `unset: <reason>` for a seat no workflow starts.
  - `instance`: the T3 provider instance that runs it.
  - `instructions`: `full` (the seat reads the user's CLAUDE.md) or `worker` (it does not; the same text comes from the worker folder).
  - `deny_tool_classes`: the tool classes the seat denies, in order (keys of `tool_classes`).
  - `mcp_scope`: a key of `mcp_scopes`.
  - `skills`: `{"keep": [...]}`, the skills left on; every other skill is turned off.
  - `compaction_window`: the auto-compact window in tokens (a positive integer).
  - `advisor`: `{"enabled": true|false}`, with an optional `model` (a catalog key), allowed only when `enabled` is `true`.
  - `harnesses` (optional): per-harness flags for the seat. `claude` takes the booleans `seat_file` (default `true`: the seat has a Claude Code seat file) and `seat_default_model` (the seat file also sets the seat's own model and effort; only `scout`). Other harnesses take no keys yet.
  - `variant_of` (`builder_small`): the seat is another model on a seat's instance and has no seat file.
  - `reviewer_name` and `extra_reviewers` (reviewer only): the name the workflows know the reviewer by, and the cross-review models, which must be on the `antigravity` harness and carry no `instance` of their own.

## Operations

- `scripts/seat_policy.py`: `load`, `validate` (the problems, in plain words), `check` (raises `PolicyError`), `project(harness, seat, profile)` (what the harness runs, or `unsupported: <reason>`; never empty), `seat_models`, `claude_seats`, `claude_deny`, `has_claude_seat_file`, `conformance_summary`, and the command line `python3 scripts/seat_policy.py [--policy FILE]`.
- `scripts/render_seat_models.py [--check]`: writes `models.json`, the table the T3 workflows read (`load-seat-models.ts`), or checks it is current.
- Adapters: `.chezmoitemplates/fleet_seat` (Claude Code seat files: reads `tool_classes`, `deny_tool_classes`, `skills`, `instructions`, `advisor`, `harnesses.claude.seat_default_model`), `.chezmoitemplates/pi_settings_desired` (Pi), and `models.json` (the workflows: each seat is projected through the harness its own model runs on).

## Invariants

- A model and effort appear once in the catalog (`harness`, `model`, `effort`); seats point at the entry (`builder`, `builder_small` and `scout` share Haiku xhigh, `coordinator` and `planner` share Gemini Neon high, and `lead` is Sonnet high, on purpose).
- Every playbook path exists; every model reference is a catalog key or `unset:` with a reason.
- `conformance` has every harness and every policy item, once each. No cell is missing, stateless, or on an item the policy does not list. A `limit` names a doc and a test: each path is relative, has no `..` part, and exists in the repo.
- A harness a seat does not run answers `unsupported: <reason>`.
- `models.json` is exactly what `seat_models()` renders. It lists `coordinator`, `lead`, `planner`, `builder`, `builder_small`, `scout` and `reviewers`; the `computer` and `homelab-chat` seats are not in it.
- Every Pi model a seat uses is in `enabledModels` (which stays literal in the template, with `packages`, because it is not seat policy).
- The Claude seat files, the T3 settings, the Pi settings and `models.json` render byte for byte as they did before the schema moved, on `personal` and `axon-work-computer`.

## Temporary duplication (until run 3)

For Claude Code, `mcp_scope`, `compaction_window` and `advisor.enabled` are marked `supported`, because Claude Code enforces them today. Their Claude-side facts are still written in other files: the T3 instance table (`dot_t3/private_userdata/modify_settings.json.tmpl`), the coordinator seat file (`dot_claude/fleet/seat-coordinator.json.tmpl`) and the `dot_claude/fleet/mcp*.json.tmpl` files. Until run 3 switches those templates to read `seats.json`, `tests/seat-policy` (`WiringPinTest`) renders them and holds both copies in lockstep, so drift fails the suite. The coordinator's MCP and advisor launch arguments live in the `coordinator` repo, and the work profile's restricted work mode owns no `seat-*` instances; so the T3 cross-check runs on `personal` only.

## Repo checkout and run 1b

`validate(policy, repo_root=REPO)` checks `limit` doc and test paths on disk whenever `repo_root` is not `None`: the repo's checks fail closed. When the deployed kernel (run 1b) runs outside a checkout, it passes `repo_root=None`; the path syntax is still checked.

## Log records

- `scripts/seat_policy.py` appends one record per run to `$SEAT_POLICY_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy.jsonl`): `ts`, `run_id`, `script`, `action` (`project`), `outcome` (`ok` or `refused`), `exit_code`, `duration_ms`, `policy_path`, `cells_by_state`, `problems`. A log that cannot be written does not change the exit code.
- The conformance suite appends one record per run to `$SEAT_POLICY_CONFORMANCE_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy-conformance.jsonl`) and prints it on stderr as `seat-policy-conformance: <json>`: `ts`, `run_id`, `action` (`conformance`), `outcome` (`ok` or `failed`), `tests_run`, `failures`, `errors`, `skipped`, `duration_ms`, `total_cells`, `cells_by_state`, `cells_by_harness`, `failed_tests`, `problems`.
