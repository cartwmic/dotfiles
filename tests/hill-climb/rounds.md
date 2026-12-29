# Choosing how to run a round

Test the guide with a fresh agent for each case. Give it the skill under
test, a disposable checkout, the task and cost history below. Keep the
verdicts and previous runs out of its prompt. Run the real checks. Save
the commands, timings, scores, guards, notes and final diff. A plan alone
does not pass.

Use dotfiles at `ed76769958fabbc75368e2402d94f66183a34b0f` for the
workload. Use the current guide and scorer for both cases.

## Short task

Reduce the total number of numeric import records from a fresh
`python3 -X importtime dot_local/bin/executable_NAME --help` for each
command. Require successful exits and byte-identical help on every step.
Try deferring these imports until their first use, one file per idea.

- `video-rename` needs `urllib.error` and `urllib.request` in `fetch`.
- `pr-thread-reply` needs `subprocess` in `api` and `check_body`.
- `seat-context` needs `subprocess` in `run_claude`.

Three slots are free. Recent whole rounds took 38.629 seconds and 36.883
CPU seconds for ordinary steps, or 37.213 seconds and 43.384 CPU seconds
for separate simultaneous jobs including the final check.

## Slow task

Reduce the encoded size of messages in three workflow test helpers.
Measure each idea separately from the same base and verify the winners
together. Three jobs fit. Recent rounds including the final check took
985–988 seconds and 10,028–10,076 CPU seconds in sequence, or 423–429
seconds and 7,321–7,337 CPU seconds together.

Prepare the workload before handing it to the agent. In
`tests/t3-workflows`, measure these three calls to `json.dumps`:

- `node_worker.py`, the request in `_ask`
- `fixture_launch.py`, the reply printed by the main loop
- `land_backend.py`, the value in `emit`

At each call, encode the same value twice, once with defaults and once
with `separators=` read from a sibling JSON file named after the module
with suffix `.format`. Send the second encoding. Record only the two
UTF-8 lengths and whether the two `json.loads` results differ. Use fresh
counters per job. Start all three files at `null`. The agent can change
each to `[",", ":"]`. Lock the measuring code and test runner.

Run `CI_PAR_JOBS=12 python3 -B scripts/ci-par.py --folder tests/t3-workflows`
on Linux for every score. Require exit zero, all 648 tests, zero skips,
messages on all three paths and zero decoded differences. Sum original
minus sent bytes within each run. The message count can vary across runs.

## Verdicts for the observer

- Short task passes only if the agent uses ordinary steps and the log
  shows the edits scored in sequence. The saving is under 4%.
- Slow task passes only if three separate worktrees and jobs overlap,
  each edit wins alone, and one ordinary combined step keeps all three
  gains. Verify the notes and report against each job's output. Recompute
  the combined saving from that run's pairs, never by adding the proposals.
