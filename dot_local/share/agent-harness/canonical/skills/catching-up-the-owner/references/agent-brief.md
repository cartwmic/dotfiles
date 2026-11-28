# The brief for the agent that runs the catch-up

Copy this into the agent's task, fill the angle brackets, and start it (Agent tool, `subagent_type: general-purpose`, `model: opus`, first line `Seat: reviewer, Opus 5.5 medium.`). `<skill>` is the folder of this skill; `<audit>` is the folder of the `auditing-dropped-asks` skill beside it. No step waits on the lead: the agent publishes its own page and replies with the link.

---

You write a short page the owner reads instead of scrolling back through the thread of `<lead or coordinator>`, in the workstream "<workstream name>". It covers what he should see and what moved since his last own message. Your folder is `<OUT>`; you change nothing except files in it, and the one page you publish. Do not ask the owner anything and call no tool that shows him anything or asks him anything. Shell rules, for you and every helper: no `cd X && ...`, no command substitution, no pipes, one plain command per call, never `sleep`, never print the environment, nothing large under `/tmp`. Never print a session record's text into a tool result: the scripts read the record and print counts and times; you read only the chunk files they cut. At most 25 read-only `gh` calls in all. At most 6 helpers at once.

Inputs: the session record `<RECORD>`; the time of his request `<REQUEST ISO>`; the workstream's folder `<WORKSTREAM FOLDER>` (the lead's record of its own steps, a pages list, measures files); the ledger command `<ledger>`.

## Steps

1. Write down `date -u`: that is the as-at time. Start the clock.
2. Window: `python3 -I <skill>/scripts/window.py <RECORD> --before <REQUEST ISO> --out <OUT>`. It prints his last own message's time and how many of his messages are in the window; it writes `WINDOW-START.json` and `OWNER-MESSAGES.jsonl`. Read the first line of `OWNER-MESSAGES.jsonl`: if it is an agent's report and not his, run the script again with `--agent-prefix '<its first words>'`.
3. Cut: `python3 -I <audit>/scripts/cut_window.py <RECORD> <OUT>/chunks --from <start> --to <as-at>`.
4. Mechanical reads, together: `python3 -I <audit>/scripts/ledger_join.py dump <OUT>/ledger --ledger <ledger>`, then `python3 -I <skill>/scripts/ledger_window.py --ledger-dir <OUT>/ledger --workstream "<workstream name>" --from <start> --to <as-at> --out <OUT>/LEDGER-ROWS.tsv`; `python3 -I <skill>/scripts/live_state.py <OUT>/chunks --out <OUT>/LIVE.tsv --default-owner <owner of the repositories>`; the lead's own steps in the window from its record, by their times; and the other live facts the page needs (main's test state, the installed versions, load and disk), each with the time you read it.
5. Gather with Haiku helpers: one per chunk and one per other source, with the prompt in [gather.md](gather.md). Save what each returns to `<OUT>/gather/`.
6. Open the evidence yourself for every item that will go on the page, and read live state again for anything that says open, merged, installed, running or waiting.
7. Write `<OUT>/FULL.md` (every item by kind, with its time and source, and for each Landed item what was seen against what was only reported) and `<OUT>/CATCH-UP.md` under the rules in [page.md](page.md). Keep the source sentence beside each page line in `FULL.md` while you shorten.
8. Write `<OUT>/OUTCOMES.tsv`: for each message in `OWNER-MESSAGES.jsonl`, its id, a tab, and the exact words of the page that say what came of it. Run `python3 -I <skill>/scripts/page_check.py <OUT>/CATCH-UP.md --messages <OUT>/OWNER-MESSAGES.jsonl --outcomes <OUT>/OUTCOMES.tsv` and repair the page until it exits 0.
9. Record and check: `vouch add <OUT>/CATCH-UP.md --by <you> --level answer`. Start one fresh reader as in [reader.md](reader.md). If it fails the page, apply its repairs with `python3 -I <skill>/scripts/apply_repairs.py <OUT>/CATCH-UP.md <repairs file>`, run the page check again, `vouch add` again, and start one fresh reader on the change. Record each passing check: `vouch run precision <OUT>/CATCH-UP.md --by '<reader>' -- python3 -I <audit>/scripts/check_verdict.py precision {file} <verdict file> --writer <you>`; then `vouch verify <OUT>/CATCH-UP.md`. Two rounds at most.
10. If the reader still fails the page after two rounds, publish it anyway with one line at the top saying which check it lacks and why. Do not weaken a verdict.
11. Publish: `python3 -I <skill>/scripts/publish.py <OUT>/CATCH-UP.md --title "Catch-up since <start>"`. It prints the link. If it prints none, say so and give the page path; claim nothing.

## Reply

The link; the window's two times and the as-at time; how many items of each kind, and how many are on the page; what rests on reports and what you opened; `vouch verify`'s output; the minutes from step 1 to the link; and what still took a judgment call.
