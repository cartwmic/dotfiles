# The sources the cutter reads

`cut_window.py` reads a session record of one of five kinds through one small reader each (`scripts/readers/`). It finds the kind from the first lines of the file; `--kind NAME` overrides it. Everything after the cut is the same for every kind. A file that no reader claims, that two readers claim, a Codex `.jsonl.zst` or an Antigravity `.pb` is refused with exit 2 and the list of kinds. A line a reader cannot read is refused by number and reason (`REFUSED.tsv`, the summary's `refused N`) and the cut goes on; `WINDOW.json` counts refusals per reader and the lines left out on purpose by label (`left_out`).

**What each reader was proven on.** Only Claude Code was proven on a real session on the machine this skill was built on. The other four readers were proven on made-up fixtures written from documentation or source (`tests/auditing-obligations/fixtures/`), because that machine held no Codex, Pi, Cursor or Antigravity session. The first run of each on a real session is where a format drift shows up as `refused` lines; look at `REFUSED.tsv` before trusting a cut.

| Kind | Where its records live | Format version it was written from | Proven on |
|---|---|---|---|
| `claude` | `~/.claude/projects/<folder>/<session>.jsonl` | Claude Code 2.x records | real sessions of the build machine, and fixtures |
| `codex` | `~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl` (`.jsonl.zst` is compressed: decompress it first) | openai/codex source, `codex-rs/history` (`RolloutLine`, `RolloutItem`), `protocol` (`EventMsg`, `SessionMeta`); a session's own version is `session_meta.payload.cli_version` | fixture only |
| `pi` | `~/.pi/agent/sessions/--<project path>--/<time>_<session id>.jsonl` | Pi's `docs/session-format.md` and `message-types.md`, session version 3 | fixture only |
| `cursor` | `~/.cursor/projects/<project folder>/agent-transcripts/<id>/<id>.jsonl` (older: `agent-transcripts/<id>.jsonl`; macOS: under `~/Library/Application Support/Cursor/`) | third-party descriptions (agentgrep, engram issue 19) and Cursor 3.5.38 as read by agit pull request 118 | fixture only |
| `antigravity` | `<data folder>/brain/<conversation id>/.system_generated/logs/transcript.jsonl`; data folder `~/.gemini/antigravity/` (App), `~/.gemini/antigravity-ide/`, `~/.gemini/antigravity-cli/` | one third-party description (volute issue 202; App 2.29, IDE 2.6, agy 1.5); no example lines and no time format given | fixture only, the weakest of the five |

## How each reader tells his words from the agent's and where the times come from

- **claude**: line `type` `user` or `assistant`; `isMeta`, `isCompactSummary` and system-reminder text are left out as injected; `origin` (other than `{"kind": "human"}`) marks a turn that is not the owner's. Time: `timestamp`.
- **codex**: the owner's and the agent's words come from the `event_msg` lines `user_message`, `agent_message`, and `item_completed` (`UserMessage` and `AgentMessage` items). The `response_item` lines repeat them with injected context (environment, AGENTS text), so reading both would count each statement twice; they are read only for tool calls (`exec_command`, `shell_command`, `shell`, `spawn_agent`, MCP calls). Time: the line's `timestamp`.
- **pi**: `message` entries with role `user` and `assistant`; `toolCall` blocks are tool calls (`bash` is the shell). Entries form a tree by `parentId`; every entry is read in file order, so text on a branch the owner abandoned is in the cut. Tool results, system, compaction and branch summaries, extension messages and bookkeeping entries are left out and counted. Time: the entry's ISO `timestamp`.
- **cursor**: `role` `user` or `assistant`; the owner's turn comes inside `<user_query>`, which is removed. Subagent notices and background-task notices come wrapped the same way and cannot be told from the owner's words, so they reach the readers as statements. Sidechains, thinking and tool results are left out and counted. Time: `timestamp` (milliseconds or ISO) in the newer shape only. The common shape has no times: a window cut is refused, and `--whole-session` cuts the file whole with `no time` in the headings and as every statement's time.
- **antigravity**: one step per line; `source` `USER_EXPLICIT` is the owner, `MODEL` with type `PLANNER_RESPONSE` is the agent, `SYSTEM` is left out as injected; `tool_calls` are the agent's tool calls. A repeated `step_index` keeps the last line; each replaced line is counted under `left_out`. Time: ISO `created_at`; any other form is refused by line.

The sent stream (what the agent sent to others) is built from tool calls: each reader maps its harness's shell tool to `shell` and its helper-start tool to `helper`; thread messages are found by the end of the tool name (`t3_thread_send`, `delegate_task`, `t3_thread_launch`, `create_threads`, `SendMessage`).

## T3's own record of a thread

T3 runs all five harnesses as providers and keeps every thread's messages, so its record was the first candidate for one reader of everything. It was checked at this build (`t3` 0.1.10-nightly.20261116.4800) and from upstream's issues and pull requests, and not built:

- `t3 thread show --json --messages N THREAD` gives the thread's metadata and, per message, only `role`, `runId` and `text`, for the text-bearing messages (25 of 460 items on one thread here). It has no time per message, no stable id (upstream pull request 40456 adds `messageId`) and no tool calls, so the sent stream cannot be built from it. Upstream issue 29945 asks for more; the command still returns only `thread` and `messages`.
- The `t3_thread_read` call with `view: "activity"` does give every item with its position, item id, `updatedAt` and tool calls with their input. It is an agent's tool call, not a command a script can run, so the cutter cannot use it.
- The machine this was built on has threads of one provider only, so "the same for a thread of any provider" could not be checked.

If upstream adds an opt-in flag to `thread show` that returns timed items and tool calls, a T3 reader is one more small reader behind the same interface.

## Who wrote a user turn

A session record cannot always say who wrote a user turn. In a session an agent host drives, the owner's turn and an agent's report are both user turns with the same fields. The cutter gives each turn an `author`: `agent` when the record marks it (an `origin` field, or text starting `Delegated task`, `Coordinator`, `mcp:` or `<task-notification`, or an `--agent-prefix`), `owner` or `agent` when a source says so, and otherwise `cannot_tell`. The owner's count holds only `owner`. `cannot_tell` turns are listed, listed and counted apart; they are never counted as the owner's.

- **claude**: no field tells. On eight user turns of a real session run through T3 (the owner's and builders' reports), `promptSource`, `turnOrigin`, `userType`, `entrypoint` and `rowSource` were the same on all. A session run in a plain terminal was not seen on the machine this was written on, so it is not assumed to differ.
- **codex**: the `user_message` event has no author field in the source the reader was written from. Fixture only.
- **pi**: a `message` entry has `role` and no author field in Pi's session format. Fixture only.
- **cursor**: a transcript line has `role` and no author field in the descriptions the reader was written from. Fixture only.
- **antigravity**: `source` `USER_EXPLICIT` says the turn is explicit user input to Antigravity, not who typed it when an agent host drives it. Fixture only.

**T3's store is the one source today.** T3 keeps `createdBy` (`user` or `agent`) and `creationSource` for every message of a thread. No T3 command gives it. `t3 thread show --json` has `role`, `runId` and `text` only at nightly 4800, the build this was written on. In the source of nightly 5399 (the build being moved to) the command takes `role` from `createdBy` but folds an agent's message into `user` and still has no time, so the store is the only source at both. If a build's command carries the field, use it in place of the store.

`--t3-thread ID` reads the table `orchestration_v2_projection_messages` (columns `thread_id`, `role`, `created_at`, `payload_json`; the payload holds `createdBy` and `text`) in `userdata/statev2.sqlite` under T3's home: `--t3-home`, else `$T3CODE_HOME`, else `~/.t3`. The code that knows these names is `read_t3` in `scripts/authors.py`; a T3 layout change touches only it. The read is one query for one thread's user messages, over a read-only connection that is closed straight after, with a time limit (`--t3-timeout`, default 5 seconds), so it never holds T3's store open while the cut runs. If the store, the table or a field is missing, or the query times out, the cut goes on, one line on stderr says what was missing, `WINDOW.json` has it as `authors_error`, and every unmarked turn is `cannot_tell`.

A turn is matched to a message by exact text, after one fixed normalisation: the citation markup T3 stores for an owner's quote of an assistant reply (a link in T3, a numbered marker and a citations block in the Claude record) is removed on both sides and spaces are collapsed. Every user turn of the record is matched in file order, not only those in the window, and a message is used once. A turn takes a message created at or before its own time. If the unused messages with that text disagree on the author, or there is none, the turn is `cannot_tell`. There is no fuzzy match and no age cap.
