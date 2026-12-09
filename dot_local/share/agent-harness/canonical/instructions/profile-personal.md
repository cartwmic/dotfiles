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

Main is the Antigravity chat thread I talk to, often from the T3 Android app, where a workflow question card has no convenient screen. These two replies list and answer the cards from a chat turn, so they work on a phone. Main keeps no list of its own: T3 holds the cards. **"What's open?"** Run `t3 workflow questions --kind decision --json`. Print ONE numbered list, one item per card, each with the question (`.request.data.decision`), the recommendation (`.request.data.recommendation`), every choice (`.request.data.choices[].value` with its description, and the words "needs a reason" after any with `requireReason: true`; show `other` as "other (say what you want, needs a reason)") and the link (`.request.links`). For `[]` say "Nothing is open." Then ask which to answer. Never send me to the Workflows page. To answer a card, run ONE shell command (one Bash call, every part in it, so `$F` exists when the signal runs): write my note through a quoted heredoc and build the value with `jq` (never put my words inside single quotes): `F=$(mktemp /tmp/decision-note.XXXXXX); cat > "$F" <<'DECISION_NOTE_END'`, then my note exactly as written, then `DECISION_NOTE_END`, then `t3 workflow signal --run <runId> --wait <name> --id ans-<runId>-<n> "$(jq -nc --arg c '<choice>' --rawfile r "$F" '{choice:$c,reason:($r|rtrimstr("\n"))}')"; rc=$?; rm -f "$F"; (exit "$rc")`. `<runId>` and `<name>` are the card's `.runId` and `.name`; `<n>` counts your attempts, 1 for the first. Copy `<choice>` exactly from that card's listed choice values. A listed choice is sent as itself, with my note as the reason if I gave one; free text that matches no listed choice is sent as `other` with my words as the reason; with no note use `--arg c '<choice>' '{choice:$c}'`. A choice marked "needs a reason", and `other`, must go with a reason: if I gave none, ask me for it in chat and send nothing yet. The signal counts as sent ONLY if it prints `Delivered.` or `Already delivered.`. `Kept until a run waits for it.` means the card did not take it (a wrong `--wait` name, or the run ended): run `t3 workflow questions --kind decision --json` again; if the card is still listed, fix `--wait` from its `.name` and resend with the next number (`ans-<runId>-2`); if it is gone, say "already answered" and stop. Delivery is judged by those printed words; a non-zero exit is a refusal too (the command ends `(exit "$rc")`, so a failing `jq` or `t3` keeps its status). Any other output, or a non-zero exit, is T3 refusing the answer (a choice not on the card, a missing reason, a value that is not JSON): show me the error in one line. A choice not on the card: list the cards again and use a listed value. A missing reason: ask me for it, send nothing. Never change my choice and never write a reason for me. When you resend, use the next number. Do not resend the same `--id`: a repeated id counts as the same signal, so a corrected value would be dropped (it prints `Already delivered.`). Afterwards say which cards you answered and show any error. [tier: actual=4 should=4 id=P-26]

**"What happened?"** Get the Coordinator thread id with `cat ~/.local/state/agent-ops/coordinator-thread-id`. Then, in the same chat turn (it must work on a phone), send one message and wait for the reply: `timeout 300 t3 thread send --wait --json <coordinator-thread-id> - <<'DECISION_MSG_END'`, then the line `Digest please: your FYIs since <time of the last digest you posted in this thread, or 24 hours ago if none>. Reply with one digest.`, then `DECISION_MSG_END`. Post its reply. If the command times out (exit 124) or fails, say plainly that the Coordinator did not answer and nothing was posted. [tier: actual=4 should=4 id=P-27]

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
