# Seat contract

A seat describes a job. The seat brief says what the agent does.
The model table selects who runs it, and the harness settings select
which tools and skills the session receives.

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

Workers use their provider's default instance. The personal seed selects
`claudeAgent` for Claude workers, `coordinator` for the coordinator and
`antigravity` for Main and the Neon reviewer. Model and effort checks come
from `seats.json` under `harnesses`. Neither reader accepts retired worker IDs.

Before upgrading an existing table, let old workers finish. Use the installed
`seat-models set` to move each old Claude worker to `claudeAgent`, preserving
its model, effort and label. Both readers validate the whole table, so finish
these changes before updating them. The personal settings and picker scripts
remove only the retired IDs listed in `t3_adapter_seats` during cleanup.

The Claude `fleet_seat` template still renders settings for both desktop
profiles. Its skill filters, scout tool restrictions and builder Stop hook
apply only when a caller loads that file. The default provider uses global
settings, including the lead turn-end hook. Scouts must follow their
read-only brief. Homelab chat keeps its own instance, tool allowlist and
memory-only server list on personal Linux, including containers.

Pi reads its profile defaults from `pi_settings_desired`. Work settings
remain profile-specific.

Check the readers in `tests/seat-models`, the generated settings in
`tests/t3-hub` and profile boundaries in `tests/profiles`.
