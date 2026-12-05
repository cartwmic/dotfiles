---
name: catching-up-the-owner
description: Use when the owner asks what moved since his last message, or after a long stretch of work when a lead or coordinator should show him what needs him and what changed without making him scroll back. TEMPORARY, until the new stack replaces it. Scripts find the window start, list one workstream's ledger rows in the window, read the live state of the pull requests it names, check the page, apply a reader's repairs and publish; a reference holds the brief for the agent that runs it. Not for a page he signs (use the full three-check audit).
---

# Catching up the owner

**Temporary.** This skill is a stopgap for the lead and coordinator seats until the new stack replaces it; it is retired then. The way back is to revert the pull request that added it.

The owner asked: "have a subagent audit the information I should see as well as the progress made since my last direct message to you. have it use haiku swarm to gather the data. then have it vouch for it. then create a shartifact for me to review." This skill is that, done the same way each time. An agent you start runs it end to end: it gathers with Haiku helpers, writes one short page, has one fresh reader check it, publishes it, and replies with the link. No step waits on the lead.

**Inputs:** the session record, the time of his request, the workstream's name, a folder `OUT` for the run. The scripts are in `scripts/` (`python3 -I <skill>/scripts/<name>.py --help`).

## Steps

1. Start an agent with [references/agent-brief.md](references/agent-brief.md), filled in. It is the whole procedure.
2. The agent runs the scripts in this order:
   - [scripts/window.py](scripts/window.py): his last own message before the request, by the `auditing-obligations` skill's cutter; and his messages in the window.
   - [scripts/ledger_dump.py](scripts/ledger_dump.py): a copy of the ledger, with the time it was read.
   - [scripts/ledger_window.py](scripts/ledger_window.py): the ledger rows of the workstream changed in the window, from that copy.
   - [scripts/live_state.py](scripts/live_state.py): the live state of every pull request the cut chunks name, each read once, within a cap on GitHub calls.
   - [scripts/page_check.py](scripts/page_check.py): the page's limits and sections, and that each of his messages has an outcome on it ([references/page.md](references/page.md)).
   - [scripts/apply_repairs.py](scripts/apply_repairs.py): a reader's repairs, exact old and new words.
   - [scripts/publish.py](scripts/publish.py): the page on the owner's page service; prints the link.
3. Haiku helpers gather with [references/gather.md](references/gather.md); one fresh reader checks with [references/reader.md](references/reader.md).

## What it does not do

It asks the owner nothing. It changes nothing but its own run folder and the one page it publishes, and the page is private to the page service (no share link). It never prints a session record's text into a tool result beyond the chunk files the cutter writes. It does not repair a page the reader failed twice: it publishes it with one line saying which check is missing. It does not replace the full three-check audit that a page he signs gets.

## Measure and way back

Each script run leaves one line in `~/.local/state/catching-up-the-owner/log.jsonl` (action, outcome, seconds, counts). The minutes from `window` to `publish` in one run are the run's time; the number of `publish` lines with outcome `failed` is how often a link was not made. Change course when the median run takes over 20 minutes or two runs in a row publish with a failed reader. This stack needs the Claude Code Agent tool and the `auditing-obligations` skill beside it; the work profile has neither the ledger nor the page service.
