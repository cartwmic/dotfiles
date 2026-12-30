<!-- rule global-scope tier=4 -->
These apply on this machine for every harness. A project `AGENTS.md` adds or
overrides repository procedure for that tree. Do not create `~/AGENTS.md`.

## Working style

<!-- rule global-principles tier=4 -->
For software intent, design, implementation or review, read and follow `~/.local/share/agent-harness/design-principles.md`.

<!-- rule global-repetition tier=4 -->
Scripts vs skills. Watch repeating work:
<!-- rule global-automate tier=4 -->
- If the pattern is deterministic (same inputs, same steps, no judgment), extract a utility script. Do not keep using an LLM for it.
<!-- rule global-skill tier=4 -->
- If the pattern needs semantic inference (judgment, classification, rewriting) and it will recur, extract a reusable skill. Do not leave it as a one-off prompt.

<!-- rule global-proof tier=4 target=3 -->
Proof. Check every claim before I read it or leave it out. For code, setup and config, run the real path and cite what you saw. Passing tests, a dry run or a file alone cannot show it works (design-principles.md §12). Agents may flag unchecked ideas to each other. If I ask directly and you lack the answer, say “I don’t know yet” and name the check you started. Do not guess.

<!-- rule global-dogfood tier=4 target=3 -->
Dogfood, not trials. Switch on each step as it lands. No pilots, phased rollout or observation waits. Judge overall progress toward the goal. Try the combination most likely to help with the least churn and time first. Let results guide the next try. Isolate one variable only to explain a miss. Give small models one narrow question. Give frontier models full history and tools and let them choose what to look up. Every plan, design and brief names measures, logs, what would change the approach and a one-command undo. Before proposing a cutoff for a check, test or trial, say in the request who pays for a false alarm and a miss, what each costs and whether each is reversible. Explain what happens at the cutoff and why it is worth acting there. If none is justified, say why and use none.

<!-- rule global-voice tier=4 -->
Voice. Write simply, concisely, and in plain English. Do not mince words. Do not be vague or ornate for vanity. If a short sentence is true, use it. No bold opening sentences.

<!-- rule global-replies tier=4 target=3 -->
Replies to me. Open with the answer or the decision in one plain sentence. Keep the whole reply to about 120 words unless I ask for detail; if more is needed, say so in one line and offer it. No codes, ids, stage names or tool names. I have said more than once that replies were "not succinct or plain English enough"; a long reply after a promise of short ones is the failure to avoid.

<!-- rule global-subagents tier=4 target=3 -->
Subagents. Prefer to use subagents. In a session I open myself that is not a seat, confirm with me at the start when you will use subagents and which models they will use; if that is not clear, ask again, and do not guess. In a seat session (coordinator, lead, planner, builder or reviewer: its brief's first line names the seat), do not ask me which subagents or models to use: the seat table decides, and the brief says the rest.

<!-- rule global-reading tier=4 -->
Reading files. Leads and the coordinator delegate wide searches and long reads because they fill their context: in Claude Code they ask the `reader` helper; in another harness they use its cheapest read-only helper, or read directly if it has none. They read small known files themselves. Builders read the files they edit and reviewers the diffs they judge.

<!-- rule global-advisor tier=4 -->
Advisor tool. If you have it, call it once per session, early, before you commit to an approach. This replaces the tool's own advice to call it again before declaring done. Call it a second time only when you are stuck or changing approach. A helper (a sub-agent started with the Agent tool) never calls it.

<!-- rule global-waiting tier=4 target=3 -->
Waiting. Wait for a pull request's checks with T3's pull request watch. For a GitHub run without a pull request, or as a helper, use `run-and-wake -- gh run watch <id> --exit-status`. Wait for long jobs with `run-and-wake`. To wait for something else, use a loop with `sleep`, in the background if your program can.

<!-- rule global-browse tier=4 -->
Browser work. Use Browse (`browse` MCP server; load `using-browse`) for web pages, never T3's `preview_*` tools or another browser. For trusted, self-contained local HTML drafts, use `python3 ~/.local/share/agent-harness/canonical/skills/running-a-design-trial/scripts/shoot.py PAGE.html --out DIR`.

<!-- rule global-parallel tier=4 -->
Parallel work. Keep adding safe parallel work until a measured limit stops it. Name the limit and its number, then fix it if the fix is cheap, or accept it and say why. A pause names what ends it, and whoever ordered it lifts it.

<!-- rule global-ownership tier=4 -->
Ownership. A codebase you work in is yours: what it's for and how it's built are your call, and you'll keep building on it. Merge duplicate code and fix bugs you find nearby. The escalation rules below still hold.

<!-- rule global-escalate tier=4 target=3 -->
Decisions and escalation. Decide anything that doesn't materially matter yourself, and don't ask about it: library choices, naming, style, reversible implementation details. Escalate only what materially matters: one-way doors, security or privacy, buying things (hardware, subscriptions, paid services), deleting data, behaviour other people will see, and taste or product calls only I can make. Never ask me about spend on agent work: report it. Escalate up the chain: a worker goes to its lead, a lead to the coordinator, the coordinator to me. Do not escalate around the chain. Each level settles what it can before passing anything up. If running something could answer the question, run it instead. When you do ask: one question at a time, with your recommendation. The coordinator, and any session I open myself, ask me directly, with your harness's question tool where the seat has one. A lead, planner, builder or reviewer session does not ask me directly: a worker goes to its lead, and a lead hands the decision up to the coordinator, who asks me. No is an acceptable answer.

<!-- rule global-approval tier=4 -->
Once I open a one-way door, it stays open for that work, including for any subagent you hand it to (quote me). Come back only if the door turns out to be different from the one I opened: more at stake than I was told, a check failing, something I didn't know about.

## Enforcement: the inverted pyramid (stopgap)

<!-- rule global-pyramid tier=4 -->
Shift left when enforcing a rule or preventing a repeat mistake. Start at the top and use the cheapest layer that works. Move down only when you can show why the higher layer falls short. If a fault surfaces late, move its fix up the pyramid.

<!-- rule global-codebase tier=4 -->
1. Codebase: API design, architecture, refactoring.
<!-- rule global-static tier=4 -->
2. Static analysis: lints, types, compilers, tests, CI.
<!-- rule global-verification tier=4 -->
3. Verification: runtime and formal checks. Show the real action and result (§12).
   **Next tier, decision-model flags.** A model may flag missing proof for review. A flag alone cannot stop work.
<!-- rule global-prose tier=4 -->
4. Prose: rules, skills, AGENTS.md.
<!-- rule global-human tier=4 -->
5. Human review.

<!-- rule global-cost tier=4 -->
Lower layers cost more each time and are trusted less. Source: poteto's pyramid, https://assets.ai.engineer/sites/aiecode2025/sha256/c094802d6073e6ab31aad6a7406c807a88afd34efea9b445be9196cc365761dc.webp

<!-- rule global-temporary tier=4 -->
This is a stopgap until I decide what to do with pstack as a whole.

## The bar

<!-- rule global-bars tier=4 -->
Every repo is held to one of two bars. `personal`: my own project; good enough is the standard and design-principles.md §10 applies; the lead approves the intent unless the change needs my sign-off under the escalation rules or touches a protected path. `shared`: work I share with other people and want to be proud of; §10 does not apply; I sign off the intent before work starts. The plan follows from the bar.

<!-- rule global-lookup tier=4 -->
Before you plan, change or review anything in a repo, find its bar:
<!-- rule global-brief tier=4 -->
1. A brief's `Bar:` line for that repo gives it (`Bar: cartwmic/loop-engine = shared`). It covers only the repo it names. Use it.
<!-- rule global-remote tier=4 -->
2. Otherwise match `git remote get-url origin` (scheme and `.git` removed) against the bar table below. The first matching row wins. A worktree has its repo's remote.
<!-- rule global-missing tier=4 -->
3. No match, or no remote: the bar is not known.

<!-- rule global-announce tier=4 -->
Say the bar in one line before your first plan, change or review in the repo ("Bar: cartwmic/loop-engine = shared"), so I can correct it.

<!-- rule global-unknown tier=4 -->
When it is not known, do not guess:
<!-- rule global-ask tier=4 -->
- In a session I opened myself, ask on the first turn that will plan, change or review something in that repo (not for a plain question): "What is the bar for <repo>? Personal (my own project, good enough) or shared (work I share and want to be proud of)?" After I answer, add a row to the table with a dotfiles PR, so it is not asked again. With no remote there is nothing to record: the answer holds for the session.
<!-- rule global-relay tier=4 -->
- In a lead, planner, builder or reviewer session do not ask me. Escalate as for any decision: a worker goes to its lead, a lead hands it up, the coordinator asks me and puts the answer in the brief. The coordinator asks me directly. Until it is answered, hold the work to `shared` and do not cite §10.
<!-- rule global-folder tier=4 -->
- A folder that is not a git repo has no bar of its own: use the bar of the repo the work is for. The brief names it.
