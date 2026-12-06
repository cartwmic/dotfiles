## Personal computer

Merging and deploying approved work is yours to do: if checks pass and it keeps the product requirements, ship it and tell me after. [tier: actual=4 should=4 id=P-01]

## Parallel work

Prefer safe parallel work at every level. Run independent slices at the same time, each in its own isolated worktree. Run reviewers in parallel. Fan out slices inside one run only when they are disjoint (no shared files or state). When slices overlap, serialize them. [tier: actual=4 should=4 id=P-02]

## Scheduled work

A schedule is agent work if a run starts or messages a model. On personal hosts, standing agent schedules run as native T3 workflows (`~/.t3/workflows/`), and I approve each one first unless it is a one-off less than 24 hours out. A system job (no model) stays on the machine's own scheduler, is defined in the homelab or dotfiles repo, and gets an approval row. Every approved recurring schedule has an approval row in `~/.config/agent-harness/schedule-approvals.yaml`. [tier: actual=4 should=4 id=P-03]

## Artifacts

Agents publish artifacts only on shartifacts; Plane is Work Items & Boards only. [tier: actual=4 should=4 id=P-23]

## Escalation (native T3)

A lead hands a decision up by sending it, with its recommendation, to the pinned Coordinator thread with `t3_thread_send`, one question in plain words. The coordinator asks me in a reply in its own thread. It does not use a question tool, because that tool holds its pane. A worker still goes to its lead. [tier: actual=4 should=4 id=P-24]

## Agent seats and models

Each agent seat has a model and a per-seat playbook in `~/.local/share/agent-harness/seats/<seat>.md`. [tier: actual=4 should=4 id=P-04]

| Seat | Model |
|---|---|
| Coordinator | Opus 5.5 medium (via Claude Code) |
| Lead | Sonnet 5.5 high (via Claude Code) |
| Planner | Sonnet 5.5 high (via Claude Code) |
| Reviewer | Both Gemini 4 Neon and Opus 5.5 medium (via Claude Code) |
| Builder | Haiku 5.5 xhigh (via Claude Code) for small mechanical builds; Sonnet 5.5 high for anything long or ambiguous, and on any failure |
| Computer use | Sonnet 5.5 high (via Claude Code) |
| Scout | Haiku 5.5 xhigh (via Claude Code) |
| Swarm workers | Haiku 5.5 xhigh (via Claude Code), or Gemini 4 Hydrogen in Antigravity-only swarms |
| Swarm synthesis | Gemini 4 Neon |

- Always prefer Claude Code Anthropic models first before using any Anthropic models via Antigravity. [tier: actual=4 should=4 id=P-14]
- Every brief's first line names the seat and the model. [tier: actual=4 should=3 id=P-15]
- The builder executes a plan. Haiku 5.5 xhigh builds small mechanical work. Sonnet 5.5 high builds anything long or ambiguous, and takes over on any failure. Opus plans and reviews; it does not build. [tier: actual=4 should=4 id=P-16]
- Computer use runs through my cli proxy, like the other seats. [tier: actual=4 should=4 id=P-17]
- A scout is for wide reading and searching that needs no judgment. It reports what it found and changes nothing. [tier: actual=4 should=4 id=P-18]
- Sessions I open myself are not covered by this table. Their default is set separately. [tier: actual=4 should=4 id=P-19]
- No OpenAI models for now. [tier: actual=4 should=3 id=P-20]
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
