---
name: searching-with-qmd
description: Search Michael's notes, repo docs and Pi session recaps with QMD keyword search, and past Pi, Claude Code and Codex sessions when asked for by collection. Use to find what was written, designed or discussed before. Keyword only, no semantic search. Not for searching source code.
---

QMD indexes markdown: scratch notes (`notes`: `*/*.md` in the agent scratch folder, which is `$AGENT_TMP` on the personal Mac and `~/tmp` on the work Mac; `notes-internal`: `~/tmp/*/*.md` not yet moved there, personal Mac only), repo docs (`repo-*`) and session recaps (`recaps`). Session transcripts, one file per session with user and assistant text only, are in `sessions` (Pi), `claude-sessions` and `codex-sessions`; a plain search leaves them out. Decisions and conventions: ask Hindsight first. Use QMD to find documents and sessions.

**Search:** run `~/.local/bin/qmd search "heavy-gate sync"` by that full path, so it works whatever PATH your shell has.
- 0.2-1 s, no models. Every word must match, so use two or three distinctive ones: names, identifiers, error strings. Cheap enough to repeat with different words.
- Nothing found? Reword (other distinctive words) and search again. Still nothing: add the transcripts, `-c sessions -c claude-sessions -c codex-sessions`.
- Never run `qmd query` or `qmd vsearch`: there are no embeddings to use, and they load models (slow, 1-5 GB).

T3 sessions: heading = thread title. `## ownerturn` marks Michael's turns, `## agentturn` agents'. Find his: `~/.local/bin/qmd search ownerturn -c claude-sessions -c codex-sessions`.

Add `-n 5` (result count) or `-c <collection>` (repeat `-c` for several; names above). Results show `qmd://collection/path`, a `#docid` and a score.

**Read a hit:** `~/.local/bin/qmd get "#docid"` or `~/.local/bin/qmd get qmd://sessions/<yyyy-mm-dd>/<id>.md`. A session file is a text-only copy; its frontmatter has the session id and cwd, so look up the full `.jsonl` if you need tool output: `~/.pi/agent/sessions`, `~/.claude/projects/<cwd with / as ->/<id>.jsonl` (a Claude sub-agent file is named `<id>-agent-<x>.md` and lives under `<id>/subagents/`) or `~/.codex/sessions/<yyyy>/<mm>/<dd>/rollout-*-<id>.jsonl`.

Do not run `qmd update`, `qmd embed`, `qmd pull` or `qmd mcp`. Refreshing the index is the owner's job: run `qmd-refresh` only if they ask. `qmd-refresh status` says when it last finished. If hits look stale, say so rather than fixing it.
