# plane-sync

`plane-sync` mirrors two things into the personal Plane (`plane.internal.cartwmic.com`, workspace `personal`) so one board shows everything: GitHub issues and Projects drafts, and TickTick tasks. (Plane is Work Items & Boards only: the former knowledge-docs mirror into Plane Pages was retired on 2026-12-04, and agents publish artifacts only on shartifacts.) It is a plain program. No model runs, no agent is started, nothing is asked. It reads upstream and writes to Plane; its one upstream write is completing a TickTick task once its Plane item is read back (see "Completing TickTick tasks").

Source: `dot_local/bin/executable_plane-sync` (thin entry) and `dot_local/share/plane-sync/` (Python 3, standard library only). Personal profile only; the 15-minute timer is personal Linux only ([profiles](./profiles.md)). Tests: `tests/plane-sync/`.

## Commands

```sh
plane-sync github    [--probe] [--dry-run] [--project GH]
plane-sync ticktick  [--probe] [--dry-run] [--project TT]
plane-sync check     [--json] [--sources github,ticktick]     # never writes
plane-sync all       [--scheduled] [--dry-run] [--sources github,ticktick]
```

- `--probe` is a read-only report of what the upstream really answers. It writes nothing anywhere.
- `--dry-run` plans and prints; it makes no write to Plane.
- `all` runs each source in order, then `check` once. `--scheduled` is what the timer passes: it reads the approval row (below).
- Exit codes: `0` ok (a budget stop that made progress too), `1` failed or drift, `2` usage or refused, `3` check cannot prove.

## Where things land

| Plane project | Holds | Written by |
|---|---|---|
| `GH` | GitHub issues of the owner's repos (not archived, not forks) and Projects v2 draft items | `plane-sync github` |
| `TT` | TickTick tasks, Inbox included | `plane-sync ticktick` |

It never creates a project. A missing project is a logged `project-missing` failure with zero writes: create `GH` and `TT` in Plane first (an owner step, below).

Each mirrored item stores `external_source` and `external_id` (a GitHub key `owner/repo#12`, a TickTick task id, a draft `PVT_x:PVTI_y`) and a marker paragraph in its description, written last: `plane-sync:v1:<hash16>`. The hash covers title, body, state, close reason, labels, due date and list. It leaves out the key, the URL and every timestamp, so a rename or a transfer is a re-key, never a change. Bodies are HTML-escaped; a hostile issue body cannot add markup or a second marker. Plane may re-serialise the HTML; the marker is read by pattern, anywhere in the description (the last one wins), so it survives that and a note you add after it.

**Sync overwrites the description whenever upstream changes.** A note or edit you make to a mirrored description lasts until the upstream title, body, state, labels, due date or list next moves; then the whole description is rewritten from upstream. Keep your own notes in a comment, not in the description. An item whose marker you deleted is not reopened: if it is Done and upstream is open, the sync writes the marker back (description only, state kept).

Labels the sync owns: `src:github`, `src:github-draft`, `src:ticktick`, `gh:<label>`, `tt:<tag>`, `list:<name>`, `upstream-vanished`, `upstream-out-of-scope`, `project-archived`. A label that Plane does not let this account create (only an admin of the project may) is left out of the item, named in the run log under `labels_left_out`, and the rest goes through; it joins the item when it exists and the upstream item changes again, so nothing written on the item is replaced for it. Until then the item's marker says that it lacks a label. The sync's own marks work differently: while `upstream-vanished` or `upstream-out-of-scope` is missing, the item gets neither the mark nor its comment, and while `ticktick-filed` is missing no task is completed. They work from the first run after their label exists. A task with a tag or list the board has no label for is kept open (`kept_open:label-not-on-board`). When the label exists later, the task stays open (`complete_failed:ticket-lacks-label`) until it changes and its item gets the label. `ticktick-filed` marks an item whose TickTick task plane-sync completed (see "Completing TickTick tasks"). Any other label on an item is the owner's and is never touched.

## The state table

The owner's rule (ask #1387): a Done item reopens only when the upstream content really moved.

| Plane item | Upstream | Action |
|---|---|---|
| none | open | create (one `/links/` write, once) |
| open | open, same hash | nothing |
| open | open, hash moved | update fields and marker |
| Done or Cancelled | open, same hash | nothing: the owner closed it in Plane (`plane_done_upstream_open`, not drift) |
| Done or Cancelled | open, marker missing | marker written back, state kept (`plane_done_upstream_open`, not drift) |
| Done or Cancelled | open, hash moved | reopen, update (the description is overwritten) |
| open | closed completed or no reason | Done, marker rewritten |
| open | closed not planned or duplicate | Cancelled, marker rewritten |
| open, gone from the open list | archived or out of scope | label `upstream-out-of-scope` and one comment |
| open, gone from the open list | renamed or transferred in scope | re-key in place (a Done item stays Done) |
| open, gone from the open list | new key already mirrored | old one Cancelled plus one comment |
| open, gone from the open list | 404 or 410 | stays open, label `upstream-vanished`, one comment |
| open, gone from the open list | the lookup failed | the pass ends `partial-fetch`; nothing is closed |
| any | TickTick status cancelled | Cancelled |

It never deletes, never closes or cancels an item because it vanished, never unarchives, never creates a project. Absence alone proves nothing.

Pass order is fixed: fetch, resolve the missing, update, create last, so no item is created while its renamed twin is unresolved. A repo rename costs one repo lookup, then N re-keys and no creates.

## Cost

- One paged `/issues/` read per Plane project (100 a page), zero per-item reads, zero `/links/` reads. A standalone `check` adds one GET by external id per missing item (at most 50), to tell an archived mirror from a missing one. `/links/` is written once, at create.
- GitHub: GraphQL pages are pinned (repos 50, issues 100, labels 50) so a query stays under the 500,000-node cap. The query text is inlined with cursors, so argv is exactly `gh api graphql -f query=...` and the gh wrapper counts it as a read. Wrapper exit 75 (budget spent) is an incomplete fetch.
- Plane: paced to 40 requests a minute (burst 10) of the 60 it allows. A 429 waits for `Retry-After`, else for `X-RateLimit-Reset`; a second 429 ends the pass as `rate-limited`.
- One run stops at 600 s of sync work (`PLANE_SYNC_BUDGET_S`) and 780 s in all (`PLANE_SYNC_RUN_DEADLINE_S`); systemd ends it at 840 s. A source that starts with no budget left is `skipped-budget`.

## Completing TickTick tasks

TickTick is the owner's general inbox; Plane tracks the coding work. After a TickTick sync has created (or already holds) the Plane item for an open task, `plane_sync_ticktick_complete` reads that item back from Plane (a fresh `GET` by `external_source=ticktick` and `external_id` = the task id, checking the id and the marker) and then completes the task in TickTick, if the task is in the list scope. By default the scope is the TickTick list named `Personal` only (see the lists switch below). It never deletes a task.
- Left open: a failed create, a failed or mismatched read-back, a Plane item that is hidden (409 on create or archived), a `--dry-run`, a `--probe`, `check`, a partial fetch, and a run whose Inbox could not be read (`phase-skipped:<reason>` is logged). A budget stop ends the phase.
- Kept open on purpose (four reasons only, within scope): a repeat rule (`repeatFlag`), any reminder (`reminders`), a due date (`dueDate`), a tag or list the board has no label for. Plane still gets them. A task outside the list scope is kept open as `kept_open:list-not-in-scope`, with no TickTick call; Plane still gets it. Every other open task in scope is completed, including one with only a start date and a parent with open subtasks.
- The Plane item gets the plain label `ticktick-filed` before the TickTick call, and the engine leaves a filed item alone when its task leaves the open list. Without it the engine would set the item Done. A completion that fails (403, 5xx, a timeout) takes the label off again, so a task the owner later completes by hand still closes its Plane item; ids are checked before anything is labelled. A 401 or 403 means the token cannot write: the phase stops for that run and the other tasks log `complete_failed:ticktick-write-denied` with no Plane read, no label and no call. If the label PATCH back fails, the next run finds the label already on the item, retries the completion and takes the label off again on a second failure. A filed task the owner reopens and gives a due date, reminder or repeat, or one that is now outside the list scope, is kept open and loses `ticktick-filed` on that run (only when the label is there: one fresh read of the item's labels, so this run's own list and tag label changes are not undone, then one PATCH), so completing it by hand later still closes its item.
- A task the owner reopens in TickTick after it was completed is completed again on the next run (its item is filed and has no keep reason). Give it a due date, reminder or repeat to keep it open.
- Each completion and skip writes one line to the run log: `{ts, run_id, command: "ticktick-complete", ticktick_id, plane_key, result}` with `result` = `completed`, `kept_open:repeat|reminder|due-date|label-not-on-board|list-not-in-scope`, `complete_failed:<error>` or `phase-skipped:<reason>`. The run line counts `ticktick_completed`, `ticktick_kept_open`, `ticktick_complete_failed` and `ticktick_phase_skipped`. `ticktick_kept_open` counts both kinds of keep, so it includes the `list-not-in-scope` keeps: each open task outside the scope writes one `kept_open:list-not-in-scope` line on every 15-minute run. A `complete_failed` never fails the Plane sync; the task stays open and the next run retries it. The tasks already in Plane and still open in TickTick (the backlog) go through the same checked path on the first run, so that run's `ticktick_completed` is the backlog count.
- Way back: `PLANE_SYNC_TICKTICK_COMPLETE=0` in the environment turns the whole phase off with nothing else changed (the `ticktick-filed` label stays only on items whose task was really completed, which the engine then leaves Open in Plane on purpose). On the timer, run `systemctl --user set-environment PLANE_SYNC_TICKTICK_COMPLETE=0` (checked 2026-12-08: a `systemd-run --user` service then sees the variable; undo with `systemctl --user unset-environment PLANE_SYNC_TICKTICK_COMPLETE`, which also ends at logout/reboot) or put `Environment=PLANE_SYNC_TICKTICK_COMPLETE=0` in a `systemctl --user edit plane-sync.service` drop-in. There is no chezmoi data key for it yet. `PLANE_SYNC_TICKTICK_COMPLETE_LISTS` sets the lists in scope by exact name: unset means `Personal` only (the other lists may be real to-do lists, and the Inbox is not completed), `*` means every list, `name,name` means those lists, and an empty string means none. A task outside the scope stays open, logs `kept_open:list-not-in-scope`, counts in `ticktick_kept_open`, and gets no TickTick call; its Plane item is still mirrored, and if that item carries `ticktick-filed` the label is taken off (one PATCH, only when the label is there). To widen it on the timer, run `systemctl --user set-environment PLANE_SYNC_TICKTICK_COMPLETE_LISTS='*'` or put the same `Environment=` line in a drop-in.
- Proven live (2026-12-09, code head cc1142d99, the code as shipped: later commits only edit docs; the earlier proofs at b56cde3c and 77dba45b are superseded because 9bd8231a changed the phase). The timer `plane-sync.timer` was stopped for the proof (`systemctl --user stop plane-sync.timer`, service inactive) and started again after (`systemctl --user start plane-sync.timer`, active). Every step ran from the change worktree against the real TickTick list `plane-sync-test` and the real Plane project TT, with `PLANE_SYNC_LIB=<worktree>/dot_local/share/plane-sync PLANE_SYNC_TICKTICK_COMPLETE_LISTS=plane-sync-test [PLANE_SYNC_TICKTICK_COMPLETE=0] plane-sync all --sources ticktick`. One new task `6b19c73a8f08159860037830` ("plane-sync proof at cc1142d9") was created in that list through the TickTick API; no list or task was deleted.
  - A, switch off (`PLANE_SYNC_TICKTICK_COMPLETE=0`, 2026-12-09T21:25:18Z): exit 0, `ticktick: ok created=1 unchanged=16`, `check: ok`. The task did not move: `GET /open/v1/project/6b19befc8f08159860018c2a/task/6b19c73a8f08159860037830` answered `status` 0, `completedTime` null. The one run-log line, in full, no `ticktick-complete` line: `{"ts":"2026-12-09T21:25:18Z","run_id":"da596f211b1b","command":"all","scheduled":false,"dry_run":false,"probe":false,"deadline_s":780,"counts":{"created":1,"updated":0,"unchanged":16,"reopened":0,"closed":0,"cancelled":0,"rekeyed":0,"vanished":0,"unvanished":0,"out_of_scope":0,"plane_hidden":0,"lookups":0,"warnings":0},"drift":{"missing_open":0,"stale":0,"plane_done_upstream_open":0,"plane_hidden":0,"vanished_open":0,"out_of_scope_open":0,"pending_sync":0,"ignored_new":0,"changed_during_run":0},"parts":{"ticktick":{"outcome":"ok","error_class":null,"consecutive_failures":0,"counts":{"created":1,"updated":0,"unchanged":16,"reopened":0,"closed":0,"cancelled":0,"rekeyed":0,"vanished":0,"unvanished":0,"out_of_scope":0,"plane_hidden":0,"lookups":0,"warnings":0},"skipped":[]},"check":{"outcome":"ok","error_class":null,"counts":{},"drift":{"missing_open":0,"stale":0,"plane_done_upstream_open":0,"plane_hidden":0,"vanished_open":0,"out_of_scope_open":0,"pending_sync":0,"ignored_new":0,"changed_during_run":0},"consecutive_failures":0}},"consecutive_failures":0,"outcome":"ok","duration_ms":9143,"error_class":null}`
  - B, switch on (2026-12-09T21:25:28Z): exit 0, `ticktick: ok ticktick_completed=1 ticktick_kept_open=1 unchanged=17`, `check: ok`. Log lines in full: `{"ts":"2026-12-09T21:25:31Z","run_id":"23e46ad94d3d","command":"ticktick-complete","ticktick_id":"6b19bf248f08c402113e1441","plane_key":"TT-25","result":"kept_open:due-date"}` and `{"ts":"2026-12-09T21:25:32Z","run_id":"23e46ad94d3d","command":"ticktick-complete","ticktick_id":"6b19c73a8f08159860037830","plane_key":"TT-28","result":"completed"}` (the dated task from an earlier run) and the run line `{"ts":"2026-12-09T21:25:28Z","run_id":"23e46ad94d3d","command":"all","scheduled":false,"dry_run":false,"probe":false,"deadline_s":780,"counts":{"created":0,"updated":0,"unchanged":17,"reopened":0,"closed":0,"cancelled":0,"rekeyed":0,"vanished":0,"unvanished":0,"out_of_scope":0,"plane_hidden":0,"lookups":0,"warnings":0,"ticktick_completed":1,"ticktick_kept_open":1,"ticktick_complete_failed":0,"ticktick_phase_skipped":0},"drift":{"missing_open":0,"stale":0,"plane_done_upstream_open":0,"plane_hidden":0,"vanished_open":0,"out_of_scope_open":0,"pending_sync":0,"ignored_new":0,"changed_during_run":0},"parts":{"ticktick":{"outcome":"ok","error_class":null,"consecutive_failures":0,"counts":{"created":0,"updated":0,"unchanged":17,"reopened":0,"closed":0,"cancelled":0,"rekeyed":0,"vanished":0,"unvanished":0,"out_of_scope":0,"plane_hidden":0,"lookups":0,"warnings":0,"ticktick_completed":1,"ticktick_kept_open":1,"ticktick_complete_failed":0,"ticktick_phase_skipped":0},"skipped":[]},"check":{"outcome":"ok","error_class":null,"counts":{},"drift":{"missing_open":0,"stale":0,"plane_done_upstream_open":0,"plane_hidden":0,"vanished_open":0,"out_of_scope_open":0,"pending_sync":0,"ignored_new":0,"changed_during_run":0},"consecutive_failures":0}},"consecutive_failures":0,"outcome":"ok","duration_ms":8231,"error_class":null}`. The Plane item read back through the client (`find_by_external` ticktick + the task id): TT-28, `external_source` `ticktick`, `external_id` the task id, `archived_at` null, state Backlog, labels `list:plane-sync-test`, `ticktick-filed`, `src:ticktick`, marker `ea000147b8fecafe` in the description. `GET` of the task: `status` 2, `completedTime` 2026-12-09T21:25:32.757+0000.
  - C, again (2026-12-09T21:25:36Z, same command as B): exit 0, `ticktick: ok ticktick_kept_open=1 unchanged=16`, `check: ok`; no new `completed` line (`{"ts":"2026-12-09T21:25:40Z","run_id":"f2b218919d25","command":"ticktick-complete","ticktick_id":"6b19bf248f08c402113e1441","plane_key":"TT-25","result":"kept_open:due-date"}`); TT-28 stays Backlog in Plane.
  - The timer's own run at 2026-12-09T21:15:46Z (deployed code, before this proof) closed one TickTick item in Plane (`closed=1`): the old deployed code sets a completed task's item Done. It was not part of the proof.
  - Fixture-only, not run live: a failed create, a failed or mismatched read-back, a 401/403 stop, a failed completion call and its label rollback, the unfile of a reopened kept-open task (with and without a tag change), and the full all-lists backlog sync (it waits on the owner's choice of lists). The old deployed code may set TT-28 Done in Plane after this proof and before merge; that is expected.
- Profile: personal only. plane-sync is a personal-host (omarchy timer) job, and the `axon-work-computer` profile has no plane-sync ([profiles.md](profiles.md)), so completion is off there by construction.

## Read only upstream

Grant #30 item 1, plus one TickTick write the owner asked for on 2026-12-09 (see "Completing TickTick tasks"). The program can read GitHub (`gh api`, REST GET paths and GraphQL `query` documents) and TickTick (HTTP GET), and it writes to Plane (POST and PATCH). The one write upstream is `POST /open/v1/project/{projectId}/task/{taskId}/complete` on TickTick, a bodyless call that cannot delete or edit a task. `tests/plane-sync/test_read_only.py` pins this twice: a static parse of every source file (the only two places that start a process, the only three that make an HTTP request, the one TickTick `POST` is bodyless and ends in `/complete`, no `DELETE`, `PUT` or `PATCH` to TickTick, the exact `gh` argument shapes, no `mutation` or write verb outside the guard's own text) and a runtime run against fakes that records every call. A new call site fails that test. That is a design change for the owner, not a test to loosen.

## Check

`plane-sync check` reads upstream and Plane and writes nothing, takes no lock, and prints what it covered and what it did not (`skipped: ticktick:not-configured`). Drift classes (counts in `drift`):

| Class | Meaning | Fails check |
|---|---|---|
| `missing_open` | open upstream, no mirror (and none archived: a standalone check looks the key up) | yes |
| `stale` | a mirror whose hash moved, or a transfer not yet re-keyed | yes |
| `plane_done_upstream_open` | the owner closed it in Plane | no |
| `plane_hidden` | the owner archived or deleted it; Plane hides it | no |
| `vanished_open` | open mirror whose upstream is 404 | no |
| `out_of_scope_open` | open mirror whose repo is archived or out of scope | no |
| `pending_sync` | the last sync stopped on its budget, so a missing item is not drift yet | no, exit 3 |
| `ignored_new`, `changed_during_run` | created or changed after the sync began | no |

An incomplete fetch is exit 3 (`partial-fetch`), never a clean 0. In `all`, the sync passes its in-memory `hidden_keys` and `seen` hashes to the check, so what the sync just did is not reported as drift.

## Run log

One JSON line per run (plus, for a TickTick sync, one `ticktick-complete` line per task) goes to `~/.local/state/agent-ops/plane-sync.jsonl` (`PLANE_SYNC_LOG` moves it). Fields: `ts`, `run_id`, `command`, `scheduled`, `dry_run`, `probe`, `outcome`, `duration_ms`, `deadline_s`, `counts{}`, `drift{}`, `consecutive_failures`, `error_class`, `labels_left_out` (when Plane refused a label), and for `all` a `parts{name: {outcome, error_class, consecutive_failures, counts}}`. Counts, ids, error classes and refused label names only: never a title, a body, a token or an email.

Outcomes: `ok`, `budget-stop` (progress made, exit 0, no streak change), `partial-fetch`, `failed`, `skipped-disabled`, `skipped-locked`, `skipped-unconfigured`, `skipped-budget`, `refused`, `pending-sync` (check). A budget stop with no progress is `failed` (`no-progress`, or `rate-limited`), never `budget-stop`. Failure streaks are per part, counted from the log tail, reset by an `ok`.

Prove the log is written the way the monitors expect with `log-probe --expect` (see `tests/log-probe`); `tests/plane-sync/test_log_probe.py` does it for `check`, `github --dry-run`, a refused call and `all --scheduled`.

## The schedule and its approval

The timer (`plane-sync.timer`, every 15 minutes, `Persistent=true`) starts `plane-sync.service`, which runs `plane-sync all --scheduled --sources <planeSync.sources>`. `TimeoutStartSec=840`; `PATH` puts the gh wrapper and the op shim first. Chezmoi data: `planeSync.enabled` (default true on personal Linux only; true anywhere else fails the render) and `planeSync.sources` (default `github,ticktick`; a retired `knowledge` in an old local value is tolerated and dropped; the list is written into the unit and into the header of `run_onchange_after_94_plane_sync_systemd.sh.tmpl`, so a change reruns the loader). Both are in [profiles](./profiles.md).

`--scheduled` reads `~/.config/agent-harness/schedule-approvals.yaml`, entry `plane-sync` (`enabled`, `hosts`, `approved_by`, `approved_at`; same reading as `scheduleApproval` in `dot_t3/workflows/stewards.ts`, checked by one shared case table, `tests/support/schedule_approval_cases.json`). Disabled, another host, or an entry with no `approved_by` or no YYYY-MM-DD `approved_at` is a logged `skipped-disabled` (with `skip_reason`) and exit 0. A missing or unreadable file, or one with no entry, fails closed with `approvals-unreadable`. To pause the sync without touching the timer: set `enabled: false` on that entry. To remove it entirely: `planeSync.enabled: false` and apply.

The row is in the source (`dot_config/private_agent-harness/schedule-approvals.yaml`) with `approved_at` set to the day it was written. The approval itself is the owner's go-ahead ("Scheduled work" in `canonical/instructions/profile-personal.md`: every approved recurring schedule has a row in `~/.config/agent-harness/schedule-approvals.yaml`). Set `approved_at` in the yaml to the day Michael said yes. Until he has, do not apply this change on omarchy.

## Failures: how you find out

A failed run exits 1, so the unit goes to `failed` state (`systemctl --user --failed`, `journalctl --user -u plane-sync`). No steward reads that failed unit. Nothing in this program pings you. Drift or three failures in a row is therefore something you read, not something you are told.

## Owner steps (not done by the build)

1. Create the Plane projects `GH` and `TT` (the program never creates a project). Until then `plane-sync github` stops with `project-missing`, zero writes.
2. TickTick sign-in is Google only, so there is no password login. Use the TickTick Open API:
   1. Register an app at `developer.ticktick.com` (a client id and secret; redirect URL `http://localhost`).
   2. Authorise it for the scopes `tasks:read` and `tasks:write` (completing a task needs the write scope) and run the OAuth code exchange once to get an access token.
   3. Store the access token in 1Password: item `developer/TickTick`, concealed field `access_token`. If `/project/inbox/data` is unreachable, set `PLANE_SYNC_TICKTICK_INBOX` to the inbox project ID in the sync environment.
   4. Run `plane-sync ticktick --probe` and read what it prints. The API facts in `plane_sync_ticktick.py` come from secondary sources; the probe is the authority.
   5. The token's lifetime and a refresh grant are not documented in what was read. A `401` bypasses the 12-hour op cache once and retries once; a second `401` is `ticktick-auth`, and you re-issue the token.
   Until the field exists the source is `skipped-unconfigured` (exit 0, named in the log) when the 1Password helper answers exit 66 on the first read (the item or field does not exist) or `PLANE_SYNC_TICKTICK_TOKEN` is set to empty. Any other exit code (75 outage or timeout, 77 credential refused, 69 missing service-account token, 1 an empty answer, or a missing or hung helper) and any failure of the re-read after a `401` is `failed`, exit 1, never a skip: a first read during a 1Password outage fails closed. To stop the timer touching TickTick at all, leave it out of `planeSync.sources`.
3. Approve the schedule: say yes to the `plane-sync` row in `schedule-approvals.yaml` (see "The row is in the source" above).

## What to change course on

- Three failures in a row for one part (`consecutive_failures` 3): look at that part's `error_class`.
- A `budget-stop` on more than half of a day's runs: the budget or the pacing needs raising; or the first sync is still going (it is expected for a large first import).
- `drift.missing_open` or `drift.stale` above 0 on two scheduled runs in a row: the sync is not keeping up.
- `rate-limited` in two runs of a day: the shared Plane key is busy; lower `PLANE_SYNC_PACE_RPM`.
- Way back, one command: `systemctl --user disable --now plane-sync.timer`, or set `planeSync.enabled: false` and apply.

## Known gaps

- A standalone `plane-sync check` tells an archived mirror from a missing one with a read-only lookup by external id. Probed 2026-12-04 against the live Plane CE (a throwaway item in the AGENT project, archived through the web app, deleted afterwards): the list (`issues/`) omits the archived item, `GET issues/<id>/` answers `404`, but `GET issues/?external_source=<s>&external_id=<id>` answers the single item with `archived_at` set (`200`), and `404` for a key that does not exist. For every `create` act (open upstream, no mirror in the list) the check makes that one GET (`Plane.find_by_external`, through `Plane.request`, so pacing, the budget and the read-only pin hold) and reports an archived hit as `plane_hidden`, not `missing_open`. At most 50 lookups a check (`MAX_ARCHIVE_LOOKUPS`); the rest stay `missing_open`, and so does a key whose lookup failed. Inside `all` the sync's own `409` on the create tells them apart and the check is told, so it makes no lookups. Not probed: a mirror Plane deleted but whose key it still blocks; the lookup may answer `404`, which reads as `missing_open`. Still no archived list: `archived-issues/` and the Plane MCP's `workitem list_archived` answer `404`, `?archived=true`, `?archived_at__isnull=false` and `?is_archived=true` are ignored, and a `pql` filter is refused on this edition. The check never writes. Re-probe after a Plane upgrade.
- When Plane hides an archived mirror, the create for its key is refused by Plane each run (a rejected `POST`, no change). It costs one request.
- A Done item whose issue is transferred between two in-scope repos while still open upstream appears as a new key and gets a new open mirror (one lookup per Done item per run would cost too much).
- `plane-sync ticktick --probe` ran against the live TickTick Open API on 2026-12-04 (22:03Z): `project` and `project/{id}/data` answered, the Inbox was reachable, 2 projects and 9 undone tasks were read, statuses `[0]`, timestamp fields `createdTime` and `modifiedTime`. That matches the fixtures, so none were changed. The probe sees only undone tasks, so a completed task (status 2), a cancelled one (-1) and `completedTime` are still fixture-tested only. A second probe on 2026-12-08 (head a17d95cf, read only, `task_fields` lists each field name with how many of the 15 open tasks carry it, never a value) confirmed the three kept-open fields against live data: `repeatFlag` (3 tasks), `reminders` (2) and `dueDate` (3) are real field names. `startDate` (3) is present too and is deliberately not a kept-open reason. The completion itself was proven live on 2026-12-09 once the token carried `tasks:write` (see "Proven live" under "Completing TickTick tasks"; re-proven at code head cc1142d99).
- An item already labelled `upstream-vanished` costs no TickTick lookups on later runs; `check` still reports it as `vanished_open`. It is unlabelled only when the task is back in the open listing, so a vanished task that is later found completed is not closed by the sync.
