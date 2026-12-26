# Gate mover, part B: what is built and what is not

Plan: the reliability root fix (umbrella cartwmic/dotfiles#1753). This change builds B1, B2 and B5 and an inert switch. B3 and B4 are separate changes.

## What is built

| Part | What it does | Turn it off |
|---|---|---|
| B1 track gates | The hourly watchdog records every open gate in `open-items.json` (inside the `scan-recent-logs` step, 60 s per call). It sends nothing. Code: `trackGates` in `workflow_clients/stalled-items.ts`, called from `stewards.ts`. | `git revert` (no switch; it only writes rows) |
| B2 `gate-park` | `gate-park <gate> --by <thread> --recommend TEXT` and `gate-park --list`. `open-items` reads the recommendation rows at display time. The Coordinator's owner-gate notice is one line (`askNoticeText` in `ask-owner.ts`). Seat prose names `gate-park`. | `git revert` |
| B5 explicit card close | `decision-close ITEM --reason R` withdraws the open cards for an item. `decision-open` leaves other open cards with the same `item` open, so two different questions on one board item both stay open. | `git revert` |
| Switch | `STEWARD_WATCHDOG_GATES`: on when unset or empty, off only when exactly `0` (process env or `watchdog.env`). Nothing reads it yet. | n/a (inert) |

`fleet-view --gate-measures` counts the rows these write (`workflow_rows_24h`) and reports `needs_you_dupes`. Its row in `fleet.jsonl` has action `gate-measures`; the owner's check-in logs no gate counts.

## What is NOT built

- B3 (park, ask, wake; the watchdog chases only gates nobody holds). The switch is for B3's gate messages.
- B4 (remove `pendingAsks` and the ledger check from the watchdog). The watchdog is not simpler yet, and the duplicate approve-plan and decision-card chase is not gone until B3 and B4 merge.

## Measures and the way back

Every outcome is a row in `workflows.jsonl` with `id` and `duration_ms`; the counts are in the `gate-measures` row of `fleet.jsonl`.

Numbers that change course:
- `needs_you_dupes` above 0 (gate/card collisions; two distinct cards sharing a board item do not count);
- any B1 `gate-track-miss` above 0;
- `gate-park-error` that is not a T3 outage;
- `dup-refused` rows, read for their cause: a refused duplicate costs the owner nothing, but repeated ones mean a lead is redoing work.

A duplicate card or a missed gate is something the owner sees or waits on, so one is enough. No age limit for a gate without a recommendation: no gate in the measures (15 `gate-measures` rows, largest missed age 0 h) has made the owner wait.

Way back: `git revert` of this change's one merge commit. A watchdog restart picks up the revert; no switch to flip. Each part is on when this merges.

Harness parity: `gate-park`, `decision-close` and `open-items` are plain CLIs and the seat prose is shared, so Claude Code, Cursor and Pi behave alike. Nothing is missing for any of them.
