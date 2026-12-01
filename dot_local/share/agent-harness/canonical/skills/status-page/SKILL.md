---
name: status-page
description: Use to run, repair or change the owner's status page. The page is a composition of views (the ledger's asks and owner lines, the host's load, more to come). A no-model feed script reads the views and writes the page's lines into the page service's shared storage; the page reads them and keeps one shared "seen" mark per line. Covers the views, the feed's contract, the storage keys, how the page is published and updated, the measures, and the way back. Not for a one-off page for the owner (use the page tool).
---

# Status page

The owner's status page shows what needs him and what changed. It is a composition of views: each view reads one part of the system and gives back a snapshot of lines, and the page is their sum. The ledger view gives every open ask (a "needs you" block) and the owner lines agents report through the ledger. He ticks a line when he has seen it; it moves to the archive, on every device. If its source changes, it comes back flagged "Changed since you saw it".

Three parts:

- **The views**, listed in `views.json` (next to this file). Each entry is `{id, title, argv, back}`; `argv` is the program and its arguments (no shell; a leading `$COORDINATOR_STATE_DIR` or `$AGENT_KIT` is filled in from the environment, or its default). `back` is the one command that switches the view off. An entry marked `pending` has no command yet and is skipped (the feed's log says so; the page does not). An entry marked `builtin` is read by the feed itself and is not a kit view: today only `host`, below.
- **The feed**, `scripts/feed.py` and `scripts/views.py`. No model, no prompt, no standard input. Each run reads the views, adds the GitHub re-read, and writes the shared keys `lines` and `views`.
- **The page**, `page/status.html`. It reads `lines`, `views` and the marks every 30 seconds and when the tab is shown again, and writes a mark when he ticks a line. Its look is the approved mock-up; do not change it without his word.

## The views

A view's answer is a snapshot `{view, title, read_at, ok, error?, lines}`; a line is the page's line shape (below) and its `key` starts with `<view id>:`. The ledger's is `ledger view --json` (the coordinator's own command, through the same ledger entry the `ledger` command uses); its lines are `ledger:ask:<id>`, `ledger:ol:<id>` and `ledger:ws:<id>`. The feed holds no copy of the ledger's rules: which ask is a need, which one waits because its work is paused, which lead shows as running, and what an owner line says are the ledger view's, and its tests cover them. The ledger view orders its lines asks oldest first, then running leads by workstream name, then owner lines newest first. The feed keeps the order each view gives its lines, and shows the views in the order of `views.json`. The workflows view is the agent kit's own `workflows view --json` (installed with the kit, v0.93.0 or later); its lines are `workflows:<run id>`, one for each run the kit knows, so a `change` run shows on the page. Where the command is missing or fails, the page shows the one red line `view:workflows`; `feed.py --off workflows` stops reading it.

Each run reads every view at once, 8 seconds each, through the agent kit's `views` command (`--source command:ID:PROGRAM ARG ... --timeout-ms 8000`). Its path is `programs.views` in the settings, else `$AGENT_KIT/bin/views`. When that command is missing, fails as a whole or prints something that is not JSON, the feed runs each view's own command itself, one thread each, and gathers the same answers: a missing `views` command never blanks the page (the log's `route` says `composer` or `direct`). One view never holds up or changes another.

A view is shown as current only when its snapshot has `ok: true`, a read time within the last 3 minutes (a read time more than a minute ahead of this host's clock is a bad clock, and is refused too; a missing or non-time `read_at` is a bad answer) and lines of its own shape (a known kind, a title, a key that starts with the view's id). Anything else is **one red line**, `view:<id>`, "The <id> view cannot be read: <why>", in place of that view's lines. Nothing from an earlier read is kept: a view that cannot be read never shows its last good lines as current. The same goes for the ledger: if the ledger cannot be read the page shows that one red line and no asks.

`host` is built in: it reads `/proc/loadavg` and counts the processes, and asks the cluster about the agent host's own pod, using the pod's own service-account token (read only; no new credential and no `kubectl`). It gives at most four red `need` lines, and otherwise none:
- `host:load`, "The agent host is overloaded: load <x> on <n> CPUs, <p> processes", when the one-minute load is above 8 times the CPU count or there are more than 5000 processes.
- `host:pod`, "The agent host pod is not ready: <containers> not ready" (or the phase), when the cluster says the pod is not Running and Ready.
- `host:restarts`, "The agent host restarted <container> (restart <n> in all)", when a container's restart count rose since the last run and the rise is less than an hour old; or "The agent host pod was evicted and replaced" when another pod of the same app ended (`Failed`) less than an hour ago. The cluster keeps an evicted pod's record, so the line's detail carries the cluster's own reason (for example "Evicted. Usage of EmptyDir volume "tmp" exceeds the limit "16Gi".") and how each container last stopped. The counts the last run saw are kept in `host-restarts.json` in the state folder. The first sight of a pod, or of a replaced pod, only sets the baseline for the counts.
- `host:restarts`, "The Coordinator daemon restarted at <HH:MM>Z", when the start of the daemon's own process changed since the last run, for one hour from the run that saw it. This needs no cluster credential, so it is the restart signal on the daemon's own runs: the daemon's container (coordinatord) is given no service-account token on purpose. The feed reads the pid in `coordinatord.pid` in the coordinator's state folder, takes the process only when its command line names `coordinatord/main.ts`, and adds its start time in clock ticks to the boot time in `/proc/stat`. A start within 10 seconds of the kept one is the same process. The start is kept in `host-restarts.json` under `daemon`; the first sight only sets the baseline. A process that cannot see the daemon (the t3 container, whose process list does not hold it) shows nothing and keeps the memory as it was.
- `host:tmp`, "The agent host's /tmp is filling up: <x> GiB of its 16 GiB limit", when `/tmp` uses more than 8 GiB. `/tmp` is a pod volume with a 16 GiB limit, and going over it evicts the pod and ends every session. The file system's own numbers (`statvfs`, `df`) are the node's, not the volume's, so the tree is walked (blocks used, one file system, no links); the walk stops as soon as it is over 8 GiB and after 4 seconds, and the log says (`tmp_whole`) when it stopped early under the limit.

If the cluster cannot be asked (this process lacks a cluster address, a token or HOSTNAME, or the cluster does not answer), there are no pod lines and the log's `host.pod_error` says which part is missing; the daemon's own runs always lack the token, so the page does not show "pod not ready" from them; the load line is not affected. The numbers (load, CPUs, processes, the pod's phase, readiness and restart counts) are in the log every run. It is not a kit view and has no command.

Settings (`~/.config/status-page/settings.json`, or the file `STATUS_PAGE_SETTINGS` names; never committed) may hold `"views": {"<view id>": "<page id>"}` (the view's own read-only page; its address is `<base>/a/<page id>`) and `"programs": {"views": "<path>", "<view id>": [argv ...]}` to replace a path or a command.

Way back for one view: `feed.py --off <view id>` (the `back` of its entry); `--on` brings it back. The state is `views-off.json` in the state folder. Switching a view off drops its lines and its entry on the next run.

## The feed's contract

Run it as `python3 -I ~/.local/share/agent-harness/canonical/skills/status-page/scripts/feed.py --once`.

| | |
|---|---|
| Environment | `COORDINATOR_STATE_DIR` (default `~/.local/share/coordinator`); `AGENT_KIT` (default `~/.local/share/agent-kit`); `STATUS_PAGE_BASE` and `STATUS_PAGE_ID` override `~/.config/status-page/settings.json` (`{"base": …, "page": …}`; never committed) |
| Exit 0 | ran (also when nothing changed, and also when a view could not be read: that is a red line on the page) |
| Exit 1 | failed: `views.json` could not be read, or storage could not be written. The old `lines` stays as it was |
| Exit 2 | refused: the page address or page id setting is missing |
| Exit 3 | skipped: another run holds the lock (an OS file lock; it frees itself when a run dies). Nothing is written |
| Timeout | give it 60 seconds. A run takes a few seconds: the views take at most 8 seconds in all (18 with a hung composer), then the GitHub reads; the worst case, 20 GitHub reads, about 40 |
| Guarantees | no standard input, no prompts (`GH_PROMPT_DISABLED`), no model |

Each run:

1. Reads `views.json`, drops the entries marked `pending` or switched off, and reads the rest as above.
2. Builds `lines` from the views' lines, each view's in its own order, the views in the order of `views.json`, a failed view as its one red line.
3. Re-reads every GitHub reference a line asks for. A line asks by linking to the pull request, issue or release with the label `Open pull request N`, `Open issue N` or `Open release TAG` (a link with any other label, such as an ask's evidence, is only a link and is never read). The feed reads these at most every 5 minutes, never again for a finished pull request or issue, at most 20 `gh` calls a run and 30 seconds in all. A `done` line the last read had not seen forces a fresh read first. The re-read state is kept in `gh-reads.json` in the state folder. The line gets the tag "Seen at the source" and a source note with the state; its `rev` is the view's `rev` folded with the state, so a line the owner ticked comes back once if the state changes; `check: failed` when a `done` line's reference says otherwise.
4. Writes `lines` on every run, so the page's "as at" time is the feed's last run, and the key `views`.
5. Writes the same two keys to the page of each view named under `views` in the settings, holding only that view's lines and entry. A failed write to one of those pages is logged and changes nothing else. Those pages are read-only: the feed writes no marks and no actions to them.
6. Moves the page's action records (`a:` keys, below) into its log and deletes them, at most 50 a run.

Source tags: **Seen at the source** (a line its view read from the component's own store, or a reference the feed re-read), **Reported only** (a line with no reference that can be re-read) and **Check failed** (a `done` line whose reference says otherwise: a pull request not merged, an issue not closed, a tag missing, an ask not answered, a decision voided; or a red view line). A GitHub reference that cannot be read keeps its last known state, and the line says so; one never read shows "Reported only" with the view's own revision.

## Storage keys

Every call is on the shared storage (`shared: true`, in the page `window.storage.…(…, true)`). A call without it reads another key space, and the page would show nothing.

- `lines` (written by the feed only): `{"v":1,"as_at":"<UTC ISO>","rev":"<digest of the lines>","lines":[…]}`. A line is `{key, kind, ws, time, title, detail, tag, source, rev, link_label?, link_url?, check?}`. `key` is `<view id>:<id>` (`ledger:ask:<id>`, `ledger:ol:<id>`, `ledger:ws:<id>`, `host:load`, `host:pod`, `host:restarts`, `host:tmp`, `view:<id>` for a view that cannot be read). `kind` is `need`, `corrected`, `know`, `decided`, `done`, `running` or `waiting`. `tag` is `seen` or `reported`. `check` is `failed` when a check failed. The `rev` is the view's own; it changes when what the line shows changes, and for a line that names a pull request, issue or release the feed folds in the state it read, so a line the owner ticked comes back flagged when that state changes. A GitHub reference keeps its last known state, so a brief GitHub failure does not flip the `rev`.
- `views` (written by the feed only): `{"v":1,"as_at":"<UTC ISO>","views":[{"id","title","read_at","ok","error"?,"lines":<count>,"address":<url or null>,"back":"<command>"}]}`, one entry for each view the feed read this run, in the order of `views.json`. `read_at` is the view's own read time; the page shows a view older than 3 minutes, or with `ok: false`, as stale or unreadable, never as current. A view's own page holds this key with only its entry, and `lines` with only its lines.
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

One JSON line per run in `${XDG_STATE_HOME:-~/.local/state}/status-page/log.jsonl`: outcome, seconds, lines, lines by kind and tag, `check_failed`, marks, page actions moved, bytes, `route` (`composer` or `direct`) and, on the direct route, `composer_error` (why the kit's command was not used), each view's `ok` and line count (and its `error` when it is not ok), the views skipped as pending or switched off, the view pages that could not be written, the host's load, CPUs and processes, the pod's phase, readiness, restart counts and any ended pods (or why they could not be read), the daemon's start (`host.daemon_started`, or null when this process cannot see the daemon), and `/tmp`'s use in bytes (`tmp_bytes`) and whether the count is whole (`tmp_whole`), `gh` calls, unreadable sources. The page's own actions are lines in the same log with `script` `page`. `feed.py --report` prints the three numbers that change course and exits 1 when one is over:

- more than 1 line in 20 tagged "Check failed";
- a run over 20 seconds;
- more than 60 `gh` calls in an hour.

The way back for one view is its `back` command (`feed.py --off <view id>`). The way back for the whole feed is one command: `coordinator config set status_feed_tick off` stops the coordinator daemon's runs (no restart). `feed.py --stop` ends only a `--loop` process started by hand; it refuses when there is none. The page then keeps its last lines and its "as at" time ages (it shows "N min ago" after 3 minutes). To remove the skill, revert the pull request that added it.

Named choices, not rules: the 8-second time for each view, the 3-minute age after which a view is stale, the 8-times-CPUs and 5000-processes limits of the host view, the one hour a restart or an eviction stays on the page, the 8 GiB at which `/tmp` shows and the 4 seconds its walk may take, the 5-minute GitHub clock, the 20-call cap, the 30-second read budget. (The 120-minute freshness of a lead's state report and the 14-day window for owner lines are the ledger view's.)

This needs the ledger (its `view` command) and the page service; the work profile has neither. Apply it only where the deployed coordinator has `ledger view`: without it the page shows one red line, "The ledger view cannot be read", and no asks.
