# Seat policy contract (version 1)

`seats.json` is the one place that says what each agent seat is. Per-harness files are projections of it: change the data, not a projection.

## Schema

- `models`: a catalog keyed by name (`opus-medium`, `sonnet-high`, `haiku-xhigh`, `gemini-neon-high`, ...). Each entry has `label`, `harness` (`claude`, `antigravity` or `pi`: where the model runs), `model` (the id that harness takes), `option` (`{id, value}`: `effort` for Claude, `thought_level` for Antigravity, `thinking` for Pi-only models), `instance` (an `antigravity` model only: the T3 Antigravity instance it runs under; no other model has one), and `pi.providers` (the Pi provider per side, `personal` and/or `work`) when Pi can reach the model. Pi names a model `<provider>/<model>`; the Claude Code effort is also Pi's thinking level.
- `pi`: what the Pi adapter renders. `defaultModel` (a catalog key), `subagentModel` (per side; the work side is machine data, `work-glm/<workGlmModelId>`, and stays in the template) and `thinkingLevels` (an ordered list of catalog keys per side: the order is the order of the file).
- `seats`: one entry per seat.
  - `playbook`: a file in this folder, or `none: <reason>`.
  - `capability`: `read-only`, `worker`, `lead`, `coordinator` or `chat`. The Claude adapter denies the four tools nobody calls (ListAgents, ReportFindings, ScheduleWakeup, Workflow) on every seat except `chat`.
  - `model`: a catalog key, or `unset: <reason>` for a seat no workflow starts.
  - `instance`: the T3 provider instance that runs it, for a Claude model (the seat's Claude Code seat file is named for it). For a model on Antigravity the instance is the catalog entry's.
  - `variant_of` (`builder_small`): the seat is another model on a seat's instance and has no seat file.
  - `reviewer_name` and `extra_reviewers` (reviewer only): the name the workflows know the reviewer by, and the cross-review models, which must be on the `antigravity` harness and carry no `instance` of their own (it comes from the catalog entry).
  - `claude`: what only the Claude Code adapter needs: `skills_keep` (the skills left on; every other skill is turned off), `deny_extra` (tools denied on top of Artifact and the four), and the optional `advisor_model` (catalog key), `seat_default_model` (the seat file also sets the seat's own model and effort), `excludes_user_claude_md`.

## Operations

- `scripts/seat_policy.py`: `load`, `validate` (the problems, in plain words), `check` (raises `PolicyError`), `project(harness, seat, profile)` (what the harness runs, or `unsupported: <reason>`; never empty), `seat_models`.
- `scripts/render_seat_models.py [--check]`: writes `models.json`, the table the T3 workflows read (`load-seat-models.ts`), or checks it is current.
- Adapters: `.chezmoitemplates/fleet_seat` (Claude Code seat files), `.chezmoitemplates/pi_settings_desired` (Pi), `models.json` (the workflows: each seat is projected through the harness its own model runs on, so the coordinator, planner and the reviewer's cross-review entry are Antigravity answers).

## Invariants

- A model and effort appear once in the catalog; seats point at the entry (`builder`, `builder_small` and `scout` share Haiku xhigh, `coordinator` and `planner` share Gemini Neon high, and `lead` is Sonnet high, on purpose).
- Every playbook path exists; every model reference is a catalog key or `unset:` with a reason.
- `models.json` is exactly what `seat_models()` renders. It lists `coordinator`, `lead`, `planner`, `builder`, `builder_small`, `scout` and `reviewers`; the `computer` and `homelab-chat` seats are not in it.
- A harness a seat does not run answers `unsupported: <reason>`.
- Every Pi model a seat uses is in `enabledModels` (which stays literal in the template, with `packages`, because it is not seat policy).
- The `axon-work-computer` render of every seat file and of `pi_settings_desired` is byte for byte what it was before the data moved.

## Conformance

`python3 -m unittest discover -s tests/seat-policy -v`. The Claude, Pi and workflow adapters are rendered with the real chezmoi and held to the data; the Antigravity seats (coordinator, planner) and the Antigravity reviewer are held to what `loadSeatModels()` returns. T3's own `antigravity` instance is not managed here.

## Log records

None. The policy is read, not run.
