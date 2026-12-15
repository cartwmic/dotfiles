# Select Cursor for an ordinary builder

The built-in `cursor` instance uses `default` for automatic model selection.
The label `Cursor Auto` describes that selection. Cursor chooses the actual model at run time.

Use the personal profile and an installed copy of the updated command and policy.
This example changes a temporary copy of the table, checks the saved row and
restores the original bytes. It does not start a provider.

```sh
(
  set -eu
  scratch=$(mktemp -d)
  trap 'rm -rf "$scratch"' EXIT
  cp "$HOME/.config/agent-harness/seat-models.json" "$scratch/original.json"
  export SEAT_MODELS_PATH="$scratch/seat-models.json"
  export SEAT_MODELS_LOG="$scratch/seat-models.jsonl"
  cp "$scratch/original.json" "$SEAT_MODELS_PATH"
  seat-models check
  seat-models set builder --model default --instance cursor --label 'Cursor Auto'
  seat-models get builder --json
  seat-models check
  seat-models undo
  cmp "$scratch/original.json" "$SEAT_MODELS_PATH"
)
```

The saved row has `"instanceId": "cursor"`, `"model": "default"` and `"options": []`.
Omit `--effort` for Cursor. Supplying it causes the setter to refuse the change.
Other providers still require an effort. Each successful write replaces the single backup.

The selector leaves Cursor permissions and approvals unchanged. The seat hooks,
which read a `Seat: Builder` first line, are off by default. They register only on
a personal installation that sets `cursorSeatHooks` to `true`
([seat contract](../dot_local/share/agent-harness/seats/CONTRACT.md)). The offline
replay checks the commands only. Live delivery of both hooks with one conversation
ID is unverified, so keep managed Cursor disabled until it is.
The worktree sets the starting directory and branch. It does not confine file access.
Only the builder may select this ordinary instance. The other seats keep their
existing routes. When checking the current value before changing a Cursor row,
use `--expect-effort -` to match the absence of effort.
