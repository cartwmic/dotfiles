# Seat policy contract (version 2)

`seats.json` is the one place that says what each agent seat is. It is harness-neutral: the policy is written once, in plain fields. Each harness has a cell for each policy item in `conformance`, and a per-harness mapping hangs off the neutral fields. Per-harness files are projections of it: change the data, not a projection.

## Schema

- `policy_items`: the policy items every harness has a cell for: `tool_classes`, `mcp_scope`, `skills`, `compaction_window`, `advisor`, `effort`.
- `harnesses`: one entry per harness id (`claude`, `antigravity`, `pi`, `codex`, `cursor`) with `effort_option`, the name of the harness's effort option (`effort`, `thought_level`, `thinking`). `cursor` is `null`. Codex's option is `reasoningEffort`.
- `conformance`: the matrix. For each harness, each policy item has a cell: `{"state": "supported"}`, `{"state": "todo"}`, or `{"state": "limit", "doc": "<path>", "test": "<path>"}`. A `limit` names a doc and a test that exist in the repo. Every non-Claude cell starts `todo`; the adapter run for that harness flips it.
- `tool_classes`: neutral tool classes (`artifact`, `unused_orchestration`, `user_question`, `file_write`, ...), each with a `description` and `harnesses.claude`, the Claude Code tool names it covers.
- `mcp_scopes`: neutral MCP scopes (`standard`, `computer`, `memory-only`, `none`), each with `servers` and `harnesses.claude.file` (the Claude Code MCP file).
- `models`: a catalog keyed by name (the keys are in `seats.json`; the seat-to-model assignments are not here: they live in `~/.config/agent-harness/seat-models.json`, read with `seat-models show`, and the Neon reviewer's model is there too). Each entry has `label`, `harness` (where the model runs), `model` (the id that harness takes), `effort` (`low`, `medium`, `high` or `xhigh`), `instance` (an `antigravity` model only: the T3 Antigravity instance it runs under), and `pi.providers` (the Pi provider per side, `personal` and/or `work`) when Pi can reach the model. The harness's effort option name comes from `harnesses`.
- `pi`: what the Pi adapter renders. `defaultModel` (a catalog key), `subagentModel` (per side; the work side is machine data, `work-glm/<workGlmModelId>`, and stays in the template) and `thinkingLevels` (an ordered list of catalog keys per side: the order is the order of the file).
- `seats`: one entry per seat.
  - `playbook`: a file in this folder, or `none: <reason>`.
  - `capability`: `read-only`, `worker`, `lead`, `coordinator` or `chat`.
  - `model` (optional): a catalog key, or `unset: <reason>`. Only seats whose rendered files need one name a model here (see "Seat assignments" below).
  - `instance` (optional): the T3 provider instance that runs it. A seat that names a model needs one.
  - `instructions`: `full` (the seat reads the user's CLAUDE.md) or `worker` (it does not; the same text comes from the worker folder).
  - `deny_tool_classes`: the tool classes the seat denies, in order (keys of `tool_classes`).
  - `mcp_scope`: a key of `mcp_scopes`.
  - `skills`: `{"keep": [...]}`, the skills left on; every other skill is turned off.
  - `compaction_window`: the auto-compact window in tokens (a positive integer).
  - `advisor`: `{"enabled": true|false}`, with an optional `model` (a catalog key), allowed only when `enabled` is `true`.
  - `harnesses` (optional): per-harness flags for the seat. `claude` takes the booleans `seat_file` (default `true`: the seat has a Claude Code seat file) and `seat_default_model` (the seat file also sets the seat's own model and effort; only `scout`). Other harnesses take no keys yet.
  - `variant_of` (`builder_small`): the seat is another model on a seat's instance and has no seat file.

## Seat assignments

Which model each seat runs is not in this policy. It is `~/.config/agent-harness/seat-models.json`, which `seat-models` and the workflows read. chezmoi creates that file once, when it is missing, and never overwrites it. Where a template renders from `seats.json` (the builder's `advisor.model`, scout's `harnesses.claude.seat_default_model` and its `model`, and the Pi defaults under `pi`), those values are rendered seat-file defaults, not the seat assignment; the assignment is the file above.

## Operations

- `seats/seat_policy.py` (this folder; it deploys beside `seats.json` on `personal` only, and the source tree runs it in place): `load`, `validate` (the problems, in plain words), `check` (raises `PolicyError`), `project(harness, seat, profile)` (what the harness runs, or `unsupported: <reason>`; never empty), `claude_seats`, `claude_deny`, `has_claude_seat_file`, `conformance_summary`, and the command line `python3 ~/.local/share/agent-harness/seats/seat_policy.py [--policy FILE]` (from the source tree: `python3 dot_local/share/agent-harness/seats/seat_policy.py`).
- Adapters: `.chezmoitemplates/fleet_seat` (Claude Code seat files: reads `tool_classes`, `deny_tool_classes`, `skills`, `instructions`, `advisor`, `harnesses.claude.seat_default_model`) and `.chezmoitemplates/pi_settings_desired` (Pi).
- `seat-models` (`dot_local/bin/executable_seat-models`) reads and changes the seat assignments in `~/.config/agent-harness/seat-models.json`. The T3 workflows read the same file through `seats/load-seat-models.ts`.

## Invariants

- A model and effort appear once in the catalog (`harness`, `model`, `effort`); seats point at the entry. Which seat runs which entry is in `seat-models.json`, not here.
- Every playbook path exists; every model reference is a catalog key or `unset:` with a reason.
- `conformance` has every harness and every policy item, once each. No cell is missing, stateless, or on an item the policy does not list. A `limit` names a doc and a test: each path is relative, has no `..` part, and exists in the repo.
- A harness a seat does not run answers `unsupported: <reason>`.
- No seat file or Pi setting is rendered from a seat assignment that is not in this policy. Seats with no model here answer `unsupported: no model in seats.json` for every harness.
- Every Pi model a seat uses is in `enabledModels` (which stays literal in the template, with `packages`, because it is not seat policy).
- The Claude seat files, the T3 settings and the Pi settings render byte for byte as they did before the schema moved, on `personal` and `axon-work-computer`.

## Temporary duplication (until run 3)

For Claude Code, `mcp_scope`, `compaction_window` and `advisor.enabled` are marked `supported`, because Claude Code enforces them today. Their Claude-side facts are still written in other files: the T3 instance table (`dot_t3/private_userdata/modify_private_settings.json.tmpl`), the coordinator seat file (`dot_claude/fleet/seat-coordinator.json.tmpl`) and the `dot_claude/fleet/mcp*.json.tmpl` files. Until run 3 switches those templates to read `seats.json`, `tests/seat-policy` (`WiringPinTest`) renders them and holds both copies in lockstep, so drift fails the suite. The coordinator's MCP and advisor launch arguments live in the `coordinator` repo, and the work profile's restricted work mode owns no `seat-*` instances; so the T3 cross-check runs on `personal` only.

## Repo checkout and deployed copy

`validate(policy, repo_root=REPO)` checks `limit` doc and test paths on disk whenever `repo_root` is not `None`: the repo's checks fail closed. The deployed kernel finds no checkout, so `REPO` is `None` and `validate` checks only the path syntax of `limit` cells.

## Log records

- `seats/seat_policy.py` appends one record per run to `$SEAT_POLICY_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy.jsonl`): `ts`, `run_id`, `script`, `action` (`project`), `outcome` (`ok` or `refused`), `exit_code`, `duration_ms`, `policy_path`, `cells_by_state`, `problems`. A log that cannot be written does not change the exit code.
- The conformance suite appends one record per run to `$SEAT_POLICY_CONFORMANCE_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy-conformance.jsonl`) and prints it on stderr as `seat-policy-conformance: <json>`: `ts`, `run_id`, `action` (`conformance`), `outcome` (`ok` or `failed`), `tests_run`, `failures`, `errors`, `skipped`, `duration_ms`, `total_cells`, `cells_by_state`, `cells_by_harness`, `failed_tests`, `problems`.

## T3 adapters

`t3_adapters` in `seats.json` says how each harness's seat instances are made in T3. The personal T3 template (`dot_t3/private_userdata/modify_private_settings.json.tmpl`) reads it. The probe notes, decisions and deferrals for run 3 are in the run 3 PR body, not here.

- One entry per harness (`claude`, `antigravity`, `pi`, `codex`, `cursor`), with these fields:
  - `enabled`: the flag. Off until that harness's adapter run turns it on.
  - `driver`: the T3 driver id, or `null` when T3 has no driver for the harness (Claude, Cursor).
  - `prefix`: the instance id is `<prefix><seat>`, for example `codex-seat-builder`.
  - `os`: the `.chezmoi.os` values the instances are made on (`linux`, `darwin`).
  - `seat_env`: how the seat name reaches the session. `T3_SEAT` puts it in the instance `environment`. A value that starts with `--` (Pi: `--name`) is a launch-argument flag: the template writes `<flag> <seat>` into the instance's `config.launchArgs`. For `pi` the template writes `--name seat:<seat> --extension <deployed seat-guard index.ts>` instead, so the seat guard loads on the launch and a missing guard stops Pi at startup (see the Limits below).
  - `effort_values`: the harness-wide effort set, the intersection of the per-model lists.
  - `effort_values_by_model` (optional, Claude only): the values each model accepts. A model not listed allows nothing.
  - `fast_reader_effort`: the value a fast vouch reader runs at. It is one of `effort_values`.
  - `hidden_models`: the model slugs the picker should hide for the harness. Each driver's full list is in `tests/t3-hub/fixtures/driver-models/`.
- `withEffort` (`load-seat-models.ts`) checks a value against the seat's own model when the harness has `effort_values_by_model`, and against `effort_values` otherwise. A model or harness it cannot match is refused, never allowed.
- The template makes `<prefix><seat>` instances only while `enabled` is true (`seat_env` is `T3_SEAT` or a launch-argument flag). It owns every `<prefix><seat>` id whatever the flag, so a flag turned off deletes its instances on the next apply.
- Claude has no driver and no prefix. Its `seat-<id>` instances stay hand-made.
- Picker hiding is written by `dot_t3/private_userdata/modify_client-settings.json.tmpl`, not by `settings.json`. It owns `providerModelPreferences[<prefix><seat>]` for the same ids. With the flag on, the entry is `{hiddenModels: hidden_models, modelOrder: []}`. With it off, the entry is deleted. Every other key passes through unchanged. With every flag off, blank input (zero bytes or whitespace only) passes through unchanged, not as `{}`; with a flag on, blank input starts from `{}`. The work profile never gets that file (`.chezmoiignore`).

## Seat guard and seat stop (AGENT-41 run 2)

- `allow_tool_classes` (optional, on a seat): the only tool classes the seat may use. A seat with it is restricted: a tool outside those classes, or in no class, is denied. It must be non-empty, name known classes, and not overlap `deny_tool_classes`. Only `scout` has it: `read`, `shell`, `helper`, `skill`, `tool_search`, `advisor`, `tracking`, `session`, `schedule_read`.
- `harnesses.<h>.native_deny` (optional boolean; `claude` is `true`): the harness's own deny list already enforces `deny_tool_classes`, so the guard skips its `deny_class` rule there. It skips only that rule; `allow_tool_classes` still applies on Claude.
- Tool classes: a class's `harnesses.claude` list is required; `codex`, `pi`, `antigravity`, `cursor` lists are optional (non-empty, unique). One tool name may be in one class per harness. New classes, each with a `claude` list: `read` (Read, Grep, Glob, LS, WebFetch, WebSearch), `shell` (Bash, Monitor), `helper` (Agent, Task), `skill` (Skill), `tool_search` (ToolSearch), `advisor` (advisor; writes no files), `tracking` (TodoWrite; writes no files), `session` (EnterPlanMode, ExitPlanMode; writes no files), `schedule_read` (CronList; lists cron jobs, creates none), `notify` (PushNotification; sends a push to the owner's device). Scout's `allow_tool_classes` is `read`, `shell`, `helper`, `skill`, `tool_search`, `advisor`, `tracking`, `session`, `schedule_read`, so scout may list cron jobs (CronList). `notify` (PushNotification) is in neither scout list, so the guard denies it on scout by omission (`not_allowed_class`). Scout's `deny_tool_classes` is unchanged from main, so no rendered native deny list changes. The inventory (`scout_tools.json`) is the real scout init: it lists `Task` (in `helper`), not `Agent`, and no TodoWrite, EnterPlanMode or ExitPlanMode. Every name in it has a tool class; `inventory_check` requires a class, and a class scout does not allow is still denied. A bare server prefix (`mcp__t3-code`) matches only `mcp__t3-code__*`.
- `seats/seat_guard.py` (`python3 -I seat_guard.py --harness claude|cursor|pi [--seat S]`, payload on stdin): reads `COORDINATOR_SEAT`. With `--seat S` the env must be exactly `S`. No seat at all is an owner session: allow. Rules, in order, each named in the reason: `seat_mismatch`, `policy_problem` (seats.json missing, unparsable or not `check()`), `unknown_seat`, `not_allowed_class`, `allowed_class`, `deny_class`, `default_allow`, and `crash` (anything that raised, with a seat set: the exception type only, never its text). A seat set always denies on a fault.
- `--replay ID`: re-decides a logged tool call from its line. Replayable rules: `unknown_seat`, `allowed_class`, `not_allowed_class`, `deny_class`, `default_allow`. Exit codes: 0 same outcome, 1 different, 2 unknown id, 3 `seats.json` changed since the call (its `policy_sha` differs), 4 not replayable (`owner`, `seat_mismatch`, `policy_problem`, `crash`, or no `policy_sha`). Invalid replay arguments and errors reading or checking the policy also exit 4 with a diagnostic on stderr, even in an owner session.
- Mappers: `seats/mappers/<harness>.py`, each with `read(payload) -> (raw, mapped)` and `answer(outcome, reason) -> (stdout, stderr, exit)`. Claude: mapped is the tool name; deny is exit 2 with the reason on stderr; allow is exit 0. Cursor: `Shell`→`Bash`, `MCP:<rest>`→`mcp__<rest>`, `CallDynamicTool` with namespace and toolName→`mcp__<ns>__<tool>`; deny is `{"permission":"deny",...}` on stdout, exit 0; allow prints nothing and exits 1 (never `allow`: `~/.cursor/hooks.json` is user-level). An unknown name passes through unchanged. Pi (`mappers/pi.py`): `bash` and `powershell` map to Bash, `read`, `write`, `edit` to Read, Write, Edit, and the read-only `grep`, `find`, `ls` to Grep, Glob, LS; deny is exit 2 with the reason on stderr, allow is exit 0. Claude's and Pi's mappers are wired in this run. Pi's is called only by the seat-guard extension (`dot_pi/private_agent/extensions/seat-guard`), and only for a managed session.
- Fail-closed deny writer: `seat_guard.py` carries its own deny writer for each harness, used when the mapper will not load. An unknown `--harness` gets the Claude shape.
- Scout's hook (`.chezmoitemplates/fleet_seat`, personal profile only): a `PreToolUse` command with matcher `*`. A missing guard file prints `seat guard missing` and exits 2.
- `seats/seat_stop.py` (`--harness claude|antigravity`, seat from `COORDINATOR_SEAT`, other args to the lead hook): the builder rule runs `hooks/stop_running_jobs.py`; the lead rule runs `hooks/lead_turn_end.py`; other seats allow. It resolves `variant_of` (`builder_small` runs the builder rule). It fails open. Claude: refuse is exit 2 with the reason on stderr. Antigravity: it acts only on `hookEventName` `Stop` with `terminationReason` `NO_TOOL_CALL`; refuse is `{"decision":"continue","reason":...}`, allow is `{}`; `continuationActive` or `executionNum > 0` is passed as `stop_hook_active`. It is registered nowhere in this run.
- Log: one JSON line per decision to `$SEAT_GUARD_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-guard.jsonl`), written with one `os.write` on an `O_APPEND` descriptor (mode 0600), so parallel hooks never interleave. A tool line has `id`, `ts`, `kind` `tool`, `seat`, `harness`, `tool` (raw name), `mapped`, `class`, `outcome`, `rule`, `reason` (cut to 512 characters), `policy_sha` (sha256 of `seats.json`), `duration_ms` and `wall_ms`. A stop line has `id`, `ts`, `kind` `stop`, `seat`, `resolved_seat`, `harness`, `outcome`, `reason`, `duration_ms`. Tool input and bodies are never logged.
- `duration_ms` is in-process time (after Python starts). `wall_ms` is time since the hook shell started: the hook sets `SEAT_GUARD_T0=$(date +%s%N)`. It is GNU `date` only; any other `SEAT_GUARD_T0` logs `wall_ms: null`.
- Bytecode: the guard, stop and kernel write bytecode only when the hook passes `-X pycache_prefix` (`$HOME/.cache/agent-harness/pycache`), so no `__pycache__` lands in the deployed folder and the kernel is not recompiled on every call.
- Scout's tool inventory: `tests/seat-guard/scout_tools.json` is the names a real scout session offers, from `tests/seat-guard/take_scout_inventory.py`, which runs `claude -p` with scout's settings and `--strict-mcp-config`. Refresh it with that script after a Claude Code upgrade.

### Limits

- A read-only seat keeps its shell tool on every harness. Its command text is not screened: scout's `Bash` is allowed (`scout_bash_allowed_limit` in `tests/seat-guard/cases.json`).
- A Pi seat's role is the `--name seat:<seat>` value on its launch line, with `--extension` pointing at the deployed seat guard beside it. The role is supplied, not authenticated per process: a Pi session given another seat's role runs as that seat. The extension refuses a managed session with no seat name, or with two different seats, before any effect (`missing_role`, `conflicting_roles`). A Pi session with an ordinary `--name` is plain. Accepted; revisit if a real failure is seen.
- A Pi tool name the mapper does not know passes through unchanged. A restricted seat (scout) denies it; a seat that only lists denied classes allows it.
- Cursor with the guard file missing: this run registers the guard on Claude only. The Cursor adapter run owns the Cursor-side command and must wrap it as Claude's is wrapped, so a missing file prints the deny JSON.
