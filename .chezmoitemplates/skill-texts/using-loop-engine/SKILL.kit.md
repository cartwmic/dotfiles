---
name: using-loop-engine
description: Use when starting, inspecting, resuming, or advancing a durable run with the agent kit's `workflows` command while an external driver performs work and supplies evidence. A run that was started on the Rust `loop-engine` keeps its old commands, in the last section.
---

# Using the `workflows` command

## Overview

The kit's `workflows` command stores workflow state and asks a program to judge each checked move (for a change run, the `lean-change` program). It never executes agents, advisors or proof commands. One logical driver
owns mutations; external workers return work and judgments, not progression authority.
Load the active provider skill as well as this procedure.

Runs started on the Rust Loop Engine stay on it: the kit cannot open a catalog that engine wrote. The last section, "Runs still on the Rust engine", has those commands word for word.

## Deterministic setup

Use the normal user catalog for production unless the owner explicitly requests
isolation in this session. Never use a user catalog for tests. Put test databases,
artifacts and retained external outputs in driver-owned directories outside the checkout.
Do not infer isolation permission from an earlier run or inherited environment. A lead can instead record a delegated approval that grants isolation ([Delegated approval](references/agent-usage.md#delegated-approval)). Ask the owner when no delegation covers the step, or the step adds, drops or changes an approved outcome.

`workflows` is a wrapper. It adds `--database ~/.local/share/workflows/catalog.db` and `--config ~/.config/workflows/workflows.toml` to a call that has none, and makes the catalog's folder. Nothing in the environment picks the catalog: `LOOP_ENGINE_DATABASE`, `XDG_DATA_HOME` and the other `LOOP_` variables do nothing here. Record the actual catalog path. To use another catalog or settings file, pass `--database FILE` or `--config FILE` on every call of the run, the same each time.

The settings file lists the programs a run may be started with, each as an absolute command:

```toml
[providers.change]
command = "/absolute/path/lean-change"
args = []
```

`start change` runs the `lean-change` wrapper as the run's program, and the run keeps that program: later `event`, `append` and `show` calls ask it again with no settings file. Only `start` needs the file; without it `start change` is refused with `unknown-workflow` and writes nothing.

Every call prints one JSON line on stdout; there is no `--json`. Parse stdout even on a nonzero exit; only `completed` (exit 0) is success. `rejected` (exit 1) means the checked request did not advance. `error` (exit 1) and `invalid-invocation` (exit 2) are not provider approval. Every call that names a database also appends one line to `<database>.log`: read it to see what was refused.

`--timeout-ms MS` (any command, any position) sets how long the run's program may take to answer one call; the default is 30000. Raise it for a slow program, not for externally executed work: external execution limits are separate. A program that does not answer in time is killed and the call is `error` `host-timeout` (exit 1); a `start` that times out writes no run, and any other call leaves the run where it was. A value that is not whole digits is `invalid-invocation` `invalid-timeout` (exit 2) and writes nothing.

## Exact profile confirmation

Before start, display the exact per-run profile bytes and SHA-256 to the user.
Confirm profile identity/version, live gates, stages/groups, axes, author floors,
self-review policy, advice and Bookends state, operating boundaries and work policy.
Copying a shipped profile is not confirmation. Rehash immediately before start;
any byte change requires renewed confirmation. Never substitute a default afterward.

Confirm a separate external role-to-model manifest, commands, write ownership,
owner-set spend/resource limits (none by default), proof owner and escalation owner. Verify the exact model with the
chosen harness and pass it explicitly; stop rather than silently substituting.
The profile hash does not cover this external fleet. No executor is frozen in the run.
Later profile edits do not change a started run's frozen obligations.

## Commands

```sh
workflows start change - --run-id RUN --label "change" < /absolute/profile.json
workflows list [--lifecycle active|final|terminated] [--label TEXT] [--workflow NAME]
workflows show RUN --view full
workflows append RUN KIND - [--record-id RECORD] < /absolute/data.json   # needs a look first
workflows event RUN EVENT                                                   # needs a look first
workflows history RUN
workflows terminate RUN [REASON]                                            # needs a look first
```

`start` answers with `result.run_id`; so do `append`, `event` and `terminate`. The Rust engine's `result.run.id` is gone: a script that still reads it gets an empty value with exit 0, so grep your own scripts for it. Initial input and append data are given as inline JSON or as `-`, which reads standard input; `@FILE` is not understood, so write `- < FILE`. On `start` only, `--run-id` names the run (with none, the kit makes one) and `--label` names it for `list`; every other command takes the run id as a bare argument. Append stores context, not semantic approval or a transition.
Use the same database and settings file for every operation on a run.
`terminate` changes workflow state, never cancels external work.

Ending a run the owner has decided to stop: `terminate RUN [REASON]` takes the run ID and an
optional reason, stores the reason on its one history entry and `show` displays it. It still does not verify the
decision or any cited proof, so put the decision on the run first.
1. Look with `show` (default or full view). Confirm no owned work is live; cancel and verify cleanup first if any.
2. Append the owner's decision as the provider's owner record (for lean-change,
   `owner-decision`; see references/agent-usage.md), holding the owner's exact words. A lead can instead record a delegated approval ([Delegated approval](references/agent-usage.md#delegated-approval)). Ask the owner when no delegation covers the step, or the step adds, drops or changes an approved outcome.
3. Append one driver-attributed record of an opaque kind (for example `external-close-note`)
   naming what the driver checked and citing it (merge commits, review verdicts, gate
   output, owner proofs), and listing what was not proven. It is not owner words.
4. Look again (`show`; an `append` does not clear the look, so this is for your own check), then `terminate`.
The run ends `terminated`, never `final`, and nothing claims completion. The kit does not check the
cited records. Use `event --override` along the remaining edges only if the
owner wants a completed-with-overrides outcome instead.

The coordinating assistant must post a concise source-backed owner update in the active Pi conversation after a meaningful observed change, before the next wait, inspect, or owner-help decision, and stay quiet for unchanged observations.

## Look before you write

The kit refuses a write to a run you have not looked at. After `start`, an `event`, `append` or `terminate` is refused until you have run `workflows show RUN` in its default (action) or its `--view full`. The refusal is `rejected` with code `run-not-observed` (exit 1) and writes nothing:

```json
{"operation":"append","status":"rejected","code":"run-not-observed","message":"run `RUN` must be observed with `show` before it can be mutated"}
```

What to do: run `workflows show RUN`, read it, and send the same call again. Do not argue with it or look for a way round it.

- `show --view status` is not a look. It is for watching a run (it writes nothing); a write after only a status view is refused the same way.
- A completed `event` or `terminate` clears the look: a caller that writes twice with an `event` between them must `show` between the writes. An `append` does not clear it, so several appends in a row need one look.
- Look again after every transition anyway: a stale view is how a record lands on a state the run has already left.

## Choose an observation

- Action show (the default) gives the current state, its instructions and the events you can request.
- Full show includes the frozen input and every record; use it for provider helpers.
- Status show is the action view without the state instructions: `show RUN --view status`. It is for watching only. It does not count as a look before a write.
- `list`, `history` and `read` only read.

```sh
workflows show RUN --view action
workflows show RUN --view status
workflows read RUN --kind history --cursor 1 --limit 20
workflows read RUN --kind context --record-kind KIND --limit 20
workflows read RUN --kind record --record-id RECORD [--pointer /data/field]
```

There is no `monitor`, no `explore` command, no `reclaim` and no `show --compact`: watch a run by calling `show --view status` again (it writes nothing and clears nothing; it does not count as a look before a write). A call that fails or an event that is refused is in `<database>.log`.
Use targeted read for bounded history or one record. `read` takes the kinds `history`, `context` and `record`; missing
execution information is unknown, not success.

## Resuming after compaction or a handoff

Read in this order; stop when you can name the next action.
1. Find the run: `workflows list --lifecycle active --label PART` (also `--workflow NAME`; a change run's workflow is named `lean-change` there, so `--workflow lean-change`). A driver's directory name is not the run ID; use `result[].id`.
2. Orient cheaply: `workflows show RUN --view status`.
3. Read what is owed with `workflows show RUN` (action view).
4. See what happened: `workflows read RUN --kind history --limit 20`. Context entries carry `context_kind`.
5. See what exists without transcripts: `read RUN --kind context [--record-kind KIND]` pages headers (id, kind, sequence, `data_bytes`, top-level scalars). Fetch one record with `read RUN --kind record --record-id ID`, or a slice with `--pointer /data/findings`.
6. Use `show --view full` only to feed a provider helper. It can reach 10 MB; write it to a file, never into your context.
7. Do not pipe JSON through `head` to shorten it; use `--limit` and `--pointer`. Re-read the artifacts on disk before trusting a summary you wrote earlier.

## Canonical loop

1. Look with `show` (action or full view, never only status); read current instructions and artifact locators.
2. Commission through the provider; missing_inputs means supply inputs, not launch-ready.
3. Perform work externally under confirmed ownership. Preserve request, original return,
   source identity and genuine command results outside the checkout.
4. Intake review returns through provider review-candidates; inspect candidates and
   diagnostics, triage findings on the four tests (see Triage findings), then append accepted
   provider-shaped context.
5. Look again, then request the shown checked event. Correct the named cause on denial;
   do not fabricate evidence or use an exception as ordinary clearance.
6. Repeat until the actual terminal state; report residuals and pending owner decisions.

## Triage findings

**Triage each finding on four tests** before you fix or reject it, whoever raised it: a person, a bot or a reviewer agent. Who wrote a finding does not make it true. Run the tests in order. When `~/.local/share/agent-harness/finding-triage.md` exists, it states the same rule at more length; this text stands alone.

1. **Real.** It holds when checked against the code, the document or a run. Say how you checked.
2. **Useful.** Fixing it changes something a user, a caller or the next maintainer would notice. Taste and hypotheticals fail, and so does a fix that an existing job or check already does.
3. **Maintainable.** The finding and its fix hold up against the owner's design principles (`~/.local/share/agent-harness/design-principles.md`). A fix that breaks a principle fails. So does a fix that adds machinery the need does not require.
4. **In intent.** It fits the stated intent and scope of the change under review. A problem that existed before the change fails this test. A defect the change itself introduces always passes it, even when the intent does not mention it.

Fix a finding that passes all four. **Name the failed test:** decline a finding that fails one with a reason that starts with it (`real:`, `useful:`, `maintainable:` or `in intent:`). A finding that fails `in intent` is a follow-up: mention it as "for a follow-up: ..." and never let it block. List the declined findings with their reasons, and the follow-ups, in what you report to the owner so they can overrule. The active provider skill says how a rejection is recorded.

## Nested runs

A plan too big for one run can be split into a parent run and child runs without any change to the kit. The parent is an ordinary run whose per-part checks read each child. Two context records link them. [Nested runs](references/agent-usage.md#nested-runs) owns the record shapes, the two per-part check lines and the procedures; this is the command's side of them.

- Link with `append`: a `child-run` record on the parent and a `parent-run` record on the child. Run `show` on each run just before you append to it (a new child has not been looked at, and the parent's look is cleared by any `event` on it). The kit stores and pages the records and checks neither.
- Start each child with `start change - --run-id PARENT.part-N < profile.json`. A run id cannot be reused, so a replacement child gets a new id.
- End an abandoned child as under Ending a run above: the stop decision, then an `external-close-note` that names the replacement, then `terminate`.
- Stopping a parent leaves its children as they are. Stop each one.

## Recovery

Diagnostics are not clearance. A refused write stores nothing: read the code and message in the answer, and `<database>.log`.
Never bypass a refusal.

## Execution recovery minimum

The external driver owns launch, cancellation and verified cleanup. Set no outer
kill deadline unless an owner limit, explicit resource constraint or justified
acceptance/execution requirement calls for one. Waiting or polling never terminates
work. Stop for owner cancellation, such a limit or an actually diagnosed stall judged
by observable progress; silence or elapsed time alone is not a stall. Preserve the
diagnosis and original failed attempt. Before an ordinary rerun within authorized
scope (no new approval needed), inspect partial edits and retained output, verify no
overlapping writer remains, and decide whether to restore or incorporate work. Never
signal remembered PIDs or claim workflow termination stopped a process. Scope or
acceptance changes remain owner decisions.

## Evidence and handoff

Keep genuine authors, review groups and self-review declarations. Effective author
counts include explicit owner-attested amendments; never silently lower a floor.
Reuse only with explicit evidence-applicability and a reason tied to current subject,
revision/source identity. A reasoned disposition does not replace review, proof or a checked event.

At completion, return run/catalog identity, terminal observation, artifact and proof
locators, actual review decisions, residual risks and outstanding Git/owner handoff.
Process exit, schema validity and semantic acceptance are separate claims.

## Runs still on the Rust engine

A run that was started with `loop-engine` stays on it. Keep using its commands, its catalog (`~/.local/share/loop-engine/loop.db`) and its settings file, and the `loop-engine` binary pinned by mise. The kit cannot open that catalog. `lean-change` on this machine is the kit's wrapper now, not the Rust binary. For a Rust run keep piping the Rust `loop-engine --json show RUN --view full` into `lean-change intent-packet`, `review-packet` or `verify` as before: the kit's program reads the same record (checked once, for `verify`, on one run). If its answer ever looks wrong for a Rust run, stop and ask the lead. `policy-document` runs also stay on the Rust engine: the kit's `workflows` refuses that program (`host-invalid-response`, "describe answer `capture` is not supported"). Do not start new change runs on the Rust engine.

The differences, once: the Rust engine asked for `--json`, took `@FILE` inputs, took `start --id RUN lean-change @FILE "label"` where the kit takes `start change - --run-id RUN --label "label"`, answered `result.run.id` where the kit answers `result.run_id`, read a record with `read --kind record --id ID` where the kit takes `--record-id ID`, and refused a write on a run you had not observed (the kit does too: see Look before you write). Its words, word for word:

### Setup (Rust engine)

Inspect flags, profile artifact_root, LOOP_ variables, XDG_DATA_HOME, HOME and
USERPROFILE before start. Record the actual catalog path; unset unintended redirects
only for this operation, preserving intentional home configuration.
Catalog precedence is explicit --database, then the first nonempty value of
LOOP_ENGINE_DATABASE, LOOP_ENGINE_DATABASE_PATH, LOOP_DATABASE, LOOP_DATABASE_PATH,
LOOP_DB_PATH, LOOP_ENGINE_DB, LOOP_DB; then LOOP_ENGINE_HOME/loop.db,
LOOP_HOME/loop.db, XDG_DATA_HOME/loop-engine/loop.db, or
$HOME/.local/share/loop-engine/loop.db (USERPROFILE if HOME is absent).
Tilde expansion follows path selection.

Pass explicit --config with machine-local provider TOML, using an absolute command:

```toml
[providers.lean-change]
command = "/absolute/path/lean-change"
args = []
```

Use --json for workflow envelopes. Parse stdout even on nonzero exit; only completed
is success. rejected means the checked request did not advance; error and
invalid-invocation are not provider approval.
Global --timeout-ms defaults to 30000 per provider describe/evaluate call. Raise it
for a slow provider, not for externally executed work: external execution limits are separate.

### Commands (Rust engine)

```sh
loop-engine --json --config /absolute/providers.toml start lean-change @/absolute/profile.json "change"
loop-engine --json list
loop-engine --json show RUN --view full
loop-engine --json append --record-id RECORD RUN KIND @/absolute/data.json
loop-engine --json event RUN EVENT
loop-engine --json history RUN
loop-engine --json terminate RUN [REASON]
loop-engine --json --database /absolute/loop.db reclaim [--apply]
```

start returns result.run.id. Initial input and append data accept inline JSON,
@FILE or stdin (-). Append stores context, not semantic approval or a transition.
Use the same resolved database for every operation; pass --database explicitly when
isolation is authorized. terminate changes workflow state, never cancels external work.

Capturing providers retain each artifact's exact bytes when a new run leaves its owning
phase (approval or override) as a `retained-artifacts` context record; read them from
full show (`content` utf-8/base64, `same_as` reference, or `absent`), not from files.
reclaim previews legacy invocation payloads of finished runs; only `--apply` clears them
and shrinks the catalog. Run it deliberately; other commands may briefly get busy errors.

### Observation (Rust engine)

- Action show (default) reveals current instructions/events and arms mutation.
- Full show includes frozen input and complete context; use it for provider helpers.
- Status show and --compact do not arm. Neither do monitor, list, history or read.
- After every transition, read action/full again before append, event or terminate.

```sh
loop-engine --json show RUN --view action
loop-engine --json show RUN --view status
loop-engine monitor --run RUN --database /absolute/loop.db --json --attention-seconds 300
loop-engine read RUN --kind history --cursor 1 --limit 20
loop-engine read RUN --kind context --record-kind KIND --limit 20
loop-engine read RUN --kind record --id RECORD [--pointer /data/field]
loop-engine explore RUN
```

Monitor is passive JSONL durable-state observation: external execution is unknown.
It does not approve, retry or cancel work. Stop the observer without stopping workers.
After a meaningful observed change, post a concise source-backed owner update naming
what changed and the needed action/decision before another wait or inspection.
Use targeted read for bounded history/delta or retained historical output; missing
execution information is unknown, not success. Explore is a terminal inspection UI.

### Resuming (Rust engine)

Read in this order; stop when you can name the next action.
1. Find the run: `loop-engine --json list --lifecycle active --label PART` (also `--provider NAME`). A driver's directory name is not the run ID; use `result[].id`.
2. Orient cheaply, no arming: `loop-engine show RUN --compact` (about 0.6 KB).
3. Read what is owed with `loop-engine --json show RUN` (action view). It arms mutation, so do it when you will act.
4. See what happened: `loop-engine --json read RUN --kind history --limit 20`. Context entries carry `context_kind`.
5. See what exists without transcripts: `read RUN --kind context [--record-kind KIND]` pages headers (id, kind, sequence, `data_bytes`, top-level scalars). Fetch one record with `read RUN --kind record --id ID`, or a slice with `--pointer /data/findings`.
6. Use `show --view full` only to feed a provider helper. It can reach 10 MB; write it to a file, never into your context.
7. Do not pipe JSON through `head` to shorten it; use `--limit` and `--pointer`. Re-read the artifacts on disk before trusting a summary you wrote earlier.

### Advice and record recovery (Rust engine)

On a supporting runtime, inspect `show.result.advice_policy` before departure;
it is authoritative over frozen start-time advice flags/guidance. A trusted owner
may append a complete `advice-policy-change` map for the current observed visit:
addition/removal applies immediately, empty occasions disables new due advice,
and original input/history remains. Use exact shapes in checkout-root
`docs/agent-usage.md`, section Running advice and append-only recovery.

Correct driver occasion bookkeeping with `revises` naming the latest declaration
for that occasion/state/visit/event and `revision_reason`; either trigger direction is legal,
with no owner ceremony or revise taken only for a new visit. No-admissible-question
claims remain explicit. Received successful answers still need reasoned dispositions
after disablement/removal/revision; scoped exceptions do not waive them.

Diagnostics are not clearance. Invalid writes on admission-
enabled runtimes store nothing; unavailable required validation fails closed.
Incomplete source builds without admission are not proof of this guarantee.
Never bypass a refusal or replace/migrate an older run's frozen executable.
