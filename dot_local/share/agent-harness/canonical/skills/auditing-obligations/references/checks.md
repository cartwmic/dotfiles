# Before delivery

Run `vouch check FILE --sources INPUT ... --json`. Fix every reported location before requesting a review. Use local snapshots of the evidence. Cite each file or explain its exclusion.

Start the personal `vouch` workflow with `name`, absolute `file`, `writer`, T3 project ID in `project`, `bar`, the original request in `scope`, the evidence paths in `sources` and your `notifyThreadId`. Set `projectPath` for repository-relative citations.

Give the writer’s configured seat name or a label containing a model name, such as `planner (opus 5.5)`. For a custom label, set `writerModel` to the model ID that wrote the report. Sign-off stops if the writer’s family is unknown or ambiguous. Both reviewers must come from outside that family.

Precision checks the report against the sources, including headlines, units, comparisons, attribution and time windows. Recall reads the sources and request for missed obligations, constraints, counterexamples and contradictions. Both readers return structured findings in one pass.

The author addresses findings together using the [checklist](repair.md). After resubmission the readers may reuse passed sections only while the sources and scope match. Require `vouch verify --json FILE` to exit zero with `sign_off` true before final delivery. An unreviewed draft carries the visible `[UNVOUCHED]` prefix.
