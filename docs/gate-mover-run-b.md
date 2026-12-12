# Gate mover, part B: what is built and what is not

Plan: the reliability root fix (umbrella cartwmic/dotfiles#1753). This change builds B1, B2 and B5 and an inert switch. B3 and B4 are separate changes.

## What is built

| Part | What it does | Turn it off |
|---|---|---|
| B1 track gates | The hourly watchdog records every open gate in `open-items.json` (inside the `scan-recent-logs` step, 60 s per call). It sends nothing. Code: `trackGates` in `workflow_clients/stalled-items.ts`, called from `stewards.ts`. | `git revert` (no switch; it only writes rows) |
| B2 `gate-park` | `gate-park <gate> --by <thread> --recommend TEXT` and `gate-park --list`. `gate-recommend` is a shim that calls it. `open-items` reads the recommendation rows at display time. The Coordinator's owner-gate notice is one line (`askNoticeText` in `ask-owner.ts`). Seat prose names `gate-park`. | `git revert` (the shim keeps the old command working) |
| B5 one card per item | `decision-open` withdraws the other open cards with the same `item`; `decision-close ITEM --reason R` withdraws the open cards for an item. A card with no `item` supersedes nothing. | `git revert` |
| Switch | `STEWARD_WATCHDOG_GATES`: on when unset or empty, off only when exactly `0` (process env or `watchdog.env`). Nothing reads it yet. | n/a (inert) |

`fleet-view --gate-measures` counts the rows these write (`workflow_rows_24h`) and reports `needs_you_dupes`.

## What is NOT built

- B3 (park, ask, wake; the watchdog chases only gates nobody holds). The switch is for B3's gate messages.
- B4 (remove `pendingAsks` and the ledger check from the watchdog). The watchdog is not simpler yet, and the duplicate approve-plan and decision-card chase is not gone until B3 and B4 merge.
- #1735 (an approve note never reaches the builder; needs `change.ts`) and finished leads.

## Measures and the way back

Every outcome is a row in `workflows.jsonl` with `id` and `duration_ms`; the counts are in the `gate-measures` row of `fleet.jsonl`.

Numbers that change course:
- a gate reaches 12 h with no recommendation;
- `needs_you_dupes` above 0;
- any B1 `gate-track-miss` above 0;
- `gate-park-error` that is not a T3 outage;
- `dup-refused` after day 3.

Way back: `git revert` of this change's one merge commit. A watchdog restart picks up the revert; no switch to flip. Each part is on when this merges.

Harness parity: `gate-park`, `decision-close` and `open-items` are plain CLIs and the seat prose is shared, so Claude Code, Cursor and Pi behave alike. Nothing is missing for any of them.
