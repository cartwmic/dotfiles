---
name: status-page
description: Use to run, repair or change the owner's status page. A no-model feed script writes the page's lines (every open ask, plus the owner lines agents report through the ledger) into the page service's shared storage; the page reads them and keeps one shared "seen" mark per line. Covers the feed's contract, the storage keys, how the page is published and updated, the measures, and the way back. Not for a one-off page for the owner (use the page tool).
---

# Status page

The owner's status page shows what needs him and what changed. Every open ask is a "needs you" block. Every other line is an owner line: one sentence an agent wrote through the ledger's owner-lines command. He ticks a line when he has seen it; it moves to the archive, on every device. If its source changes, it comes back flagged "Changed since you saw it".

Two parts:

- **The feed**, `scripts/feed.py`. No model, no prompt, no standard input. Each run writes the one shared key `lines`.
- **The page**, `page/status.html`. It reads `lines` and the marks every 30 seconds and when the tab is shown again, and writes a mark when he ticks a line. Its look is the approved mock-up; do not change it without his word.

## The feed's contract

Run it as `python3 -I ~/.local/share/agent-harness/canonical/skills/status-page/scripts/feed.py --once`.

| | |
|---|---|
| Environment | `COORDINATOR_STATE_DIR` (default `~/.local/share/coordinator`); `STATUS_PAGE_BASE` and `STATUS_PAGE_ID` override `~/.config/status-page/settings.json` (`{"base": …, "page": …}`; never committed) |
| Exit 0 | ran (also when nothing changed) |
| Exit 1 | failed: the open asks could not be read, or storage could not be written. The old `lines` stays as it was |
| Exit 2 | refused: the page address or page id setting is missing |
| Exit 3 | skipped: another run holds the lock (an OS file lock; it frees itself when a run dies). Nothing is written |
| Timeout | give it 60 seconds. A run takes a few seconds; the worst case, 20 GitHub reads, about 40 |
| Guarantees | no standard input, no prompts (`GH_PROMPT_DISABLED`), no model |

Each run:

1. Reads the open asks (`ledger list asks --json --state open`). Each one is a "needs you" line: the question is the sentence, the evidence address is the link. It leaves when the ask is no longer open. An ask whose workstream is not active, or is hidden (`status` other than `active`, or `hidden_at` set in `ledger list workstreams --json`), is a `waiting` line instead, with a source note that its work is paused; it is not counted in "N need you". It goes back to a "needs you" line by itself when the workstream is active again. An ask with no workstream, a workstream the ledger does not list, or a list that cannot be read stays a "needs you" line.
2. Reads the owner lines of the last 14 days (`ledger list owner-lines --json --since …`). If that command is not there yet, it uses the asks alone and logs `owner lines not available`.
3. Reads the workstream list (`ledger list workstreams --json`) once. An active, visible workstream with a lead thread (`pane` or `conversation`), a state report and a report (the workstream's `last_seen`) newer than 120 minutes, and with no `running` or `waiting` owner line of its own written since that report, becomes a `running` line (key `ws:<workstream id>`, "Reported only", "the lead's last state report in the ledger, not checked live"). This is how a lead shows on the page with no hand write; it leaves when the report ages out, the workstream is parked or hidden, or the lead writes its own owner line. A workstream with no lead thread, or a lead that never reports state, shows nothing.
4. Re-reads every `ask` and `decision` reference from the ledger each run, with at most two list calls however many lines there are (`ledger list asks --json` for all states when a referenced ask is not open, and `ledger list decisions --json`). It reads `pr`, `issue` and `tag` references from GitHub at most every 5 minutes, never again for a finished pull request or issue, at most 20 `gh` calls a run and 30 seconds in all. The re-read state is kept in `gh-reads.json` in the state folder.
5. Writes `lines` on every run, so the page's "as at" time is the feed's last run.
6. Moves the page's action records (`a:` keys, below) into its log and deletes them, at most 50 a run.

A reference is `{"type": …, "value": …}`. The value is `OWNER/REPO#N` for `pr` and `issue`, `OWNER/REPO@TAG` for `tag`, and the bare number as a string for `ask` and `decision`. Any other form (a pull request URL, say) is not read: the line shows "Reported only", with no link and no check.

Source tags: **Seen at the source** (an ask, or a reference that was re-read), **Reported only** (an owner line with no reference that can be re-read) and **Check failed** (a `done` line whose reference says otherwise: a pull request not merged (a `done` line written after the last try always gets a fresh read first), an issue not closed, a tag missing, an ask not answered, a decision voided). A GitHub reference that cannot be read keeps its last known state, and the line says so. An ask or decision reference that cannot be read, or is not in the ledger's list, shows as "Reported only" for that run.

Order: asks oldest first; then lead lines by workstream name; then owner lines newest first, grouped by kind on the page. `fyi` shows as "You should know".

## Storage keys

Every call is on the shared storage (`shared: true`, in the page `window.storage.…(…, true)`). A call without it reads another key space, and the page would show nothing.

- `lines` (written by the feed only): `{"v":1,"as_at":"<UTC ISO>","rev":"<digest of the lines>","lines":[…]}`. A line is `{key, kind, ws, time, title, detail, tag, source, rev, link_label?, link_url?, check?}`. `key` is `ask:<id>`, `ol:<id>` or `ws:<id>`. `kind` is `need`, `corrected`, `know`, `decided`, `done`, `running` or `waiting`. `tag` is `seen` or `reported`. `check` is `failed` when a check failed. An ask's `rev` changes when the ask's state, question, revision time or update time changes. An owner line's `rev` changes when its reference's state changes; owner lines are not edited once written, so their text is not in it. A GitHub reference keeps its last known state, so a brief GitHub failure does not flip the `rev`.
- `m:<line key>` (written by the page only): `{"r":"<rev the owner saw>","n":<ms>}`. One key per line, so two devices never overwrite one another's marks. A line is archived while its mark's `r` equals the line's `rev`, and comes back flagged when they differ. Bring back deletes the key.
- `a:<ms>-<id>` (written by the page, read and deleted by the feed): `{"a":"seen|bring_back|undo|save_failed|read_failed|copy|copy_failed","n":<count>,"at":<ms>}`. One record for each tick, bring back, undo, mark that could not be saved, storage read that failed, way back copied (`copy`) and copy that fell back to selecting the text (`copy_failed`). A view page writes none. The feed writes each as one line in its log (`script` `page`, `action` the name above) so the owner's use can be counted from the log. A record the page could not write stays in the page and is sent on a later poll.

## Running it

The coordinator daemon runs `feed.py --once` once a minute. The coordinator setting `status_feed_tick` turns it off (`coordinator config set status_feed_tick off`; no restart). The daemon skips, and logs why, while the script is not installed. There is no early run after a ledger write: the page refreshes once a minute. Each run is one `status-feed run` record in the coordinator's `actions.jsonl`.

Before the daemon runs it, or if the daemon is off, one detached loop runs the feed on the pod:

- Start: `python3 -I ~/.local/share/agent-harness/canonical/skills/status-page/scripts/feed.py --loop` (prints its process id; refuses if one is running).
- Stop: `python3 -I ~/.local/share/agent-harness/canonical/skills/status-page/scripts/feed.py --stop` (ends exactly the process in `loop.pid`, after checking it is the loop).

The loop dies with the pod. Do not run it beside the daemon: the second run exits at once on the lock, but there is no reason to keep both.

## Creating and updating the page

Only `page publish` writes the page (a hook refuses anything else). Once: `page publish page/status.html --title "Status"`, then put the printed page id in `~/.config/status-page/settings.json`. After a change to the page: `page publish page/status.html --artifact <id>`. The tool adds its Sources footer; that is expected. The feed never publishes: it writes storage only, so an update to the page does not touch marks or lines.

## The views section and the view pages

The page opens with a "Views" section (open on a wide window, folded on a phone). It reads the shared key `views`: `{"v":1,"as_at":…,"views":[{"id","title","read_at","ok","error"?,"lines","address","back"}]}`. Each view shows its title, its own page (the address, opens on its own), how old its read is, its line count and its way back (a command, with a Copy button). A view with `ok:false` shows "unreadable: <error>"; one read more than 3 minutes ago, or one with no readable time, shows "stale, older than 3 minutes". With no `views` key the section says "Views: the feed has not written them yet" and the lines show as before. A line whose key starts with `<view id>:` carries a small badge with that view's title.

A view page is the same file published with the view's id in `<meta name="status-view">`. It shows only that view's lines, writes nothing (no ticks, no bring back, no action records) and says so. `scripts/publish-views.py` makes and publishes one per entry of `views.json` (a `pending` entry is skipped): a view with a page id under `"views"` in the settings file is updated, any other gets a new page and its id is written to the settings file (never printed). `publish-views.py --render ID` prints a view's page file. `views.json` arrives with the feed change; until it is in the skill, a run with no `--views` refuses (exit 2). Each run, each view and each render writes a record in the log (`publish`, `publish_view` with the view id, result and exit, `render`); a settings file that is not valid JSON is refused with a logged message.

Marks written before the views existed (`m:ask:12`, `m:ol:3`, `m:ws:5`) still count for the new keys `ledger:ask:12` and so on while the mark's revision is the line's revision, so a line he ticked stays ticked. Once the line's source changes the old mark stops counting and the line is new. A bring back clears both marks.

## Measures and the way back

One JSON line per run in `${XDG_STATE_HOME:-~/.local/state}/status-page/log.jsonl`: outcome, seconds, lines, lines by kind and tag, `check_failed`, owner lines available, marks, page actions moved, asks held back as paused, whether the workstream list was readable, bytes, ledger calls, `gh` calls, unreadable sources. The page's own actions are lines in the same log with `script` `page`. `feed.py --report` prints the three numbers that change course and exits 1 when one is over:

- more than 1 line in 20 tagged "Check failed";
- a run over 20 seconds;
- more than 60 `gh` calls in an hour.

The way back is one command: `coordinator config set status_feed_tick off` stops the coordinator daemon's runs (no restart). `feed.py --stop` ends only a `--loop` process started by hand; it refuses when there is none. The page then keeps its last lines and its "as at" time ages (it shows "N min ago" after 3 minutes). To remove the skill, revert the pull request that added it.

Named choices, not rules: the 120-minute freshness of a lead's state report, the 14-day window for owner lines, the 5-minute GitHub clock, the 20-call cap, the 30-second read budget.

This needs the ledger and the page service; the work profile has neither.
