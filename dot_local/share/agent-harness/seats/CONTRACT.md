# Seat policy contract (version 2)

`seats.json` is the one place that says what each agent seat is. It is harness-neutral: the policy is written once, in plain fields. Each harness has a cell for each policy item in `conformance`, and a per-harness mapping hangs off the neutral fields. Per-harness files are projections of it: change the data, not a projection.

## Schema

- `policy_items`: the policy items every harness has a cell for: `tool_classes`, `mcp_scope`, `skills`, `compaction_window`, `advisor`, `effort`.
- `harnesses`: one entry per harness id (`claude`, `antigravity`, `pi`, `codex`, `cursor`) with `effort_option`, the name of the harness's effort option (`effort`, `thought_level`, `thinking`). `cursor` is `null`. Codex's option is `reasoningEffort` (probed; see "T3 adapters" below).
- `conformance`: the matrix. For each harness, each policy item has a cell: `{"state": "supported"}`, `{"state": "todo"}`, or `{"state": "limit", "doc": "<path>", "test": "<path>"}`. A `limit` names a doc and a test that exist in the repo. Every non-Claude cell starts `todo`; the adapter run for that harness flips it.
- `tool_classes`: neutral tool classes (`artifact`, `unused_orchestration`, `user_question`, `file_write`, ...), each with a `description` and `harnesses.claude`, the Claude Code tool names it covers.
- `mcp_scopes`: neutral MCP scopes (`standard`, `computer`, `memory-only`, `none`), each with `servers` and `harnesses.claude.file` (the Claude Code MCP file).
- `models`: a catalog keyed by name (`opus-medium`, `sonnet-high`, `haiku-xhigh`, ...; the Neon reviewer's model is not here, it lives in `~/.config/agent-harness/seat-models.json`, read with `seat-models show`). Each entry has `label`, `harness` (where the model runs), `model` (the id that harness takes), `effort` (`low`, `medium`, `high` or `xhigh`), `instance` (an `antigravity` model only: the T3 Antigravity instance it runs under), and `pi.providers` (the Pi provider per side, `personal` and/or `work`) when Pi can reach the model. The harness's effort option name comes from `harnesses`.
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

- A model and effort appear once in the catalog (`harness`, `model`, `effort`); seats point at the entry (`builder`, `builder_small` and `scout` share Haiku xhigh).
- Every playbook path exists; every model reference is a catalog key or `unset:` with a reason.
- `conformance` has every harness and every policy item, once each. No cell is missing, stateless, or on an item the policy does not list. A `limit` names a doc and a test: each path is relative, has no `..` part, and exists in the repo.
- A harness a seat does not run answers `unsupported: <reason>`.
- No seat file or Pi setting is rendered from a seat assignment that is not in this policy. Seats with no model here answer `unsupported: no model in seats.json` for every harness.
- Every Pi model a seat uses is in `enabledModels` (which stays literal in the template, with `packages`, because it is not seat policy).
- The Claude seat files, the T3 settings and the Pi settings render byte for byte as they did before the schema moved, on `personal` and `axon-work-computer`.

## Temporary duplication (until run 3)

For Claude Code, `mcp_scope`, `compaction_window` and `advisor.enabled` are marked `supported`, because Claude Code enforces them today. Their Claude-side facts are still written in other files: the T3 instance table (`dot_t3/private_userdata/modify_settings.json.tmpl`), the coordinator seat file (`dot_claude/fleet/seat-coordinator.json.tmpl`) and the `dot_claude/fleet/mcp*.json.tmpl` files. Until run 3 switches those templates to read `seats.json`, `tests/seat-policy` (`WiringPinTest`) renders them and holds both copies in lockstep, so drift fails the suite. The coordinator's MCP and advisor launch arguments live in the `coordinator` repo, and the work profile's restricted work mode owns no `seat-*` instances; so the T3 cross-check runs on `personal` only.

## Repo checkout and deployed copy

`validate(policy, repo_root=REPO)` checks `limit` doc and test paths on disk whenever `repo_root` is not `None`: the repo's checks fail closed. The deployed kernel finds no checkout, so `REPO` is `None` and `validate` checks only the path syntax of `limit` cells.

## Log records

- `seats/seat_policy.py` appends one record per run to `$SEAT_POLICY_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy.jsonl`): `ts`, `run_id`, `script`, `action` (`project`), `outcome` (`ok` or `refused`), `exit_code`, `duration_ms`, `policy_path`, `cells_by_state`, `problems`. A log that cannot be written does not change the exit code.
- The conformance suite appends one record per run to `$SEAT_POLICY_CONFORMANCE_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy-conformance.jsonl`) and prints it on stderr as `seat-policy-conformance: <json>`: `ts`, `run_id`, `action` (`conformance`), `outcome` (`ok` or `failed`), `tests_run`, `failures`, `errors`, `skipped`, `duration_ms`, `total_cells`, `cells_by_state`, `cells_by_harness`, `failed_tests`, `problems`.

## T3 adapters (run 3 probe)

Source-read, not live. The probe read the installed T3 bundle (`~/.t3/runtime/versions/0.1.16-nightly.20261210.6017/t3`) and the model caches `~/.t3/caches/<instance>.json`. It did not start a scratch T3 session, so the two live checks below are still open. The personal T3 template reads `t3_adapters`: it owns every `<prefix><seat>` id (all flags off, so no change to the `settings.json` apply writes) and writes an instance only while the flag is on and `seat_env` is `T3_SEAT`. Picker hiding is not written (below), so no flag may be turned on until the lead decides it.

- **Seat name per instance (`environment`).** Codex: the codex client gets `environment: zc(e.environment ?? process.env)`, so the instance environment reaches it. Antigravity: its ACP launcher gets `environment: T` (the origin of `T` was not traced). Claude: `env: {...Pa(e.environment), ...}`. Pi: no environment wiring found; the only Pi branch reads `launchArgs` (a string), which is the fallback candidate. **Live check still open:** a scratch instance with `environment: [{name:"T3_SEAT", value:"probe"}]` per driver, reading `env` in the session.
- **Cursor.** The driver id `cursor` is registered (its label is "Grok Build", state dir `CURSOR_CONFIG_DIR`). The `cursor` instance is disabled, not installed and lists no models, so requirement 2 (a non-empty hidden list) cannot be met yet. Open recommendation for the lead: `driver: null` until a cursor instance is installed and lists models. The intent's rule (add a generated instance if T3 offers Cursor) is not decided here.
- **Picker hiding.** Hidden models are not a field of a provider instance. They live in `~/.t3/userdata/client-settings.json`, not `settings.json`, under the top-level key `providerModelPreferences[<instanceId>] = { hiddenModels: [slug, ...], modelOrder: [slug, ...] }` (the live file has `{}` there today; the same file holds `favorites`). Exact slugs only; no wildcard. The two reads are the picker (it filters `hiddenModels`) and the `defaultModelSelection` override (a hidden default is skipped). Nothing else in the bundle reads `hiddenModels`, so a hidden model should still dispatch. **Live check still open:** `agent({model:{instanceId,model}})` on a hidden slug. So the template would have to write a second file, `client-settings.json`, which the T3 client also writes, and the personal script does not own it today. That is a change beyond `OWNED=`, so it is a stop-and-report for the lead.
- **Full model lists.** `jq '[.models[].slug]' ~/.t3/caches/<instance>.json`, saved as `tests/t3-hub/fixtures/driver-models/{codex,antigravity,pi}.json` (codex 10, antigravity 8, pi 24). The caches may lag the driver.
- **Effort options and values** (from each model's `optionDescriptors` in the caches):
  - `claudeAgent`, option `effort`: `low`, `medium`, `high`, `max` on some models; `xhigh` and `ultrathink` on others.
  - `antigravity`, option `thought_level`: `low`, `medium`, `high` on some models; `xhigh` added on others.
  - `codex`, option `reasoningEffort` (so `harnesses.codex.effort_option` is `reasoningEffort`): `low`, `medium`, `high`, `xhigh`, `max`, plus `ultra` on some models.
  - `pi`, option `thinking`: seven different value sets across models, with `off`, `minimal`, `max` among them.
  - The set depends on the model, so one list per harness is not safe. A value must be checked against the model that runs, or refused. That choice is open for the lead.

### Run 3 decisions: the `t3_adapters` key in `seats.json`

Data: `t3_adapters`, one entry per harness, all `enabled: false`. Fields: `enabled`, `driver`, `prefix`, `os`, `seat_env`, `effort_values`, `fast_reader_effort`, `hidden_models`. Checked by `tests/seat-policy/test_t3_adapters.py` (`seat_policy.validate()` does not read this key).

- **Effort values.** Per harness, the intersection of the option values each cached model exposes: Claude `low, medium, high, max`; Antigravity `low, medium, high`; Codex `low, medium, high, xhigh, max`; Pi `low, high`. Claude uses haiku-5-5's own set (`low, medium, high, xhigh, max, ultrathink`) because the intersection drops `xhigh`, which the seed `builder_small` needs. Pi's intersection drops `medium`, which the Pi catalog uses, so a Pi seat at `medium` is refused until the Pi adapter run widens it. Where the intersection is wrong, a refusal is the safe outcome.
- **Fast-reader effort.** `high` for every harness that has effort values. `vouch` takes only `low, medium, high, xhigh` (its payload schema), and `high` is in each set.
- **Hidden models.** The driver-models fixture plus each seed seat model on that harness. **Not written yet (a flag turned on now shows these models in the picker):** T3 keeps the hidden list in `~/.t3/userdata/client-settings.json` (top-level `providerModelPreferences`), and the personal script does not own that file. Writing it is a stop-and-report for the lead.
- **OS.** `linux` for Antigravity, Pi and Codex. Not probed. This is the narrowest set until an adapter run records macOS.
- **Seat name.** `T3_SEAT` for Antigravity and Codex (source-read). Pi is `launch_arg` (source-read only: no environment wiring found, and the argument is not chosen).
- **Cursor.** `driver: null`, so no instance. Limit: the `cursor` driver is registered, but no installed `cursor` instance lists models, so a non-empty hidden list cannot be built. The Cursor adapter run decides; the lead can override.
- **Catalog model ids in `seats.json`** (the `models` section) stay. `seat_policy`, `fleet_seat` and the Pi renderer read them, and removing them breaks the byte-for-byte invariant above. Only prose names are changed.
- **Vouch.** `vouch` reads the effort option its harness names (`effortOptionOf`) and, with `fast: true`, the harness's `fast_reader_effort`; a value its `effort_values` does not allow is refused by `withEffort`. With `fast: false` it starts with no effort when the harness has none (logged as null). An unknown instance, a missing policy file or an unmapped harness gives no option and never throws at load.
- **Known gap, not fixed here.** `seat-models` shows `-` in the effort column for a Pi `thinking` entry, because it reads only `effort` and `thought_level`. The Pi adapter run fixes it.
- **Not run (live).** The `T3_SEAT` environment check per driver, and a dispatch of a hidden model with `agent({model:{instanceId,model}})`.
- **Tested limits and what the tests cover (fix pass).** Pi writes no `pi-seat-*` instance even with its flag on (`test_pi_flag_on_writes_no_pi_seat_instance_because_its_seat_name_carrier_is_open`, `tests/t3-hub/test_t3_hub.py`); every owned `pi-seat-*` id is still owned. The adapter seat map covers every seed seat except `main` and `coordinator` (`test_the_adapter_seat_map_covers_every_seed_seat_except_main_and_coordinator`). With all flags off, the personal script answers every `tests/t3-hub` JSON file as the merge base does (`test_flags_off_the_personal_script_answers_every_fixture_as_the_merge_base_does`). Dispatch: each of six seats on codex and antigravity resolves to its harness and renders with `T3_SEAT` (`test_dispatch_proof_...`); a steward dispatches on the codex and antigravity scout instances (`test_a_steward_dispatches_on_each_adapter_scout_instance_named_by_the_seat_file`, `tests/t3-workflows/test_t3_workflows_stewards.py`). `change` dispatch: a full shared-bar run on codex, antigravity and Pi dispatches its planner, builder and reviewers on `<prefix><seat>` (`test_change_dispatches_each_seat_on_the_instance_the_seat_file_names_for_each_adapter_harness`, `tests/t3-workflows/test_t3_workflows.py`). `change` dispatches no `lead`, `computer` or `scout` seat, so no test covers those there.

- **Stops, reported to the lead (not decided here, no flag turned on).** Each is open until the lead answers:
  - Picker hiding: `hiddenModels` lives in `~/.t3/userdata/client-settings.json`, which the personal script does not own. Not written.
  - Pi seat-name carrier: no environment wiring found; `launchArgs` is the untested candidate. `pi-seat-*` stays unwritten.
  - Cursor: the driver is registered, but no installed instance lists models, so `hidden_models` cannot be non-empty. `driver: null` stays a tested limit.
  - Effort sets: the per-harness intersection drops Pi `medium`, which the Pi catalog uses. Refusal is the current outcome.
  - AGENT-217 catalog ids: `seats.json` catalog model ids stay, because renderers read them and the byte-for-byte invariant depends on them. Prose only.
  - Live checks not run: `T3_SEAT` per driver in a scratch T3 session, and dispatch of a hidden model with `agent({model:{instanceId,model}})`.
