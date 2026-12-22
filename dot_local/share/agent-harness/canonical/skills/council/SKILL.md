---
name: council
description: Use when the owner asks for a multi-seat council on any subject, including prior art, design, reviews or research.
---

# Council

Run `seat-models show` to find the configured seats and models.
If `seat-models` is missing, ask the owner which models to use.
Start independent delegates in parallel with the same inputs. For reviews,
use the existing bar in `~/.local/share/agent-harness/finding-triage.md`,
`reviewing-prs` and `~/.local/share/agent-harness/design-principles.md`.

## Round 1

Give each delegate the owner's question verbatim and the raw sources.
Ask what the user gets and when. Require a source for each example.
Save local inventory, comparisons, equivalents and collisions for Round 2.

In each round, verify findings read-only as delegates return. Wait until
everyone in the round has finished before editing any files.

## Round 2

Send every Round 1 idea and finding back to the seats, including anything
only one reviewer caught. Ask them to check the local behavior directly.
To claim “covered” or “already handled”, quote the local line at `path:line`
that gives the same result at the same trigger and the same lifecycle stage.
A merge gate cannot establish readiness or replace a pre-review check.

Compare incremental changes with ways to unify or replace overlapping tools
or extract a shared primitive. Say what each option saves or costs the user.

In Round 2 and the final report, mark each item kept, consolidated, deferred
or dropped with evidence. Link consolidated items to the decision they share.
Answer the owner's question first. Give incidental local defects a separate section.
