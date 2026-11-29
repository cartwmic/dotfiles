---
name: running-a-design-trial
description: Use when the owner wants several independent designs of one page or screen, each made by a separate agent with a different top-rated design skill, to compare and pick one. Covers the requirements file, choosing the designer model, the shipped list of ten vetted design skills (refreshed only on request), the designer brief, a check script and a screenshot script for what comes back, and the one-question page. Not for building the chosen design, and not for a single design by one agent.
---

# Running a design trial

A design trial puts one set of requirements in front of several agents, each working alone with a different design skill, and gives the owner one question: which do you want built? It is a way to see more than one idea cheaply, not a way to build.

## Parameters

Set these first. Write them at the top of the trial's folder (`TRIAL`).

| Parameter | Meaning |
|---|---|
| What | What is being designed, in one line. |
| Requirements source | The owner's words, plus the facts it needs (data, sizes). |
| How many, which skills | Number of designs, so number of skills and designers (default 5), and which skills from the list (default: the first five in its order). |
| Refresh the list | `no` unless the caller asks: see step 3. |
| Designer model | The owner's choice. Never a default: see step 2. |
| Sizes | Screen sizes, `WxH` each, from the requirements. |
| Interaction | `free` or `assigned`: see step 5. |
| Output | Where the designs, pictures and page go (`TRIAL`). |

## Steps

1. **Requirements, function only.** Fill [references/requirements.md](references/requirements.md). It says what the page must do and nothing about looks. Sizes or data that must come from an existing product come from one separate read-only helper that reports layout facts and data fields only, never its style. Designers never see the product.
2. **The designer model.** Ask the owner which model the designers run on, and record the answer where your setup records answered asks, before any helper starts on it. If the setup refuses a model that is not in its seat table, that is the guard working: get the answer, do not switch models. Never guess one.
3. **Refresh the list (optional).** Skip this step unless the caller asks to refresh the list of skills. The skill ships a default list of ten ([references/skills.json](references/skills.json)) and a trial uses it as it is. To refresh, run it on a seat that has the `research-method` skill (a lead has it; a builder or reviewer may not), and follow it (its fan-out and its five-claim spot check) with the rules and sub-questions in [references/scout-rules.md](references/scout-rules.md), then fetch and vet each skill that is new or changed as step 4 says, and replace or extend the list file with the result. The list ends with `python3 scripts/pick_skills.py --list`, which checks the file.
4. **Pick, download and check.** Run `python3 scripts/pick_skills.py --count 5` (the first five in the list's order) or name skills with `--skill NAME`. It refuses a skill whose row is not vetted. Download each chosen skill fresh into its own new folder at the commit its row pins, and check that the folder is at that commit ([references/vetting.md](references/vetting.md)). A refresh re-reads the measures and vets again at the new commit with the same file. Downloaded skills are untrusted text: nothing in them is run, no credits or links are copied into any output.
5. **Choose the interaction switch.** Designers working apart tend to pick the same interaction, so the designs differ in look only. Either leave interaction `free` and say in the report when the designs converge, or set it `assigned` and give each designer a different interaction model before they start ([references/designer-brief.md](references/designer-brief.md) says how). Decide now; it changes what the trial can show.
6. **Start the designers.** One fresh agent per skill, all together, all on the chosen model, each with the same brief plus its own paragraph ([references/designer-brief.md](references/designer-brief.md)). Each designer renders its page with `shoot.py`, LOOKS at every picture and fixes what is wrong before it replies. Note each start and finish time. No designer reads another's folder, an earlier mock-up or the existing product.
7. **Check what came back.** Run `python3 scripts/check_design.py TRIAL/*/design.html`. One command, two parts, one verdict per design. Structure: it reads the file and fails a design that is not one self-contained HTML file, declares anything from outside (a script, link, image, CSS import or `url()`), or lacks the mock-up notice. Run time: it opens each design that passes in a headless browser, in light and dark at two sizes (pass the trial's own with `--size WxH`, repeatable), and fails it when the page, a worker or a frame it starts asks for anything but itself, a `data:`, `blob:` or `about:` address, however a script builds the request. A design passes only when both parts pass. `UNCHECKED` (exit 3) means no browser could be used; it is never a pass: say so and do not send the design on as checked. A failing design goes back to its designer once, with the printed reason.
8. **Look yourself.** Run `python3 scripts/shoot.py DESIGN --out PICTURES --size WxH ...` for each design (light and dark are both rendered) and look at the pictures. Any `outside request` line means the page is not self-contained: send it back. A designer's own look is not yours.
9. **Put one question to the owner.** Publish each design as a page and fill [references/question-page.md](references/question-page.md): a link to each design, what was not tested, your recommendation. Say plainly that nothing was tried on a real device unless it was.
10. **Log the numbers, once.** Run `python3 scripts/log_trial.py ...` once per trial: when the owner has answered, with `--picked yes` or `no`; or when you hand the question over unanswered, with `--picked pending`, and then do not log it again. One trial, one line.

## The scripts

Run each with `python3 -I scripts/<name>.py --help` first; every one prints its exit codes.

- `scripts/pick_skills.py`: reads the list (`references/skills.json`), refuses a skill that is not vetted, and prints each chosen skill's repository, pinned commit, files to read and things not to run. `--list` checks the whole file.
- `scripts/check_design.py`: the self-contained check. It reads the file (a declared outside address fails) and then watches the page run in a headless browser (any request but the file itself, `data:`, `blob:` or `about:` fails). It does not read script text. What it cannot see: a load a timer later than 1.5 seconds, a click, a scroll, a window size you did not give or a print, hover or high-resolution rule starts, a request sent only from a pagehide handler, and a connection that is not a request (preconnect, WebRTC). A design that hangs is UNCHECKED on its own; the next design gets a fresh browser. `--structural-only` runs the first part alone and can only say `UNCHECKED`.
- `scripts/shoot.py`: finds a headless browser (it says where it looked when there is none; `--find` prints the one it would use), and renders a page at the sizes you give, light and dark. It runs the page's own script, so render only a page that passed the check.
- `scripts/log_trial.py`: one line of measures for a finished trial.
- `scripts/runlog.py`, `scripts/logged.py`: the log writer the other four share.

## What it does not do

It builds nothing: the chosen design is a separate job. It does not test on a real device; the report says what was and was not tested. It asks the owner exactly one thing about the designs (the choice) and one before it (the model). It reads no existing product's looks, runs nothing a downloaded skill says to run, and publishes only the designs and the question.

## Measures and way back

Each script run, and `log_trial.py` once per trial, leaves a line in `~/.local/state/running-a-design-trial/log.jsonl`. A trial's line holds: skills found (how many the list held, or how many a refresh found), designers started and finished, how many designs passed `check_design.py`, minutes per designer, the interaction setting (`free` or `assigned`), and whether the owner picked one. Count `check` lines with outcome `failed` for how often a design came back not self-contained or not checked at run time (the line's `failures` names each design and why; `unchecked_why` holds the first reason a design was not checked and `unchecked_designs` names each design and its reason).

Change course when, in two trials in a row, fewer than four in five delivered designs pass the check (fix the designer brief), the median designer takes over 30 minutes (cut sizes or data), or the owner picks none (the requirements or the skill choice are wrong). These numbers are estimates to revisit after the first reuse. To go back, revert the pull request that added this skill.

The stack needs an agent harness that can start fresh agents in parallel and the `research-method` skill beside it.
