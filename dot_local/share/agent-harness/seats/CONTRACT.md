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

The personal seed uses the harness default for leads, builders, reviewers
and computer use. Claude Code uses `claudeAgent`. Main and the Neon reviewer
use `antigravity`. The coordinator uses `coordinator`. The seed points scout
at `seat-scout`, which loads the tool restrictions in
`~/.claude/fleet/seat-scout.json`. An existing scout row may use another
harness. Those jobs do not load the Claude file or its restrictions.
Homelab chat keeps its own instance, tool allowlist and memory-only server
list on personal Linux, including containers.
Both model readers check model and effort against `seats.json` under
`harnesses` and reject retired instance IDs in any active row.

### Switching existing tables

Each personal machine or container has its own table. Chezmoi creates it
once and leaves it in place. A container can apply the newest tested main
on restart, so complete these steps **before merging**.

1. Before moving any rows, make sure the [fleet view change](https://github.com/cartwmic/dotfiles/pull/2074) is live. The [change for the two reports](https://github.com/cartwmic/dotfiles/pull/2164) that find leads by the name `seat-lead` must also be live. These are the obligations audit (`auditing-obligations/scripts/standing.py`) and the token audit (`steward-checks/audit-1116`).
2. Find every home that uses the personal profile, including containers. For each one with a table, save a copy of the table. Then use the installed `seat-models set` to move every `lead`, `builder`, `computer` and `reviewers.*` row that names `seat-lead`, `seat-builder`, `seat-computer` or `seat-reviewer` to `claudeAgent`. Keep models, efforts and labels unchanged. Leave every other row alone. Older tables also have `planner`, `builder_small`, `swarm_workers` and `swarm_synthesis` rows. The new code ignores them, so leave those too, even if they name a retired instance.

   Then look at the scout row. Read-only scheduled jobs have their write lock only on `seat-scout`. If the row names another program or instance, those jobs run without the lock. Do not merge until the row names `seat-scout` or the owner has decided about it.
3. Check each table with the reader from this change. The installed reader still accepts the old names, so it cannot show that a table is ready. Run this command from a checkout of this change.

   ```sh
   SEAT_MODELS_PATH="$HOME/.config/agent-harness/seat-models.json" \
   SEATS_POLICY_PATH=dot_local/share/agent-harness/seats/seats.json \
   python3 dot_local/bin/executable_seat-models check
   ```

   Then start one short test thread on `claudeAgent` on each machine and container. If a check fails or a thread does not answer, go back and do not merge.
4. Move threads off the retired instances, or let them finish. To find them, have an agent on that machine call the T3 tool `t3_thread_list` with `allProjects: true`, `includeSubagents: true`, `archived: false` and `settled: false`, follow `nextCursor` to the end, and keep the rows whose `providerInstanceId` is one of the four names in step 2. That list leaves out settled threads, so also search the settings of any program that sends T3 messages for the four names.

   Check the saved threads of scheduled jobs one by one. `~/.local/state/agent-ops/steward-threads.json` holds thread ids, not instance names, so a search for the four names does not find them. A job keeps using its saved thread, and changing the model table does not move that thread. For each id in the file, run `t3 thread configure <thread>` to see its instance:

   - **On a retired instance:** move the thread, or save a copy of the file and remove that job's entry. Without an entry, the next run starts a new thread on the instance in the model table.
   - **A read-only job on anything but `seat-scout`:** it has no write lock, even if the scout row is right. Move the thread to `seat-scout`. Or make sure the scout row names `seat-scout` and remove the job's entry. Do not merge until one of these is done or the owner has decided about it.
   - **A lead job** (`seat: "lead"` in `dot_t3/workflows/stewards.ts`): it is not meant to have the lock. Its thread belongs on the instance in the lead row.

   Move the ones people still use, and any thread a program sends messages to, **even if it is settled**. Change any program setting that starts threads on a retired instance, and restart the program so it reads the new value. To move a thread, run `t3 thread configure <thread> --provider claudeAgent --model <its current model>`. For a read-only job, use `--provider seat-scout`. Then check that each moved thread answers. Where they are used, check that `land` reads its reviewers and that an existing scheduled job finishes. For jobs on `seat-scout`, also check its tool restrictions.
5. Merge only after every machine and container passes. Apply on each and repeat the checks. The settings and picker scripts remove the retired IDs listed in `t3_adapter_seats`.

#### Going back

If a check fails before the merge, do not merge. Use `seat-models set` to put back each row you moved, from the saved copy, and put back any thread or program setting you moved. Nothing else needs undoing.

If a check fails or a thread is cut off after the merge, revert the change and reapply on each affected machine or container. Grant usage permission again in T3 for the restored instances. Then put back the rows, threads and program settings as above and repeat the checks.

### Provider settings

The default Claude provider uses global settings, including the lead
turn-end hook where enabled. The Claude `fleet_seat` template still renders
files for both desktop profiles. Its tool denials, skill filters and builder
Stop hook apply only to sessions that load the corresponding file.

On personal, the coordinator, lead, reviewer and computer files deny no tool.
The builder and scout files still deny some. The work profile keeps the denials
it had, listed in `work_deny_tool_classes`. Leads, builders, reviewers and
computer use on `claudeAgent` load no fleet file. They have every built-in tool,
and Advisor through the global `advisorModel` setting.

The `advisor` entries in `seats.json` do not turn Advisor on or off in a
session. `fleet_seat` uses only the model named in the builder entry.

Pi reads its profile defaults from `pi_settings_desired`. Work settings
remain profile-specific.

Check the readers in `tests/seat-models`, the generated settings in
`tests/t3-hub` and profile boundaries in `tests/profiles`.
