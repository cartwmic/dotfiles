---
name: searching-with-qmd
description: Search Michael's notes, repo docs and Pi session recaps with QMD keyword search, and past Pi, Claude Code, Codex, Cursor and Antigravity sessions when asked for by collection. Use to find what was written, designed or discussed before. Keyword only, no semantic search. Not for searching source code.
---

QMD indexes markdown: scratch notes (`notes`: `$AGENT_TMP/*/*.md` personal, `~/tmp/*/*.md` work; `notes-internal`: `~/tmp/*/*.md` personal), repo docs (`repo-*`) and session recaps (`recaps`). Session transcripts (user and assistant text only) live in `sessions` (Pi), `claude-sessions`, `codex-sessions`, `cursor-sessions` and `antigravity-sessions` (last two personal only); plain search leaves them out. Decisions and conventions: ask Hindsight first.

**Search:** run `~/.local/bin/qmd search "heavy-gate sync"` by full path, so it works on any PATH.
- 0.2-1 s, no models. Every word must match, so use two or three distinctive words. Cheap enough to repeat.
- Nothing found? Reword and search again. Still nothing: add `-c sessions -c claude-sessions -c codex-sessions -c cursor-sessions -c antigravity-sessions`.
- Never run `qmd query` or `qmd vsearch`: no embeddings are used, and they load models (1-5 GB).

T3 sessions: heading = thread title. `## ownerturn` marks Michael's turns, `## agentturn` agents'. Find his: `~/.local/bin/qmd search ownerturn -c claude-sessions -c cursor-sessions -c antigravity-sessions`.

Add `-n 5` or `-c <collection>` (repeat `-c` for several). Results show `qmd://collection/path`, `#docid` and score.

**Read a hit:** `~/.local/bin/qmd get "#docid"` or `~/.local/bin/qmd get qmd://sessions/<yyyy-mm-dd>/<id>.md`. Frontmatter has session id and cwd; full `.jsonl` transcripts live under `~/.pi/agent/sessions`, `~/.claude/projects`, `~/.codex/sessions`, `~/.cursor/projects/*/agent-transcripts`, `~/.gemini/antigravity-cli/brain` and `~/.t3/userdata/providers/antigravity/*/antigravity-acp/brain`.

Do not run `qmd update`, `qmd embed`, `qmd pull` or `qmd mcp`. Refreshing the index is the owner's job: run `qmd-refresh` only if they ask. `qmd-refresh status` says when it last finished. If hits look stale, say so rather than fixing it.
