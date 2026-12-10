# Seat policy contract (version 2)

`seats.json` is the one place that says what each agent seat is. It is harness-neutral: the policy is written once, in plain fields. Each harness has a cell for each policy item in `conformance`, and a per-harness mapping hangs off the neutral fields. Per-harness files are projections of it: change the data, not a projection.

## Schema

- `policy_items`: the policy items every harness has a cell for: `tool_classes`, `mcp_scope`, `skills`, `compaction_window`, `advisor`, `effort`.
- `harnesses`: one entry per harness id (`claude`, `antigravity`, `pi`, `codex`, `cursor`) with `effort_option`, the name of the harness's effort option (`effort`, `thought_level`, `thinking`). `cursor` is `null`. Codex's option is `reasoningEffort` (probed; see "T3 adapters" below).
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

For Claude Code, `mcp_scope`, `compaction_window` and `advisor.enabled` are marked `supported`, because Claude Code enforces them today. Their Claude-side facts are still written in other files: the T3 instance table (`dot_t3/private_userdata/modify_settings.json.tmpl`), the coordinator seat file (`dot_claude/fleet/seat-coordinator.json.tmpl`) and the `dot_claude/fleet/mcp*.json.tmpl` files. Until run 3 switches those templates to read `seats.json`, `tests/seat-policy` (`WiringPinTest`) renders them and holds both copies in lockstep, so drift fails the suite. The coordinator's MCP and advisor launch arguments live in the `coordinator` repo, and the work profile's restricted work mode owns no `seat-*` instances; so the T3 cross-check runs on `personal` only.

## Repo checkout and deployed copy

`validate(policy, repo_root=REPO)` checks `limit` doc and test paths on disk whenever `repo_root` is not `None`: the repo's checks fail closed. The deployed kernel finds no checkout, so `REPO` is `None` and `validate` checks only the path syntax of `limit` cells.

## Log records

- `seats/seat_policy.py` appends one record per run to `$SEAT_POLICY_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy.jsonl`): `ts`, `run_id`, `script`, `action` (`project`), `outcome` (`ok` or `refused`), `exit_code`, `duration_ms`, `policy_path`, `cells_by_state`, `problems`. A log that cannot be written does not change the exit code.
- The conformance suite appends one record per run to `$SEAT_POLICY_CONFORMANCE_LOG` (default `$XDG_STATE_HOME/agent-harness/seat-policy-conformance.jsonl`) and prints it on stderr as `seat-policy-conformance: <json>`: `ts`, `run_id`, `action` (`conformance`), `outcome` (`ok` or `failed`), `tests_run`, `failures`, `errors`, `skipped`, `duration_ms`, `total_cells`, `cells_by_state`, `cells_by_harness`, `failed_tests`, `problems`.

## T3 adapters

`t3_adapters` in `seats.json` says how each harness's seat instances are made in T3. The personal T3 template (`dot_t3/private_userdata/modify_settings.json.tmpl`) reads it. The probe log, what was decided and what is deferred are in the sections below.

- One entry per harness (`claude`, `antigravity`, `pi`, `codex`, `cursor`), with these fields:
  - `enabled`: the flag. Off until that harness's adapter run turns it on.
  - `driver`: the T3 driver id, or `null` when T3 has no driver for the harness (Claude, Cursor).
  - `prefix`: the instance id is `<prefix><seat>`, for example `codex-seat-builder`.
  - `os`: the `.chezmoi.os` values the instances are made on (`linux`, `darwin`).
  - `seat_env`: how the seat name reaches the session. `T3_SEAT` puts it in the instance `environment`. A value that starts with `--` (Pi: `--name`) is a launch-argument flag: the template writes `<flag> <seat>` into the instance's `config.launchArgs`.
  - `effort_values`: the harness-wide effort set, the intersection of the per-model lists.
  - `effort_values_by_model` (optional, Claude only): the values each model accepts. A model not listed allows nothing.
  - `fast_reader_effort`: the value a fast vouch reader runs at. It is one of `effort_values`.
  - `hidden_models`: the model slugs the picker should hide for the harness. Each driver's full list is in `tests/t3-hub/fixtures/driver-models/`.
- `withEffort` (`load-seat-models.ts`) checks a value against the seat's own model when the harness has `effort_values_by_model`, and against `effort_values` otherwise. A model or harness it cannot match is refused, never allowed.
- The template makes `<prefix><seat>` instances only while `enabled` is true (`seat_env` is `T3_SEAT` or a launch-argument flag). It owns every `<prefix><seat>` id whatever the flag, so a flag turned off deletes its instances on the next apply.
- Claude has no driver and no prefix. Its `seat-<id>` instances stay hand-made.
- Picker hiding is written by `dot_t3/private_userdata/modify_client-settings.json.tmpl`, not by `settings.json`. It owns `providerModelPreferences[<prefix><seat>]` for the same ids. With the flag on, the entry is `{hiddenModels: hidden_models, modelOrder: []}`. With it off, the entry is deleted. Every other key passes through unchanged. The work profile never gets that file (`.chezmoiignore`).

## Decided in run 3

Every adapter flag is off, so no adapter run has started. These two points are settled for run 3.

- **Pi effort `medium` is refused.** The values every cached Pi model accepts are `low` and `high` (the intersection of its `thinking` lists; one model's list has no `medium`). Pi's model slugs carry a provider prefix (for example `cliproxy/gpt-6.1-sol`) that the seat catalog ids do not, so a per-model map cannot match yet. The refusal is accepted. The Pi adapter run builds the map with the prefixed ids.
- **Cursor is a tested limit.** The `cursor` driver is registered in T3, but no `cursor` instance is installed or lists models, so `hidden_models` cannot be non-empty. Cursor has `driver: null` and no instance. The Cursor adapter run decides whether it gets a driver.

## Open for the lead

- **Picker hiding is a second owned file (decision needed).** The decided change allows one line in the personal settings script (`OWNED=`). `dot_t3/private_userdata/modify_client-settings.json.tmpl` is a second personal script. It owns `providerModelPreferences[<prefix><seat>]` in `client-settings.json`, because the probe found T3 keeps hidden models there (see "Picker hiding" in the probe log). Recommendation: keep it. Without it, the picker does not hide the seat models, so the intent's proof 2 is not met. With every flag off it passes its input through byte for byte (see "All-flags-off check"), except a zero-byte file, which it writes as `{}`. The lead decides whether to keep it.
- **Two live probes are not run.** The seat-name probe (`T3_SEAT` per driver, and the Pi `--name` flag) and the hidden-model dispatch probe need a live T3 session. Until they run (AGENT-223), the intent's "no way to carry the seat name" stop condition is not checked.
- **AGENT-217 model ids are still in `seats.json`.** This file's prose no longer names models (it points to `seat-models.json`). The `models` catalog in `seats.json` still holds the model ids, and it cannot go yet: `seat_policy.py` reads it (`policy["models"][key]`, around lines 338 and 366) to render the Claude seat files and the Pi settings, and this run may not edit `seat_policy.py`. Blocked on a lead decision: keep the catalog as seat policy's data, or move seat policy onto `seat-models.json` in run 1b, which edits the same file.

## For run 1b (PR body)

- The codex projection now carries `options`: `harnesses.codex.effort_option` is `reasoningEffort`, and `tests/seat-policy/test_conformance.py` pins the projection with it. Run 1b must keep that. Put this line in the PR body when the PR is made (no PR exists yet for this run).

## Deferred to the adapter runs (AGENT-223)

These three live checks have not been run. Each adapter run runs them before it turns its flag on. They are filed as AGENT-223.

- **`T3_SEAT` reaches the session, per driver.** Start a scratch T3 instance with `environment: [{name: "T3_SEAT", value: "probe"}]` and read `env` in a session. Run it for `codex` and `antigravity`, which have `seat_env: T3_SEAT`. The Antigravity origin of its `environment` value has not been traced, so `antigravity`'s `seat_env: T3_SEAT` is unproved until this runs. No `agy-seat-*` instance is proved to carry its seat name before AGENT-223.
- **`--name` reaches the Pi session.** Start a scratch Pi instance with `config.launchArgs: "--name probe"` and read the session name. This is Pi's entry in AGENT-223 (its `seat_env` is `--name`).
- **A hidden model still dispatches.** Call `agent({model: {instanceId, model}})` on a slug listed in `hidden_models`. No read of `hiddenModels` is named on the dispatch path, but the ACP-registry discovery read (see the probe log) could drop a hidden slug for a registry-backed driver such as Pi. Not proved; run it on Pi first.

## Probe log (source-read, 2026-12-10)

Read from the installed T3 bundle (`~/.t3/runtime/versions/0.1.16-nightly.20261210.6017/t3`) and the model caches (`~/.t3/caches/<instance>.json`). No scratch T3 session was started, so every item below is a source read.

- **Seat name per instance.** Codex: its client gets `environment` from the instance. Antigravity: its ACP launcher gets an `environment` value whose origin was not traced. Claude: `env` from `environment`. Pi: its settings schema has no `environment` field (only `binaryPath`, `launchArgs`, `customModels`). Its `launchArgs` is "passed to pi --mode rpc on session start", and `pi --help` lists `--name, -n <name>` (session display name), so `--name` is the carrier. Source read only: `pi --offline --name probe --list-models x` and `pi --offline --bogus-xyz --list-models x` both exit 0, so that check cannot show the flag parses.
- **Picker hiding.** Hidden models are per instance, in `~/.t3/userdata/client-settings.json`: `providerModelPreferences[<instanceId>]`. The picker reads that key by instance id. Exact slugs only, with no wildcard. Two reads: the picker filters `hiddenModels`, and `defaultModelSelection` skips a hidden default.
- **Full model lists.** `jq '[.models[].slug]' ~/.t3/caches/<instance>.json`, saved as `tests/t3-hub/fixtures/driver-models/{codex,antigravity,pi}.json`. The caches may lag the driver.
- **Effort options.** `claudeAgent`: `effort`. `antigravity`: `thought_level` (`low`, `medium`, `high`, plus `xhigh` on some models). `codex`: `reasoningEffort`. `pi`: `thinking` (seven value sets across models, with `off`, `minimal` and `max`).
- **Claude effort per model**, from the cache:

  ```sh
  jq '[.models[] | {key: .slug, value: [.. | objects | select(.id? == "effort") | [.options[].id]][0]}] | from_entries' ~/.t3/caches/claudeAgent.json
  ```

  The intersection of the non-empty lists is `low, medium, high, max`, which is `effort_values` in `seats.json`. A test pins it.
- **OS.** `linux` for Antigravity, Pi and Codex. Not probed on macOS.
- **Known gap, not fixed.** `seat-models` shows `-` in the effort column for a Pi `thinking` entry. The Pi adapter run fixes it.
- **Antigravity `environment` origin, source read (2026-12-10).** The string `T3_SEAT` appears nowhere in the installed T3 bundle, as expected for data. The generic ACP-registry driver builds its runtime `environment` from the instance `environment`. The Antigravity adapter is built on that generic path (`makeAntigravityAdapterV2`, which passes its runtime arguments on to the ACP runtime), but the step from those arguments to the process environment was not traced, and no Antigravity-specific `create` was found by name. The Antigravity carrier is still open, so `seat_env: T3_SEAT` for `antigravity` is unproved.
- **Hidden-model reads, source read (2026-12-10).** The installed bundle has eight `hiddenModels` occurrences: the schema, the preference update, the `defaultModelSelection` skip, the picker list filter, and `acpRegistryModelsToDiscover`, which builds a set of hidden slugs from the instance's preferences. None is named on an explicit `agent({model})` path. The discovery read is the risk: if a hidden slug is dropped during ACP-registry discovery, an explicit dispatch could fail for a registry-backed driver. Pi is one (`acpRegistryAgentIds: pi-acp`). The AGENT-223 dispatch probe must cover Pi.

## All-flags-off check (2026-12-10)

Run on this branch after `e3e47819d` against origin/main `62ab3eb8c`, by a scratch script kept outside the repo. Each render is `chezmoi --source <tree> --config <scratch> execute-template` with the hub off and an empty home. The live file was only copied, never written.

- **Four modes.** Personal Linux differs from origin/main on one line: `OWNED=`, which gains the `agy-seat-*`, `codex-seat-*` and `pi-seat-*` ids. Personal macOS, container Linux and the `axon-work-computer` work script are byte-identical.
- **Both personal scripts over every input.** The settings script, base and branch, runs over the three JSON files directly under `tests/t3-hub` and a copy of the live `~/.t3/userdata/settings.json`. Stdout, stderr and return code match on all four.
- **Client-settings script, all off.** `modify_client-settings.json.tmpl` passes the same inputs through byte for byte, and a copy of the live `~/.t3/userdata/client-settings.json`.
- **Flag on, scratch copy.** With `codex.enabled` true, personal Linux renders six `codex-seat-*` instances (lead, builder, planner, reviewer, scout, computer), each with `driver: codex` and `T3_SEAT`. The settings script has no `hiddenModels`. The client-settings script writes `providerModelPreferences` for the six `codex-seat-*` ids, each `{hiddenModels: <codex list>, modelOrder: []}`. With `pi.enabled` true, the `pi-seat-*` instances carry `config.launchArgs` `--name <seat>`.

Not run: the live apply diff (a post-merge step), and any live T3 session.
