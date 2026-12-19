# Change action log v1

On the personal profile, call `appendAction(record, path?)` in TypeScript or
`append_action(record, path=None)` in Python. The optional path names a file.
The default is `${XDG_STATE_HOME:-$HOME/.local/state}/coordinator/actions.jsonl`.
Each call validates before opening, then appends one compact UTF-8 JSON object
and LF in one write. Errors propagate, including a short write.

| Required field | Value |
| --- | --- |
| `ts` | UTC calendar time `YYYY-MM-DDTHH:mm:ss` with optional 1–6 fractional digits and `Z` or `+00:00`. Hours run from 00 through 23. |
| `action`, `outcome`, `change_id` | Nonblank strings. Use the same change ID throughout the run, including refusals. |
| `duration_ms` | Finite nonnegative number of milliseconds. Fractions are allowed. |

Pass plain JSON data with unique keys, Unicode strings and finite numbers.
All integer values, including whole floats and nested values, must be between
`-9007199254740991` and `9007199254740991` inclusive. Use strings for larger
identifiers so both runtimes preserve every digit.

Each stage, ruling, override or refusal gets its own record. Include `stage`,
`pr`, `reason`, `fault` or nested `details` as needed to reconstruct the request,
steps and visible result. Keep credentials out. Count terminal results per
action and outcome for usage, excluding intermediate steps.

`validateAction` / `validate_action` throw on invalid input.
`formatAction` / `format_action` return the validated line including LF.
Both operations are pure. Run `python3 tests/log-probe/test_actionlog.py`
to compare both adapters on the same fixture.

Run `log-probe --changed --expect REGEX -- COMMAND` once per changed path.
The command gets scratch state. Only new action lines count. All must be
valid and at least one must match the optional expression. Older coordinator
lines can coexist in the file. The default probe keeps its broader JSON check.
`python3 tests/log-probe/test_replay.py` checks the recorded sequence, fault
and usage against known runs. A single missed fault fails the check.
