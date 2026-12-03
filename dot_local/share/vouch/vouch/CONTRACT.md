# vouch contract

`vouch` records that this exact file text was checked, and says whether it was. It is a standalone Python 3 command (stdlib only) with no
dependency on the agent kit at runtime (dotfiles#1140). Personal profile only (WORK-1): `.chezmoiignore` keeps it off `axon-work-computer`.

It is **not** `agent-check claim-check`. That is one cheap classifier call. `vouch` is the real thing: a file passes only when every check its level needs has
been recorded as passed **for exactly its current bytes**. Never present a classifier call as sign-off.

## Commands

```
vouch add FILE --by WHO --level LEVEL [--dir DIR]
vouch run CHECK FILE [--by WHO] [--dir DIR] -- COMMAND...      ({file} in the command is the file)
vouch verify FILE [--dir DIR]
vouch lower FILE LEVEL --by WHO --reason TEXT [--dir DIR]
```

- `add` records the file's SHA-256, its name, who recorded it, when, and its level. The same bytes under the same name again change nothing.
- `run` runs the command (stdin closed, stdout and stderr merged, last 16384 bytes kept) and records its exit code as the check: 0 is a pass. It exits 0 whether the
  check passed or failed (`verify` decides). It refuses when the bytes are not recorded, and when the file changed while the command ran.
- `verify` exits 0 only when every check the recorded level needs has a latest record for these bytes that passed.
- `lower` records that a file goes out at a lighter level, with a reason. It is refused when any check ran and failed for these bytes.
- A reader's judgment is recorded by running a command that turns it into an exit code, for example the auditing skill's `check_verdict.py`.
  `vouch` never calls a model and never reads a verdict's text.

## Levels

| Level | Checks needed | Choosable by `add` |
|---|---|---|
| `sign-off` | `recall`, `precision`, `facts` | yes |
| `answer` | `precision` | yes |
| `read-only` | none | no: only by `lower`, and then a pass only because it was lowered |

## Exit codes

`0` passed or recorded. `1` not passed, refused, or a failure (`vouch: <reason>` and `Next: <command>` on stderr). `2` typed wrong (unknown command or option, missing `--by`, a level that cannot be chosen).

## Records (compatible with the agent kit's `vouch`)

`<dir>/.vouch/records.jsonl`, one JSON object per line, appended; `--dir` defaults to the file's own folder. A record written by either command is read by the other.

```
{"t":"content","fp":SHA256,"name":BASENAME,"by":WHO,"at":ISO8601_Z_MS,"level":LEVEL}
{"t":"check","fp":SHA256,"check":NAME,"passed":BOOL,"by":WHO,"at":ISO,"kind":"command","how":COMMAND_AS_TYPED,"exit":N,"out":TAIL_OF_OUTPUT}
{"t":"lower","fp":SHA256,"level":LEVEL,"from":LEVEL,"by":WHO,"reason":TEXT,"at":ISO}
```

A half-written last line (a crash mid-append) is skipped with one warning and removed by the next append. Any other line that is not JSON is an error (exit 1).

## Log (design principle 14)

One JSON line per run, including refusals and usage errors, in `${XDG_STATE_HOME:-~/.local/state}/agent-ops/vouch.jsonl` (`VOUCH_LOG` moves it):
`utc`, `action` (`add`, `run`, `verify`, `lower`, `help`, `usage`), `outcome` (`recorded`, `already-recorded`, `check-passed`, `check-failed`, `pass`, `not-passed`, `lowered`,
`refused`, `usage-error`, `error`, `crashed`, `help`), `exit`, `duration_ms`, and when known `name`, `fp` (12 characters), `level`, `check`, `command_exit`, `lacking`, `failed`, `reason`.
It never holds a file's text, a command or its output. A log that cannot be written never changes the exit code.

## Layering (principles 2, 3, 7)

`vouch_rules.py` and `vouch_actions.py` do no I/O (no `os`, `sys`, `subprocess`, `pathlib`, `urllib`, `json`) and import only each other; `vouch_disk.py` is the adapter (log file, disk, clock, process);
`vouch_cli.py` reads arguments and prints. The package imports nothing from `agent_check` or the kit.

## Undo

`git revert` the change and apply. After that `vouch` is not on the search path; the kit's own copy still exists at
`~/.local/share/agent-kit/node_modules/@cartwmic/agent-kit/dist/vouch/cli.js` (run it with `node`), and only the auditing skill's `log_audit.py` falls back to it by itself.
