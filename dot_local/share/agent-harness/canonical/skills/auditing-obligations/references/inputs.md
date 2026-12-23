# Inputs: the adapters

`adapt_inputs.py` reads saved files, never live sources, so an audit can be repeated and its inputs kept beside it. Save each input as below, then run `adapt_inputs.py OUT --intent F --shartifact F --workitem F --transcript DIR` with any mix. Each input becomes `OUT/sources/*.md` (units of about 45,000 characters at most) and a line in `OUT/SOURCES.tsv`. An input that cannot be read stops the run and is named: a silent gap here would be a silent gap in the audit.

| Kind | What it is | How to save it | Proven on |
|---|---|---|---|
| `intent` | an approved intent or spec, Markdown | it is the file already; a `<!-- vouched-file: ... -->` first line is dropped | real: run on this repo's `docs/gate-coverage.md`, and on a fixture |
| `shartifact` | a shartifacts page and its comment threads | one JSON file: `{"artifact": <get_artifact result>, "comments": <artifact_comments result, op list, all true>}` (either key alone is read) | page: the shape of a real `get_artifact` result (`id`, `revisions[version, title, kind, content]`), run on a fixture of that shape; threads: fixture only (the page read had an empty `threads` list) |
| `workitem` | a GitHub issue or pull request, or a Plane work item | GitHub: `gh issue view N --json number,title,body,comments,state,url,createdAt,author > issue.json` (or `gh pr view`). Plane: the `workitem` retrieve result plus a `comments` list from `workitem_comment` list, in one JSON file | GitHub: real (`cartwmic/dotfiles#1371` run end to end; `#1374` adapted only); Plane: fixture only (the Plane server here answered 404 to a list call, so no real item was read) |
| `transcript` | a session record of Claude Code, Codex, Pi, Cursor or Antigravity | `cut_window.py RECORD CUT_DIR --hours N` (or `--from`/`--to`, `--whole-session`); pass `CUT_DIR` | Claude Code: real sessions; the other four: fixture only (see [sources.md](sources.md)) |
| `thread` | the owner's messages of one T3 thread and the answers to them | `standing.py inputs` writes it, one file per thread | real: run on T3's own store, and on a made-up one |

A new kind is one small module in `scripts/adapters/` (`KIND`, `DESCRIBE`, `read(path)`) and a line in `adapters/__init__.py`; `--kind-file KIND=PATH` reads it without a new flag.

**Transcripts.** `cut_window.py` is the cutter for every kind of record; it no longer reads the retired coordinator ledger, and it no longer copies ledger commands into the sent chunks. Who wrote a turn comes from the record's own marks or from T3's store (`--t3-thread`): see [sources.md](sources.md). An owner's statement in a transcript is an obligation source like any page.

The first run on a real input of a kind marked "fixture only" is where a format drift shows up: read the `SOURCES.tsv` unit counts against the input before trusting it.
