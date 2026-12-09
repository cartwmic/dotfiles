## Personal computer

Merging and deploying approved work is yours to do: if checks pass and it keeps the product requirements, ship it and tell me after. [tier: actual=4 should=4 id=P-01]

## Parallel work

Prefer safe parallel work at every level. Run independent slices at the same time, each in its own isolated worktree. Run reviewers in parallel. Fan out slices inside one run only when they are disjoint (no shared files or state). When slices overlap, serialize them. [tier: actual=4 should=4 id=P-02]

## Scheduled work

A schedule is agent work if a run starts or messages a model. On personal hosts, standing agent schedules run as native T3 workflows (`~/.t3/workflows/`), and I approve each one first unless it is a one-off less than 24 hours out. A system job (no model) stays on the machine's own scheduler, is defined in the homelab or dotfiles repo, and gets an approval row. Every approved recurring schedule has an approval row in `~/.config/agent-harness/schedule-approvals.yaml`. [tier: actual=4 should=4 id=P-03]

## Artifacts

Agents publish artifacts only on shartifacts; Plane is Work Items & Boards only. [tier: actual=4 should=4 id=P-23]

## Escalation (native T3)

A lead hands a decision up by sending it, with its recommendation, to the pinned Coordinator thread with `t3_thread_send`, one question in plain words. The coordinator opens each decision for me as a `decision` T3 question card (T3's Workflows page, "Questions waiting on you", or "what's open?" in Main) and keeps FYIs in its own thread. It does not use a question tool, because that tool holds its pane. A worker still goes to its lead. [tier: actual=4 should=4 id=P-24]

## Main: what's open and what happened

**"What's open?"** Run `decision-answer list`. It prints ONE numbered list, one item per card: the question, the recommendation, every choice with its description ("needs a reason" after any with `requireReason: true`; `other` shows as "other (say what you want, needs a reason)"), the links, `runId` and `name`. For `Nothing is open.` say so. Then ask which to answer. Never send me to the Workflows page. To answer a card, run ONE Bash call: `decision-answer send --run <runId> --wait <name> --id ans-<runId>-<n> --choice '<choice>' --reason-stdin <<'DECISION_NOTE_END'`, then my note exactly as written, then `DECISION_NOTE_END`. `<n>` counts your attempts, 1 for the first; never reuse an `--id`. Copy `<choice>` exactly from the card's listed values. A listed choice is sent as itself, with my note as the reason if I gave one; free text that matches no listed choice is sent as `other` with my words as the reason. A choice marked "needs a reason", and `other`, must go with a reason: if I gave none, ask me for it in chat and send nothing yet. With no note, leave out `--reason-stdin` and the heredoc. Never change my choice and never write a reason for me. Exit 0 (`Delivered.` or `Already delivered.`) counts as sent. Exit 3 (`Kept until a run waits for it.`): run `decision-answer list` again; if the card is still listed, resend with `--wait` from its `.name` and `--id ans-<runId>-2`; if it is gone, say "already answered" and stop. Exit 1 or any other exit: show the error in one line; a choice not on the card means list the cards again and use a listed value. Afterwards say which cards you answered and show any error. [tier: actual=4 should=4 id=P-26]

**"What happened?"** Run `coordinator-digest --since "<time of the last digest you posted in this thread>"` in the same chat turn (it must work on a phone). It sends one message to the Coordinator and waits up to 300 seconds for one reply; leave out `--since` when there is no earlier digest (it then starts 24 hours ago). Post its reply. If it exits 124 (timeout) or any other non-zero exit, say plainly that the Coordinator did not answer and nothing was posted. [tier: actual=4 should=4 id=P-27]

**"What's moving?"** Run `fleet-view --door main` and post what it prints as your whole reply, exactly as printed: it is a Markdown list written for a phone (what waits on an answer, what is stuck, every open lead thread with its runs and the lead's last words, the runs that report to the Coordinator, and what closed in the last 24 hours). Add nothing, cut nothing and do not summarise it. It reads T3 at that moment and keeps no list of its own, so never answer from an earlier reply. If it exits non-zero, say in one line that T3 could not be read and show the error it printed. [tier: actual=4 should=4 id=P-29]

When the decision inbox is switched off (`t3 workflow store set decision-inbox '"off"'`), a decision reaches Main as a message starting `Decision needed [<key>]` that names a reply thread. When I answer, forward it with `t3 thread send <reply-thread-id> - <<'DECISION_MSG_END'`, then the line `Decision <key>: <choice>. <reason>`, then the last line `(answered by Main)`, then `DECISION_MSG_END`, and say you did. The last line `(answered by Main)` is required: the Coordinator acts on no answer without it. [tier: actual=4 should=4 id=P-28]

## Agent seats and models

Each agent seat has a model and a per-seat playbook in `~/.local/share/agent-harness/seats/<seat>.md`. [tier: actual=4 should=4 id=P-04]

| Seat | Model |
|---|---|
| Main | Gemini 4 Neon |
| Coordinator | Gemini 4 Neon |
| Lead | Sonnet 5.5 high (via Claude Code) |
| Planner | Gemini 4 Neon |
| Reviewer | Both Gemini 4 Neon (via Antigravity) and Opus 5.5 medium (via Claude Code) |
| Builder | Haiku 5.5 xhigh (via Claude Code) |
| Computer use | Sonnet 5.5 high (via Claude Code) |
| Scout | Haiku 5.5 xhigh (via Claude Code) |
| Swarm workers | Haiku 5.5 xhigh (via Claude Code), or Gemini 4 Hydrogen in Antigravity-only swarms |
| Swarm synthesis | Gemini 4 Neon |

- Always prefer Claude Code Anthropic models first before using any Anthropic models via Antigravity. [tier: actual=4 should=4 id=P-14]
- Every brief's first line names the seat and the model. [tier: actual=4 should=3 id=P-15]
- The builder executes a plan on Haiku 5.5 xhigh; there is no larger builder fallback. Opus reviews; it does not build or plan. [tier: actual=4 should=4 id=P-16]
- Computer use runs through my cli proxy, like the other seats. [tier: actual=4 should=4 id=P-17]
- A scout is for wide reading and searching that needs no judgment. It reports what it found and changes nothing. [tier: actual=4 should=4 id=P-18]
- The Main row is the model my own main session is meant to run. The harness defaults (Claude Code, Pi) are set separately; this table does not switch them. [tier: actual=4 should=4 id=P-19]
- If you are unsure of a model ID for a harness, use the human names above. Agents read this table; nothing parses it. [tier: actual=4 should=4 id=P-21]

## Bar table

First match wins. (`cartwmic/coordinator` and `cartwmic/agent-kit` are frozen for deprecation and fall through to `personal`.) [tier: actual=4 should=4 id=P-22]

| Remote | Bar |
|---|---|
| `github.com/cartwmic/loop-engine`, `gitea.internal.cartwmic.com/cartwmic/loop-engine` | shared |
| `github.com/cartwmic/dotfiles`, `gitea.internal.cartwmic.com/cartwmic/dotfiles` | shared |
| `github.com/cartwmic/pi-response-visibility`, `gitea.internal.cartwmic.com/cartwmic/pi-response-visibility` | shared |
| `github.com/cartwmic/*`, `gitea.internal.cartwmic.com/cartwmic/*` | personal |

The bar table is rendered from `seats/bars.json`, the one source the `change` and `merge-gate` workflows read. Edit that file, then run `python3 scripts/render-bar-table.py`; never edit the table by hand. [tier: actual=4 should=4 id=P-25]
