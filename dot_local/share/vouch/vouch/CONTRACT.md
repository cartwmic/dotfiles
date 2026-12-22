# Vouch contract

Vouch checks a UTF-8 report against local evidence. The author owns every edit.
The Python CLI uses the standard library. The CLI, T3 workflow and publication
gate are personal only. The work profile excludes this workflow.

## Before review

```
vouch check FILE [--sources INPUT ...] [--root DIR] [--scope TEXT] [--json]
```

This runs locally without a model or a submission. Exit 0 means no mechanical
errors. Exit 1 means fix the reported errors. Exit 2 means incorrect usage.
JSON includes the verdict and errors with one-based line, column, kind and detail.
An omission or missing input belongs to the whole report and points to line 1.

- Cite local evidence as `path:line` or `path:first-last` with inclusive bounds.
  A path needs a slash, a dot or a declared source name. Write citations in
  prose. The check skips fenced examples and inline code spans.
  Use `--root` for repository-relative paths. Otherwise citations start in the
  report folder and may use a unique declared basename or the working directory.
  Relative source arguments start in the working directory unless a root is set.
- Use straight or curly double quotes for literal text on one line. The words must
  occur in a cited span on that line or, without a local citation, in a declared
  or cited source. A quote without supporting evidence fails.
- Name every declared input, including excluded ones. Explain exclusions for the
  reviewers. Use snapshots for web evidence and include scope files as sources.
- Equations use multiplication and division before addition and subtraction.
  Mark a count breakdown with a total or repeat the unit in each part.
  For Markdown or HTML table totals use Total, Sum, Grand
  total or Whole step as the header or row label. Use consistent units. Division
  rounds to the displayed precision. Complex formulas, mixed units, the meaning of
  a headline and the adequacy of the source list still need review.

## One submission

Start the `vouch` workflow with `name`, absolute `file`, `writer`, T3 project ID
in `project`, and `bar` (`personal` or `shared`). Supply the request in `scope`,
the evidence paths in `sources` and optional `instructions`, `projectPath` (root)
and `notifyThreadId`. Both `scope` and `sources` must be non-empty. Legacy `contextPaths` adds one file per line to the declared sources. Project ID
syntax is checked locally. T3 resolves the project when starting a reader.

A page fails only for something misleading: a false claim, or a hidden risk or
omission that would change the reader's decision. Everything else a reviewer
says is a note. Notes are listed and never block. Designs and plans go out as
drafts and do not come here.

1. The workflow adds `--by WRITER` and `--reviewers JSON` to the check: the name
   and model of every reviewer in the seat table, whoever wrote the page.
   Mechanical errors stop it before any reader starts.
2. One fresh read-only thread per reviewer runs in parallel. Each answers both
   questions: is anything false, and is a risk, constraint or contrary evidence
   hidden or left out? It returns `file_sha256`, `unread` (what it could not read)
   and `findings`. A finding has `kind` (`false-claim`, `hidden-risk` or `note`),
   `section` and `detail`. The two blocking kinds also say in `misleads` what a
   reader would wrongly believe or decide.
3. A reply counts only in exactly that form: no other field, every text filled,
   this digest and an empty `unread`. T3 refuses a wrong shape when the reviewer hands
   it over and asks for a corrected one. `judge` refuses the rest. Nothing is guessed
   and the reviewer is not asked again, because that could hide what it said: the
   outcome is `reviewer-failed`, the page is not signed off, and it is not a round.
   This holds for a reply with nothing but wording notes too. Only a reader that never
   started or was cut short is asked once more, in a fresh thread.
4. The workflow passes every try, by reviewer name and with each `model` and
   `reader` thread ID, to `vouch judge FILE --submission ID` on stdin. This local
   interface trusts the workflow and local record store. It refuses a missing or
   extra reviewer, another model, a thread that wrote the file or already read it,
   stale inputs and repeat submissions. It prints `round`, the recorded reviews of
   this path since it last signed off, this one included (0 when a reply could not be
   counted; a review cut off before both its records were written does not count),
   `faults`, the tries that could not be counted, and `unread`.
5. `unread` holds every such try on this path, from earlier submissions too, with its raw
   reply, or only its thread ID when T3 refused it. Each result lists them first, as
   `unread-reply`, until the lead has read them and runs
   `vouch read FILE --submission ID --by WHO --found misleading|notes|nothing`.
6. A reply that stopped a review (`stops`) also blocks every later sign-off of this path
   until then. After `notes` or `nothing` the last clean review counts, with no rerun.
   After `misleading` the page stays blocked until its text changes. A try that was cut
   short and then repeated is listed but blocks nothing. An owner waiver still counts.

The result includes `passed`, `outcome` (`passed`, `blocked`, `reviewer-failed` or
`check-failed`), `rounds` (one when a review was recorded, else zero), `findings`,
`cached`, `summary` and `verifyExit` (-1 when verification did not run). A passed
run lists its notes in `findings` and `summary`.
A section with no blocking finding in the preceding submission can be reused. A
blocking finding about the whole report (`global`) clears no section.
Section IDs are first line numbers, split at Markdown or HTML headings. The
start line and section bytes must match. Any change to a cited or declared source
hash, source inventory, root, writer, reviewers, project, bar, scope text or instructions
invalidates the cache. Every reader still checks the report as a whole.

## Delivery

Require exit 0 and boolean `sign_off: true` from `vouch verify --json FILE`.
Verification checks the latest submission for the absolute path, current bytes
and all source hashes. A missing source, changed bytes or incomplete submission
blocks delivery. Old command-only records require a new submission.

Publish with `shartifact-publish --title TITLE --sign-off FILE`. The publisher
and hook check the path in the first-line marker and the exact SHA-256 of the
body against the verifier. A draft uses `--draft FILE` and visibly starts with
`[UNVOUCHED] `. Removing the prefix requires sign-off.

## Other levels and commands

```
vouch add FILE --by WHO --level LEVEL [--dir DIR]
vouch run CHECK FILE [--by WHO] [--dir DIR] -- COMMAND...
vouch lower FILE LEVEL --by WHO --reason TEXT [--dir DIR]
```

`add` records a writer and the initial level of the bytes. `run` substitutes
`{file}`, records the command exit and keeps the last 16384 bytes of output.
It refuses a writer of these bytes (trimmed, case-insensitive) or changed bytes.
Command checks can satisfy precision at `answer` level. They cannot grant
`sign-off`, which needs mechanical, precision and recall for one submission.
`lower` requires a reason and refuses failures. Only lowering can reach
`read-only`. Neither lighter level permits final delivery.

## Owner waiver

`waive` lets the owner accept the failed checks of one file at level `sign-off`, without changing any record that failed.

`vouch waive FILE --by owner --decision ASK_ID --reason "..."` appends one `waive` record: `{"t":"waive","fp","submission","decision","reason","answer_sha","by":"owner","at"}`.
It is refused (exit 1, or 2 for a missing `--decision`/`--reason`, nothing written) when:
- `--by` is not `owner`, or names a writer of the bytes;
- the file has no `sign-off` content record for its current bytes, or any of its checks has not run on those bytes;
- the ask does not hold Michael's own answer (`ownerAnswerFault` in the coordinator's `04-owner-answer.ts`, with an absent or null `answered_by` refused too): its state is not `answered`, `relayed` or `decided`, it has no answer time or words, `answered_by` is not exactly `michael` (or, for a native 32-hex T3 decision card, not `Main` or `owner`), or `closed_by` starts with `t3:`;
- the owner's answer itself does not contain the file's full SHA-256 (or, for a native T3 decision card, a bounded 32–64 hex prefix of it in the picked choice slug, such as `waive-<34-hex>`): the option he picked (its title or consequence), his Other text, or his answer. The question, the summary or an option he did not pick naming it is not enough, so a "no" to a question that names the SHA-256 does not waive;
- the owner's choice is a refusal: the picked option's title, his Other text or his answer starts with a negative key (`no`, `reject`, `deny`, `stop`, `hold` or `cancel`; the first word, lower-cased, punctuation removed; for native T3 choice slugs, the segment before the first `-` is read, so authors must name choice keys plainly), even when it names the SHA-256. The picked option's consequence is not read for this;
- no choice of the owner's that names the SHA-256 starts with an affirmative key (`waive`, `yes`, `accept` or `approve`; the first word of the picked option's title, his Other text or his answer, read the same way). A picked "Do not waive <sha>" or "Keep the findings blocking on <sha>" fails closed;
- the owner's Other text, when he typed any, does not itself start with an affirmative key (read the same way). "Actually, keep it blocked" and "I waive it" are refused, even with the picked option naming the SHA-256;
- the ledger cannot be read.

`answer_sha` is the SHA-256 of the answer words (the picked option, the Other text, the answer, and any native T3 `reason` stored as `detail` — which is bound against tampering without affecting choice matching or `other_affirmed`), each written as its UTF-8 byte length, a colon, the bytes and a newline.

`verify` counts a `waive` record only for the current submission with unchanged evidence when every one of these holds at each verify: its `fp` is the file's current SHA-256; the level is `sign-off`; `by` is `owner` and no writer is the owner; every check the level needs has run on these bytes; and a fresh read of the ask passes the same owner-answer rule, is not a negative answer, names the SHA-256 in an affirmative choice, has Other text (if any) that starts with an affirmative key, and gives the same `answer_sha`.
Otherwise the file is not signed off. A waived file lists its failed checks as before. Changing one byte makes the file `bytes-changed`.

### Ledger port

The ask is read by the `Ledger` port (`vouch_actions.py`). `OwnerLedger` (`vouch_ledger.py`) routes exact 32-hex run IDs (including all-digit ones, never falling back to SQLite) to `T3DecisionLedger`, routes 1–31 ASCII decimal digit IDs to `SqliteLedger`, and rejects longer decimal strings (direct `SqliteLedger` calls remain unchanged).
- `SqliteLedger` opens `$XDG_DATA_HOME/coordinator/ledger.sqlite`, or `~/.local/share/coordinator/ledger.sqlite` when XDG_DATA_HOME is unset, with `mode=ro`, reads one `asks` row, and parses its `options`.
- `T3DecisionLedger` calls `t3 workflow show <run_id> --json` (read-only, without opening `statev2.sqlite`) and cross-checks `agent-ops/workflows.jsonl` (strict `\n`-delimited JSONL) and, when `answeredBy == "Main"`, `agent-ops/decision-cli.jsonl` under `$XDG_STATE_HOME` (or `~/.local/state`).
There is no override variable. The paths follow HOME, as the vouch records do, so a chosen HOME adds no new way around the gate; `change` and `merge-gate` run with the host's HOME.
The ledgers are never written. Any read, decode, payload, or log-corroboration failure raises `LedgerError` with a fixed safe `cause` code (such as `t3-exec-error`, `t3-exit-error`, `t3-invalid-json`, `t3-result-invalid`, `workflows-missing`, `workflows-mismatch`, or `decision-cli-missing`), and the file is not signed off. On refusal, `vouch.jsonl` records `why`, the validated `decision` id (omitted when invalid), and (when present) the safe `cause` on `waive`, and (when a stored waiver was rejected) `waive_fault` plus the validated `decision` id on `verify` — never raw file paths or command output.

### States and `verify --json`

`verify --json FILE` prints one JSON object on stdout for every state and exit code; hints go to stderr:
`{"file","sha256","level","state","failed","lacking","waive","sign_off"}`.
- `state`: `passed`, `waived`, `lowered`, `failed`, `not-recorded` or `bytes-changed`.
- `failed`: checks whose latest record for these bytes failed. `lacking`: checks that never ran on these bytes. A name is in at most one list. Both are empty when only an unread reply blocks.
- `waive`: the waive record, or null.
- `sign_off`: true only for `passed` or `waived` at level `sign-off`. This is the one sign-off rule; every caller reads it and nothing else.
- Exit 0 for `passed`, `waived` and `lowered`; 1 for the rest.

## Records and measures

The append-only `<dir>/.vouch/records.jsonl` defaults to the report folder.
Content, command and lowering records retain the kit format. Mechanical checks
record evidence and scope hashes, section hashes, errors and the submission ID.
`judge` appends one `precision` record, failed by any false claim, and one `recall`
record, failed by any hidden risk. Both hold the readers (name, model, thread),
the cleared sections and every finding, notes included. It also appends an
`unusable-reply` record for each try that had a thread and could not be counted, and
`read` appends a `read` record. A torn final line is ignored
with a warning and removed on append. Other malformed JSON fails closed.

Each command and workflow writes to
`${XDG_STATE_HOME:-~/.local/state}/agent-ops/vouch.jsonl` (override with
`VOUCH_LOG`). Workflow rows include elapsed time, document name, `page` (the first
12 hex digits of the SHA-256 of its absolute path), submission, outcome, blocking
finding kinds, `notes`, reused section count, `reviewers`, `failures` (each try that
could not be counted: `reviewer` and `reason`), `unread` (how many replies wait to be
read), `error` (why the workflow itself stopped)
and `round` (0 when no review was recorded). They also go to `workflows.jsonl`.

Change course if one misleading page passes, or if checks take more than 2 rounds
on average over 10 pages. This prints the average, how many runs stopped because a reply
could not be counted, and how many of those held only wording notes (`--found notes`). A
page counts once each time it goes through the check, with its last round. Runs without a
review are left out of the average.

```
jq -nR '[inputs | fromjson?] as $all
  | [$all[] | select(.action == "workflow" and .round > 0)] as $r
  | [$all[] | select(.action == "workflow" and .outcome == "reviewer-failed") | .submission] as $stops
  | [range($r | length) as $i | first($r[$i+1:][] | select(.page == $r[$i].page)) // {round: 1}
     | select(.round == 1) | $r[$i].round][-10:]
  | {pages: length, average_rounds: (if length > 0 then add / length else null end),
     stopped_by_a_reply: ($stops | length),
     only_notes: [$all[] | select(.action == "read" and .found == "notes" and IN(.submission; $stops[]))] | length}' ~/.local/state/agent-ops/vouch.jsonl
```

To undo, revert the merge with `git revert -m 1 MERGE_COMMIT`.
