# quota-report v1

This personal Linux command reports spend and remaining quota, estimates a workflow's cost and sends advisory messages inside T3. It has no authority to stop a run, spend a reset credit, change a workflow or switch a provider. The work profile and pod are outside this release. The recurring timer is separate deployment work.

```sh
quota-report status [--json]
quota-report estimate --workflow change [--stage explore-and-plan] [--json]
quota-report alert [--json]
quota-report alert --simulate tests/quota-report/fixtures/exhaustion.json [--json]
quota-report alert --test-alert THREAD [--json]
```

Use the checkout's `node --experimental-strip-types dot_local/share/quota-report/cli.ts` before installation. The launcher uses Node's native type stripping. Live alerts also use Linux `flock`, `sqlite3` and the local `t3` executable. For `status`, live `alert` and `alert --test-alert`, `--base-dir DIR` overrides `T3CODE_HOME` and then `~/.t3`. It has no effect on `estimate` or `alert --simulate`. Config and state use `XDG_CONFIG_HOME` and `XDG_STATE_HOME`, defaulting to `~/.config` and `~/.local/state`. The optional config file `agent-harness/quota-report.json` holds a numeric `warnUsedPercent` in (0, 100], default 80. An invalid file fails the alert check. No setting is created.

## Status and source boundaries

- T3 already supplies cached subscription windows and daily usage. We use its three read commands directly. Status retains each account's driver, ID, plan, label, upstream check time, windows and available reset credits. Each window has its own age, duration, reset, used and remaining percentages, eligibility and forecast. Its interval starts one reported duration before reset when both are known. Missing times stay unknown. The CLI read time never replaces an upstream observation.
- The `quotaSources` list exposes source metadata and numeric counters. Accounts and windows from those sources join the same evaluation. Provider refusals appear in `notices`. Status exposes only the source key, kind, label and parsed URL origin from `userdata/settings.json`. Match against source IDs, keys, account ID segments and visible source labels. Missing configured keys appear in `settings.missing`. An unreadable settings file reports unavailable. Settings are never written.
- `cost` and `tokens` aggregate T3 buckets by provider over the same inclusive UTC day. Each records its own read time, host, coverage and source gaps. Costs are API-equivalent US dollars. Subscription charges are outside this data. Token components retain T3's categories. A source with no buckets shows no records or unavailable. Partial coverage includes missing source paths and unpriced records. No dollar sum combines incompatible sources.
- OpenRouter spend uses the last seven days of `agent-ops/agent-check.jsonl`. Only that input follows `AGENT_OPS_LOG`. The override marks producer host unverified. Limiting this to System One and excluding the utility log and Pi is our scope choice. Key attribution is unavailable and pricing may include fallback estimates. See `agent_check/CONTRACT.md:190–193` for the action log, secrets rule (191), batch costs and refusals. Line 91 concerns utility sample scrubbing.
- Count `skipped-*` by outcome alone. Batch companions can have zero attempts. Preserve paid rows even with zero tokens. Among attempts with zero cost, separately count those with zero tokens. Older rows without attempts contribute recorded cost and increment `unknown_attempt_rows`. A readable empty interval or all-zero-attempt interval reports zero recorded cost and `zero_attempt_only` when all counts are known. Absent, malformed or unreadable input reports unavailable with null cost. An unfinished last line after at least one finished line is ignored, because another process may still be writing it. The reader never contacts OpenRouter or refreshes any collector.

## Advisory delivery and persistence

A live alert reads limits only. Each stable (driver, account ID, window ID) tuple has a digest key. Display names can overlap or be absent. Blank IDs and repeated observable keys are ambiguous. We cannot distinguish two successive occupants of the same upstream ID. Invalid, future-dated, over-two-hour-old or already reset observations cannot warn, enter history or forecast. Exactly two hours is eligible.

`steward-checks/burn-check.ts:3–7,25,109–137` supplies the precedent for 14-day Weekly history and persistent wake state. Its files were absent on omarchy at design time. The existing `burn-rate.ts:151–190` simulates a list of accounts as a pool. At lines 124–145 and 167–190, transferring an exhausted account's rate to a healthy account can project another gap. We choose independent series and implement the math locally.

Use the oldest continuous observation within six hours of the upstream check, at least one hour earlier. A usage decrease or reset change breaks continuity. Project remaining percentage points at the observed positive hourly rate. Missing history, unknown resets and invalid or overflowing dates give no forecast. Warn at the highest applicable level.

1. Threshold when usage reaches the configured percentage.
2. Runout when projected exhaustion precedes a future reset.
3. Exhausted at 100% or higher, even without history.

Under the state root, `quota-report/history.jsonl` holds 14 days of distinct window observations by check time. `quota-report/alerted.json` independently stores cycles and notice deliveries. Ignore malformed history rows. A corrupt delivery file stops the alert. Drop notices with no successful delivery in the past 14 days. The writer holds a nonblocking exclusive lock across read, observation, delivery and atomic file replacements. Status reads a single complete history snapshot. It never updates cycle state.

Known resets match when less than five minutes apart and the later reset is still ahead. A missing reset keeps an unexpired known cycle while usage stays at or above its prior high within 1e-9. This retains runout level 2, suppresses a lesser threshold for that recipient and allows escalation to 3. Otherwise clear the known cycle. With no known reset, usage strictly below the threshold minus five percentage points clears recipient levels and resets the prior high. On a newly known reset always clear the null cycle. Carry its deliveries only when usage has held or risen and the gap since last observation fits the shorter applicable duration, using 24 hours for unknown durations.

Persist observations and cycle clears before sending. Only exit 0 from `t3 thread send THREAD MESSAGE` advances recipient level and last delivery time. Retry failed recipients on a later applicable reading. A crash between send and persistence can repeat a message. Success means T3 accepted the message. Each distinct provider notice has a six-hour cooldown per recipient.

Coordinator resolution follows `workflow_clients/ask-owner.ts:76` using `AGENT_COORDINATOR_THREAD_ID` then the state file `agent-ops/coordinator-thread-id`. Main follows `watchdog-scan.ts:109`. Both receive all warnings. Running agent threads on the identified driver also receive them. Resolve each instance through `providerInstances[id].driver` in the local settings, falling back to its ID. Treat `claude` as `claudeAgent`. A hub refusal without an identified driver goes only to the fixed recipients, and its text says that no running agents were told. Use the local T3 database read-only for indexed running threads and pending requests across projects. Without the database, `t3 thread list --json` covers only the current project. Skip pending questions because a send can answer them. Discovery and delivery are separate operations, so thread status can change between them. When thread discovery fails, ask `t3 thread show` about each fixed recipient and still warn it unless it has a pending request. The missed agents are recorded as one failed delivery to `Agents`. Unavailable fixed recipients are recorded as failed deliveries.

Simulation reads an array of clock ticks with `now` and either a T3 `limits` object or `usedPercent` and `resetsAt`. It uses a private directory and scripted T3 executable, with no live recipients or live cycle changes. Test alert sends one synthetic message to the specified ID only and leaves cycle state alone. Use a dedicated thread with no pending question.

## Estimates

The desktop reader uses flat rows from `agent-ops/workflows.jsonl`. Workflow and optional stage selectors accept 1–120 letters, digits or characters from `._:@/-`. A stage sample needs no usage reason, explicit `incomplete: false`, valid time and finite nonnegative costs and token counts. A cancelled run can contribute stage samples. `run_has_total_count` counts samples with totals.

Whole samples join by `t3_run` because run names repeat (`token-efficiency/README.md:39`). Requiring distinct nonempty stage thread IDs is our conservative guard. Unique totals must have zero null and incomplete counts, exactly the reported stage count and eligible stages. Token sums must match exactly and cost sums within 0.000001 dollars. Distinct thread IDs do not prove disjoint descendant trees, hence `potential_thread_overlap`.

Report sample bounds, newest age, actual host, exclusion counts and per-component linearly interpolated median, p75 and p90. Separate input, output, cache reads, both cache write durations, base cost, advisor and inclusive cost. Missing advisor data stays null. No samples yields a null estimate. Count explicitly non-Claude rows separately from unknown-seat nulls. Unknown seats make the denominator uncertain. A confirmed Claude null rate above 10% flags reader repair. For manual verification follow `token-efficiency/README.md:41–45`. Check agent step count and reread each stage with `session-cost thread THREAD --json`. Any growth above 2% fails that verification and is a coverage gap.

## Replay and operation

Each invocation appends one scrubbed record to `agent-ops/quota-report.jsonl`. JSON output is the replay record. It includes run ID, UTC, OS hostname, action, mode, trigger, inherited invocation ID or null, elapsed milliseconds, outcome, provider results, alerts per recipient, suppressions, observation transitions and any estimate. Simulation and test alerts have distinct triggers. A live alert under a service invocation outside a T3 thread counts as a timer tick. Other calls are manual. Raw command failures, credentials, secret references and control characters stay out of output and state.

Exit 2 indicates invalid arguments. Exit 1 indicates a failed action, alert read, partial or failed delivery, or log failure. Partial status remains readable. Measure failed reads, delivery failures, suppressed alerts and elapsed time in the replay log. After two consecutive unattended read or delivery failures, manually pause the separately provisioned timer with `systemctl --user disable --now quota-report-alert.timer`. This CLI never schedules or stops anything. Run `node --experimental-strip-types --test tests/quota-report/*.test.ts` for pure cases, the source fence and isolated launcher journeys.
