# mistakes-report

One script, run every day by the job `steward-retro-mistakes-report` (docs/t3-link-renew.md), that keeps one page on shartifacts up to date, "Failures that repeat", always the last 7 days beside the 7 before: whether failures get rarer, how the development process did, then the mistakes that repeat. No new service, no join to T3. The design is the "smallest first step" in the agent-traces audit (shartifacts page 05b4024e55201cca4768a408, section 5; insights 1 and 2).

Personal profile, Linux only (`docs/profiles.md`). Nothing is read on the work Mac.

## Checks against your answers

The page includes the 29 December 2026 inventory of judgment checks and agent test lists, even when no activity logs are available. The evaluation lead owns the comparison with answers held out of development. The inventory describes that release. It does not inspect local overrides or infer a score from a benchmark, a refusal or an agent grade. Update the inventory and its coverage test when a check, test list or scoring status changes. No examples, private settings or answers are read for this section.

## What it reads and writes

| | Path | Notes |
|---|---|---|
| reads | `~/.local/share/agent-traces/emitted/review/*/findings.jsonl` | The review log. Contract: `~/.local/share/agent-harness/findings-contract.md`. Blocking findings (`effective: blocking`) and `escape` events. Findings come only from `agent-traces review add`. `change review` keeps its findings in its own records, as `land` did when it ran the reviews, and Table 1 says so. `land` writes only `escape` events here. |
| reads | `~/.claude/projects/**/*.jsonl` | Claude Code session files. Failed `tool_result` blocks (`is_error`). |
| reads | `~/.local/state/` (`--logs-root`), and on any machine but omarchy also a copy of omarchy's logs in `~/omarchy-state/` (`--copy-root`): `coordinator/actions.jsonl`, `agent-harness/guard.jsonl`, `agent-ops/agent-check.jsonl`, `agent-ops/agent-check-utility.jsonl`, `public-text-check/log.jsonl`, `agent-ops/workflows.jsonl` | For "How the process did", below. Merges and refusals go through `agent-harness/workflow_clients/fleet_sources.py`, the reader `fleet-view` uses. |
| reads | the board, through `plane-item show`; GitHub, through `gh` (this repository only) | For "Do failures get rarer?", below. Read only. |
| calls | `claude -p --model claude-haiku-5-5` | Headless, no hooks, no tools, no session saved. One call per 20 items. |
| writes | `~/.local/state/mistakes-report/` | State, below. |
| publishes | `https://shartifacts.internal.cartwmic.com` | One html page, created once, updated in place (POST, then GET and PUT with `base_version`; a 409 is retried up to 3 times). |

## Do failures get rarer?

The first section (`rarer.py`). No model. Up to two sentences from it stand before everything else on the page: the failure at the top of the list has not moved and a failure that has a case came back.

**Set it up.** Put the key of the board item whose children are the failures in the local chezmoi data and apply:

```yaml
mistakesReport:
  board: WORK-12
```

It is empty by default, and then the page says "not set up". The template `mistakes_report_config` checks it, and `settings.json` beside the code gets it.

**What to write on the board.** Each child of that item is one failure; its title is what the page shows. A cancelled child is left out, but for a counted one: cancelling closes no failure, so it stands there as one that nobody has. These comments count, each on a line of its own, several in one comment if you like:

| Line | Meaning |
|---|---|
| `Counted by: guard RULE` | The refusals of that rule in `guard.jsonl`: the number that the guardrail tables show. |
| `Counted by: agent-check CHECK` | The refusals of that small-model check, likewise. |
| `Counted by: seen` | The lines that start with `Seen again:`, by the time of the comment. `Seen again (3):` counts as three. Before the first such line nobody counted, so that time reads "not counted yet", not 0. |
| `. Harm: high` after any of these | The failure is ranked before the others that happened this week. |
| `Given to: THREAD` | An agent repairs it from now on. The newest one counts. |
| `Has a case: NAME` | An agent case tests for this failure. The name does not reach the page. |
| `Happened N times in the week it was finished.` | Written by `plane-item transition` when it finishes the item. It refuses an item with a `Counted by:` line that the newest published run does not let go (`fell` in `runs.jsonl`). |

The newest `Counted by:` line counts, and it corrects a wrong one before it. A failure with none is "not counted yet". A line that starts with `Counted by:` and has another form, and a comment with no readable time, are skipped and the page says how many. A rule that no log names is "not measured", not 0: it may be misspelled.

| Number | Meaning |
|---|---|
| Order | What happened this week comes before what did not; then high harm, then this week's count. For an item in work whose repair went live less than a week ago (`Has a case:` since `Given to:`), the page counts from the day it went live and shows the rate a day before and after so earlier days do not hide its effect. A finished item is ranked only when it came back. |
| Can be finished | The case of an item in work was named when it was given out or later, and at least a week ago (whoever repairs it writes that line when the repair is live, also for a second repair), and it happened less often this week than in the 7 days before it was given out. A failure that was quiet in both weeks stays open, until it is measured or the owner says that it may close (`plane-item transition --signed-off`). Once its repair is live, an open one does not hold up the next repair. A week that was not measured is no drop: when the counting began with the repair, a new `Given to:` line a week later, and a new `Has a case:` line, give it a week to compare with. |
| The first that nobody has | The first in that order that happened this week and is not of the group `started`. One that was finished and only reopened, with no new `Given to:` line, is one that nobody has. The page says this, and the two counts of each item in work; the Coordinator decides what to do. The daily job (`stewards.ts`) sends these sentences, which the command prints as `todo:` lines, to the Coordinator, but only when a step is another than in its last message that was sent (`told` in its row of `workflows.jsonl`). The steps are in the line `state:`: for each item in work `no date`, `no case`, `live` (its week of measuring runs), `can be finished`, `not rarer` or `no week to compare` (the week before it was given out was not measured) or `not measured` (this week has no number), and the first that nobody has. `?` could not be read this time, and that is no change. |
| "Has not moved for a week" | The most frequent failure, or else the first in that order, happened at least as often this week as the week before, also while it is being repaired. Nothing is said when it did not happen or was not measured the week before: a failure that is new this week had no week to move in. |
| "Came back" (a finished item) | It happened this week after it was finished, more often than in the week it was finished (in the 7 days before, when the owner closed it). The date is that of the comment `plane-item transition` writes when it finishes an item. An item finished by hand in Plane has none: the page then lists it apart. |
| Right answers of each agent | From the rows of `agent-ops/workflows.jsonl` with the workflow `agent-cases` and the action `case`. Runs that were `right`, of those that were `right` or `wrong`, in the newest version that was run in that time. A version is as new as its first run. Control cases count like the others. Rows marked `old: true` are left out. |
| Do the tests tell us anything useful? | This week and since the first daily result, count changed agents once per run when at least one case needed all three answers. Sum right and wrong answers and known costs from the matching case rows. Show unpriced answers separately. With at least three grades on each side, show when the share right changed by at least two thirds across all grades of each version. Smaller differences can be chance. Manual repairs appear separately. Missing or unreadable logs mean “not measured”. |
| Failures that have a case and came back | The finished items that came back, as above, and have a case. |
| Changes that only added tests | From the newest merge in the landing log back, passing over every other PR (about one in 75 only adds tests, so ten next to each other would never come): the PRs of this repository in which every file is new or changed (not moved or removed), is under `tests/`, and loses no line, and at least one is not a text (`.md`). The count stops at the first of them that a later PR reverted (a title that starts with "Revert" and names it by number or by title, or GitHub's own line `Reverts #N`), or that a `Caused by:` line names, and at ten, which is what is needed before the owner is asked. |

The daily job starts the cases before making the page. The page log keeps the figures under `failures.daily` and `failures.repairs`.

A board or a GitHub that cannot be read is "not measured" and never stops the page. The board is read one item at a time, because Plane answers 60 requests a minute: when it says it is too busy, the report waits a minute, at most five times in a run. After five minutes it reads no further item; the open ones come first. A failure that could not be read has no count. What went wrong is in `failures` in `runs.jsonl`, not on the page. If the section itself fails, the page says so and `failures_error` holds the error.

## How the process did

The second section (`process_week.py`). No model: it counts log rows for the 7 days up to the run beside the 7 days before.

The landing log has rows of two tools. Up to #2122 `land` also ran the reviews: rows with action `land`, stage `review` or `flag`, and `flag-ruling`. Since then `change review` does, and its rows have the action `review`. Both are read, and a week or a PR can have rows of both.

| Number | Meaning |
|---|---|
| PRs merged by land, by the owner's override | `land` results `merged`; approved `owner-override` results, which went past the review. Each PR once, at its first merge. Merges made any other way are not in this log. `land` writes a `merge` row with outcome `sending` just before it merges. Such a row must name its PRs, as a merge must. A PR with such a row and no final row that says it merged is not counted; the page says how many there are, whether or not GitHub confirmed the merge. The two medians below leave it out and say so too; when it is the only one of that week they read "not measured". |
| Review rounds per merged PR | Median, up to the merge. In the old rows a round is one `land` run in which a reviewer wrote a new review of the PR. A first check of a repair (`look: "first"`) contributes time but no whole round. In the new records a whole round is one `round` number of the PR with a `recorded` or `incomplete` row: several reviewers, or a cancelled round that was run again, are still one round, and `unchanged` is not a new review. A round for the PR in the review log counts too; neither tool writes there. A review whose row has no `pr` but names several PRs in `prs` is counted for none of them, and the page says for how many tries that was so. |
| Time to merge | Median. From the start of the first review or of the first `land` run on the PR, whichever came first, to its merge, by `land` or by override: the `sending` row of the run that merged it, or its result when it has none. A cancelled review or a refused try counts as a start. When the PR was opened is not in these logs. |
| Tries at landing that were refused | Final `land` refusals, in total and by the stage that refused. A refusal of `change review` is not one. A try that T3 cut off counts at the merge, whatever it was doing. A stage the page does not know counts as "at another step". |
| Faults that got past review | `caused-by` rows of `land` with the outcome `fault`: a merged repair named the change that brought the fault in. `change/CONTRACT.md`, "The fault a repair names", says which merges are repairs. `land` began to log this later than the rest, so these rows are taken as a log of their own that starts at the first one on each machine: a week before it, or a copy without them, reads "not measured". |
| A reviewer had named it | How many of those faults a reviewer had named, as the repair says. A line that does not say is counted apart and never taken for a no. |
| Repairs that do not say which change caused the fault | `caused-by` rows with the outcome `missing`. `not-recent` is neither a fault past review nor a gap. |
| Guardrail tables | One row per rule in `guard.jsonl`, per check in `agent-check.jsonl`, plus `public-text-check`, `land-flagger` (the small model that points reviewers at changes) and `utility-sample`. |
| Refused | `refuse` and `deny` rows (the check on agents' briefs writes `launch` as the `door`, not a rule; its `told`, `reseat` and `unsourced` rows are notes and are not counted; nor is a `slow` row, a safety check that took over 10 seconds and answered, or a `not-judged` row, a call of a tool that no guard knows); for the small models the outcome `refused`. `agent-check` writes a refusal to both logs: a row in `guard.jsonl` is left out only when its twin (same rule, time and session) is in `agent-check.jsonl`. |
| Flags sent for review | `counted`, `churn`, `warn`, `critical`, `reassess` (`OUTCOMES`), the flags of `land-flagger` (`flag-ruling` rows, or `hint` rows with `positive`), and `handoff` of `quiet-judge` (a silent thread that is stuck): the check raised a flag and did not itself refuse. The flag does not say how the work ended. |
| Let through | `let-through` rows (a second flag after a refusal), `override` rows in `guard.jsonl`, `skipped` rows of `public-text-check`. A rule that writes no such row shows "not measured". |
| How many were right | The latest weekly sample (`agent-check utility-sample`) on each machine, with its dates. Samples are never added up. It is not random: it takes every refusal of its 7 days whose corrected reply it can find, and a small model grades them. The page says so beside a removal proposal. For `land-flagger` it is "not measured": no log says it. |
| Cost | An estimate, for this week and the week before. `cost_usd` in the logs: the provider's price, or list price when it gave none. A call with no `cost_usd` is never counted as free: the page says how many had no price. `change review` writes 0 for a call with no price, so a 0 there is read as no price. An amount below one cent shows as "under $0.01". On/off rows and skipped checks are not calls. The reply checks (`stop`) are sent together and the log puts the cost on the first, so they share one figure. |

**Cleaning.** Each raw row goes through one `pick_*` function in `process_week.py`, which checks the type of every field it uses. A row with a wrong type, an unknown outcome, or a time that has not come yet is skipped. So is a merge that does not name its repo and PRs, any landing row but a refused result that names no PR at all, a landing row with no `duration_ms`, an on/off row with no `mode`, and an `agent-check` row in `guard.jsonl` that is not a refusal. In the landing log `LANDED` lists every stage and outcome that `land` and `change review` write, also those the page does not count; any other is skipped. Only rows of other actions there are left out without a word. In the weekly sample log every row must be a sample. The page says how many were skipped, and each number they could change says so too: a 0 then reads "not measured". A rule name that is not a short identifier (letters, digits, `. _ / : -`) counts as "other". If the section fails all the same, the page says so in one line, the other tables are still made, and `process_error` in `runs.jsonl` holds the error.

**Two machines.** The report runs on omarchy since 2026-12-23, where the work is, and reads only that machine's logs in `~/.local/state/`: no log is copied for it. The other linked computers have a small table each (below). On any other machine, or with `--copy-root`, it reads two: its own logs, which it calls the pod's, and a copy of omarchy's in `~/omarchy-state/`, laid out the same way. Nothing makes that copy any more; a log that is not in it is named on the page. The rest of this part is about a page that reads two. An event that is in both files counts once; equal rows within one file all count. A landing row is recognised by the fields the page uses, so a full row and its cut-down copy are one event. Any other row is recognised by its `action_id`, or by all its values when it has none: those logs are copied whole, and different events in them can look the same in the few fields the page uses. The paths are one table, `LOGS`.

- A number that covers one machine says which ("the pod only"). A log that is not in the copy reads "not copied from omarchy".
- The landing log holds long free text, so a copy of it may be cut down to the rows and fields named here, which are all the page reads. Leave out `fitsReason`, a reviewer's words and the text of `reason`:

  | Rows | Fields | Values of `stage`: `outcome` |
  |---|---|---|
  | `land`, `owner-override` | `ts`, `action`, `stage`, `outcome`, `run`, `change_id`, `repo`, `prs`, `duration_ms`, on a landing `merge_sha`, on an override also `card` and the fixed word `given` for `reason` (a landing without them is a skipped row), `failed_stage` (without it a refusal counts under "the log does not say where"; `other` is a step the page does not name), and on `review` rows `pr`: a whole number, the PR that was reviewed | the page counts `result`: `merged`, `refused`, `approved`; `review`: `written`; `merge`: `sending`. Any other row only helps to date the first try |
  | `flag-ruling` | `ts`, `action`, `stage`, `outcome`, `run`, `change_id`, `repo`, `prs`, `duration_ms`, `pr` and `id` (which flag) | `review`: `confirmed-new`, `duplicate`, `dismissed`. The page counts them as the flags of `land-flagger` |
  | `review` | `ts`, `action`, `stage`, `outcome`, `run`, `change_id`, `repo`, `pr`, `duration_ms`, `round`, optional `look`, and on `hint` rows `cost_usd` and `positive` | `review`: `recorded`, `incomplete`, `unchanged`, `ok`, `refused`; `hint`: `checked`, `abstain`, `ok`, `refused`; `load`: `ok`, `refused`; `result`: `reviewed`, `incomplete`, `refused`, `failed`, `cancelled`. The page counts `recorded`, `incomplete` and `checked`; the others date the first review |

  The old `land` rows with stage `flag` and outcome `checked` are the small model's calls. A copy keeps their `cost_usd` too.
- `agent-ops/workflows.jsonl` gets rows every hour, so the time of its last row is the age of each machine's logs. The page prints it, and warns when it is missing or older than 36 hours. The copied landing log is the one exception, because it comes on its own: its age is the time the copied file was written. The page prints that too, since what landed after it is not counted. Older than 36 hours, the page warns, and every number that rests on the landing log says when it was last copied. The page also lists the last row of every other log, without a warning: a quiet log is not a broken one.
- Review records copied from omarchy lie in the pod's own review folder with no mark, so that folder is read once and stands for both machines. If that copy stops, only the age of the newest record shows it.

A number a log cannot give is never 0: the page says "not measured" and why (the log is missing, starts later or stopped earlier). Missing logs are named at the top of the section, with the number of rows skipped. A cut-off last line is a skipped row. A "not measured" keeps the note the number would have had. An empty week inside a log that goes on is a real 0, except for a check that logs each answer: with no answer in a week it reads "it gave no answer in that time".

**The other computers.** The workflow reads each computer of `look_back_computers` first (`docs/t3-link-renew.md`) and passes what `steward-checks/count_days.py` counted there in the 7 days up to the run (`--others`). `other_computers.py` makes one small table for each: T3 runs, scheduled runs, refused actions, small-model checks, landings, failed tool calls. A log that is not there, or could not be read, says so and is never 0. A computer that was not read has the reason in place of a table. The detailed figures leave these computers out. A guardrail is not proposed for removal while one of them was not read, while its refused actions, small-model checks or public-text checks could not be read in full, or when the guardrail refused something there in those 7 days. A log that does not exist there is no reason.

**Removal proposals.** The owner decides; nothing is removed by code. A proposal is one of three claims, and `land-flagger` is never proposed:

| Claim | Period | It rests on |
|---|---|---|
| `public-text-check` caught nothing | the last 4 weeks | the public-text log |
| A small model caught nothing: nothing refused, flagged or let through, and no sample from that time holds a refusal, graded or not | the last 4 weeks | the small-model log and the refusal log. No row of the sample log from that time was skipped |
| Fewer than half of a small model's sampled refusals were right, on every machine with a sample | the days the usable samples cover, up to now | the small-model log, and a usable sample from at least one machine |

One test, `lacking()`, asks whether the evidence for the claim is complete for the whole period on **every machine the page reads**. A period is made up to whole weeks. All of this must hold on each machine:

| Evidence | Needed for |
|---|---|
| The hourly clock is at most 36 hours old; for a copied landing log, the copy is | every claim |
| The log is there, starts before the period, and its last row (for a copied landing log, the copy) is at most 36 hours old | every log above except the sample log |
| No row in the period was skipped; a cut-off last row is a skipped row | every log above |
| The check has a record from before the period | every claim |
| It was on when the period began, and never off in it | small models |
| It gave an answer in each week of the period (a failed call is no answer). Only the small models and `public-text-check` log each check | every claim |
| Either a usable sample: the newest one, at most 14 days old, at least 20 graded refusals, and it says its window, how many it could not match and how many it could not grade. Or no refusal by this check, in its logs or in any sample there, and no skipped row in the sample log there, since the first day the usable samples cover: then there was nothing to sample | the sample claim |

If anything is missing there is no proposal, and the page says what is missing and on which machine under "Not proposed, and why". The sample log needs no older rows: its newest row says itself which days it covers. The sampler runs on omarchy only. When the check refused something on a machine with no usable sample there is no proposal, and the page says since when, on which machine, and why. It gives no number: the logs and the samples can each hold refusals that the other lacks. A sample holds a refusal when `sampled`, `unmatched` and `errors` add up to more than 0; one that lacks `unmatched` or `errors` is taken to hold one. Apart from the refusals it holds, a sample that is not usable neither supports nor stops a proposal. If one from the last 4 weeks holds refusals, the check is not said to have caught nothing.

A guardrail that by design runs on one machine only is therefore never proposed by a page that reads two: the other machine has no record of it, and the page cannot tell "does not run there" from "the record is lost". The reason shown is "it has no record before ...".

A check done by code (every rule in the refusal log that calls no model) logs only what it stops, so a quiet week of it cannot be told from a week in which it did not run. It is never proposed. When it caught nothing in 4 weeks and all the other evidence is complete, one sentence under the proposals names it and says why.

Only counts, rule names, dates and file names reach this section: no reason, command or message text. A new rule needs no change here: it appears under its raw name until `WHAT` in `process_week.py` says what it stops. A new outcome in `agent-check.jsonl` needs a line in `OUTCOMES`; until then its rows are skipped and counted.

## Table 1 and 2: mistake classes

`classes.json` is the fixed list of classes (id, plain name, description) plus the model id. The classes came from reading the 27 escapes and a sample of blocking findings; replace them when the data says so. A change to the list or the model invalidates every saved answer (the next run classifies everything again; about 740 items cost about $0.16 at list price).

The model sees, per item: kind (finding or escape), item, text (1500 characters), obligation or `found_by` (300). It answers `{"<number>": "<class id>"}`. A reply with a missing number, a number outside the batch or an id outside the list is asked for again once; if items still have no class the run fails, publishes nothing and keeps the answers it has.

Counted: blocking findings by their log time, this week against last; escapes the same, plus "all records" (every escape in the log). When the review log is missing, or does not cover a week, that week's counts and totals say "not measured". Two examples per class: the newest.

## Table 3: failed tool calls

No model. The session files are those of the machine the report runs on, and the page says so. A file last written more than an hour before the two weeks began is not opened: it cannot hold a result from them or from a saved last week, and reading every old session can take longer than the job may run. A result counts once per `tool_use_id` (the files repeat records per content block and hold copies of resumed sessions). Rows group by tool name and the first 100 characters of the first line of the error text, with `<tool_use_error>` tags removed. When the second line is an `at [...]` pointer (which argument a check complained about) it is added to the text. Every `Invalid parameters for tool 'X'` failure of one tool is one group, whatever argument it names; the row shows the commonest wording and how many other wordings it covers. A first line that is exactly `Exit code N` is a command's own exit status: counted in one summary line under the table, not as rows. Top ten by the larger of the two weeks.

## Weeks and snapshots

This week is the 7 days up to the run; last week the 7 days before. After each run `snapshots/YYYY-MM-DD.json` keeps this week's counts. A later run takes as last week the snapshot whose week ended within an hour of its own week start and which was made with the same class list; (the hour allows for a run that took longer: a failure of those minutes can count in both weeks or in none); otherwise (the first run, a missed day, a page made at another hour, a changed class list) it counts last week from the logs and says so on the page. A snapshot from a run that could not read the review log for its week is used for the tool table only: findings and escapes are then counted again from the log. A same-day rerun therefore never takes its own snapshot as last week.

## State files (`${XDG_STATE_HOME:-~/.local/state}/mistakes-report/`)

| File | Contents |
|---|---|
| `page-id` | The shartifacts page id. Delete it to publish a new page. |
| `classifications.json` | `{"classes_hash", "labels": {"<item>\|<finding id>": "<class id>"}}`. Escape keys are `<folder>\|escape\|<sha1 of item, head, text>`. |
| `snapshots/YYYY-MM-DD.json` | `{start, end, classes_hash, findings: {class: n}, escapes: {class: n}, tool_errors: [[tool, key, n]], command_exits, review_gap}` for the week ending at the run. |
| `runs.jsonl` | One line per run: run id, UTC time, duration, items classified, calls, tokens, list-price cost (`cost_usd`: the model calls of the report itself, also when it then failed; `helpers`: the computers on which the job started a small helper, and `helpers_cost` says that T3 does not know what they cost), counts, page id, version and publishing conversation (null when unknown), where last week came from, `logs_missing`, `logs_old`, `rows_skipped` and `removal_proposals`, or `process_error`; `failures`, or `failures_error`. |
| `page.html` | The last page built. |

## Run it

```
mistakes-report                 # classify, build, publish; prints tokens, cost and the page URL
mistakes-report --no-publish    # write page.html in the state directory and stop; saves no snapshot
mistakes-report --computers TEXT --others JSON   # the workflow passes both: which computers were read, for the top of the page, and the numbers for their tables
mistakes-report --copy-root DIR # read omarchy's copied logs from DIR
```

Tests: `kgate test tests/mistakes-report` (the model and shartifacts are replaced by fakes).

## Turning it off

Set `mistakesReport.enabled: false` in the local chezmoi data and apply: chezmoi stops managing the command and its code (they stay on disk). Switch the schedule of `steward-retro-mistakes-report` off too, because the command that stays on disk would go on.

## The retired timer

`mistakes-report.timer` and `mistakes-report.service` (once a week) are gone. One apply on a host that still has them runs `run_onchange_after_78_retire_mistakes_report_timer.sh`: it runs `systemctl --user disable --now mistakes-report.timer`, removes both unit files and reloads systemd. `~/.local/state/mistakes-report/` and the published page stay. Prune that script, its `.chezmoiignore` lines and its test once every machine has applied.
