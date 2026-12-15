# Main audit

`scripts/main-audit.py` checks every first-parent update on `main` against the merge gate's
records. It is read-only and makes no model calls. It writes only private local evidence. It is
not scheduled and nothing runs it automatically.

## Commands

```
python3 scripts/main-audit.py collect --repo OWNER/NAME --base <sha> --tip <sha> --out <snapdir>
python3 scripts/main-audit.py check --snapshot <snapdir> --producer-id <github-user-id> [--log-root <dir>]
```

- `collect` is the only part that reads the network. It takes a bare clone, GitHub GETs,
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

Revert the commit that added the script and this page: `git revert <merge-sha>` through the
merge gate. Nothing is scheduled, so nothing else needs disabling.
