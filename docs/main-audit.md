# Main audit

`scripts/main-audit.py` has four commands. `collect` and `check` check every first-parent update on
`main` against the merge gate's records. `live-hash` reports when the files on this host drift from
`origin/main`, and `repo-settings` compares live GitHub repository settings against `expected.toml`;
a systemd user timer runs `live-hash` and `repo-settings` once a day (see [live-hash](#live-hash) and
[repo-settings](#repo-settings)). All four are read-only and make no model calls. They write only
private local evidence (and `live-hash` fetches the remote-tracking ref). Nothing else runs this script.

## Commands

```
python3 scripts/main-audit.py collect --repo OWNER/NAME --base <sha> --tip <sha> --out <snapdir>
python3 scripts/main-audit.py check --snapshot <snapdir> --producer-id <github-user-id> [--log-root <dir>]
python3 scripts/main-audit.py live-hash [--ref origin/main] [--repo ~/.local/share/chezmoi] [--home ~] [--config FILE] [--no-fetch] [--log-root DIR]
python3 scripts/main-audit.py repo-settings [--expected FILE] [--log-root DIR] [OWNER/REPO]
```

- `collect` is the only part that reads the GitHub API. It takes a bare clone, GitHub GETs,
  `t3 workflow list` and `show` reads, and byte copies of the journal and the waiver source.
  It writes `manifest.json` last. An interrupted collect leaves no manifest.
- `check` reads only the snapshot and the local Git clone. It contacts nothing.
- `--producer-id` is the GitHub user ID the gate must post statuses as. It is an identity to
  compare, not an approval. The audit never learns the expected ID from statuses or journal rows.
  A status whose creator is not this ID is a foreign status even when `github/producer.json` does
  not match it. A mismatch in that file adds `producer-unverified`. The command exits 2
  unless it also finds a discrepancy, which takes precedence and gives exit 1.

Environment for `collect`:

| Variable | Use |
|---|---|
| `MAIN_AUDIT_JOURNAL` | Gate journal path. Default `$XDG_STATE_HOME/agent-ops/workflows.jsonl`. |
| `MAIN_AUDIT_RECORDS_DIR` | Colon-separated directories of local change records (`*.json`). When several directories are supplied, snapshot filenames include the directory index. |
| `MAIN_AUDIT_WAIVER_SOURCE` | Waiver merge-audit file. Unset means the source is absent. |

## live-hash

`python3 scripts/main-audit.py live-hash` checks the files on this host against `origin/main`. A
*target* is a file chezmoi installs into the home folder. The *live* copy is the file there now. The
*expected* copy is what chezmoi would write from a clean export of `origin/main`.

What it does, in order:

1. Fetches `origin/main` (`git fetch origin main`, the remote-tracking ref only; `--no-fetch` skips
   this). Its branches, index and working tree are never touched.
2. Exports that commit into a temporary folder. Every archive external's URL is replaced by a local
   `.tar.gz` that holds one empty file per `include` pattern (`**` becomes `f`, `*` becomes `x`), under the
   table's `stripComponents`. So no network is used, and the file that names the externals still renders.
   Externals are not compared (step 3 leaves them out).
3. Asks chezmoi for every target (`managed`, then `dump`) with a copy of the chezmoi config whose
   `hooks` block is removed. The config is converted by chezmoi itself. A read never runs a hook.
   Every chezmoi call runs with `HOME` set to `--home`, the XDG folders unset and a closed proxy, so
   `.chezmoi.homeDir`, `stat` and `glob` read the home under test and nothing reaches the network.
4. Hashes each live target and compares it with the expected copy. A file is compared by the
   sha256 of its bytes and its executable bit. A symlink is compared by the sha256 of its target.
   A live file that is not a target gives no finding.

Findings, one line each: `differs` (content or executable bit), `missing` (no live copy) and
`type-changed` (a file where a link should be, a link where a file should be, or a folder). Then a
line per unreadable target and per skipped template, then the summary `checked N, drift M, ref <sha>`.

Flags: `--ref` (default `origin/main`), `--repo` (default `~/.local/share/chezmoi`), `--home`
(default `~`), `--config` (default the first of `~/.config/chezmoi/chezmoi.{yaml,yml,toml,json}`),
`--no-fetch`, `--log-root` (default `~/.local/state/main-audit`). `--home` and `--config` exist for
tests and for another home; the timer uses the defaults.

**Exit codes**, in the same order as `check`:

| Exit | Meaning |
|---|---|
| 0 | No drift, every target was read, and every skipped template is in the expected skipped list below. |
| 1 | Any drift. Drift takes precedence: a run that also skipped or could not read something still exits 1. |
| 2 | Nothing drifted, but the run could not finish, a target was unreadable, or a skipped template is not in the expected list. Never a clean 0 when incomplete. |
| 3 | Usage error. Nothing is logged. |

**Owner ruling #6299** (2026-12-16, design-principles §13), quoted in full on the exit rule:

> exit 0 when the findings are empty and every skipped target is in the reviewed set {models.json, pi-sub-bar-settings.json, codex-seat-manifest.json} (skipped <= EXPECTED_SKIPPED). Any other skipped target still exits 2, any drift still exits 1, and every run logs skipped_count and skipped_paths.

The Codex seat cleanup later retired `codex-seat-manifest.json`. The two remaining templates in `EXPECTED_SKIPPED` are `models.json` and `pi-sub-bar-settings.json`. A clean omarchy home skips only those two and exits 0. The log records `skipped_count` and `skipped_paths`.

**What is not compared (skipped or left out):**

- `modify_` and `create_` targets. Their content is computed from the live file at apply time, so the
  live copy is not a fixed copy of `origin/main` by design.
- Run scripts, externals and directories. They are outside the check.
- Encrypted sources (`encrypted_`). Dumping them would run age or gpg.
- Templates that could run a command, reach a secret store or read something other than local files.
  The check renders a template only if every identifier in its actions is on a read-only list (`SAFE`
  in the script: Go's keywords and builtins, plus the sprig and chezmoi functions the repo uses). Any
  other name, such as `output`, `onepassword*`, `pass*`, `decrypt` or a new function, skips the
  template. A `template` or `includeTemplate` whose name is not a literal, or names nothing readable,
  also skips it (it fails closed). A skipped template is never rendered, so nothing runs.
- A binary file: its contents are read with `chezmoi cat`, not from the JSON dump.

**Expected skipped list**:

| Target (on this host) | Why it is skipped |
|---|---|
| `~/.pi/agent/models.json` | Calls `env` and `output` (a command and an environment read). |
| `~/.pi/agent/pi-sub-bar-settings.json` | Calls `output` (a command). |

Count: 2. These are the only skipped targets on a home built from this commit (a scratch run with `--home` on an
empty folder lists exactly these two). The set is `EXPECTED_SKIPPED` in `scripts/main-audit.py`, and the
script's keys are the home-relative names. Owner ruling #6299 (design-principles §13): a run
whose only skipped targets are these two exits 0 when nothing drifted and nothing was unreadable. Any other
skipped template exits 2 and logs `error.stage` `skipped`. A skipped target that is not in this table means
the skip rule is hiding more than expected: change course (see the measures). `test_live_hash_pure.py` checks
that the repo's skipped templates are exactly these two; `test_live_hash_journey.py` checks their destination
names and that a run whose only skips are these two exits 0.

**Empty templates.** A template that renders nothing (and has no `empty_` in its name) is listed by
`managed` but omitted from `dump`. The check reads it with `chezmoi cat`: exit 0 and no bytes means the
target is absent, because chezmoi would remove it. This was proven on chezmoi 2.74.1 (the version on
the machine where it was built). The journey test checks it on the installed chezmoi and fails loudly if
a future version changes it.

**Log.** Every run that gets past the arguments appends one line to `<log-root>/live-hash.jsonl`
(mode 0700 folder). The keys are `ts`, `ref` (the sha, or `null` when the ref did not resolve),
`checked`, `drift`, `exit`, `duration_ms`, `unreadable` and `unreadable_paths` (`{path, reason}`),
`skipped_count` and `skipped_paths`. `skipped_count` is the count of skipped templates, reviewed ones included, and
`skipped_paths` lists each one in full. `error` is `null` when the run finished, every target was read, and
every skipped template is in the expected list above. Otherwise it is `{stage, detail}`, set on every exit 2
and on any exit 1 that also had unreadable targets or a skipped template outside the expected list. Stages:
`fetch`, `ref` (the detail names the ref asked for), `export`,
`config` (the detail names the path), `chezmoi-missing`, `managed`, `select-empty`, `dump`, and the
pure stages `unreadable`, `skipped` (a template outside the expected list) and `empty-expected`. `internal` is an unexpected Python error: the
run still exits 2 (never Python's 1, which reads as drift), logs `internal`, and prints the traceback to
stderr, which the journal keeps. A command that runs longer than 240 s fails its stage, so the run logs
it before systemd's 390 s start limit kills the unit. If the log folder cannot be written, the run prints
`live-hash: log:` to stderr and exits 2.
Details are capped at 200 characters and never hold file contents or rendered output. Paths only, no
contents.

**Reading a failed run.** Read the last line of `~/.local/state/main-audit/live-hash.jsonl`, or run
`journalctl --user -u main-audit`. The `error.stage` names the step that failed.

**Timer and host.** `main-audit.timer` runs `main-audit.service` daily at 09:00 UTC. The service runs
`/usr/bin/python3 -I ~/.local/share/chezmoi/scripts/main-audit.py live-hash`. A failed run (exit 1 or 2)
fails the unit, so `systemctl --user --failed` shows it. Nobody gets a message about a
drift. The second step below does send one. It is installed only on personal Linux (`mainAudit.enabled`, default on there). The loader
(`run_onchange_after_97_main_audit_systemd.sh.tmpl`) enables the timer only when the `main-audit` row of
`schedule-approvals.yaml` is enabled and lists this host. Applying the change does not run the check:
the timer starts the first run.

**Second step.** While the agent host follows this computer (`agentHostSync.follow`), the same service then runs `agent-host-sync compare` ([agent-host-sync.md](./agent-host-sync.md)), also after a
drift. When the two differ, or the agent host could not be read, it sends one message to the Coordinator thread. Exit 1 or 2 of either step fails the
unit. The comparison takes at most a minute and has its own log.

**Way back.** Set `enabled: false` on the `main-audit` row and run `dotfiles-apply` (the loader stops
the timer), or revert the merge commit.

**Measures.** Log line above. Change course on: a `drift` count that names a file
chezmoi itself rewrites at apply time (a false alarm); any exit 2 (the audit could not finish), read the same day, since a look costs minutes and a day it did not finish leaves drift on main unseen until it runs again; a `skipped_paths`
entry not in the expected table above.

**Tests.** `tests/main-audit/test_live_hash_pure.py` runs the comparison, selection, skip rule,
dump-entry and exit rules on fixed tables with no mocks. `tests/main-audit/test_live_hash_journey.py` runs
the real command on a scratch git repo and a scratch home. It skips, and says so, where chezmoi is not
installed.

## repo-settings

`python3 scripts/main-audit.py repo-settings [--expected FILE] [--log-root DIR] [OWNER/REPO]` reads a
GitHub repository's live settings through `gh` and compares them with the expected values in
`~/.local/share/repo-settings-check/expected.toml` (or `--expected`). When `OWNER/REPO` is omitted, it
checks every repository table in the expected file. Each run appends one JSON line per repository to
`<log-root>/repo-settings.jsonl` (default `${XDG_STATE_HOME:-~/.local/state}/main-audit/repo-settings.jsonl`).
Exit 0: every value agrees. Exit 1: a value differs or could not be read. Exit 2: wrong usage, unreadable
expected file, missing table, or unknown setting key. `main-audit.service` runs it daily after `live-hash`.
Tests: `tests/main-audit/test_repo_settings.py`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | At least one update checked, every check verified, no discrepancy. |
| 1 | Any discrepancy, even if something is also incomplete. |
| 2 | Incomplete or unverified, with no discrepancy. An empty range counts here. |
| 3 | Usage error, or a snapshot file is missing, does not match its manifest hash, or is not listed in the manifest. Each bad path is logged as an `incomplete` event with its expected and observed hash, and the run is still recorded in `run.json`. Nothing is judged. |

Escalate only `foreign-status` and `forged-record`. `check` prints one line for that and sends
nothing.

## Logs

Each `check` run writes `<log-root>/<run-id>/events.jsonl` (one line per finding) and `run.json`
(revisions, counts, record directories, journal digest and window, exit). The default log root is
`~/.local/state/main-audit`, mode 0700. Logs include private source paths. They omit raw messages and credentials.

## What each check does

- **Range:** the tip must not move during collect. Updates are the first-parent commits from
  base to the tip, then any post-tip updates. Git gives the list. No counts are hard-coded.
- **Link:** a commit must map to exactly one merged PR with the same merge SHA. Commits with no
  PR are `uncovered-update`. A disagreement between the commit lookup and PR detail logs
  the differing fields and references both sources.
- **Gate run:** the merge-gate run for the PR must be found. Missing gate evidence is reported
  as `no-gate-run` (unverified), not as proof of an admin merge. If discovery is incomplete
  and more than one run parsed, the gate step also reports `ambiguous`.
- **Record, head, base, content:** the gate's `check-record` result must be a complete object.
  The approved head and base must match the PR head and the actual first parent. The diff bytes
  of the approved change and the landed commit must match exactly, with index lines included.
- **Statuses:** every `merge-gate/*` status must come from the pinned creator ID and be logged
  by the journal. A visible status with no journal row is a foreign status when the journal is
  complete and the status falls inside the journal window. It is unverified when the journal is
  incomplete, or the status falls outside the window. A journal `foreign-status` row is always a
  foreign status, even from an incomplete journal. Page completeness gates only `forged-record`.
  A journal row is forged when its `id`, `state` and `context` match no status on the head's
  complete pages, so a reused non-gate ID or a flipped state is caught. A missing or naive
  timestamp is unverified, never a crash or a discrepancy.
- **Waiver:** only for a merge with no gate run. The waiver source gets the same completeness
  test as the journal: no rotated sibling and no failed read. An incomplete source is
  `incomplete`, never a missing waiver. Exactly one matching row is needed, with no reused IDs.
  A matching row never grants authority.
- **Plane key:** the key comes from the PR body's `Plane:` lines. A gate run adds its
  completed `resolve-plane-key` results, its `payload.planeItem` (when the show output has one),
  the change record's `planeItem` and the journal's `moved` rows. Keys that disagree are a
  conflict. Without a gate run, only the PR body's keys are used.
- **Closure:** require one successful gate run for the PR. Between the merge (exclusive)
  and that run’s end (inclusive), require one successful journal move and one Plane change
  to a completed state for the same item. Plane can record the change after the journal
  entry. Compare deployment readback with the actual Plane timestamp. An ambiguous match
  or a missing or invalid readback stays `closure-unverified`. A failed readback or one
  after closure gives `premature-closure`. Only a successful readback by closure passes.
  No grace period is applied.
- **Contract, deploy:** each is checked only where its source exists. Missing sources stay
  unverified.

Incomplete reads, truncated output and unreadable sources are never a clean result.

## Limits

- Run on the host that posts the gate statuses. Another host's journal may be missing
  legitimate posts. Let the merge run finish before interpreting a missing gate record.
  Only completed runs appear in the lookup.
- The manifest can reveal accidental changes to captured files. It excludes the bare Git
  clone and has no independent signature. Store the snapshot in a trusted directory.

- Plane is read through the existing plane-sync client (read-only GETs: project states and
  paginated activities). If the client, its key or a page is unavailable, that key is a failed
  read and its closure check stays unverified.
- Not collected yet: the contract journal, the versioned contract copy, the deploy readback and
  the authenticated Plane witness. Their checks stay unverified. The collector can read a
  waiver file when configured. It cannot establish waiver authority from that file alone.
- Plane activity pages are complete only when the page says `next_page_results` is `false`.
  A missing or non-boolean value is incomplete. A project's states and issues are read once per
  `collect` run, not once per key.
- A shared GitHub account cannot prove which process posted a status. The escalation remedy is
  a dedicated GitHub App.
- Live protected-ref behaviour (base moves, a stop during merge, a deploy regression) is not
  simulated here. It belongs to the gate's own proof.

## Undo

Two ways back. To stop the daily timer, set `enabled: false` on the `main-audit` row in
`dot_config/private_agent-harness/schedule-approvals.yaml` and run `dotfiles-apply` (the loader then
disables the timer). To remove the change, revert the commit that added the script and this page:
`git revert <merge-sha>` through the merge gate.
