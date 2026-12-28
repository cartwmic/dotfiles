# Seat contract

A seat describes a job. The seat brief says what the agent does.
The model table selects who runs it, and the harness settings select
which tools and skills the session receives.

There are five roles: main, coordinator, lead, reviewer and computer.
Homelab chat is a chat bot with its own limits, not a role.

Builder and scout are model settings, not roles. They have no brief. The
owner picks what helpers and scheduled reads run on with their rows in the
model table (`seat-models set builder`, `seat-models set scout`). The work
computer's settings for them are under `helper_settings` in `seats.json`.

## Models on personal hosts

Chezmoi seeds `~/.config/agent-harness/seat-models.json` once, from
`.chezmoitemplates/seat_models_seed`. An existing file
belongs to the owner: an apply changes only the effort of an Opus, Neon or
Astra in it (`personal_efforts`, below). The work profile receives no table or command.

Version 1 requires main, coordinator, lead, builder,
scout, computer and a nonempty reviewers array. `lead_rotation` is
an optional nonempty array of named candidate models for picking the next lead;
each entry follows the same name, instance, model and effort rules as a reviewer
and may carry an optional `tags` array of lowercase strings made of letters,
digits and dashes (for example `["hard-build"]`). Each reviewer and
lead-rotation entry has a unique lowercase name within its list, made of
letters, digits and dashes. Extra rows from older tables are ignored. The
singular reviewer key is invalid.

Each entry has a label, instanceId, model and options. Each option has a
text id and a text or boolean value. The instance determines the harness
and its effort option. Claude checks effort against the selected model.
Codex checks its driver model list and reasoningEffort. Only builder may
select ordinary Cursor, which takes an empty options array.

- `seat-models show` lists the active seats, configured reviewers and
  configured lead-rotation models.
- `seat-models get SEAT [--json]` reads one entry. Use `reviewers.NAME`
  for a reviewer or `lead_rotation.NAME` for a lead-rotation entry listed
  by `show`.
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

On a personal machine every Claude row names `claudeAgent`, the one Claude
set-up in T3. Both model readers check model and effort against `seats.json`
under `harnesses` and refuse a row that names a removed set-up.
What a session may do depends on the thread that started it:
`hooks/caller_limits.py` asks T3's record. A scheduled job is read-only unless
`lead_jobs` in `seats.json` names it. A job named there takes model and effort from the
`lead` row, except `steward-obligations`, which chooses between `lead` and
`reviewers.neon` by recent allowance headroom.

Only the work computer still has a settings file per seat. `fleet_seat`
renders them from `seats.json`: `deny_tool_classes` names what a seat may not
use, `tool_classes` says which tools that is, and `except` lets one tool of a
connection through. On personal machines a read-only thread is refused every
class; `scripts/rules.py check` proves both.

`personal_efforts` is the one place that decides the effort of every Opus,
Neon and Astra on personal machines. The seat table, the list of leads
(`lead-defaults.json`) and the defaults of Claude Code, Pi and T3 take it
with every apply. Another level that `seat-models set` gives one of them lasts
until the next apply. The effort in a row of `models`
counts for other models and for the work computer.

`session_default` names, per profile, the row in `models` that a new Claude
Code or Pi session starts on when nobody picks a model. Both settings
templates read it, and on personal the T3 settings script moves T3's own
default for new threads from Opus 5.5 to it. The owner's own sessions use it. Seats started by T3 use
the model table instead. A Claude model that Pi's own catalog lacks also needs an entry under
`claude-compat` in `dot_pi/private_agent/private_models.json.tmpl`.

Pi reads its profile defaults from `pi_settings_desired`.

### Moving to the shared set-up

Do this on every personal machine and server **before merging** the change
that removes the separate set-ups. A server applies the newest main when it
restarts. The removed set-ups are `coordinator`, `claude-judge` and every
`seat-*`.

1. Copy `~/.config/agent-harness/seat-models.json` and
   `~/.t3/userdata/settings.json`. Keep both copies on that computer, readable
   only by you and never in a repository: T3's settings can hold keys. Also
   write down which set-up each thread is on (`providerInstanceId` in
   `t3_thread_list`): neither copy holds that. With `seat-models set`, point
   each row that names a removed set-up at `claudeAgent`. Keep model, effort
   and label.
2. Check the table with the reader of the change, from its checkout. The
   installed reader still accepts the old names.

   ```sh
   SEAT_MODELS_PATH="$HOME/.config/agent-harness/seat-models.json" \
   SEATS_POLICY_PATH=dot_local/share/agent-harness/seats/seats.json \
   python3 dot_local/bin/executable_seat-models check
   ```
3. Move each thread that people, jobs or programs still use, settled ones too:
   `t3 thread configure <thread> --provider claudeAgent --model <its model>`.
   `t3_thread_list` shows a thread's set-up as `providerInstanceId`. Saved job
   threads are in `~/.local/state/agent-ops/steward-threads.json`. Change every
   program setting that starts threads on a removed set-up, and restart that
   program.
4. Look at one real run of each kind: a scheduled job and the homelab chat
   are refused a tool that is not on their list, and a builder is not.
5. Merge, apply, and run `scripts/harness_parity.py --live --require-t3`. It
   names every separate set-up and settings file that is left.

**Way back.** Before the merge: put the rows back from the copy and the
threads from the list. After it:

1. Revert the change and apply. That writes the files again, and each `seat-*`
   and `claude-judge` entry that the computer had. It does not write
   `coordinator`: the older version only updates that entry, it never made it.
2. Put `providerInstances.coordinator` back into `~/.t3/userdata/settings.json`
   from the copy of step 1, and only that entry. Do it before its row and thread.
3. Allow usage in T3 for the other restored set-ups; the `coordinator` entry
   brings its own. Then put back the rows from the copy and the threads from
   the list.

The revert leaves nothing that the older version does not know: on a fresh
server the `claudeAgent` entry stays, as T3 itself makes it, and the older
version sets its window.

Tests: `tests/seat-models`, `tests/t3-hub`, `tests/harness-parity`,
`tests/caller-limits` and `tests/profiles`.
