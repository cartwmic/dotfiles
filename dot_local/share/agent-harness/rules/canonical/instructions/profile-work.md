{{ $_ := includeTemplate "require_work_data" . -}}
## Work computer

<!-- rule work-approval tier=4 -->
Never merge or deploy without my explicit approval for that change.

## Agent seats and models

<!-- rule work-models tier=4 -->
Each agent seat has a model. This is a rule, not a mechanism: there is no launch helper and no lookup.

| Seat | Model |
|---|---|
| Coordinator | Gemini 4 Neon medium, Cursor (gemini-4-neon) |
| Lead | Sonnet 5.5 high, Claude Code (claude-sonnet-5-5) |
| Planner | Gemini 4 Neon medium, Cursor (gemini-4-neon) |
| Reviewer | Gemini 4 Neon medium, Cursor (gemini-4-neon) |
| Builder | GLM 5.3 Flash H200 high, Pi (work-glm/{{ .workGlmModelId }}) |
| Computer use | Sonnet 5.5 high, Claude Code (claude-sonnet-5-5) |

<!-- rule work-brief tier=4 -->
- Every brief's first line names the seat and the model.
<!-- rule work-providers tier=4 -->
- Coordinator, the planner and the reviewer use Cursor (`gemini-4-neon`, `medium` effort). Leads use Claude Code (Anthropic, `claude-sonnet-5-5`, `high` effort); T3 provider claudeAgent. Builders use Pi (`work-glm/{{ .workGlmModelId }}`, `high` thinking). Computer use uses Claude Code (Anthropic, `claude-sonnet-5-5`, `high` effort).
<!-- rule work-sessions tier=4 -->
- Sessions I open myself are not covered by this table. Their default is set separately.
<!-- rule work-lookup tier=4 -->
- If you are unsure of a model ID for a harness, use the human names above.

## Bar table

<!-- rule work-bars tier=4 -->
First match wins.

| Remote | Bar |
|---|---|
| `{{ .workGitHost }}/*`, `github.com/axon-*` | shared |
| `github.com/cartwmic/dotfiles` | shared |
| `github.com/cartwmic/coordinator` | personal |
| `github.com/cartwmic/pi-response-visibility` | shared |

<!-- rule work-privacy tier=4 -->
On this machine, never add a row for an employer repo to dotfiles (that would put its name in a public repo): after Michael answers, the answer holds for the session.

## Work escalation

<!-- rule work-escalation tier=4 -->
Leads record decisions, including unknown bars, with `ledger open` and stop. For `--question`, pick a listed `--because` and explain IDs. The coordinator asks me and puts my bar in the brief. Use plain words. Explain the subject, what changed and why it matters. Quote and answer my questions before choices. Give each option’s effect, including no, cost or risk, advice and why. List every step for chores.
