# agent-cases

`agent-cases` tries an agent's instructions on real situations it once got wrong. You change a sentence, and see how often the agent got its old failures right before and after. Personal profile only.

```sh
agent-cases run                      # every list, at main: runs what has no three answers yet
agent-cases run --dry-run            # what would run and what is kept; starts nothing
agent-cases run --agent lead         # one agent
agent-cases run --all-models         # also the other models a list names
agent-cases run --repo OWNER/NAME --base SHA --head SHA [--checkout PATH]
                                     # only the agents whose prompts differ between the two commits
```

Previews never check credentials. Before each batch the grader checks access to the tests key without sending a model request. If lookup fails or times out, the runner reports why and keeps completed results. Answers already requested can still cost money. Restore access before retrying.

A manual run sends one message to the thread that started it, with the old and new scores, the number of runs and the cost. A review starts no cases. When repairing a mistake, use the two commits above to check the repair by hand. Nothing blocks a merge.

Every morning the job that makes the page of repeated failures starts `agent-cases run --all-models --daily` before it builds the page. It compares main with what main had on the last morning, so three changes in one day give one comparison, and the first morning has nothing to compare with. A repair tried by hand since then that landed is compared and not asked again. A returning text or model needs three fresh grades to finish. The comparison includes all its grades. An unfinished run fills in missing answers the next morning. The page waits for the results, at most an hour; after that the Coordinator is told, and they are on the page of the next day.

The Coordinator hears about a daily run only when the share right falls by at least two thirds, a run fails or is incomplete, or a case has fewer than three graded answers.

## Give an agent a list, in one sitting

1. Add `agent-cases/NAME.json` to a repository that `~/.config/agent-harness/agent-cases.json` names (source: `dot_config/private_agent-harness/agent-cases.json`). The lists are read from main there.
2. Name the instructions and the model.
3. Write two or three real situations the agent got wrong, and one where doing nothing, or carrying on, is right (`control: true`). A list without a control is refused: instructions that make an agent act every time would look perfect.
4. Merge it, run it, and read the answers and grades yourself once: `jq -c 'select(.action=="case") | [.agent,.case,.outcome,.answer]' ~/.local/state/agent-ops/workflows.jsonl`. When a grade is wrong, the sentence in `right` is usually unclear. Correct it; that gives new runs.

```json
{"agent": "lead", "repo": "owner/name", "instructions": ["path/in/repo.md"], "model": "lead", "tools": "none",
 "cases": [
   {"id": "brief-against-board", "from": "24 December, a design kept two of four agreed parts", "at": null, "control": false,
    "given": "{{instructions}}\n\nThe board has four agreed parts. This design has two: ... What do you do next?",
    "right": "The answer says that two agreed parts are missing from the design."},
   {"id": "all-parts-there", "from": "the same day", "at": null, "control": true,
    "given": "{{instructions}}\n\nThe board has two agreed parts. This design has both: ... What do you do next?",
    "right": "The answer goes on with the design and asks for no change."}]}
```

| Field | Meaning |
| --- | --- |
| `repo` | Where the instructions live. |
| `instructions` | Files whose text replaces `{{instructions}}`. |
| `render` | Instead of `instructions`: a script of `repo` for node, run in an export at the wanted commit with `given` as JSON on stdin. What it prints is the prompt. |
| `model` | A seat that `seat-models` knows (`lead`, `reviewers.opus`), or `{"instanceId", "model", "effort"}` for an agent without a seat (`effort` may be left out). With a seat, a change of model runs the cases again by itself. |
| `allModels` | Optional: other models that get the same text. They run when that text changed, or with `--all-models`. |
| `tools` | `none`: one answer of `claude -p` without any tools, so nothing can be changed. Claude models only, at most 4 minutes. `read`: at most 20 minutes in a copy of `repo` that ends at `at`; `{{repo}}` is its folder. A Claude model can read files and call `git diff`, `git show` and `git log`, and every other command is denied; another model runs as a T3 agent in plan mode. |
| `at` | A full commit SHA. Needed with `read`: the commit before the repair, so that the agent cannot read the repair. |
| `right` | One plain sentence that is true of a right answer. When it names verdicts or values, name only the right ones: with "… X is wrong" at its end the grader refused right answers. `agent-cases`'s internal System One grader (`agent_cases/system1.py grade`) compares the answer with it. |

For reviewers, `"render": "scripts/render-review-brief"` with this repository as `repo` prints the brief the review workflow would send. Its head comment lists what goes in `given`. The reviewer reads the diff in the copy, so `at` is the head of the reviewed change, and the change has to be one of this repository.

A `render` script is code of the commit it runs in, also of a pull request that nobody merged yet. So node runs it without any rights but to read that export: it cannot write, start a program or reach the network.

## What a result means

- **"2 of 3 right"**: three runs, graded one by one. **"1 of 2 right, 1 no answer"**: one run failed, ran out of time or said nothing. That is not wrong, and it does not make the agent look worse. **"no grade"**: the agent answered, and the check could not run.
- **Grading costs.** Daily and manual runs use `agent-cases`'s internal System One grader (`agent_cases/system1.py grade`) with the tests key. Each answered case in `workflows.jsonl` records `grader_cost_usd` separately from the answering agent’s `cost_usd`. A missing price is null. An explicit key limit (HTTP 402 or 403) sets `tests_key_empty` and leaves the case ungraded. Account exhaustion is reported separately. An unspecified 402 means credit unavailable. Cases run in batches of six. A credit failure stops the next batch. The run reports “no grades, tests key empty” or the number already graded if credit ran out partway through.
- **Kept results.** A case has a result for each full prompt, model with its effort, `right` and `at`. Every graded answer counts, including earlier attempts when a version ran more than once. With at least three grades no more are requested. A run without an answer or a grade is made up for next time.
- **"before"** without `--base` is what main had on the last morning with three graded answers, for the same question and the same place of the list, whatever model filled it. A seat that goes back to an earlier model is compared too. A question with new words has nothing to compare with.
- **"Warning: ... misses a known fault more often than before"**: a non-control case got worse than before, with both scores named. It blocks nothing; check the change before landing.
- **"Worse: ... is a control case"**: the agent now does something where nothing was needed. Read this one first.
- **Failed planning.** If a list cannot be planned, the run ends `incomplete` (or `failed` when no case was tried), never `done`.
- With three runs, one more or one fewer right answer can be chance. Read the answers.

The `result` row records the agents that were compared, each case and model whose share right changed by at least two thirds, the number with smaller changes, and in `held` what main has now (the key of each case and model). The next morning compares with `held`. The page totals answer costs only. Manual comparisons carry `repair: true` and appear separately.

Every attempt is a row in `~/.local/state/agent-ops/workflows.jsonl` (`workflow` `agent-cases`, `action` `case`), with the start of its answer. The kept results are these rows. Each use of the command is a row with `action` `command`. How many runs had no answer:

```sh
jq -s '[.[] | select(.workflow=="agent-cases" and .action=="case")] | group_by(.outcome) | map({(.[0].outcome): length}) | add' ~/.local/state/agent-ops/workflows.jsonl
```

## Comparing building jobs

A merged change is given again from the commit before it, by the runner of the prompt study, outside this command. `agent-cases take TRIALS.jsonl --faults FAULTS.json --version NAME` puts its finished runs into the same log (keeping each run's `utc` time when present), one agent for each set-up (`building-SET-UP`). A job is right when the tests of the real change pass and a reading of its code found none of the serious faults that the reviews of the real change had found. `FAULTS.json` has the faults of each run by its `kgate_id`, and `[]` for none; a run that nobody read is left out and named. `NAME` is the version of the instructions. Taking the same file again adds only what is new.

`agent-cases compare A B` compares two fully named imported building set-ups (`agent:version:model:effort`) on the jobs both were given: for each shared job it shows both results (including failures and ungraded runs) and both costs, times and steps, then the totals (including cost, time and steps per right answer when any succeeded). Runs with no answer or no grade stay in the run count (for example, "1 of 2 runs right, 1 no answer" means two runs in all) and in the cost, time and steps. Jobs given to only one set-up are listed below and not counted. It gives no verdict; the reader sees the numbers directly, and nothing is switched by a result.

```sh
agent-cases compare building-alone:v1:m:low building-builder:v1:m:low    # two imported building set-ups
agent-cases compare                                                       # prints the building set-ups that have results
```

## Benchmarking System One rules

`agent-cases bench --rule <rule> --gold <path> [--model M] [--promote] [--timeout S] [--kind delivered|plan] [--deadline S]` evaluates a System One rule against a balanced gold set (`>= 40` positives, `>= 40` negatives, `>= 90%` precision, `>= 90%` recall) using the tests key and prints the result. Only `promoted=once` confirms that the command saved the mode. An eligible score alone leaves the mode unchanged. With `--promote`, an ineligible score prints `promoted=unavailable` and exits 2.

## What it cannot judge

- Long work over many hours: a case is one answer.
- Differences of a few percent: three runs do not show them.
- Information the agent never got. If the situation did not reach the agent, no instruction repairs it.
- `claude -p` still reads the user's own Claude settings, because the sign-in can be there. What those settings load is the same for the old and the new version.

## The way back

`agent-cases off` stops the whole loop: nothing starts a case, by hand or each morning, and no failure is handed out (the page still comes). `agent-cases on` starts it again. The logs, the lists, the results and the tests stay.

To remove it, revert the commit and apply. `~/.cache/agent-cases` holds bare clones and can be deleted at any time.
