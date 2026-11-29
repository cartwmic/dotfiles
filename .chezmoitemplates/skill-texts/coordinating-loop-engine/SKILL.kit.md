---
name: coordinating-loop-engine
description: Use when delegating independent outcomes to external provider drivers or resuming durable handoffs without controlling peer runs.
---

# Coordinate independent drivers

Outcome: each driver finishes or returns a durable blocker independently of chat history.

1. Confirm outcomes, acceptance boundaries, risks and non-goals. Obtain owner-supplied
   checkout/write ownership and coordination ownership. Do not invent worktrees,
   a scheduler or permission to share a writer; stop on consequential ambiguity.
2. Load the [engine skill](../using-loop-engine/SKILL.md) and the selected provider
   skill at its crate-local skills directory. Generate-PRD additionally requires
   using-generate-prd beside the research skill. The coordinator does not replace policy.
3. Confirm exact profile bytes/hash and separate external role/model commands,
   owner-set spend/resource limits (none by default) and proof owner. Verify model availability once per launch, with one probe, and use no fallback; do not re-audit earlier launches' metadata.
4. Give each driver a durable handoff: outcome, provider/skill, working directory,
   source references, write ownership, confirmations, serial dependency closure,
   escalation owner, catalog/run identity, artifact locators, next observation and
   return destination. Do not copy test isolation into production without permission.
5. Observe each run passively with `workflows show RUN --view status` (the kit has no `monitor`). External execution remains
   the launching driver's responsibility, not a monitor inference. Post meaningful
   source-backed changes and needed owner decisions in the active conversation.
   Observation authorizes no peer append, event, termination or cancellation. Runs started on the Rust engine are observed with that engine's commands (see the engine skill).
6. A blocked driver returns completed outcomes, retained failed outputs, unresolved
   cleanup/ownership, concrete blocker, required decision and resume references.
   Keep successful peers independent; do not restart them to unblock another.
7. Resume from current action/full show and actual files, not a chat summary. Plan
   serial closure, proof and review; ordinary authorized reruns need no new approval.
   Set no outer kill deadline absent an owner limit, explicit resource constraint or
   justified acceptance/execution need. Waiting/polling never terminates work. Stop for
   owner cancellation, such a limit or a stall diagnosed from observable progress,
   never silence or elapsed time alone. Preserve the diagnosis and original failed
   attempt; verify process ownership/cleanup and no overlapping writer before retry.
   Escalate scope/acceptance changes or exceeding owner-set spend/resource limits.
8. Separate execution facts, conformance and independent judgment in final handoff.
   Preserve pending calibration, Git authorization and hosted-delivery obligations.

To split one outcome that is too big for a single run into parts, use a parent run with child runs rather than independent drivers: see [Nested runs](../using-loop-engine/references/agent-usage.md#nested-runs).

Example: retain a research driver's missing-source blocker while a document driver
finishes its own outcome. Return newly supplied evidence only to the blocked driver;
that driver observes its current run before continuing. Do not advance the peer run.
