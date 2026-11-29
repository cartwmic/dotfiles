# Agent usage

## Public surface

Commands: `start`, `list`, `show`, `append`, `event`, `history`, `terminate` and `read`. The kit has no `explore`, `monitor` or `reclaim`. Every call prints one JSON line.

`list` accepts optional `--lifecycle active|final|terminated`, `--label TEXT` and `--workflow NAME` filters (a change run's workflow is named `lean-change`, not `change`); with none, every run is listed. `read` kinds are `history`, `context` and `record`. `read RUN --kind context [--record-kind KIND] [--cursor N] [--limit N]` pages headers of the run's context records (`id`, `kind`, `sequence`, `data_bytes` and top-level scalar fields) without transcripts; `read RUN --kind record --record-id ID [--pointer POINTER]` returns that record exactly as full show lists it, or a JSON Pointer slice of it (for example `/data/findings`). `history` entries that add context carry `context_kind`. A closed pipe (`| head`) ends output quietly.

The `workflows` wrapper fills in the catalog and the settings file; pass `--database` and `--config` yourself only for another catalog. Never use a user catalog for tests. `workflows --help` and `workflows COMMAND --help` give exact arguments. The kit refuses a write on a run you have not looked at (`rejected`, code `run-not-observed`, exit 1, nothing written): run `show` (default or `--view full`; `--view status` does not count) before an `append`, `event` or `terminate`, and send the call again. A completed `event` or `terminate` clears the look; an `append` does not. Add `--timeout-ms MS` to any call when the run's program is slow (default 30000).
## External-driver loop

The kit stores and evaluates workflow state; it never executes agents, advisors or proof commands. The driver may use any agents or harness. "The driver" is the one agent that drives a run through the CLI and owns progression; there is no separate "run driver".

1. Inspect action/full `show` and provider `commission`. Early commissions return `missing_inputs`; supply those inputs before treating a commission as ready.
2. Do the work externally. Reviewers return judgments; the driver runs deterministic checks and owns progression.
3. Submit external judgments through the provider tools its skill names (for example research `review-candidates`) and accepted context through `workflows append`.
4. Read action/full `show`, then send the checked `event`; re-read after each transition. A successful process exit alone does not prove the deliverable.

For new workflows advertising provider record admission, supported provider-owned append/intake records are checked before storage. Named rule refusals and unavailable/incompatible/malformed validator responses fail closed; refused writes leave context/history unchanged. Deterministic validity is not semantic approval or aggregate readiness. Started runs keep frozen capabilities/runtime; no migration or bypass is implied.

Preserve review groups, self-review declarations, author counts and amendments. Declare evidence applicability explicitly; check ordinary review clearance before challenge review. Respect declared source scopes and current source identity. Record residual risks honestly and cover every applicable sufficiency axis; zero axes do not require invented reviews. Reuse evidence only while its declared applicability remains true.

## Delegated approval

A lead or driver may record the owner's approval of an intent itself, in two cases: an approval the owner gave earlier of the design or plan, or a standing grant from the owner. User instructions that name someone else to approve this repo's intents are such a standing grant: that approver records the approval as a delegation with `basis` `standing-grant`, citing the instructions (or the decision they rest on) as `source` and quoting the user's words. Cite that approval or grant by its id, and quote the owner's words exactly. Ask the owner when no delegation covers the step, or the step adds, drops or changes an approved outcome. Also ask the owner if an intent was rejected earlier in this run.

The lead judges whether the cited source covers the step, and writes the reason in `text`. The kit does not judge that. Under a delegation, `text` is the lead's own statement of why the source covers the step. It is not the owner's words. The `quote` holds the owner's words.

The kit does not stop a delegation from citing an approval that is older than a rejection the owner made in this run. In that case the lead must ask the owner. The kit also keeps an intent the owner approved and later rejected as the baseline for the no-change check. The kit does not enforce the rule about rejections; the lead must follow it.

### The record

A delegated approval is an `owner-decision` record with a `delegation` object. The fields are:

- `basis`: `approval` for an approval the owner gave earlier of the design or plan, or `standing-grant` for a standing grant.
- `source`: the id of that approval or grant, such as a ledger ask id, a playbook rule id or a grant number.
- `quote`: the owner's words, copied exactly.
- `covers`: a non-empty list of the criterion ids that the cited approval is said to cover.
- `rewrites` (optional): the criterion wording this approval changes, one entry for each: `{"criterion", "field", "before", "after", "reason"}`. `field` is `statement` (the default) or `check`. For `statement`, `before` and `after` are the exact old and new text. For `check`, they are the whole check (`argv` and `timeout_ms`) as JSON. `reason` says why. Leave it out when no wording changes.

A delegation is allowed only with `"decision": "approve"`. A rejection that has one is refused when it is parsed.

Cite the ask in the place that fits the approval. A delegated approval cites it in `delegation.source`. An approval in the owner's own words has no `delegation`, so put the ask id in `reason`, for example `"reason": "ask #1404"`. The kit accepts `reason` on an approval. Never put the ask id in `text`, which must hold the owner's exact words. Never add a top-level `source`. The kit rejects it as an unknown field and ignores the record, so `approved` is refused with `owner-decision-missing`. The refusal's `ignored` list names the field `source`.

```json
{"checkpoint": "intent", "subject": "intent", "subject_revision": "intent-1", "decision": "approve",
 "text": "intent-1 lists exactly the outcomes in the approved plan; none added, dropped or changed.",
 "actor": {"name": "lead:workflows", "kind": "agent"},
 "delegation": {"basis": "approval", "source": "ask #412",
                "quote": "yes, go ahead with the plan as written",
                "covers": ["c1", "c2"]}}
```

Append it with:

```sh
workflows append RUN owner-decision '<the record above>'
```

When a later intent rewords a criterion, the approval declares it. This one rewords the statement of `c1` and moves the check of `c2`:

```json
{"checkpoint": "intent", "subject": "intent", "subject_revision": "intent-2", "decision": "approve",
 "text": "intent-2 keeps the approved outcome; only the wording of c1 and the check of c2 changed.",
 "actor": {"name": "lead:workflows", "kind": "agent"},
 "delegation": {"basis": "approval", "source": "ask #412",
                "quote": "yes, go ahead with the plan as written",
                "covers": ["c1", "c2"],
                "rewrites": [
                  {"criterion": "c1", "before": "Lag is logged.", "after": "Lag is logged once a minute.",
                   "reason": "name the interval the owner agreed"},
                  {"criterion": "c2", "field": "check",
                   "before": {"argv": ["sh", "-c", "./old.sh"], "timeout_ms": 60000},
                   "after": {"argv": ["sh", "-c", "./new.sh"], "timeout_ms": 60000},
                   "reason": "the script moved"}]}}
```

### What the kit checks

The kit reads the approval of the latest intent record at `approved`, at `approved-hard` and again at `verified`. For a delegated approval it runs these checks.

1. **Coverage.** The `covers` list, read as a set, must equal the criterion ids of the latest intent record. Order and repeats do not matter. Otherwise the event is refused with `delegation-not-covering`. The refusal lists the ids the intent has and `covers` lacks (`missing`), and the ids `covers` has and the intent lacks (`extra`).
2. **No change to an approved outcome.** The kit finds the baseline: the latest earlier intent that the owner approved in their own words, or that a delegation approved after passing both checks. A refused delegation is never a baseline; a delegation whose `rewrites` hold is one. The outcome is the `goal`, the `constraints` (in order) and the set of criterion ids. If any of them differ from the baseline, the event is refused with `delegation-changes-approved-outcome`. The refusal names the baseline record and which of `goal`, `constraints` and `criteria` (the ids) differ. Changes to `old`, to the `hard` flag or to `author` do not count.
3. **Rewrites.** A criterion's `statement` may change only through `rewrites`. Each criterion whose statement changed needs exactly one entry with that `criterion`, a `before` equal to the baseline statement, an `after` equal to the new statement, and a nonblank `reason`. A change to a criterion's `check` needs no entry, but an entry that is declared must be exact in the same way (`before` and `after` are the baseline's and the new intent's check). An entry for something that did not change, two entries for the same criterion and field, or a statement change with no entry is refused with `delegation-rewrite-mismatch`. The refusal lists `undeclared` criteria, `not_changed` entries, `duplicate` entries and `wrong` entries (which of `before`, `after` or `reason`, with the expected value). When the outcome and the rewrites both differ, the outcome refusal comes first. Checks 2 and 3 compare with a baseline, so they run only when an earlier approved intent exists; a delegation that approves the run's first intent has nothing to compare, and its `rewrites` are not checked.

A refusal with `delegation-not-covering` or `delegation-changes-approved-outcome` means: ask the owner. A refusal with `delegation-rewrite-mismatch` means fix the `rewrites` to match the intents, or ask the owner when the wording change is not yours to make.

The kit does not check that the quote is the owner's words, or that the source covers the step. Actor kinds are claims the record makes, not checks.

### Audit

`show --view full` shows the record as it was appended. The outcome map says that the approval was delegated, and shows its basis, source and quote, and each rewrite with its criterion, before, after and reason.

### Where the owner's words are required

This table lists where the owner's words are required, and whether a delegation can stand in for them.

| Place | Enforced by | Delegation |
|---|---|---|
| lean-change intent approval and `verified` | the kit (`owner-decision`) | yes: the `delegation` field, checked by the kit |
| owner override, ending a run | the kit checks only that the owner or actor and a reason are present; the rest is a claim | the guide for that step says when a lead may act under a delegation and points here; the kit does not check it |
| starting a run, production isolation | skill text | the guide for that step says when a lead may act under a delegation and points here; the kit does not check it |
| accepting requirement text, commits, pushes, release steps | repository guides | the guide for that step says when a lead may act under a delegation and points here; the kit does not check it |
| cap asks and redesign asks after review rounds | the coordinator's playbook, outside this repository | not changed here |

## Ending a run the owner has decided to stop

`terminate RUN [REASON]` takes the run ID and an optional reason. It records one history
entry, stores the reason on it and `show` displays it as `termination_reason`. It still does not
verify the decision or any cited proof, so put the decision on the run first:

1. Observe with `show`. Confirm no owned work is live; cancel and verify cleanup first if any.
2. Append the owner's decision with the owner's exact words, in the record kind the
   provider's skill names for owner words (lean-change: `owner-decision`; otherwise an
   opaque kind such as `owner-stop` carrying the words and an actor). A lead can instead record a delegated approval ([Delegated approval](agent-usage.md#delegated-approval)). Ask the owner when no delegation covers the step, or the step adds, drops or changes an approved outcome.
3. Append one record of an opaque kind (for example `external-close-note`) authored by the
   driver. It names what the driver checked and cites it (merge commits, review verdicts,
   gate output, owner proofs), and lists what was not proven. It is driver provenance,
   not owner words, and grants no authority.
4. Observe again, then `terminate`.

The run ends `terminated`, never `final`, and nothing claims completion. The kit does
not check the cited records. Walk the remaining edges with `event --override` only if the
owner wants a completed-with-overrides outcome instead.

## Nested runs

A plan that is too big for one run can be split into a parent run and child runs. The kit's `workflows` command does not change and does not know about it. A parent is an ordinary lean-change run whose checks read the state of other runs. Two small records link the runs. A run with no link records and no child check is an ordinary single run.

The parent is a lean-change run, because the gate on each part is a lean-change criterion check; it needs a Git repository. The part checks read the catalog on the machine that runs `lean-change verify`, so verify a parent there, not with `--runner kgate`. They use `jq`, which must be on that machine: without it every part check fails. The link records and the part checks use only engine commands, so a child may be any provider's run. Nothing here has been run for a child that is itself a parent.

### When to split

No number decides. The driver proposes the split while it explores; the owner decides by approving the parent's intent, which is the split. Nothing in code measures size. Pick the smallest form that fits:

1. **One run.** The default. The owner can hold the whole intent in their head, and one review can read the whole diff.
2. **One run with parallel builders.** The steps touch different files but share one intent and one approval (lean-change skill, Parallel builders).
3. **A parent with child runs.** Use it when at least one of these holds: a part needs its own approved intent, because the owner would want to approve or refuse it alone; the criteria fall into groups that can each be built, checked and judged without the others; different drivers or providers will do different parts; one review could not read the joined diff in one pass.
4. **A series of runs with no parent.** Use it when the parts share no plan and no joined result.

### The parent intent

The parent is a lean-change run with `hard` true, so it also carries a `plan` record. Its intent holds:

- the goal: the whole outcome, in plain words;
- one criterion per part. The statement says what the part delivers and names who must approve the child's intent: "owner's own words" or "delegated allowed" (see the next subsection). The check is one of the two lines below, naming the child run by id. Its `old` is `{"expect": "none", "reason": "..."}`, because the check reads the state of another run, not the code;
- joined criteria, when the parts must work together, each checking the joined result;
- a `plan` record: the order of the children, which run at the same time, and each child's run id, worktree and branch.

Keep the child's run id out of the statement and in the check. Then replacing a child changes only a check. Give children ids `PARENT.part-N` and labels `PARENT/part-N`, for people reading `list`. A run id cannot contain `/`, and `list --label` matches substrings, so neither is the link.

The kit does not know which parts need whose approval. The parent intent says so, and the owner approves that intent. Choose "owner's own words" for a part the owner wants to approve in person. Choose "delegated allowed" where the owner has said a driver may approve for them.

### Link records

Two context records tie the runs together. The kit stores and pages them. It does not check them, and a record can name a run that does not exist; the part check still fails closed, because an unknown run does not pass.

- On the parent, one `child-run` record per child: `{"run": "<child id>", "criterion": "<parent criterion id>"}`, with `"replaces": "<old child id>"` on a replacement.
- On each child, one `parent-run` record: `{"run": "<parent id>", "intent": "<parent intent id>", "criterion": "<parent criterion id>"}`.

A write to a run needs a look at that run first, so run `show` on each run before the append on it:

```sh
workflows show PARENT
workflows append PARENT child-run '{"run": "PARENT.part-1", "criterion": "part-1"}' --record-id child-1
workflows show PARENT.part-1
workflows append PARENT.part-1 parent-run '{"run": "PARENT", "intent": "intent-1", "criterion": "part-1"}' --record-id parent-1
```

### The check for each part

A part passes when its child run is `final`, has no overrides, and its latest intent approval comes from the approver the parent names. The kit refuses to end a run whose latest owner decision is not for its latest intent, so the latest approval is the one that let the child end. A child forced to its end with `event --override` reads `final` but has overrides (`has_overrides` true), so it does not pass. A child that was stopped reads `terminated`, so it does not pass either. The check reads `lifecycle` and `has_overrides` from the full view of the child.

Put the line in the criterion as `"check": {"argv": ["sh", "-c", "<line>"], "timeout_ms": 30000}`. Write the absolute catalog path for `DB` and the child's run id for `CHILD`.

**Owner's own words.** The child's latest intent approval has no delegation:

```sh
workflows --database DB show --view full CHILD | jq -e '.result as $r | ([$r.context[] | select(.kind=="owner-decision" and .data.checkpoint=="intent" and .data.decision=="approve")] | last) as $a | $r.lifecycle=="final" and $r.has_overrides==false and $a!=null and ($a.data | has("delegation") | not)'
```

**Delegated allowed.** Any intent approval counts, including a delegated one:

```sh
workflows --database DB show --view full CHILD | jq -e '.result as $r | $r.lifecycle=="final" and $r.has_overrides==false and ([$r.context[] | select(.kind=="owner-decision" and .data.checkpoint=="intent" and .data.decision=="approve")] | length) > 0'
```

The kit's own gate accepts a delegated approval on any run, so without the delegation clause a child approved that way would satisfy the parent. The clause is what makes the owner's review of each child a gate. The check fails closed: an unknown run, a renamed field or a missing `jq` all exit non-zero.

### The child's first constraint

A child is an ordinary run. Its intent is approved in the child run, as for any run. The first entry of its `constraints` quotes its parent criterion word for word:

`Delivers criterion <id> of run <parent> (<parent intent id>), which reads: <the criterion statement, copied exactly>`

Whoever approves the child's intent then reads the part it serves first. For a profile b child, the fresh intent checker gets the quote too, because it is in the intent packet.

### Start, report, retry and replace

- **Start.** The driver may start a child, and explore and draft its intent, at any time after the parent's proposed split names it, including before the parent's intent is approved. The driver starts each child with `start change - --run-id PARENT.part-N < profile.json`, in its own Git worktree when children run at the same time, then runs `show` on the child and appends the `parent-run` record on it, and runs `show` on the parent and appends the `child-run` record on it (a write to a run needs a look at that run first, and a new child has not been looked at). The child's intent is approved by the approver the parent names for that part. Children that do not depend on each other can run at the same time on one catalog. The one order that matters: the child's parent criterion must be final before the child's intent quotes it, so the parent intent comes first if it may still change.
- **Report.** A child reports through its own records: `show --view status`, its history and its outcome map. Nothing is copied into the parent. The parent reads each child's state through the part check when it verifies.
- **Retry.** Most failures stay inside the child. When a check fails, the child goes back with `revise` to `implement`, is fixed, and verifies again. The intent did not change, so nobody approves again and the parent is untouched. A child whose intent turns out wrong goes back to `explore`, gets a new intent and a new approval; the parent is still untouched.
- **Replace.** When a child is abandoned: follow "Ending a run the owner has decided to stop" for the old child, with an `external-close-note` that carries `"replaced_by": "<new child id>"`, then `terminate` it. A run id cannot be reused, so start the new child under a new id. Then update the parent: `revise` back to `explore`, write a new intent whose part check names the new child, and have it approved by the same approver as before. The new child's intent is approved by the same approver as before too. Run `show` on the parent (the `event` before it cleared the look), then append a `child-run` record on it with `replaces` naming the old child. Parts that already finished are not redone. A parent intent that changes only a check passes a delegated approval's outcome check, because the goal, the constraints and the criterion ids stay the same.

Stopping a parent leaves its children as they are, because the kit holds no link between runs. Stop each child the same way, one by one.

### Reading parent and child together

Put the parent's criterion and the child's intent side by side for the approver, straight from the kit:

```sh
workflows read CHILD --kind record --record-id intent-1 --pointer /data
workflows read CHILD --kind context --record-kind parent-run
workflows read PARENT --kind record --record-id intent-1 --pointer /data/criteria/0/statement
```

The tree is `workflows read PARENT --kind context --record-kind child-run`; each run's state is in `list` and `show --view status`. The owner's map of the whole plan is the parent's outcome map: `lean-change outcome-map` on the finished parent shows one row per part, with its statement, its check and its result.
