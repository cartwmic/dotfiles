# seat-guard (Pi)

The Pi adapter of the seat guard. It runs the same guard as Claude Code and Cursor
(`~/.local/share/agent-harness/seats/seat_guard.py`, policy in `seats.json`) before
each Pi tool call takes effect. Personal profile only, like the seats folder.

## What counts as managed

A Pi session is managed when it names a seat, or when it carries this guard's
explicit path. The dispatcher's seat launch does both:

- `--name seat:<seat>`: the role is read from `--name` only. `COORDINATOR_SEAT`
  never supplies it. It may only agree with it.
- `--extension ~/.pi/agent/extensions/seat-guard/index.ts` (the constant
  `GUARD_EXTENSION` in `index.ts`): the launch names the guard explicitly. Pi fails
  startup when that path is missing, so a seat launch cannot run without the guard.

Plain Pi has neither, so it is untouched: the extension returns at once, spawns
nothing and writes no line. A plain `pi --name my-notes` is plain, because an
ordinary name is not a seat.

The guard path also catches a launch whose name went missing. A launch with
`--name --extension <guard>` (Pi reads the path as the name) is still managed. Its
seat is missing, so it is refused.

Pi also loads this file from its extensions folder. Pi merges that copy with the
explicit path by canonical path (`mergePaths` in `dist/core/resource-loader.js`, keyed
by `getResourcePathKey` in `dist/core/source-info.js`), so the extension loads once and
each tool call is guarded once.

## What a managed session refuses, before any effect

| Case | Rule in the refusal |
| --- | --- |
| No `--name seat:<seat>`: no name, a name without the prefix, or an empty seat, including a session with `COORDINATOR_SEAT` set | `missing_role` |
| Two different seats | `conflicting_roles` |
| `COORDINATOR_SEAT` set to a different seat from `--name` | `conflicting_roles` |
| No guard script, no `seats.json` beside it, or no `/usr/bin/python3` | `missing_control` |
| The guard does not answer in 20 s, or exits with neither 0 nor 2 | `guard_failed` |
| Exit 2 with no reason text | `guard_failed` |

Unknown seats are refused by the guard's own `unknown_seat` rule. A deny from the guard
comes back with the guard's reason, and the guard has already logged it, so this
extension adds no line.

Each refusal the extension makes itself writes one line to the seat-guard log
(`$SEAT_GUARD_LOG`, else `~/.local/state/agent-harness/seat-guard.jsonl`) in the
guard's shape, with `harness: pi`. The tool name is logged, never the input. The
guard also logs every decision it makes, so allow and refusal counts come from that
one file.

Only the tool name is sent to the guard. The policy does not screen command text
(see `seats/CONTRACT.md`, Limits). The Pi mapper (`seats/mappers/pi.py`) names the
tool: `bash` and `powershell` are the Bash class, `read`, `write` and `edit` are
Read, Write and Edit. Other names pass through unchanged.

## Extension-free Pi processes

T3 starts some short-lived Pi processes with `--no-extensions`: text generation,
model discovery and fork. T3 strips the `--extension` path from those launches, so
they start without this guard. They make no tool calls, so nothing goes unchecked.
The `--name seat:<seat>` part stays and is harmless there.

## If the extension is missing

The seat launch names this guard explicitly. Pi 1.9.1 reads an explicit extension path
as a load request, and a missing file becomes a load error
(`dist/core/resource-loader.js` 431–436, `dist/main.js` 725–727), which exits before any
session starts. Read from Pi 1.9.1's source, not run.

## Limit: the role is supplied, not authenticated

The dispatcher supplies the seat name on the launch line. Nothing proves per process
which seat a Pi session really is. A session given another seat's name runs as that
seat. This is the accepted limit. The ordinary hooks and guards stay, a missing or
conflicting seat is refused, and the limit is revisited if a real failure is seen.
