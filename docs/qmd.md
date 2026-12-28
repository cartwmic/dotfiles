# QMD search

[QMD](https://github.com/tobi/qmd) (MIT, Tobi Lütke) is a local markdown search engine: SQLite FTS5 (BM25), sqlite-vec vectors,
a query-expansion model and a reranker, all run on this Mac through node-llama-cpp. Michael chose it as the one search index
for notes, repo docs, Pi session recaps and Pi sessions (ask #159 = C, 2026-10-26). Claude Code and Codex sessions were added on 2026-11-02, on both profiles like the Pi sessions. Research and measurements: `~/tmp/qmd/PLAN.md` (scratch, not in the repo).

**Keyword-only is the default now (ask #1452, QMD Slim part A, AGENT-141).** The first choice, hybrid (semantic) search as the default query path
(ask #160), is superseded. The scheduled refresh no longer embeds or cleans up ([Embedding switch](#embedding-switch)), a plain `qmd search`
leaves out the three session-transcript collections (`includeByDefault: false`, [Default scope](#default-scope)), and the skill says to run `~/.local/bin/qmd search` only, never `qmd query` or
`qmd vsearch`. The embed code, the models and the vectors stay on disk, untouched, until Michael decides what to do with them (S4); the sections below that
describe embedding, hybrid queries and costs still describe how that code works if the switch is turned on.

## Past requests on personal machines

For an old request start with `~/.local/bin/qmd search "distinctive words" -c requests`.
Read the heading with `qmd get "#docid"` to check who said what. A hit can also match the reply or board state.
Continue with plain search for notes and documents, then select the session collections for other conversations.
The search skill guides this order. Plain searches still exclude private transcripts and requests.

The existing refresh exports one file per eligible Main message in the private `requests` directory.
Like the other personal transcript collections, this may contain sensitive text. It reads direct web and mobile messages and includes the final reply only for a completed run with a single user message.
Board states come from explicit message references in item descriptions and carry the UTC date of lookup.
Quote comments count as the author’s words. The quoted text stays out. The same age limit applies by request date.
A missing or ambiguous reply shows as unavailable.
If the board cannot be reached, the last dated state remains. The export log warns when the local source is unavailable. Other collections still refresh.
Check `qmd-refresh status` and run `qmd-refresh` to refresh manually. Work keeps its existing search.

## What is in the repo

| Step | Source | Lands at |
|---|---|---|
| Install, pinned | `dot_config/mise/conf.d/qmd.toml` | `~/.config/mise/conf.d/qmd.toml`; `mise install` fetches `@tobilu/qmd@2.8.3` (200 MB, no models) |
| Collections | `dot_config/qmd/index.yml.tmpl` | `~/.config/qmd/index.yml` |
| Skill | `dot_local/share/agent-harness/canonical/skills/searching-with-qmd` | skill sync links it into Claude, Codex, Pi, Cursor and agy (below); keyword-only |
| Refresh wrapper | `dot_local/bin/executable_qmd-refresh` | `~/.local/bin/qmd-refresh` |
| Exporter | `dot_local/bin/executable_qmd-export.tmpl` | `~/.local/bin/qmd-export`; writes `~/.local/share/qmd-corpus/{sessions,claude-sessions,codex-sessions,cursor-sessions,antigravity-sessions,recaps}` |
| `qmd` on PATH | `dot_local/bin/executable_qmd` | `~/.local/bin/qmd`, a wrapper around the mise shim that also appends one line per call to the search log ([qmd on PATH](#qmd-on-path), [Search log](#search-log)) |
| Search log stats | `dot_local/bin/executable_qmd-search-stats` | `~/.local/bin/qmd-search-stats` (manual; [Search log](#search-log)) |
| Search check | `dot_local/bin/executable_qmd-search-check`, `tests/qmd/search-check/queries.json` | `~/.local/bin/qmd-search-check` (manual; [Search check](#search-check)); the 25 questions stay in the checkout |
| Work-Mac off switch | `dot_local/private_state/private_agent-ops/create_search-log.off` | `~/.local/state/agent-ops/search-log.off` on `axon-work-computer` only ([Search log](#search-log)) |
| Scheduled refresh (macOS) | `Library/LaunchAgents/local.qmd-refresh.plist.tmpl`, `dot_local/bin/executable_qmd-refresh-scheduled`, `run_onchange_after_71_qmd_refresh_launchd.sh.tmpl`, `.chezmoitemplates/qmd_refresh_minutes` | `~/Library/LaunchAgents/local.qmd-refresh.plist`, `~/.local/bin/qmd-refresh-scheduled` ([Scheduled refresh](#scheduled-refresh)) |
| Claude transcript retention | `dot_claude/modify_settings.json.tmpl` | `cleanupPeriodDays: 365` in `~/.claude/settings.json`, other keys kept ([The session corpus](#the-session-corpus-qmd-export)) |
| Cleanup and embed switches | `dot_config/qmd/refresh.conf.tmpl`, `.chezmoitemplates/qmd_refresh_cleanup` | `~/.config/qmd/refresh.conf` (two lines: `cleanup=on` or `off`, then `embed=on` or `off`; [Embedding switch](#embedding-switch), [Daily cleanup](#daily-cleanup)) |

All of it is on the **personal and work (`axon-work-computer`) profiles**, not Termux (`.chezmoiignore`; decision 303: QMD on both). The
`run_onchange_after_10_mise_bootstrap` hash covers the mise file on both, so a full apply reruns `mise install` once. See
[The work profile](#the-work-profile-axon-work-computer).

## index.yml is written in qmd's own format

qmd rewrites `index.yml` (dropping comments and re-serialising) when its `models:` block is missing or incomplete,
and on `qmd collection add` / `qmd context add`. A chezmoi-managed file that qmd rewrote would show as drifted, and a
non-TTY `chezmoi apply` stops on a destination that changed since chezmoi wrote it. We saw this directly: a commented
template without `models:` was rewritten by the first `qmd` call. So the template is plain (no comments, no blank lines,
unquoted scalars where qmd would not quote them) and carries the full 2.8.3 `models:` block, and qmd leaves it
byte-identical. Checked after `status`, `update`, `search`, `collection list`, `get` and `query` (tests/qmd/proof.sh).
Do **not** use `qmd collection add` or `qmd context add`: edit the template. After bumping the pin, rerun the proof
script and compare qmd's default `models:` block with the template's.

qmd also picks a project-local `.qmd/index.yaml` from the current directory or an ancestor over the global config unless
`--index` is given. None exist today; do not create one under a repo you search from, or pass `--index index`.

Repo-docs collections (`repo-*`) list only checkouts that exist on the machine at apply time (`stat` in the template).
Pattern: `**/README.md,**/AGENTS.md,docs/**/*.md`. Add a repo by adding its name to the `range` list.

## Default scope

`sessions`, `claude-sessions`, `codex-sessions`, `cursor-sessions` and `antigravity-sessions` (the last two personal only) carry `includeByDefault: false` in `index.yml.tmpl`, as the last key of their block, where qmd
writes it itself (checked on a scratch index with qmd 2.8.3: `qmd collection list`, `exclude` and `include` rewrote the rendered file byte for byte). A plain
`qmd search "words"` then searches `notes`, `notes-internal`, `repo-*` and `recaps` only. The transcripts are one `-c` away:
- Personal: `qmd search "words" -c sessions -c claude-sessions -c codex-sessions -c cursor-sessions -c antigravity-sessions`
- Work: `qmd search "words" -c sessions -c claude-sessions -c codex-sessions` (omit the last two on work; `qmd` exits on an unknown collection).
`qmd collection list` prints ` [excluded]` after those collections;
the collection check reads that ([Linux timer](#linux-timer)). Way back: delete the `includeByDefault: false` lines and apply `~/.config/qmd/index.yml`.

## First use on a machine

```sh
qmd pull      # downloads the three models, about 2.1 GB, once, into ~/.cache/qmd/models
```

Only needed to turn embedding on ([Embedding switch](#embedding-switch)); keyword search (`qmd search`) uses no model.

## Refreshing the index: `qmd-refresh`

```sh
qmd-refresh [--wait SECONDS] [--no-embed] [--no-export] [--no-cleanup] [--reembed] [--dry-run]
qmd-refresh status        # when the last refresh and the last cleanup finished, and whether one is running
```

One blocking command. It runs `qmd-export` and `qmd update` and, **only when embed is on** ([Embedding switch](#embedding-switch)), `qmd embed` and, at most once a day, `qmd cleanup` ([Daily cleanup](#daily-cleanup)) as a single `nice -n 10 heavy-gate --wait 7200 --` job (one slot,
waits for a quiet Mac). On macOS a launchd agent runs it every hour ([Scheduled refresh](#scheduled-refresh)), on personal Linux a systemd timer ([Linux timer](#linux-timer)); the owner, or an agent the
owner asked, can also run it by hand. With no `refresh.conf`, or `embed=off`, it is export and update only.

- Embed uses `QMD_EMBED_PARALLELISM=1 --timeout 0 --max-docs-per-batch 50 --max-batch-mb 8`: 1.9 GB RSS instead of 4.5 GB at
  qmd's defaults, same speed; `--timeout 0` removes qmd's hard 30-minute cap (tobi/qmd#673). Only changed documents are
  embedded, so an interrupted run resumes.
- One refresh at a time: an `flock(2)` on `~/.local/state/qmd-refresh/lock`, taken before heavy-gate starts and inherited by
  every process of the job. A second run exits 75. The kernel drops the lock when the last process of the job exits, so there is
  no pid file to go stale or be reused, and a wrapper killed with SIGKILL does not free the lock while its job still runs.
- TERM, INT or HUP: the job runs as its own process group (the lock helper calls `setpgrp`, so the group is led by the pid the wrapper
  holds). The wrapper polls (no blocking wait, so a signal at any moment is handled), sends TERM to the whole group and, leaves first,
  to the process tree, re-lists both for `QMD_REFRESH_GRACE` seconds (default 10) of clock time, however slow the machine is, then
  KILLs every process it found and signals KILL to the group, until none is left or for up to 6 seconds, and exits 143. The clock
  counts whole seconds, so the grace period lasts at least its value and less than a second more (a grace of 0 waits up to 1 s),
  and the KILL phase lasts just under 6 s at most. It checks all the pids it has seen with one `ps`, so a stop costs a few commands,
  not one per pid per turn. A group signal reaches every process of the job, also one whose parent already exited (a tree walk
  alone is a snapshot and misses it). It has to do this because heavy-gate runs its job in the foreground and
  would otherwise defer the signal until a 45-minute embed ended. A hand run in a terminal: Ctrl-C goes to the wrapper only (the job
  is not in the terminal's foreground group), and the wrapper stops the whole job as above. Ctrl-Z also goes to the wrapper only: it
  pauses the wrapper and the job keeps running (and keeps the lock); `fg` resumes the wrapper, and a TERM to a paused wrapper is
  handled once it is resumed. Not handled: a SIGKILL of the wrapper itself (the job lives on and keeps the lock until it is gone;
  the wrapper says so when it sees a survivor), or a job process that leaves the group on its own (`setsid`, `setpgid`).
- qmd has no offline switch and downloads a missing model by itself, and which model it picks depends on `QMD_EMBED_MODEL`,
  `index.yml` and a project-local config. So embed runs only for the **pinned** model
  (`embeddinggemma-300M-Q8_0`, as in `index.yml.tmpl`): if `QMD_EMBED_MODEL` is set or `index.yml` names another embed model,
  only `update` runs. The pinned file (`hf_ggml-org_embeddinggemma-300M-Q8_0.gguf` under `~/.cache/qmd/models`) must also exist,
  checked after the gate wait, just before embedding; otherwise only `update` runs and it says to run `qmd pull`. The job runs
  in `~/.local/state/qmd-refresh` so a `.qmd/index.yaml` in the caller's directory is not picked up. To change the model, edit the
  template and the wrapper together.
- `--wait` is how long heavy-gate may wait for a quiet Mac, not a run-time limit. Exit: 0 ok, 75 another refresh is running
  (reported out of band) , 127 qmd, heavy-gate or perl missing, 143 stopped by a signal, otherwise the job's or heavy-gate's own status
  unchanged (heavy-gate's 75 means it gave up waiting; its 76 means refused for disk: the volume that holds `$HOME`, or a volume in `~/.config/heavy-gate/volumes` (`/Volumes/Workshop`), is under the floor `HEAVY_GATE_MIN_FREE_GB`, 15 GB by default, or that volume is not mounted). The last success is stamped in `~/.local/state/qmd-refresh/last-success`.

Verified live (2026-10-27, personal Mac, after `qmd pull`): `qmd-refresh` updated 9 collections and embedded 2,085 chunks from 411
documents in 2 min 31 s (3 min 8 s wall, 1.6 GB peak RSS), and `~/.config/qmd/index.yml` stayed identical to the chezmoi source
(`chezmoi diff` empty) — the first proof on the real applied file.

## Embedding switch

Ask #1452 chose keyword-only search, so the refresh no longer embeds. The switch is the second line of `~/.config/qmd/refresh.conf`, rendered by chezmoi
from local data `qmd.refresh.embed` (default `false`):

```yaml
data:
  qmd:
    refresh:
      embed: false           # true: qmd-refresh embeds again (needs qmd pull) and the daily cleanup returns with it
```

| `refresh.conf` | What `qmd-refresh` does |
|---|---|
| no file, or `embed=off` | `qmd-export` and `qmd update` only. No `qmd embed`, no check for the model file, no `qmd cleanup`. `--reembed` is refused (exit 2, rule `reembed-needs-embed` in `~/.local/state/agent-harness/guard.jsonl`). `status` says `embed: off` |
| `embed=on` | As before: update, then embed when the pinned model is on disk, then the daily cleanup. `--no-embed` still skips embed for one run (and still allows the cleanup) |

The file is strict. It must hold exactly two lines besides comments and blank lines, **in this order**: `cleanup=on` or `cleanup=off`, then `embed=on` or `embed=off`.
Anything else (one line, a repeat, `embed=yes`, `embed =on`, a reversed order, an empty or unreadable file) makes `qmd-refresh` exit 2 before it runs anything, and the
refusal is logged (rule `bad-refresh-conf`). A value that is not `true` or `false` in chezmoi data fails the render, so a typo applies nothing.
Only a missing file is accepted without the two lines, and it means embed off. An old one-line `refresh.conf` from before this change is refused until `~/.config/qmd/refresh.conf` is applied again.

**Cleanup follows embed.** `qmd update` drops a changed document's old text but leaves its old vectors; `qmd cleanup` deletes the vectors no active document uses.
With embed off nothing re-embeds the changed documents, so a daily cleanup would slowly empty the vector store. That is S4, and it is Michael's call, so while embed is off
(or there is no file) cleanup is off too. `qmd-refresh status` and `--dry-run` say `cleanup: off while embed is off`.

Nothing is deleted: the embed code, the models (`~/.cache/qmd/models`) and the vectors stay as they are. Way back, embed on: set `qmd: {refresh: {embed: true}}` in
`~/.config/chezmoi/chezmoi.yaml`, apply `~/.config/qmd/refresh.conf`, and run `qmd pull` if the model file is gone. The qmd-refresh log of an embed-off run reads `done: update`,
and `last-success` reads `ok: update`.

The macOS job renders the same `refresh.conf`, so a Mac stops embedding and cleaning at its next apply. The Mac mini job and loader are #1567.

## Scheduled refresh

On macOS (personal and work profiles) a launchd user agent, `local.qmd-refresh`, runs a plain `qmd-refresh` every 60 minutes. Never
`--reembed`. It is set in **local chezmoi data**, `qmd.refresh.enabled` and `qmd.refresh.intervalMinutes`
(`~/.config/chezmoi/chezmoi.yaml`, not the repo):

```yaml
data:
  qmd:
    refresh:
      enabled: true          # false: no agent (chezmoi removes the plist; the apply unloads it)
      intervalMinutes: 60    # whole minutes, 15 to 1440
```

Both keys are optional; the defaults are `true` and `60`. Change a value and run `chezmoi apply`: the plist is rewritten and
`run_onchange_after_71_qmd_refresh_launchd.sh` runs again (its hash covers the plist template and the setting). It does
`launchctl bootout gui/$UID/local.qmd-refresh`, then `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/local.qmd-refresh.plist`,
or, when disabled, removes the plist and loads nothing. If launchd does not end up as the setting asks (the unload or load fails;
loading needs a GUI login session, so an apply over ssh alone fails here), the script fails the apply and chezmoi runs it again on the
next apply. Any other value (`5`, `90.5`, `hourly`, `enabled: "yes"`) fails the render,
so a typo applies nothing rather than scheduling something else. A bootout stops a run in progress (qmd-refresh stops its job, all its processes,
on TERM); the next run starts one interval after the load.

| Piece | Does |
|---|---|
| `Library/LaunchAgents/local.qmd-refresh.plist.tmpl` | `StartInterval` = interval; `RunAtLoad` false, so an apply or a login does not start a heavy job; `PATH` with the mise shims first (qmd, node, python3) |
| `~/.local/bin/qmd-refresh-scheduled` | what the agent runs: `qmd-refresh --wait <interval in seconds>`, and the log |
| `.chezmoitemplates/qmd_refresh_minutes` | reads and checks the setting; used by the plist and the load script |
| `run_onchange_after_71_qmd_refresh_launchd.sh.tmpl` | `print` (is it loaded?), bootout, then bootstrap (or remove when off). No other `launchctl` verb |

**No second gate.** The agent adds no heavy-gate, `nice`, lock or launchd `Nice` of its own: `qmd-refresh` already runs its job as
`nice -n 10 heavy-gate --wait N --` under its `flock`. heavy-gate may wait up to one interval for a quiet Mac, then gives up (75, or 76 when a disk is under heavy-gate's free-space floor or `/Volumes/Workshop` is not mounted)
and the next tick tries again. launchd never starts a second copy of a running agent, and the lock refuses one started by hand,
so runs cannot pile up. Not `ProcessType` Background: macOS throttles such a job to a near stop on a busy Mac (see
`local.agent-events`), and this one holds a heavy-gate slot while it runs.

**Log:** `~/Library/Logs/qmd-refresh/qmd-refresh-YYYY-MM-DD.log`, one block per run between `== <time> start` and `== <time> end rc=N
after Ns`. It keeps qmd-refresh's own lines and qmd's counts (documents written, indexed, chunks embedded) and collection paths: no
document text, no environment, no secrets. Status 75 (lock held, or heavy-gate gave up) is one `skipped` line. Dropped: terminal
escapes, progress bars, heavy-gate's echo of the job script, and the per-chunk "truncated to fit embedding context" warnings (one
count line instead; they are expected, see below). A run is about 3 KB. Bounded: day files older than 14 days are deleted; a day file
never grows past 2 MB (output is filtered as it is read, a run's output is cut to the room left, and a full file gets nothing more
that day); `launchd.log` (the runner's own stray output) is emptied when over 2 MB.

```sh
tail -n 30 ~/Library/Logs/qmd-refresh/qmd-refresh-$(date +%F).log
launchctl print gui/$(id -u)/local.qmd-refresh | grep -E 'state|last exit|run interval'
qmd-refresh status
```

Turn it off: set `enabled: false` and apply (as above). By hand, until the next apply: `launchctl bootout gui/$(id -u)/local.qmd-refresh`.

### What an hourly run costs (measured 2026-10-27, personal Mac, other jobs running)

| Run | Wall | CPU (user+sys) | Peak RSS | Work |
|---|---|---|---|---|
| after about 2 h | 172 s | 38 s | 1.9 GB | 297 docs exported, 333 docs and 2,374 chunks embedded |
| 15 min after that | 145 s | 30 s | 1.96 GB | 32 docs exported, 33 docs and 1,689 chunks embedded |

- **It will nearly always have work.** Over the last 24 hours every hour had changed sessions (1 to 36 per hour), recaps (6 to 81) or
  notes. qmd embeds per document, so a session that changed is embedded again whole: one long Pi session that stays open (the
  coordinator's, 1,025 chunks) alone means about 1,000 chunks every hour, and busy hours reach about 1,800. The embed runs on the GPU
  (Metal); hence the low CPU. Expect 2 to 3 minutes and about 2 GB each hour, at `nice 10`, inside one heavy-gate slot.
- **Disk:** the index (`~/.cache/qmd/index.sqlite`, 557 MB now) keeps the vectors of a document's old version: `qmd update` drops
  old content but not old vectors (`qmd cleanup` does). About 3 KB per chunk, so 3 to 5 MB per run, roughly 70 to 120 MB a day.
  `qmd cleanup` on a copy of today's index removed 4,820 such chunks in 4.7 s (115 MB RSS) and shrank it by 15 MB. `qmd-refresh`
  now runs it once a day: [Daily cleanup](#daily-cleanup).

## Linux timer

On personal Linux (the `omarchy` desktop) a systemd user timer, `qmd-refresh.timer`, runs a plain `qmd-refresh` every 60 minutes, the
twin of the launchd agent above. It uses the same chezmoi data (`qmd.refresh.enabled`, `qmd.refresh.intervalMinutes`) and the same
`qmd-refresh-scheduled --wait <interval in seconds>` runner. Not on the work profile (a Mac, launchd only), Termux or the pod.

| Piece | Does |
|---|---|
| `dot_config/systemd/user/qmd-refresh.timer.tmpl` | `OnActiveSec` and `OnUnitInactiveSec` = interval (so runs never pile up), `RandomizedDelaySec=120`; no `OnBootSec`, no `Persistent`, so loading or booting does not start a heavy job |
| `dot_config/systemd/user/qmd-refresh.service.tmpl` | `Description=qmd-refresh (session export and qmd update, embed off, ...)`; `Type=oneshot`, `TimeoutStartSec` = the interval in seconds plus 4 h (heavy-gate may wait up to an interval, then the job has 4 h; not `infinity`, because an embed once spun for 50 h; at the limit systemd stops the job and the next tick resumes it), `SuccessExitStatus=75` (a skip is not a failure), no `Nice=` (qmd-refresh does its own), `CPUQuota=200%` and `CPUSchedulingPolicy=idle` (so the embed cannot starve etcd on a homelab node); `ExecCondition` first, then two `ExecStart` lines |
| `dot_local/user_scripts/executable_qmd_refresh_check.py` | `enabled` (the `ExecCondition`) and `collections` (the second `ExecStart`) |
| `run_onchange_after_93_qmd_refresh_systemd.sh.tmpl` | daemon-reload, then the approval-row check: a row that does not allow this host leaves the timer disabled and stopped (units stay); a missing check script or a check that errors fails the apply; otherwise enable, restart, is-active (or, when off, disable, remove both units, reload). Every run, pass or fail, writes one line to `~/.local/state/qmd-refresh/qmd-refresh-loader.jsonl` (`outcome`: `loaded` \| `paused` \| `unloaded` \| `skipped` \| `stuck` \| `check-missing` \| `check-error` \| `failed`, with a `reason`) |

**Three off switches**, fastest first:

1. The approval row. `qmd-refresh` in `~/.config/agent-harness/schedule-approvals.yaml` has `enabled:` and `hosts:`. The unit's `ExecCondition` reads
   it at every tick; `enabled: false`, a missing row, a host not in `hosts:` (the short hostname, or `STEWARD_HOSTNAME`), or a row with no `approved_by` or an `approved_at` that is not a YYYY-MM-DD date (logged `approval-incomplete`) exits 1 and systemd skips the run quietly.
   No apply is needed, but the file is chezmoi-managed: edit the source and apply, or an apply restores the row. The loader also hashes the row, so an apply after the row changes re-runs it: it stops the timer when the row says no and starts it when the row says yes.
2. `qmd.refresh.enabled: false` in local chezmoi data, then `chezmoi apply`: the units render empty and loader 93 stops the timer and removes them.
3. By hand, until the next apply: `systemctl --user disable --now qmd-refresh.timer`.

**Collection check.** After each refresh the second `ExecStart` runs `qmd collection list`, prints `collection=<name> files=<N>`, and exits 1
(failing the unit, which shows in the journal) if any collection has 0 files or the output cannot be read. qmd prints ` [excluded]` after a
collection with `includeByDefault: false` (`sessions (qmd://sessions/) [excluded]`); the check reads those lines too, tested with real output. `QMD_COLLECTIONS_ALLOW_EMPTY`
(comma-separated names) lists exceptions. A collection that is empty after a refresh is the failure this exists to catch.

**Measures** (all under `~/.local/state/qmd-refresh/`, one JSON line each; the unit sets `QMD_REFRESH_LOG_DIR`):

```sh
tail -n 1 ~/.local/state/qmd-refresh/collection-counts.jsonl | jq '{ts, outcome, total, empty}'
jq -s 'group_by(.outcome) | map({outcome: .[0].outcome, n: length})' ~/.local/state/qmd-refresh/collection-counts.jsonl
jq -s 'group_by(.outcome) | map({outcome: .[0].outcome, n: length})' ~/.local/state/qmd-refresh/qmd-refresh-check.jsonl
tail -n 30 ~/.local/state/qmd-refresh/qmd-refresh-$(date +%F).log   # qmd-refresh's own lines (the scheduled runner logs there, not to the journal)
journalctl --user -u qmd-refresh --since today | tail -n 30         # unit start, stop, exit status and the collection= lines
systemctl --user list-timers qmd-refresh
```

The numbers that change course: two `empty`, `error` or `unparseable` rows in a row in `collection-counts.jsonl` means turn it off (switch 1) and look; a scheduled run that lasts over 15 minutes, any `qmd embed` or `qmd cleanup`
appearing while embed is off, or a drop in `select count(*) from content_vectors` means the same. `last-cleanup` must not move while embed is off.

**Preconditions on this host.** The user manager must keep running with nobody logged in for the timer to fire: `loginctl show-user $USER -p Linger`
(it read `Linger=yes` on 2026-12-03). The embedding model `embeddinggemma-300M-Q8_0.gguf` was not in `~/.cache/qmd/models` on 2026-12-03 (only the query-expansion model
was); with embed off (the default now) a refresh never looks for it. A refresh that embeds downloads it first, so the first run can be slow, and `notes` and `notes-internal` showed `Files: 0` in `qmd collection list` then. The collection check will fail until they are indexed.

Rollback: set the approval row to `enabled: false` (switch 1); to remove it for good, set `qmd.refresh.enabled: false` and apply, or revert the commit.

## Daily cleanup

`qmd update` replaces a changed document's text but leaves the vectors of its old version in the index, so the index grows by every
chunk that is embedded again (3 to 5 MB per hourly run, 70 to 120 MB a day here). `qmd-refresh` therefore ends its job with
`qmd cleanup`, **at most once per 24 hours**, inside the same lock and the same `nice -n 10 heavy-gate` job as the refresh: no second
gate, no second lock, no extra launchd agent. It runs only after export, update and embed succeeded (also when embed was skipped for
a missing model, or with `--no-embed`), and **only while `embed=on`** in `refresh.conf`: with embed off, or no file, it does not run, because
nothing would re-embed the changed documents and the cleanup would slowly delete the vector store ([Embedding switch](#embedding-switch)).

What `qmd cleanup` (2.8.3, `runCleanup` in `store.js`) does, in this order:

- empties qmd's LLM response cache (query expansion and rerank answers, now and then pruned to the newest 1,000 rows; it was
  empty here). The next hybrid query with the same words computes them again.
- deletes the vectors whose content no **active** document refers to: old versions of changed documents, and documents whose file
  is gone. A vector an active document uses is never touched (`WHERE NOT EXISTS (… d.hash = cv.hash AND d.active = 1)`).
- deletes inactive document records (files that were removed; `qmd update` only marks them) and content rows nothing refers to.
- compacts the full-text index and runs `VACUUM`, which rewrites the file: it briefly needs free disk about the size of the index
  (550 MB). A `qmd search` or `qmd query` started meanwhile waits (qmd's SQLite busy timeout is 120 s) rather than failing.

**Guard: a missing or emptied collection folder.** `qmd update` does not check that a collection's folder exists: if the
`/Volumes/Workshop` disk is not mounted, say, it marks that collection's documents inactive, and a cleanup would then drop their
vectors, so they would be embedded again once the disk is back. So the cleanup is skipped, with one line in the log, and tried
again on the next refresh, when:

- a collection folder is missing. The folders are read from the index's `store_collections` table, which qmd fills from its own
  parse of `index.yml` and which `qmd update` globs, so no YAML is parsed here;
- a collection has inactive documents and no active one left (a folder that exists but is empty, such as an empty mount point);
- the index or its collection list cannot be read, or the list is empty.

A collection whose files were all really deleted also holds the cleanup off until it is removed from `index.yml` (then qmd drops
it from the table) or `qmd cleanup` is run by hand.

**When it runs.** `~/.local/state/qmd-refresh/last-cleanup` holds the time of the last successful cleanup. A refresh 24 h or more after
it runs the cleanup; earlier it skips quietly. A held lock exits 75 as before (nothing runs). A failed cleanup is logged
(`qmd cleanup failed (status N)`) but does not fail the refresh, and the next refresh tries again. The scheduled log and
`qmd-refresh` say `update + embed + cleanup` on the run that did it; `qmd-refresh status` prints the last cleanup.

**Switch.** Local chezmoi data `qmd.refresh.cleanup`, default on:

```yaml
data:
  qmd:
    refresh:
      cleanup: true          # false: qmd-refresh never runs qmd cleanup
```

It renders the first line of `~/.config/qmd/refresh.conf` (`cleanup=on` or `cleanup=off`; the second line is `embed=on|off`, [Embedding switch](#embedding-switch)), which `qmd-refresh` reads on every run, scheduled or by hand.
It is independent of `qmd.refresh.enabled`. Any other value fails the render (`"yes"`, `1`). The file must hold exactly the two lines
described in the embed switch; anything else (`cleanup=yes`, `cleanup=`, `cleanup =off`, one line, an empty or unreadable file) makes `qmd-refresh` exit 2 before it runs anything.
A missing file means cleanup would be on but embed is off, so it does not run. `--no-cleanup` skips it for one run.

**Measured** (2026-10-27/28, personal Mac, on a `.backup` copy of the live index, never the index itself):

| | Before | After |
|---|---|---|
| index file | 556.5 MB | 541.1 MB |
| vectors (chunks) | 63,950 | 59,130 (4,820 orphaned removed) |
| active documents without vectors | 0 | 0 |
| time, peak RSS | | 3.5 s (0.9 s user, 2.3 s sys), 117 MB; a first copy earlier the same day took 4.7 s and 115 MB |

**There is no undo.** The removed vectors belong to text no current document has, so nothing a search can find goes away. To get
them back you would have to re-embed: a plain `qmd-refresh` embeds every active document that lacks vectors (only those), at about
18 chunks a second and 1.9 GB RSS; a full `qmd-refresh --reembed` redoes everything, about 55 to 80 minutes for this corpus. The
code itself rolls back with `git revert` and an apply, or `cleanup: false`.

## qmd on PATH

mise puts qmd's install directory on PATH only in a shell where mise is activated, at the moment it activates
(`private_dot_zshrc.tmpl`). A non-interactive shell does not activate it, and a process keeps the PATH it started with. Pi's bash tool
runs `bash -c` with the environment of the Pi that started it, so Pi sessions and the coordinator pane often had no `qmd`.

`~/.local/bin/qmd` (`dot_local/bin/executable_qmd`) fixes that: `~/.local/bin` is on PATH in every zsh (`~/.zshenv`), so the one file
reaches every Pi, its children and sessions already running. It runs the mise shim
(`${MISE_DATA_DIR:-~/.local/share/mise}/shims/qmd`), which picks the pinned version and puts node on PATH. In an activated shell
mise's directory comes first and the wrapper is not used. If mise cannot resolve qmd the shim would search PATH and find the wrapper
again; `QMD_PATH_WRAPPER` stops that loop (exit 127 with a hint), as does a missing shim.

Checked 2026-10-27: a `pi -p` child started with only a running Pi's PATH (no mise directory) could not find `qmd`; with the wrapper
on that PATH, the same child's bash tool printed `qmd 2.8.3 (facd35e)` in 0.3 s. Not changed: `~/.zshenv`, the mise setup, Pi.

## Search log

Every call through `~/.local/bin/qmd` appends one JSON line to `${XDG_STATE_HOME:-~/.local/state}/agent-ops/search.jsonl`, then runs the shim
exactly as before. The point is to measure how often a search finds nothing, and which harness runs it.

| Field | Value |
|---|---|
| `ts` | UTC time of the call (`""` if `date` fails; the line is still written) |
| `harness` | the harness named by the first environment name that is set (below), else `unknown` |
| `cwd` | `$PWD`, or `null` if it is over 300 characters or holds a control character |
| `sub` | the first word that is not an option, skipping `--index NAME`; `null` for a bare `qmd` |
| `args` | every argument, escaped; one over 300 characters or with a control character is `null` |

- **One write, under 4 KB.** cwd and args share a budget of 900 units; past it the rest are dropped and the line has `"args_cut":true`.
  Invalid UTF-8 is written as is, so that line is not strict JSON (`qmd-search-stats` counts it and does not replay it).
- **It never changes the call.** Nothing is printed, a failed log write is ignored, and the exit code and the environment of `qmd` are
  the same. Every shell name it uses starts `_qmdlog_` and is unset before the `exec`; the one difference is that a caller's own exported
  `_qmdlog_*` name is lost. It runs one `date`, and on the first write only a subshell (`mkdir`).
- **Undercount.** Only calls that reach the wrapper are logged. In a shell where mise is activated, mise's directory is first on PATH, so
  `qmd` runs the mise install and nothing is logged. A bare `qmd` (no subcommand) is logged with `sub` `null`. A `search` run by a harness whose
  `command -v qmd` shows a mise path is missing from the log.
- **`sub` limit.** An option's value is not skipped except for `--index`: `qmd -n 5 search x` logs `sub` `5`.
- **Off switch.** The file `search-log.off` next to `search.jsonl` turns logging off (one `[ -e ]`). Way back: `touch
  ~/.local/state/agent-ops/search-log.off`, or revert the change. `rm` it to turn logging on again.
- **Work Mac.** On `axon-work-computer` the profile creates `search-log.off` (`dot_local/private_state/private_agent-ops/create_search-log.off`), so the work
  Mac does not log what agents search until it is turned on. It is a `create_` file: the next apply after an `rm` finds the file missing
  (checked with chezmoi on a scratch home, 2026-12-08) and asks whether to write it again. With `--force` it is written without asking; a
  non-interactive apply with no `--force` stops with an error on this file. So `rm` turns logging on only until the next apply, and a
  lasting turn-on needs a repo change.
- **Privacy.** The log holds cwd and every query. `search.jsonl` is `0600`. `agent-ops` is `0700` when the wrapper creates it, and left alone
  when it exists (other tools write there too). On the work profile the source folders are `private_state/private_agent-ops`, so chezmoi
  makes `~/.local/state` and `~/.local/state/agent-ops` `0700` (private_ only ever tightens; it never widens).

### Harness label

The first match wins, in a fixed order. `PI_*` and `T3CODE_*` are set everywhere and prove nothing; only these exact names are
used, each read from that harness's own tool shell. No harness unsets another's variable, so a harness started inside another carries both
names and the label cannot tell which is inner. The order is right for the nestings that really happen here (Pi run from Claude Code gives
`pi`; agy run from Claude Code or Pi gives `agy`) and wrong for their reverse:

| Order | Name | Label | Read from |
|---|---|---|---|
| 1 | `ANTIGRAVITY_AGENT` | `agy` | agy's tool shell (2026-12-08, Linux) |
| 2 | `PI_CODING_AGENT` | `pi` | Pi's tool shell (2026-12-08, Linux) |
| 3 | `CLAUDECODE` | `claude` | Claude Code's tool shell |
| | none | `unknown` | |

Codex and Cursor are not in the table yet: their names have not been read from a real tool shell, so they log `unknown`. Add the name and a
row in `LabelTest.PINNED` in `tests/qmd/test_search_log.py` when it is read.

Nestings that mislabel (each pinned in `LabelTest.test_the_fixed_order_mislabels_these_nestings`):

- Claude Code started from Pi (both `PI_CODING_AGENT` and `CLAUDECODE` set) logs `pi`.
- Claude Code or Pi started from agy, if agy's `ANTIGRAVITY_AGENT` is inherited, logs `agy`.
- Codex or Cursor started from Claude Code, Pi or agy logs `claude`, `pi` or `agy` (their own names are not checked); started alone they log `unknown`.
- A plain shell opened inside any harness logs that harness.

These lines go into the per-harness counts and zero-hit numbers of the wrong harness. They are rare here; read the `cwd` of a suspect line.

`unknown` rows in `qmd-search-stats` mean Codex or Cursor until they are logged in for real use; neither has run a real session yet, so both are covered only at the skill-link level (`tests/qmd/test_search_reach.py`, `tests/sync-harness-skills`).

### `qmd-search-stats`

`qmd-search-stats [--log PATH]` (manual; nothing runs it; `QMD_BIN` names the qmd to use) prints, per harness, the `search` calls, how many were
replayed, how many found nothing, and the zero-hit share; the share of calls labelled `unknown` (above 10% after a week means a name is missing
or a plain shell calls qmd; read the `cwd` and `args` of those lines); and searches per ISO week. Every replay runs with
`--format json` put first in argv (any `--format` the caller gave is dropped) and a scratch `XDG_STATE_HOME`, so it adds nothing to the log.
Zero hits are measured against the index as it is now, not as it was when each search ran. A line with `args_cut`, a `null` argument, invalid
UTF-8 or a missing cwd is counted but not replayed. A replay that exits non-zero or prints something that is not a JSON list is an error, not a hit.

### Search check

`qmd-search-check [--queries PATH]` (manual; nothing runs it; `QMD_BIN` names the qmd to use) scores keyword search on 25 questions with a known gold document each
(`tests/qmd/search-check/queries.json`, read from the checkout the script is in, then from `~/.local/share/chezmoi`). Per question it runs
`qmd search "<the terms joined by a space>" -n 5 --format json`, one search at a time, in two arms:

- **default:** the default scope, which leaves the transcripts out.
- **all:** `-c <name>` for every collection `qmd collection list` shows, the three `[excluded]` transcript collections included. `-c` replaces the scope, it does not add to it, so the arm must name them all.

It prints, per arm, the hit-at-5 count (the gold document is among the first 5 files returned) as `N of 25`, the mean and max seconds per search, and the ids of the misses.
It counts the gold path only; the original scoring also counted content copies, `also` versions and recap/session pairs, so a gold-only rescore of that run gives 12 of 25.
It is a measure, not a gate: it exits 0 always. It is read-only, and it runs every qmd call with a scratch `XDG_STATE_HOME`, so none of them enters the search log.

**Run log.** Each run appends one JSON line to `${XDG_STATE_HOME:-~/.local/state}/qmd-search-check/log.jsonl` (its own file, not `agent-ops/search.jsonl`): `action`, `ts` (UTC),
`queries` (the file used), `qmd` (the binary), `outcome` (`ok`; `partial` when arm `all` was skipped or some search failed; `error` when the run stopped before scoring (no or bad queries file, no qmd) or every search that ran failed),
`arms` (per arm `default` and `all`: `hits`, `total`, `mean_s`, `max_s`, `missed`, `search_errors`, and `failures`, one `{id, why}` per failed search: `exit N`, `timed out after 120 s` or `did not print a JSON list of files`),
`error` (why it stopped early or skipped arm `all`, with the reason `collection list` failed or showed nothing; else null) and `duration_s`.
Counting records whose `outcome` is not `ok` gives the failed runs.
A log that cannot be written is a note on stderr and the exit code stays 0. `log-probe` checks that a run leaves such a line.

**Baseline:** keyword search scored 11 to 13 of 25 at 0.05 to 0.5 s per search on 2026-12-07, before the default scope left the transcripts out. Expect arm `default` at or below that
on questions whose gold is a session, and arm `all` near it. First run on 2026-12-08: default 7 of 25 (0.27 s mean), all 12 of 25 (0.48 s mean).

**Course-change numbers**, read from `qmd-search-stats` (the search log):

- over 40% zero-hit across at least 100 searches reopens the GPU option;
- fewer than 10 searches in 30 days retires QMD.

The way back is to delete the script and its two lines in `.chezmoiignore`; there is no state to undo.

## Long chunks: `QMD_EMBED_CONTEXT_SIZE=506` (stop-gap for tobi/qmd#897)

QMD 2.8.3 makes chunks of about 900 tokens but builds its embedding context with a 512-token physical batch (open issue
tobi/qmd#897; fix proposed in #993, unmerged). A chunk of 511+ tokens is then embedded from its last micro-batch only, so the
vector describes the end of the chunk. Measured on the live index (2026-10-27, read-only, copy of the index): 76.6% of 2,085 chunks
were 511+ tokens, and their stored vectors had cosine 0.2-0.8 against the same text embedded whole. Chunks up to 510 tokens were
identical. BM25 and the reranker see the full text and are not affected; only the vector half of `qmd query` and `qmd vsearch`.

`qmd-refresh` therefore runs the embed step with `QMD_EMBED_CONTEXT_SIZE=506` (the update step is not given it). QMD then clips every
input to its first ~500 tokens, which fit one batch.

- **What it costs:** the vector covers the first ~500 tokens of a chunk (title included); the rest of a long chunk is found by keyword
  search only. Better than today (end only), not as good as the whole chunk.
- **Old vectors are not redone by a plain `qmd embed`** (the embedding fingerprint does not include the context size). So
  `qmd-refresh` records in `~/.local/state/qmd-refresh/embed-context` what made the vectors:
  - no index or no vectors yet: everything is made with the setting; it records `506`.
  - an index that already has vectors and no record: they may be wrong. `qmd-refresh` still does the normal refresh, then prints
    a `NOTE` (every run) and `qmd-refresh status` says "may predate". It never clears vectors by itself.
  - `qmd-refresh --reembed` runs `qmd embed -f`: clears every vector, then embeds everything (about 80 minutes for the session
    corpus, estimated from 13.8 chunks/s). It only runs when the pinned model file exists, so a missing model never leaves an empty
    index. It records `reembed <UTC start time>` first. **`506` is recorded only when it is shown**: after the embed, no vector row
    (`content_vectors.embedded_at`) may be older than that start. An exit status is not proof (qmd exits 0 without doing anything
    when another embed holds its lock, and it clears the vectors only later, after taking it). If the clear never happened, the
    marker stays, the NOTE keeps appearing and `status` says "not confirmed"; run `--reembed` again. If it was interrupted after the
    clear, the next plain `qmd-refresh` embeds what is missing (no second clear) and then confirms it the same way.
    `--reembed` with `--no-embed` is a usage error; with another embed model it is ignored.
- **Vector rows** are read with `sqlite3` (ships with macOS); if they cannot be read, the index is treated as having old vectors. They are read with a plain open, not `sqlite3 -readonly`: qmd's index is in WAL mode, and a read-only open of it fails when no `-wal`/`-shm` files exist, which is the state after qmd exits (found on the first real full re-embed, 2026-10-27).
- **When to remove this:** once the pinned QMD contains the #897 fix, drop the variable and the bookkeeping, bump the pin, and do one
  `--reembed` (vectors made from clipped input differ from whole-chunk ones).

### Later decision: the proper fix (not part of this change)

Two ways, both Michael's call:
1. **Wait for upstream #993, then bump the pin** in `dot_config/mise/conf.d/qmd.toml`. Nothing to maintain; no date.
2. **Install a patched fork** whose `createEmbeddingContext` calls pass `batchSize: contextSize` (llm.js:842-845 in 2.8.3). mise can
   install npm packages from Git: its npm backend docs (mise.jdx.dev/dev-tools/backends/npm.html, "Install from Git") show
   `mise use 'npm:github:owner/repo@v1.2.0'` or `npm:git+https://github.com/owner/repo`, the version being a tag, branch or commit.
   So the pin line would become a fork ref. **Not verified:** that it works with the mise on this Mac (2026.7.18; the docs read are
   current), and that the build runs on a Git install. tobi/qmd git-ignores `dist/` and builds it in its `prepare` script
   (`node scripts/build.mjs`), which needs devDependencies; an install that skips `prepare` would give a package with no `dist`.
   It must be tried once before relying on it. The work Mac would then fetch a fork from GitHub instead of the npm registry,
   which the work-profile PR would have to disclose.

## The session corpus: `qmd-export`

QMD indexes markdown files, so the Pi, Claude Code, Codex, Cursor and Antigravity sessions and the session-recap records are exported to markdown first (`qmd-refresh` does
this as the first step of its job; `qmd-export` also runs alone). On personal desktops the launcher uses the verified Blood binary when its source stamp matches. Otherwise it uses the Python 3.9+ fallback in `scripts/qmd-export`. The work profile and containers keep the Python command. The personal requests collection reads board status through the board client.

| Reads | Writes |
|---|---|
| `~/.pi/agent/sessions/**/*.jsonl` | `~/.local/share/qmd-corpus/sessions/<day>/<session-id>.md` |
| `~/.claude/projects/**/*.jsonl` | `~/.local/share/qmd-corpus/claude-sessions/<day>/<session-id>.md` (sub-agent: `<session-id>-agent-<id>.md`) |
| `~/.codex/sessions/**/*.jsonl` | `~/.local/share/qmd-corpus/codex-sessions/<day>/<session-id>.md` |
| `~/.cursor/projects/**/*.jsonl` | `~/.local/share/qmd-corpus/cursor-sessions/<day>/<session-id>.md` |
| `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript[_full].jsonl` and `~/.t3/userdata/providers/antigravity/*/antigravity-acp/brain/<id>/.system_generated/logs/transcript[_full].jsonl` | `~/.local/share/qmd-corpus/antigravity-sessions/<day>/<session-id>.md` |
| `~/.local/share/session-recap/records/<day>/<record>.json` | `~/.local/share/qmd-corpus/recaps/<day>/<record-id>.md` |

Everything is relative to the machine's own home directory, so it is identical on every profile (a work Mac exports its own
sessions and recaps; nothing is copied between machines).

- **What goes in:** user and assistant text (4000 characters per message), compaction summaries (8000), recap summaries, with
  the session id, cwd and start time as frontmatter. Tool results, thinking, system and custom entries stay out. Headings
  inside message text are escaped so they do not split chunks. Sub-agent sessions (`.../run-0/session.jsonl`) are included;
  two files with one session id get a hash suffix.
- **Claude Code** (`claude-sessions`): user prompts and assistant text. Tool calls and results, thinking, attachments (system
  reminders), `isMeta` entries and request logs stay out; a compact summary (`isCompactSummary`) is a compaction. The title is
  the session's custom title, else its AI title, else the first prompt. Sub-agent transcripts (`<id>/subagents/agent-*.jsonl`)
  are included; their frontmatter `session` is the parent's id. Claude has no header line, so the id and day come from the
  first entry that has a `sessionId` and `timestamp`.
- **T3 context** (`claude-sessions`, `codex-sessions`, `cursor-sessions` and `antigravity-sessions`, for a session T3 ran): the T3 thread's title heads the file (the title above is the fallback),
  and the frontmatter gets `t3_thread`, `t3_title`, `t3_project` and, for a fork or a sub-agent thread, `t3_parent` and
  `t3_parent_title`. Each user turn that T3 matches is headed `## ownerturn` (Michael typed it) or `## agentturn` (a coordinator or a lead
  talking); the other user turns stay `## user`. A turn is matched by its text, then by its place in T3's order and its time, with
  the rules in Retro's `src/episodes/t3.ts`. Sub-agent files get the title but no marks, because their prompts are the parent's words.
  T3's state db (`~/.t3/userdata/statev2.sqlite`; `QMD_EXPORT_T3_DB` overrides it, for tests) is opened read-only, once per run, and
  never written or copied. (A read-only open of a WAL db can create its `-wal` and `-shm` side files if they are absent; the db file itself is not written.) A missing db, an unreadable one or one from another T3 version adds nothing and says nothing, so the output
  is what it is without T3. The change is inert on every profile where there is no T3 db.
  **Only what Michael typed:** `qmd search "ownerturn <words>" -c claude-sessions -c codex-sessions -c cursor-sessions -c antigravity-sessions` narrows topic searches in those T3-backed collections to sessions with an owner turn (the work profile keeps its existing `SKILL.md` unchanged). `ownerturn` is not ordinary text, so the search itself filters out automated agent threads. `qmd get --no-line-numbers "#docid" | awk '/^## /{p = /^## ownerturn /} p'` prints only those turns.
- **Codex** (`codex-sessions`): user and assistant `response_item` messages and `compacted` summaries. Developer messages,
  reasoning, tool calls and output and the duplicate `event_msg` copies stay out. The id, cwd and day come from the first
  line (`session_meta`). When personal collections are enabled in `index.yml` and a Codex session belongs to a T3 thread,
  `qmd-export` attaches T3 metadata and `ownerturn`/`agentturn` marks and splits multi-day or long threads by UTC day and
  ~4 KB user-turn chunks (`<day>/<session-id>-p01.md`, ...) so decisions in long threads such as Main stay competitive in
  BM25; non-T3 Codex sessions and the work profile (even when T3 is present there) stay single-file unchanged.
- **Cursor** (`cursor-sessions`, personal `index.yml` only): user and assistant `text` blocks from `.jsonl` agent transcripts.
  Tool calls (`tool_use`), tool results (`tool_result`), `thinking`, non-user/assistant roles and harness envelopes
  (`<timestamp>`, `<user_query>`, `<t3_code_orchestration_instructions>`, `<user_request>`) stay out. Non-`.jsonl` files
  such as `mcp-auth.json` and `sdk-agent-store/*.db` are never read.
- **Antigravity** (`antigravity-sessions`, personal `index.yml` only): `USER_INPUT` text (unwrapped from `<USER_REQUEST>` /
  `<user_request>`) and `PLANNER_RESPONSE` text. `GENERIC` tool outputs, `PLANNER_RESPONSE`
  `thinking` and `tool_calls`, `CHECKPOINT` compaction summaries (redundant with full turns and full of T3 setup text),
  `SYSTEM_MESSAGE`, `ERROR_MESSAGE` and truncated boilerplate stay out. Multi-day sessions are split into one markdown file
  per UTC day, and busy days split at user-turn boundaries (~4 KB chunks, `<day>/<session-id>-p01.md`, ...) so long
  conversations (such as Main) stay competitive in BM25 ranking. Reads only `transcript_full.jsonl`
  (falling back to `transcript.jsonl`) inside `<id>/.system_generated/logs/` under `~/.gemini/antigravity-cli/brain` and
  `~/.t3/userdata/providers/antigravity/*/antigravity-acp/brain`; login or sibling files are never opened. If a root or an
  account's `antigravity-acp/brain` folder is missing, prior exports from that folder are kept rather than pruned.
- **Work-profile guard (fail closed):** `qmd-export` exports `cursor-sessions` and `antigravity-sessions` only when their
  `--cursor-root` / `--antigravity-root` flag is passed explicitly or when `~/.config/qmd/index.yml` declares them. When
  `index.yml` is missing, unreadable, empty, or omits them (the work profile), `qmd-export` skips both kinds completely —
  it creates neither folder and copies no Cursor or Antigravity chats there.
- **What is not filtered:** none of the five session exporters scrubs passwords or keys out of user or assistant prose; they
  omit tool calls, tool results, thinking, system/meta entries and injected context blocks. The corpus stays on this machine.
- **Injected context is dropped** for Claude and Codex: a user text that starts with `# AGENTS.md instructions`, or is one
  `<tag>...</tag>` block (`<environment_context>`, `<system-reminder>`, `<local-command-caveat>`), is not something the person typed.
- **Every collection folder exists** even when its source does not (no `~/.codex` yet), because `qmd-refresh` skips the daily
  cleanup while a collection folder is missing. A collection whose documents all go (no Claude or Codex use for a year)
  also holds the cleanup back until it has a document again ([Daily cleanup](#daily-cleanup)).
- **Claude Code deletes its own transcripts** after `cleanupPeriodDays` (30 by default), and a deleted source's output is
  pruned, so `claude-sessions` keeps only what Claude keeps. `dot_claude/modify_settings.json.tmpl` (a chezmoi modify script)
  sets `cleanupPeriodDays` to 365 on every apply and keeps every other key Claude writes, so Claude keeps the same year as the
  Pi window. A file that is not a JSON object fails the apply instead of being replaced.
- **Incremental:** a source whose output exists and is not older than it is skipped without reading it (a session's id and day
  come from its first line). A source with nothing to export is remembered by mtime in `.qmd-export-state.json`. A Claude session's output also records a digest of
  the T3 facts it was rendered with (the thread's title, project, parent, last update and user messages), so a T3 change re-renders
  that session without touching its source; the T3 db is read once per run, not once per file.
  Measured here: first run 48 s, 203 MB RSS, 8,359 sessions and 8,777 recaps -> 135 MB; second run 2.3 s.
- Keep personal notes outside the generated collection folders. Each export removes unneeded Markdown files there, including files added by hand.
- **One year:** sources last modified more than `--days` (default 365) days ago are not exported and their outputs are deleted,
  as are outputs whose source is gone. This bounds the index (the default was 90 days until 2026-10-27). It is by modification time, so a session you resume comes back.
- **Safe to run:** one exporter at a time (a lock in the output directory; a second one exits 3, so `qmd-refresh` fails clearly if a
  standalone export is running). An output is reused only if it was rendered from the same source file (the state file records
  which), so when one of two files with the same session id goes away the other is re-rendered, not mixed up. A source that
  cannot be stat-ed counts as an error and suppresses pruning. Nothing is pruned from a source root that is missing or unreadable (an unmounted disk does not wipe the
  corpus), and the program refuses a non-empty output directory that it did not create (`.qmd-corpus` marker). Files are
  written whole and renamed into place. `--dry-run` changes nothing.
- The file names are what `qmd get qmd://sessions/<day>/<id>.md` and the skill's hits show.

## The notes collections and the Workshop SSD (personal)

Agent scratch lives on the Workshop SSD (`docs/agent-scratch.md`), and `~/tmp/<name>` is a link to `/Volumes/Workshop/macbook/tmp-home/<name>` for each subtree that moved. `~/tmp` itself stays a real directory for good. qmd's glob does not follow links (`followSymbolicLinks: false` in qmd 2.8.3, `dist/store.js`), so a collection at `~/tmp` stops seeing a subtree the moment it moves, `qmd update` marks its notes inactive, and the next daily cleanup would drop their vectors. So on the personal profile:

- `notes` is `/Volumes/Workshop/macbook/tmp-home`, pattern `*/*.md`. New scratch (`$AGENT_TMP`) and everything that moved is here.
- `notes-internal` is `~/tmp`, the same pattern, for what is still a real directory there. The links are skipped, so nothing is indexed twice.

The config is the same in every state, so nothing needs re-applying when more subtrees move. A moved note keeps its path inside the collection, so it reactivates under `notes` with its vectors. The work profile has no Workshop and keeps one `notes` collection at `~/tmp`. If the Workshop disk is not mounted the `notes` folder is missing and the cleanup is skipped (see the guard above).

**Known edge.** The cleanup guard holds the cleanup off when a collection has inactive documents and no active one left. If `~/tmp` ever holds no real directory with a `.md` in it, `notes-internal` trips that guard: the cleanup is skipped (nothing is lost). Fix: remove the `notes-internal` collection from `index.yml.tmpl` and apply.

## The work profile (axon-work-computer)

The same files land on the work Mac as on the personal one (the pin, `qmd-refresh`, `qmd-export`, the skill, the same models, the `qmd` wrapper and the scheduled refresh). Only `index.yml.tmpl` and `searching-with-qmd/SKILL.md.tmpl` render differently:
`notes` only if `~/tmp` exists there, and the repo collections are the checkouts that exist under `~/git` (`coordinator`, `retro`) instead of `/Volumes/Workshop/macbook/git`. `repo-dotfiles`, `sessions`, `claude-sessions`, `codex-sessions`, `recaps` are on both; `cursor-sessions` and `antigravity-sessions` stay personal-only (omitted from work's `index.yml`, work's rendered `SKILL.md`, and skipped by `qmd-export` when absent from `index.yml`). The sessions and
recaps are the work Mac's own; nothing moves between machines. Termux gets none of it.

**What leaves the machine.** Checked in the pinned `@tobilu/qmd@2.8.3` package (the unpacked `dist/`), on 2026-10-27:
- The only network call in qmd's own code is `getRemoteEtag` (`dist/llm.js:158-171`): a `HEAD` request to `huggingface.co/<repo>/resolve/main/<file>`, called from `pullModels` (`qmd pull`)
  to compare a model's ETag. It sends no document or query text. The URL is fixed to huggingface.co in qmd; `HF_ENDPOINT` is honoured only by the model downloader of the dependency.
- Model files are downloaded by `node-llama-cpp` from the same `hf:` URIs (the three in `index.yml`) during `qmd pull`, or by `embed`/`query` if a model file is
  missing. After that, search, embed and query run on the Mac; the index never leaves it.
- A search of `dist/` for telemetry, analytics, crash-report or similar code finds none. The only server code is `qmd mcp --http` (`dist/mcp/server.js`): it binds to `localhost`
  unless `QMD_HOST` says otherwise and checks `Origin`/`Host` against loopback (`origin-guard.js`, against DNS rebinding). Nothing starts it; the skill tells agents not to.
- Observed, not just read: while a real `qmd query` ran (models cached, 48 s), `lsof -i` was sampled every 0.3 s on the qmd processes (33 samples, 2 pids): **no sockets at all**.
- Not covered: the dependencies' own code beyond one look. `node-llama-cpp` can fetch llama.cpp release data from GitHub and compile when no prebuilt binary fits the machine; the Apple Silicon
  prebuilt (`@node-llama-cpp/mac-arm64-metal`) is in the package here, so that path did not run. Whether the work Mac is Apple Silicon is not known to this change.

**What the work Mac downloads.** All from public hosts, once:
- `mise install`: the npm package `@tobilu/qmd@2.8.3` and its dependencies from the npm registry (129 packages, about 200 MB unpacked; MIT/ISC/Apache/BlueOak licences). Install scripts run for
  `node-llama-cpp` (`postinstall`) and five `tree-sitter-*` grammars (`node-gyp-build`, which uses a shipped prebuild and only compiles if there is none).
- `qmd pull`: the three GGUF models from huggingface.co, 2.1 GB (`embeddinggemma-300M-Q8_0`, `qmd-query-expansion-1.7B-q4_k_m`, `qwen3-reranker-0.6b-q8_0`).
- If a corporate proxy re-signs TLS, `qmd pull` can fail on the certificate; `NODE_EXTRA_CA_CERTS` is the usual fix. Not tried on the work network.
  The model files can also be copied into `~/.cache/qmd/models` by hand under the same file names.

**What is stored on the work Mac, in plain text.** `qmd-export` copies the user and assistant text of Pi, Claude Code and Codex sessions (365 days) and the recaps to `~/.local/share/qmd-corpus`, and the index
(with embeddings) is `~/.cache/qmd/index.sqlite`. Neither is in the dotfiles repo or synced. Work conversations are therefore in one more place than before. Claude Code also keeps its own full transcripts (tool output included) in `~/.claude/projects` for 365 days instead of 30, through `dot_claude/modify_settings.json.tmpl`.

**The hourly job.** The work Mac gets the same launchd agent (`local.qmd-refresh`, [Scheduled refresh](#scheduled-refresh)): a recurring
background job on the employer laptop, on by default once the plist is applied, first run one interval after it is loaded.
- What it runs: `qmd-export` and `qmd update`; since ask #1452 not `qmd embed` or the daily `qmd cleanup` unless `qmd.refresh.embed: true` is set there
  (with it on: `qmd embed` if the pinned model file is already there, and once a day `qmd cleanup`,
  [Daily cleanup](#daily-cleanup); local SQLite work, no model, no network), as one `nice -n 10`
  heavy-gate job that waits for a quiet Mac. It never downloads: without the model it skips embedding (qmd downloads a model only in
  `qmd pull` or an embed/query that runs without it, and `qmd-refresh` checks the file first). No network, no new data leaves the Mac.
- What it costs (with embed on; with embed off, the default since ask #1452, it is the export and `qmd update` only, a few seconds of CPU): on the personal Mac 2 to 3 minutes, about 30 to 40 s of CPU and 1.9 to 2 GB peak RSS per hourly run, nearly every hour
  (long open Pi sessions are re-embedded whole). Disk: the daily `qmd cleanup` removes the old vectors that would otherwise add
  roughly 70 to 120 MB a day (on the personal Mac 3.5 s and 117 MB RSS once a day; it rewrites the index, so it needs free disk
  about the index size for a moment). The work Mac's numbers depend on its own sessions. The first run after `qmd pull` embeds the whole corpus
  (55 min on the personal Mac); run `qmd-refresh` by hand once, as in the steps below, so it is not left to a background tick.
- What it logs: `~/Library/Logs/qmd-refresh/`, one short block per run with qmd's counts and collection paths (no document text,
  no environment, no secrets), 14 days, 2 MB a day at most.
- Turn it off: `qmd: {refresh: {enabled: false}}` in `~/.config/chezmoi/chezmoi.yaml` (before the first apply, so it is never
  loaded, or later), then apply; `launchctl bootout gui/$(id -u)/local.qmd-refresh` stops it at once. The daily cleanup alone:
  `qmd: {refresh: {cleanup: false}}`, then apply `~/.config/qmd/refresh.conf`.

**Cost (embed on only).** Same as above, per machine. With embed on, the first `qmd-refresh` embeds the whole corpus: on the personal Mac 58,056 chunks took 55 min (about 18 chunks/s, 1.9 GB peak RSS). The work
corpus is its own size; `qmd-export --dry-run` and then the `qmd update` line of the first run show the document count. Everything above about `QMD_EMBED_CONTEXT_SIZE=506` applies unchanged:
a fresh work index has no old vectors, so the first `qmd-refresh` records `506` itself and no `--reembed` is needed. If the fork route (above) is chosen later, the work Mac would fetch from GitHub
instead of npm: that needs a fresh look from the work side.

**Apply on the work Mac** (Michael; scoped, as usual):

```sh
git -C ~/.local/share/chezmoi pull --ff-only
chezmoi --source ~/.local/share/chezmoi apply --dry-run --verbose ~/.config/mise/conf.d/qmd.toml ~/.config/qmd/index.yml ~/.config/qmd/refresh.conf \
  ~/.local/bin/qmd-refresh ~/.local/bin/qmd-export ~/.local/share/agent-harness/canonical/skills/searching-with-qmd \
  ~/.local/bin/qmd ~/.local/bin/qmd-refresh-scheduled ~/Library/LaunchAgents/local.qmd-refresh.plist ~/71_qmd_refresh_launchd.sh \
  ~/.claude/settings.json
chezmoi --source ~/.local/share/chezmoi apply ~/.config/mise/conf.d/qmd.toml ~/.config/qmd/index.yml ~/.config/qmd/refresh.conf \
  ~/.local/bin/qmd-refresh ~/.local/bin/qmd-export ~/.local/share/agent-harness/canonical/skills/searching-with-qmd \
  ~/.local/bin/qmd ~/.local/bin/qmd-refresh-scheduled ~/Library/LaunchAgents/local.qmd-refresh.plist ~/71_qmd_refresh_launchd.sh \
  ~/.claude/settings.json
                                      # 71 and the plist load the hourly agent (omit them, or set enabled: false, to leave it off)
mise install                          # npm package, about 200 MB
mise exec -- ~/.local/user_scripts/apply_harness_config.sh   # links the skill into Claude, Codex and Pi (needed after a full apply too)
qmd pull                              # 2.1 GB of models, once; only if you turn embed on (qmd.refresh.embed: true)
qmd-export --dry-run                  # how many sessions (Pi, Claude, Codex) and recaps it would write
qmd-refresh                           # export and update in one gate job (embed too only with embed=on, and then the first one is long)
qmd-refresh status
qmd search "something you know is in your notes"
```

A full `chezmoi apply` also works and re-runs the bootstrap once (the new work hash line in `run_onchange_after_10_mise_bootstrap`), which includes `mise install`. It does **not** reliably link the skill: the harness-config script hashes skill names from the source tree, where this skill has existed since #81, so on an up-to-date work Mac it is skipped. Run the `apply_harness_config.sh` line either way.

## Cost (measured 2026-10-26, this Mac, other jobs running)

`qmd search` 0.2-1 s, 120-180 MB, and it is the only search the skill hands out (ask #1452). The rest of this paragraph is what hybrid costs, kept for turning embed back on: `qmd query` cold 23-28 s and 5-5.5 GB RSS, repeat 5-10 s and 1.1-2.2 GB. Models 2.1 GB
on disk. No daemon runs unless someone starts `qmd mcp --http`; the scheduled refresh is a launchd job that exits after each run. QMD calls do not coordinate: concurrent calls each load their own
models (upstream issue tobi/qmd#942); the skill forbids `qmd query` and `qmd vsearch`, and a keyword search is cheap enough to repeat.

## Other harnesses

The skill is canonical, so Claude, Codex, Pi, Cursor and agy (Antigravity) list it too (one name and description line each, a fixed text; it does not change
between sessions, so it does not affect prompt caching). None gets a QMD MCP entry or hook.

Cursor and agy read the skill, and on the personal profile `qmd-export` and `index.yml.tmpl` now also index `cursor-sessions`
and `antigravity-sessions` (excluded from a plain search like the other session collections; pass `-c cursor-sessions -c antigravity-sessions`).
The work profile keeps `sessions`, `claude-sessions` and `codex-sessions` only. The skill's search steps are the same for all five harnesses.
