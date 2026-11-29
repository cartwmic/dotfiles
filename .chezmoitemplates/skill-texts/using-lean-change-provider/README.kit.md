# lean-change-provider

The agent kit's `change` program, which runs as the `lean-change` workflow, for software changes. It checks; the driver works.

```text
explore -> intent-approval -> (plan if hard) -> implement -> verify -> review -> end
```

- The intent names an executable check for each criterion. The owner approves it in their own words. A lead can instead record a delegated approval (`using-loop-engine`'s `references/agent-usage.md#delegated-approval`); user instructions that name someone else to approve this repo's intents are a standing grant for it. Ask the owner when no delegation covers the step, or the step adds, drops or changes an approved outcome.
- `verify` runs the checks and binds the result to the repository tree. Any later edit or commit makes it stale.
- The old-vs-new check is on by default: `verify` also runs each check on the base commit with the proof files laid over
  it, and each criterion says what it must do there (`fails`, `same`, `absent`, or `none` with a reason). `--proof-path`
  at setup names the directories or files that hold the tests and journeys.
- Profile `b` adds one fresh-context check of the draft intent before the owner sees it (six fixed questions: use,
  edge, control, terms, criteria-gap, principles-gap; the packet carries the owner's design principles) and one fresh-context diff review with six fixed questions (intent, scope, edge cases,
  checks, docs, the owner's design principles). Every finding gets a disposition.
- Profile `c` is the same code with the intent check and the review state absent.

Command: `lean-change`, the kit's wrapper for its `change` program. Commands: `setup`, `verify`, `intent-packet`, `review-packet`,
`review-check`, `outcome-map`, and the workflows host protocol on stdin when it has no argument. Driving procedure: the `using-lean-change-provider` skill.

`outcome-map` makes one page for the owner from a finished run. It reads `workflows show RUN --view full` on stdin and prints HTML
on stdout. It writes no file. The section "What was approved and what ran" shows the goal, each criterion with one
label, and each issue with how it was settled. With `--into AR_PAGE` the section goes into Accountable Review's page at
its two anchors and every other byte is kept; a page without the anchors exits 1. Exit 0 on success. Exit 1 on any
error, with the message on stderr and nothing on stdout.

The labels are:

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

The section's first line is one of:

- `These results are current: the last run of the checks (<verification id>) used the code as it is now.`
- `These results are out of date: the code changed after the last run of the checks (<verification id>). Code fingerprint now <tree>; when checked <tree>.` Each row with a recorded result then starts with `out of date: `.
- `The checks have not run yet for the latest goal (<intent id>).`
- `The last run of the checks (<verification id>) could not be read: <error>`
- `It is unknown whether these results are current: <reason>`
