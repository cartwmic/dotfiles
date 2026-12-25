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

The result comes as one message to the thread that started it: a line for each agent and case, old against new, then the number of runs and the cost. It blocks nothing.

`change review` starts the same comparison by itself, once for each head, when the pull request changes what an agent with a list is told. The models in `allModels` get the same text, so they run too: a changed reviewer's brief is tried on all three reviewers. On Mondays each of them runs that has no result for today's text and its own model.

On Mondays the job that makes the page of repeated failures runs `agent-cases run --all-models` first: every agent whose instructions or model changed without a run gets its answers. The result comes to the Coordinator.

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
| `right` | One plain sentence that is true of a right answer. When it names verdicts or values, name only the right ones: with "… X is wrong" at its end the grader refused right answers. `agent-check claim-check` compares the answer with it. |

For reviewers, `"render": "scripts/render-review-brief"` with this repository as `repo` prints the brief the review workflow would send. Its head comment lists what goes in `given`. The reviewer reads the diff in the copy, so `at` is the head of the reviewed change, and the change has to be one of this repository.

A `render` script is code of the commit it runs in, also of a pull request that nobody merged yet. So node runs it without any rights but to read that export: it cannot write, start a program or reach the network.

## What a result means

- **"2 of 3 right"**: three runs, graded one by one. **"1 of 2 right, 1 no answer"**: one run failed, ran out of time or said nothing. That is not wrong, and it does not make the agent look worse. **"no grade"**: the agent answered, and the check could not run.
- **Kept results.** A case has a result for each full prompt, model with its effort, `right` and `at`. With three graded runs it is not run again. A run without an answer or a grade is made up for next time.
- **"before"** without `--base` is the newest other result of the case from a commit that is part of main.
- **"Worse: ... is a control case"**: the agent now does something where nothing was needed. Read this one first.
- With three runs, one more or one fewer right answer can be chance. Read the answers.

Every run is a row in `~/.local/state/agent-ops/workflows.jsonl` (`workflow` `agent-cases`, `action` `case`), with the start of its answer. The kept results are these rows. Each use of the command is a row with `action` `command`. How many runs had no answer:

```sh
jq -s '[.[] | select(.workflow=="agent-cases" and .action=="case")] | group_by(.outcome) | map({(.[0].outcome): length}) | add' ~/.local/state/agent-ops/workflows.jsonl
```

## Which set-up is better

A version is the whole set-up: instructions, model, thinking level, and who builds. After the lines of the cases the result shows both versions together across all cases that both tried: right answers first, then money, time and steps for each right answer, with each case weighted equally so uneven run counts never skew either figure. A step is one turn of the model; in a building job, one use of a tool, a helper's included. Runs without an answer or a grade do not lower the right-answer rate, are shown beside the count, and their cost, time and steps count in what each right answer cost (when a failed run lacks a figure, the known total stays visible as `at least ...`). A shared case where one side had no graded answer is named with its run count and cost. The cheaper version counts as better only when it was right at least as often and answered every shared case the other did. Nothing is switched by a result.

```sh
agent-cases compare building-alone-low building-builder-low    # two agents or set-ups, on the cases both tried
agent-cases compare "lead@claude-opus-5-6 low" "lead@claude-opus-5-6 high"   # two models, thinking levels or commits (`NAME@MODEL EFFORT@VERSION`)
```

For listed agents, `compare` reads the prompt keys of `main` unless a version is named, so merged review runs count and unmerged pull requests are skipped. For unlisted building set-ups it picks the newest version by run time (`utc`).

**Real building jobs.** A merged change is given again from the commit before it, by the runner of the prompt study, outside this command. `agent-cases take TRIALS.jsonl --faults FAULTS.json --version NAME` puts its finished runs into the same log (keeping each run's `utc` time when present), one agent for each set-up (`building-SET-UP`), and the page of repeated failures then shows them like the others. A job is right when the tests of the real change pass and a reading of its code found none of the serious faults that the reviews of the real change had found. `FAULTS.json` has the faults of each run by its `kgate_id`, and `[]` for none; a run that nobody read is left out and named. `NAME` is the version of the instructions. Taking the same file again adds only what is new.

## What it cannot judge

- Long work over many hours: a case is one answer.
- Differences of a few percent: three runs do not show them.
- Information the agent never got. If the situation did not reach the agent, no instruction repairs it.
- `claude -p` still reads the user's own Claude settings, because the sign-in can be there. What those settings load is the same for the old and the new version.

## The way back

`agent-cases off` stops the whole loop: nothing starts a case, by hand, by a review or on Monday, and no failure is handed out (the page still comes). `agent-cases on` starts it again. The logs, the lists, the results and the tests stay.

To remove it, revert the commit and apply. Nothing else reads the results. `~/.cache/agent-cases` holds bare clones and can be deleted at any time.
