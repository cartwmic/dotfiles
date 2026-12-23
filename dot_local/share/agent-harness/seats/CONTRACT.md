# Seat contract

A seat describes a job. The seat brief says what the agent does.
The model table selects who runs it, and the harness settings select
which tools and skills the session receives.

There are five roles: main, coordinator, lead, reviewer and computer.
Homelab chat is a chat bot with its own limits, not a role.

Builder and scout are model settings, not roles. They have no brief. The
owner picks what helpers and scheduled reads run on with their rows in the
model table (`seat-models set builder`, `seat-models set scout`). Their
Claude settings are under `helper_settings` in `seats.json`. The scout
settings keep the write lock that scheduled read-only jobs run under.

## Models on personal hosts

Chezmoi seeds `~/.config/agent-harness/seat-models.json` once, from
`dot_config/private_agent-harness/create_seat-models.json`. Existing files
belong to the owner. The work profile receives no table or command.

Version 1 requires main, coordinator, lead, builder,
scout, computer and a nonempty reviewers array. Each reviewer has a unique
lowercase name made of letters, digits and dashes. Extra rows from older
tables are ignored. The singular reviewer key is invalid.

Each entry has a label, instanceId, model and options. Each option has a
text id and a text or boolean value. The instance determines the harness
and its effort option. Claude checks effort against the selected model.
Codex checks its driver model list and reasoningEffort. Only builder may
select ordinary Cursor, which takes an empty options array.

- `seat-models show` lists the active seats and configured reviewers.
- `seat-models get SEAT [--json]` reads one entry. Use `reviewers.NAME`
  for a reviewer listed by `show`.
- `seat-models check` and `loadSeatModels()` in
  `load-seat-models.ts` reject missing or invalid tables. Workflows read
  the table at run time. Both readers use one policy revision per load.
- `seat-models set SEAT --instance I --model M --effort E --label L`
  validates before writing. Omit effort for Cursor. Optional `--expect-*`
  fields reject a change if the corresponding current value differs.
- `seat-models undo` exchanges the table with its validated private
  `.bak`. Another undo reverses the exchange. Writers lock the table,
  replace it atomically and read it back. Set preserves unrelated bytes.

Commands log the action, outcome, reason, duration and changed selection in
`$XDG_STATE_HOME/agent-harness/seat-models.jsonl` (default under
`~/.local/state`). Tests can set `SEAT_MODELS_PATH`, `SEATS_POLICY_PATH`
and `SEAT_MODELS_LOG` to isolate all three files.

## Harness settings

`seats.json` supplies template data for both desktop profiles. The Claude
`fleet_seat` template renders native tool denials, skill selections, advisor
settings and the seat environment. On personal, coordinator, lead, reviewer and
computer deny no tool. The work profile keeps the denials it had, listed in
`work_deny_tool_classes`.
Scout keeps Bash for searches and must follow its read-only brief. Personal
scouts also deny questions and push notifications. A tool class with `except`
blocks its whole MCP server but that one tool: Claude Code gets it as a
PreToolUse hook, and `scripts/rules.py check` compares the hook's matcher and
settings and runs its command. Work's builder keeps the
running jobs stop hook. Homelab chat keeps its own allowlist. Lead turn-end runs
from the global settings.

`lead_jobs` names the scheduled jobs that run as a lead. `stewards.ts` runs every other
job as a read-only helper, and `hooks/caller_limits.py` refuses it the writing tools.

`session_default` names, per profile, the row in `models` that a new Claude
Code or Pi session starts on when nobody picks a model. Both settings
templates read it, and on personal the T3 settings script moves T3's own
default for new threads from Opus 5.5 to it. The owner's own sessions use it. Seats started by T3 use
the model table instead. A Claude model that Pi's own catalog lacks also needs an entry under
`claude-compat` in `dot_pi/private_agent/private_models.json.tmpl`.

Pi reads its profile defaults from `pi_settings_desired`. Its work model
settings remain profile-specific. T3 settings and picker preferences share
`t3_adapter_seats` on personal desktops outside container mode. Only enabled
adapters for the host OS generate instances. Pi carries the seat name in
`--name seat:NAME` and Antigravity uses `T3_SEAT`. Ordinary Codex and
Codex Hub use their existing settings.

Check the readers in `tests/seat-models`, the generated settings in
`tests/t3-hub` and profile boundaries in `tests/profiles`.
