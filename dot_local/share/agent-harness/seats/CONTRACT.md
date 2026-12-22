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

The personal seed uses the harness default for leads, builders, reviewers
and computer use. Claude Code uses `claudeAgent`. Main and the Neon reviewer
use `antigravity`. The coordinator uses `coordinator`. The seed points scout
at `seat-scout`, which loads the tool restrictions in
`~/.claude/fleet/seat-scout.json`. An existing scout row may use another
harness. Those jobs do not load the Claude file or its restrictions.
Homelab chat keeps its own instance, tool allowlist and memory-only server
list on personal Linux, including containers.
Both model readers check model and effort against `seats.json` under
`harnesses` and reject retired instance IDs anywhere in the table.

### Switching existing tables

Each personal machine or container has its own table. Chezmoi creates it
once and leaves it in place. A container can apply the newest tested main
on restart, so complete these steps **before merging**.

1. Before moving any rows, make sure the [fleet view change](https://github.com/cartwmic/dotfiles/pull/2074)
   and the separate change for the two scheduled reports are both live. Both
   must find leads on the default instance. The reports change is still to come.
2. On every personal machine or container with a table, use the installed
   `seat-models set` to move `lead`, `builder` and `reviewers.opus` from the
   retired Claude instances to `claudeAgent`. Keep models, efforts and labels
   unchanged. Leave the scout row alone. Start one short test thread on
   `claudeAgent` on each machine and container. If any thread fails to answer,
   stop, restore the three rows and do not merge.
3. On each machine and container, move running threads off retired instances
   or let them finish. List finished threads on those instances that are
   neither archived nor settled. Move the ones people still use. Verify that
   `land` reads its reviewers and an existing scheduled job finishes. For jobs
   on `seat-scout`, also verify its tool restrictions.
4. Merge only after every machine and container passes. Apply on each and
   repeat both checks. The settings and picker scripts remove the retired
   IDs listed in `t3_adapter_seats`.

If any check fails before merging, do not merge. Use `seat-models set` to
restore the three rows to their previous values in each table you changed.
No other rollback is needed before the merge.

If a check fails or a thread is cut off after the merge, revert the change
and reapply on each affected machine or container. Grant usage permission
again in T3 for the restored instances. Use `seat-models set` to restore
each table's previous rows, leave scout alone and repeat both checks.

### Provider settings

The default Claude provider uses global settings, including the lead
turn-end hook where enabled. The Claude `fleet_seat` template still renders
files for both desktop profiles. Its skill filters and builder Stop hook
apply only to sessions that load the corresponding file. On personal,
coordinator, lead, reviewer and computer deny no tool. The work profile keeps
the denials it had, listed in `work_deny_tool_classes`.

Pi reads its profile defaults from `pi_settings_desired`. Work settings
remain profile-specific.

Check the readers in `tests/seat-models`, the generated settings in
`tests/t3-hub` and profile boundaries in `tests/profiles`.
