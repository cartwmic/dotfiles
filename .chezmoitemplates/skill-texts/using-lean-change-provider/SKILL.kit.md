---
name: using-lean-change-provider
description: Use when driving a lean-change run with the agent kit's `workflows` command: explore, approved intent, implement, verify with digest-bound checks, and (profile b) one fresh-context intent check and one fresh-context diff review.
---

# Using the lean-change provider

lean-change checks; it does not work. You do the work and append records. The provider refuses
a transition until the records for it are complete. Load the `using-loop-engine` skill for
the commands (`start`, `show`, `append`, `event`). The `workflows` command fills in `--database` and `--config`; pass them only to use another catalog or settings file.

Who approves a run's intent is decided outside the kit. By default the owner does, in their own words. If the user's instructions name someone else to approve this repo's intents, treat those instructions as a standing grant: that approver approves by recording a delegation (`basis` `standing-grant`) that cites the instructions, or the decision they rest on, and quotes the user's words (see the Delegated path below). "The owner" in this guide always means the user. The kit's `owner-decision` gate is the same either way.

Two profiles, one provider: **b** has an intent check and a review state, **c** has neither. The profile is frozen at start.
The old-vs-new check is on by default in both (see its section below).

## Start (owner confirms first)

Starting a run is an owner decision by default. Where the repository's own instructions say who may start a run (for example the repository's root `AGENTS.md`), they win; otherwise this section applies. Before `start`, show the owner: the profile file path and its
sha256, the repository path and base, the provider binary version, and what you will build.
Wait for their go. Never swap the profile. A lead holding a delegated approval that covers this run (`using-loop-engine`'s `references/agent-usage.md#delegated-approval`) may start without waiting and cites that approval in the start report. Ask the owner when no delegation covers the step, or the step adds, drops or changes an approved outcome.

```sh
lean-change setup --profile b --repo /abs/repo --principles /abs/design-principles.md > /abs/profile.json
lean-change setup --profile c --repo /abs/repo > /abs/profile.json     # no review
lean-change setup --profile c --repo /abs/repo --proof-path tests --proof-path ':(glob)**/*_test.go' > /abs/profile.json
shasum -a 256 /abs/profile.json
workflows start change - --run-id RUN --label "label" < /abs/profile.json
```

`setup` freezes the Git worktree root, even when `--repo` names a subdirectory; a profile that names
a subdirectory is refused at verify and review. `--proof-path P` (repeatable) names each directory or file that
holds the tests or journeys: a git pathspec relative to the repository root, such as `tests` or `:(glob)**/*_test.go`.
With none, the old tree is the bare base; see the old-vs-new check below.
The settings file (`~/.config/workflows/workflows.toml`) names the program `change` with the `lean-change` wrapper as its command, so a run is started as `start change`. `start lean-change` is refused with `unknown-workflow`.
Keep every file the run produces (profile, database, config, verification, packet) in a work directory
`$WORK` OUTSIDE the repository: a new file inside it is an edit and makes the verification stale.
Run `workflows show RUN` (the default view, or `--view full`) before every write and after every transition: it gives the state's instructions and the
events you can request. The kit refuses a write to a run you have not looked at: an `append`, `event` or `terminate` after `start` is `rejected` with `run-not-observed` (exit 1, nothing written) until you have run `show`. Run `show` and send the same call again. `show --view status` is not a look. A completed `event` or `terminate` clears the look, so after each `event` run `show` again before your next write; an `append` does not clear it, so several appends in a row need one look. A `show --view full | lean-change ...` pipe is a look. Any other refusal names what is missing; fix that, do not argue with it.

## The loop

1. **explore.** Read the repo and the request. Append the intent, then request `intent-ready`:

   ```sh
   workflows append RUN intent '{
     "author": {"name": "you", "kind": "agent"}, "goal": "...", "constraints": ["..."], "hard": false,
     "criteria": [{"id": "c1", "statement": "...", "check": {"argv": ["sh","-c","pytest tests/x.py"], "timeout_ms": 120000},
                   "old": {"expect": "fails"}}]}' --record-id intent-1
   ```

   Every criterion also needs `old`, the old-vs-new expectation described in its section below.

   Write the goal, each criterion statement and each `old` reason for a technical reader who does not know this project, the change or the agent kit: the outcome map at the end shows them exactly as written. Say what the change does before how it is checked. Explain a project name the first time it appears, or leave it out. Use short sentences. A command, path or string a check depends on stays exact. Apply the no-ai-slop skill to every sentence before `intent-ready`. If that skill is not installed, tell the owner and write plainly without it.

   Every criterion needs a command that fails when the criterion is not met and passes when it is.
   Before `intent-ready` (profile b, whose setup froze a principles file), add one constraint per section of that file: "§N applies: cN" or "§N n/a: reason".
   Cover edge cases with extra criteria, not prose. Set `hard` true only when the work needs a plan.
   Each new intent gets a new record id (`intent-2`, ...); the latest one counts.
   **Intent check (profile b).** Before `intent-ready` have the draft checked once by a reviewer who has not seen this work
   (a fresh session or a different model). Give them the packet unchanged:

   ```sh
   workflows show RUN --view full | lean-change intent-packet > "$WORK/intent-packet.md"
   ```

   The reviewer returns one JSON object, after piping it through `lean-change review-check --kind intent-check` (the packet says so); append it as kind `intent-check`. `append` refuses an intent check that fails that same check and names the fix, so you never get a record you cannot edit. Each question they could not settle from the
   intent fails with a finding whose text is a concrete question for the owner. The kit records one intent check per
   run, the first well-formed one; a later one cannot replace it. The check carries `findings_schema: 1`: each finding has a
   `severity`, and only an effectively-blocking finding needs a disposition (see the review below). For each such finding, either change the intent (`fixed`, and append a new intent record
   that carries the fix) or reject it with a reason that names the failed test (see the four tests below). A `criteria-gap` finding names a delivery
   that passes every check yet misses the goal; fix it with a criterion whose check fails for that delivery. A `principles-gap`
   finding names a principles section that applies and has no criterion or constraint; fix it with that criterion or constraint. Append one
   `finding-disposition` per effectively-blocking finding, with `review` set to the `intent-check` record id. Notes need none. The check runs once per run; a later revision is not re-checked.

   **Triage each finding on four tests** before you fix or reject it, whoever raised it: a person, a bot or a reviewer agent. Who wrote a finding does not make it true. Run the tests in order. When `~/.local/share/agent-harness/finding-triage.md` exists, it states the same rule at more length; this text stands alone.

   1. **Real.** It holds when checked against the code, the document or a run. Say how you checked.
   2. **Useful.** Fixing it changes something a user, a caller or the next maintainer would notice. Taste and hypotheticals fail, and so does a fix that an existing job or check already does.
   3. **Maintainable.** The finding and its fix hold up against the owner's design principles (`~/.local/share/agent-harness/design-principles.md`). A fix that breaks a principle fails. So does a fix that adds machinery the need does not require.
   4. **In intent.** It fits the approved intent and scope of this change (at the intent check, the owner's request and the goal). A problem that existed before the change fails this test. A defect the change itself introduces always passes it, even when the intent does not mention it.

   Fix a finding that passes all four. **Name the failed test:** reject a finding that fails one with a reason that starts with it (`real:`, `useful:`, `maintainable:` or `in intent:`). A finding that fails `in intent` is a follow-up: record it `rejected` with an `in intent:` reason, mention it as "for a follow-up: ...", and never let it block. A disposition is `fixed` or `rejected`; there is no third value.

   **Fix the sentence, not the word.** A finding quotes a sentence of the goal or a constraint, and its question often names
   more than one thing that sentence promises. Nothing re-checks your fix, so a fix that covers some of them leaves the rest
   unproved. Before you change the intent, copy the quoted sentence and list each promise in it (split at every "and", comma
   and semicolon). For each, name the criterion whose check fails when only that promise is unmet, and add a criterion where
   there is none. Put the list in the `finding-disposition` reason so the owner sees it. When a check reads a file the work
   will write (an evidence file or a log), also write a sample of that file and run the check's test on it before
   `intent-ready`: spelled the way the criterion's statement spells it (a name written `Alice` in the statement is `Alice` in
   the sample) it must pass, and with one promise broken it must fail. A check that refuses the first or accepts the second is
   wrong. Nothing in the provider enforces this step.
2. **intent-approval.** Show the owner the intent verbatim, with the check's findings and how each was disposed (profile b), and ask: "What do you expect that is not listed?" Their answer may change the intent. Append their exact words (do not edit them):

   ```sh
   workflows append RUN owner-decision '{"checkpoint": "intent", "subject": "intent",
     "subject_revision": "intent-1", "decision": "approve", "text": "<their words>",
     "actor": {"name": "owner", "kind": "human"}}'
   ```

   Request `approved` (hard false) or `approved-hard` (hard true). If they want changes, request `revise`,
   run `show` (the `revise` cleared the look), write `intent-2`, and ask again. A rejection is the same record with `"decision": "reject"`, a `target` of `intent` and a `reason`.

   For an approval in the owner's own words, put the ask id in `reason`, for example `"reason": "ask #1404"`. Never put it in `text`, which holds the owner's exact words. Never add a top-level `source`: the kit rejects it as an unknown field and ignores the record, so `approved` is refused with `owner-decision-missing`, and the refusal's `ignored` list names the field `source`.

   **Delegated path.** Use it only when a delegation covers the run: an approval the owner gave earlier of the design or plan, or a standing grant. User instructions that name someone else to approve this repo's intents are such a standing grant: cite them, or the decision they rest on, as `source`, and quote the user's words in `quote`. Read `using-loop-engine`'s `references/agent-usage.md#delegated-approval` first. Check that every criterion of the intent is one the cited approval covers. Then append the approval yourself, with a `delegation` (`basis` `approval` or `standing-grant`, `source`, `quote`, `covers`):

   ```json
   {"checkpoint": "intent", "subject": "intent", "subject_revision": "intent-1", "decision": "approve",
    "text": "intent-1 lists exactly the outcomes in the approved plan; none added, dropped or changed.",
    "actor": {"name": "lead:workflows", "kind": "agent"},
    "delegation": {"basis": "approval", "source": "ask #412",
                   "quote": "yes, go ahead with the plan as written",
                   "covers": ["c1", "c2"]}}
   ```

   Append it with the same `workflows append RUN owner-decision` command as the owner's words, then request `approved` or `approved-hard`. Under a delegation, `text` is your statement of why the cited approval covers this intent, not the owner's words; `quote` holds the owner's words. The run's frozen workflow text still says that `text` holds the owner's words. Nobody is asked "What do you expect that is not listed?", so put the intent check's findings and how each was disposed in `text`.

   Ask the owner when no delegation covers the step, or the step adds, drops or changes an approved outcome. Also ask the owner if they rejected an intent earlier in this run. A refusal with `delegation-not-covering` or `delegation-changes-approved-outcome` also means ask the owner.

   You may reword a criterion statement yourself when the promised outcome stays the same: add `"rewrites": [{"criterion": "c1", "before": "<old statement>", "after": "<new statement>", "reason": "<why>"}]` to the `delegation`, copying `before` and `after` exactly from the two intents. The goal, the constraints and the criterion ids must not change. A check change needs no entry; if you declare one, use `"field": "check"` with the whole old and new check as `before` and `after`. A refusal with `delegation-rewrite-mismatch` names what is undeclared, unchanged, duplicated or wrong in the entries; fix the entries and request again.
3. **plan** (hard only). Append `{"intent": "intent-1", "text": "..."}` as kind `plan`, request `planned`.
4. **implement.** Change the code. Stay inside the approved goal and constraints. When the work has steps
   that touch different files, build them at once ([Parallel builders](#parallel-builders)). Request `ready`.
5. **verify.** Run the checks on the current tree and append what they print:

   Commit before `lean-change verify` if your checkpoint decision lets you commit: the tree fingerprint includes `HEAD`, so a commit after verify makes the result stale even when no file content changed.

   ```sh
   workflows show RUN --view full | lean-change verify > "$WORK/v.json"
   workflows append RUN verification - < "$WORK/v.json"
   ```

   **Heavy checks run on kgate.** A check that installs, builds or runs a test suite is a heavy job and belongs on the
   cluster, not on this machine. Add `--runner kgate`: `lean-change verify --runner kgate`. `verify` then runs each
   check, on the current tree and on the old tree, as `kgate --profile <repo>/kgate.toml -- <argv>` from that tree:
   kgate ships the tree to a pod and the check runs there. The repository needs a `kgate.toml` at its root, and the
   same profile is used for the old tree. `--kgate-profile FILE` (a path inside the repository) picks another profile,
   for a repository whose `kgate.toml` is sized for its baseline and asks for more than one check needs. Nothing else changes: the criterion's check, its digest, the old-vs-new
   expectations and the verification record are the same, and `verified` judges them the same way. Four things differ.
   - If kgate did not run the check to its end (it exits 64, 69, 75, 130 or 143, or dies by a signal), `verify` prints
     no record and exits 1, naming the criterion and the tree. That is neither a pass nor a failure. Read the end of
     `${XDG_STATE_HOME:-~/.local/state}/kgate/log.jsonl`, fix the cause and run verify again. A check that itself
     exits with one of those codes is read the same way.
   - `timeout_ms` also covers waiting for a node, the image pull and shipping the tree. Set it for that. The client
     gets SIGTERM when the time runs out, so it deletes its pod. If that happens before kgate prints
     `kgate[<job>]: running` (the line it prints in the pod just before it starts the check), the check never began:
     that is the same "not run" case, with no record. A timeout after that line is recorded as timed out.
   - The kgate lines (`kgate: ...`, `kgate[<job>]: ...`) are left out of `output_tail`. A pod gives the check's two
     streams in no fixed order, so a check with `old: same` should send both to one stream (`2>&1`).
   - The old tree is a full clone rather than a shared one, so that git works inside the pod.

   Run it under `run-and-wake` and end the turn, as any long job: `run-and-wake -- sh -c 'workflows show RUN --view full |
   lean-change verify --runner kgate > "$WORK/v.json"'`. Without `--runner`, checks run on this machine as before.

   Request `verified`. It is refused if any criterion failed, was not run, its old runs do not meet its `old`
   expectation, or the tree changed after the run (any edit, even a comment, to a tracked or not-ignored file;
   git-ignored files are not covered, so a check must not depend on them). Checks run in their own process group and are killed at their timeout.
   If the checks rewrite the repository between them, verify refuses; make them read-only. If a check fails, fix the code and verify again. Do not edit the intent
   to make a check pass; that needs a new intent and the owner's approval.
6. **review** (profile b only). Produce the packet and give it to a reviewer who has not seen this work
   (a fresh session or a different model), unchanged:

   ```sh
   workflows show RUN --view full | lean-change review-packet > "$WORK/packet.md"
   ```

   The reviewer returns one JSON object with `findings_schema: 1` and answers all seven questions, after piping it through
   `lean-change review-check --kind review` (the packet says so). Append it as kind `review`. `append` refuses a review that
   fails that same check, names the fix and stores nothing: send the message back to the reviewer, who returns a corrected
   record. A reviewer given as a plain string is read as an agent of that name. The kit records one review per intent, the first well-formed one; a later one cannot replace it. Any
   further review round is driver procedure: it follows `~/.local/share/agent-harness/reviewer-brief.md` and the
   review-round rule that brief names (playbook 58fdb05d), and the kit does not run it.
   Each finding has a `severity`. A finding is effectively blocking only if it is `blocking` and has an `obligation`,
   `evidence` and `consequence`; a blocking finding that lacks one is read as a note, with the reason
   `demoted: missing ...`. Notes need no disposition. Triage each effectively-blocking finding on the four tests of step 1 before you decide.
   Fix it, or reject it with a reason that names the failed test (`real:`, `useful:`, `maintainable:` or `in intent:`), and append one `finding-disposition`:

   ```sh
   workflows append RUN finding-disposition '{"review": "<review record id>", "finding": "f1",
     "disposition": "fixed", "reason": "..."}'
   ```

   If you changed code, run verify again and append the new verification. Request `reviewed`. If the review has no
   effectively-blocking finding, a changed tree needs only the new verification, not a `fixed` finding.
7. **end.** Report the criteria, their results, and each finding with its disposition. List the declined findings (the ones you recorded `rejected`), each with the test it failed, and the follow-ups (`for a follow-up: ...`), so the owner can overrule. Then make the owner's page: see [Outcome map](#outcome-map).

`revise` from implement, verify and review goes back (to explore, implement and implement). Going back is free; the
gates check the records again when you return.

## Parallel builders

When the plan has two or more steps that touch different files, build those steps at the same time,
each in its own git worktree, and gate the joined tree once. Only you merge, append and request
events; the kit and the provider never see the steps.

The step worktrees, the step commits and the landing merges are the driver's (you, the one agent that drives this run; checkout-root `AGENTS.md` uses the same word), under the run's
recorded Git checkpoint decision (or the repository's own rule that stands in for it). If no such
decision names you as committer, get one before you start. No builder commits. Where
the repository's own instructions say more about commits, worktrees, deleting or run starts, they win.

1. **Split.** In the plan (or your own notes, for work that is not hard) name each step, the files it
   owns, and which steps are independent. A file that two steps need (a CLI dispatch table, a
   registry, a README) belongs to one of them, or to a last wire-up step done after the join.
   Commit the repository first, if the checkpoint decision allows you to: a step starts from `HEAD`, not from uncommitted edits.
2. **Start** every independent step in its own worktree, outside the repository:

   ```sh
   # REPO: the run's repository. WORK: your work directory outside it. STEP: a short step id.
   git -C "$REPO" worktree add -q -b "step/$STEP" "$WORK/wt-$STEP" HEAD
   ```

3. **Build all at once.** Launch one builder per step together, each with its worktree as its working
   directory, and wait for all of them. Tell each builder: edit only files in this worktree; run only
   this step's focused tests (one test file, or one crate with a filter), or none; never run the full
   test suite, a full or workspace build, a journey or any other heavy job; never commit, merge or call
   `workflows`. For Rust, give the builders one shared `CARGO_TARGET_DIR` outside the worktrees.
4. **Land** each finished step, in plan order:

   ```sh
   if git -C "$WORK/wt-$STEP" add -A && git -C "$WORK/wt-$STEP" commit -q -m "step $STEP"; then
     git -C "$REPO" merge -q --no-ff --no-edit "step/$STEP" || { git -C "$REPO" merge --abort; echo "conflict: $STEP" >&2; false; }
   else
     echo "not committed: $STEP" >&2; false
   fi
   ```

   If it fails, the step has not landed and the repository is as it was. On `not committed`, read
   git's message (a hook, or a step with no changes), fix it in the worktree and land it again. On
   `conflict`, resolve the conflict yourself, or build that step again from the landed tree (a new
   worktree off the new `HEAD`).
5. **Join, then gate once.** After the last independent step lands, run the full build and the full
   test suite once, in `REPO` (through kgate where the repository uses it; its own `AGENTS.md` says
   which commands run, where, and how the result is recorded). Fix what they find
   in `REPO`, then do the wire-up step, if any. Steps that depend on others are built after the join,
   the same way.
6. **Clean up** each step, then request `ready`:

   ```sh
   if [ -n "$(git -C "$WORK/wt-$STEP" status --porcelain --ignored)" ]; then
     echo "not clean: $STEP" >&2; false
   else
     git -C "$REPO" worktree remove "$WORK/wt-$STEP" && git -C "$REPO" branch -q -D "step/$STEP"
   fi
   ```

   Removing a worktree or branch is deleting. Run this block only where the repository's own rules
   let the driver remove them (the owner's say, or a standing exception, for example a rule that allows removal
   once the work has merged to main and the worktree is clean, which is usually after `ready`: run the block then);
   otherwise leave the landed step worktrees and branches in place and report them. The block removes nothing and
   prints `not clean: <step>` when `git status --porcelain --ignored` lists anything in the worktree: uncommitted work,
   untracked files, or ignored files (a local config file or scratch output, which `git worktree remove` would delete
   without a word). Land the work first, or report the ignored files to the owner. Dropping a step's work that has not
   landed (`--force`, or `branch -D` on a step that did not land) always needs the owner.

Verify, the old-vs-new check and the review are unchanged: they judge the merged tree in `REPO`.

## Nested runs

A plan too big for one run is split by the driver's proposal; the owner decides by approving the parent's intent. The shapes and procedures are in `using-loop-engine`'s `references/agent-usage.md#nested-runs`. Read it before you write a parent. In short:

1. **Choose the smallest form.** One run; one run with [parallel builders](#parallel-builders); a parent with child runs; or unrelated runs with no parent.
2. **Write the parent.** A lean-change run with `hard` true: one criterion per part, each naming its approver ("owner's own words" or "delegated allowed") and carrying that approver's check line, with `old` `none`. Add joined criteria for the whole result. Verify the parent on the machine that holds the catalog.
3. **Write each child.** An ordinary run. Its first constraint quotes the parent criterion word for word. Its intent is approved by the approver the parent names.
4. **Retry inside a child.** `revise` back to `implement`; no new approval. Replace a child only when it is abandoned, and approve the updated parent intent and the new child's intent by the same approvers.
5. **Show the owner both sides.** Put the child's intent next to the parent criterion with the read commands in the guide. The parent's outcome map is the owner's map of the whole plan.

## Outcome map

At the end, make one page for the owner. It is Accountable Review's (AR) page for the run's change, with the section "What was approved and what ran" added at the top. The section comes from the run's records. `lean-change outcome-map` makes it from the show and prints HTML to stdout. It writes no file.

Write the show first: `workflows show RUN --view full > "$WORK/show-full.json"`.

When `$HOME/.local/share/agent-harness/external-skills/accountable-review/review-map/SKILL.md` exists and `git -C "$REPO" status --porcelain` prints nothing, read that SKILL.md and run review-map on the run's change: `review-map BASE..HEAD --base-sha BASE --head-sha HEAD --output "$WORK/ar"`. BASE is the run's base commit. HEAD is `git -C "$REPO" rev-parse HEAD`. Use its default effort. AR writes `$WORK/ar/index.html`. Otherwise skip AR and tell the owner why: AR is not installed, or the tree has uncommitted changes, which AR's diffs leave out. The end step does not commit.

Write every sentence of Accountable Review's page for that same reader: a technical reader who does not know the project, the change or the agent kit. Apply the no-ai-slop skill to every sentence of its prose before AR's coverage gate and lint. If that skill is not installed, tell the owner and write plainly without it. AR's own text and rules stay as they are.

The default block makes the page and opens the local file. It does not publish.

```sh
# REPO: the run's repository. WORK: your work directory outside it.
if [ -f "$WORK/ar/index.html" ] && [ -z "$(git -C "$REPO" status --porcelain)" ]; then
  set -- --into "$WORK/ar/index.html"
else
  set --
fi
lean-change outcome-map "$@" < "$WORK/show-full.json" > "$WORK/outcome-map.html" && open "$WORK/outcome-map.html"
```

Run the link block only when the owner asks for a link. It publishes the file to shartifacts and prints the link to give the owner:

```sh
python3 -c 'import json,sys; print(json.dumps({"title": "Outcome map", "kind": "html", "content": sys.stdin.read()}))' < "$WORK/outcome-map.html" |
  curl -sS --fail-with-body -X POST -H 'Content-Type: application/json' --data-binary @- https://shartifacts.internal.cartwmic.com/api/artifacts |
  python3 -c 'import json,sys; print("https://shartifacts.internal.cartwmic.com/view/" + json.load(sys.stdin)["id"])'
```

Each criterion row has one of these labels, from the latest verification of the latest intent:

- `changed as intended: failed on the old code, passes now`
- `kept: same output on the old and new code`
- `new: the old code did not have this`
- `old code did not behave as expected: expected it to fail`
- `old code did not behave as expected: expected the same output`
- `old code did not behave as expected: expected the feature to be missing`
- `not run on the old code: <reason>`
- `not run on the old code: this run has no old-code check`
- `fails on the new code`
- `not run yet`

The section's first paragraph is one of these sentences:

- `These results are current: the last run of the checks (<verification id>) used the code as it is now.`: the tree is the one verified.
- `These results are out of date: the code changed after the last run of the checks (<verification id>). Code fingerprint now <tree>; when checked <tree>.`: the tree changed since then. Each row with a recorded result starts with `out of date: `, even one recorded for another check.
- `The checks have not run yet for the latest goal (<intent id>).`: no verification names the latest intent. Every row is `not run yet`.
- `The last run of the checks (<verification id>) could not be read: <error>`: the latest verification does not parse. Every row is `not run yet`.
- `It is unknown whether these results are current: <reason>`: the repository cannot be read. Labels carry no prefix.

An AR page without the anchors is refused with exit 1. Then run the command without `--into` for the standalone page.

## The old-vs-new check (on by default)

Every profile this setup writes checks each criterion on the old code as well as the current code. The old tree is the
intent's base commit in a temporary checkout outside the repository, with the current proof files laid over it:
tracked and not-ignored proof files are copied and proof files the change deleted are removed; git-ignored files are not
copied. `verify` runs the check there and records the runs; `verified` judges them against the `old` expectation:

- `"fails"`: a bug fix or a feature. The check must fail on the old tree, twice, with the same exit code (not 126 or 127,
  not a timeout).
- `"same"`: a refactor. The check must exit 0 on the old tree with exactly the output the current tree gives.
- `"absent"`: brand-new behavior. Any result but a pass; a command that cannot start there is accepted.
- `"none"`: work the check cannot apply to, with a required `reason`. Its old runs are not made. This is the escape hatch,
  for example a guard the old tree cannot inform, such as a full mutation proof.

`--proof-path` tells the old tree where the proof lives. With no `--proof-path` the old tree is the bare base: a test
file the change adds is missing there, so a check that runs it exits non-zero cheaply. For `"fails"` that counts as a real
failure but proves nothing, so add `--proof-path` for test files. A check whose proof sits inside product files (Rust
unit tests in source files, for example) cannot be separated by proof paths; use `"absent"` or `"none"` with a reason.
The old tree has no build cache, so a check that builds pays a cold build. A check whose old binary dies by a signal has no
exit code there, which is no real failure for `"fails"`; wrap such a command (for example in `sh -c`) so the death becomes an
exit code. Each criterion that is not `none` adds one run
(`same`, `absent`) or two (`fails`) to every verify.

## Rules

- The reviewer must not be you and must be in a fresh context. `fresh_context: true` is a claim; make it true.
- The intent check has six fixed questions and the review has seven (six in a record without `findings_schema`), including whether the diff breaks the owner's design principles and whether a materially smaller design exists.
  Do not shorten or reword them. Do not pre-answer them for the reviewer.
- The kit records one review per intent (and one intent check per run), the first well-formed one. A further review round is driver procedure that follows `~/.local/share/agent-harness/reviewer-brief.md` and the review-round rule it names (playbook 58fdb05d).
- A blocking finding needs an obligation, evidence and a consequence a user would hit in ordinary single-user use; everything else is a note, and a note needs no disposition. Code checks that the three fields are present, not that they are true. Triage each effectively-blocking finding on the four tests, fix what passes, and reject only with a reason that names the failed test.
- Never write a `verification` record by hand. Never copy an owner decision from an earlier intent. A delegation names its own source and quote; do not copy one from an earlier intent either.
- The kit never runs your checks or agents. Everything outside the records is yours.
