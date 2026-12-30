# Passage references

`passages` is a record-only Blood program for tagging passages in personal Main. Its replay modes (`resolve`, `--split`, `--plan`, `--classify`, `--obligations`) operate offline on JSON from standard input; its live modes (`capture`, `hook`, `read`) record private passage tags for personal Main with zero authority to act.

The caller authenticates the speaker, excludes work material and supplies the unmodified messages for this conversation. An automated notice that uses the user role is not a human reply. The caller must resolve that distinction before constructing a reading.

A reading contains `thread_id`, a list of `messages` and a list of `marks`. Each message supplies `message_id`, `run_id`, `role`, `created_at` and `text`. Each mark has a `kind` and a `quote` containing the source message ID and exact words. Supply `start_byte` when words occur more than once. A `target` is a second quote from an earlier message. Repeat the mark with a different target for a single answer to several questions. Leave unresolved links absent. Record the `subject`, `board_items` and `links` only when known.

Output spans use UTF-8 bytes with an exclusive end. An edit to the quoted words, position, kind or target changes the tag ID. Repeated identical marks, dates out of order on a link, missing sources or mismatched quotes invalidate the reading. Rebuild it from the original messages. Nothing is emitted for a rejected reading.

A linked human correction or statement that something does not matter creates two pending questions about the earlier passage. Each question collects all its corrections within the supplied reading. Its stable ID lets the caller replace the same candidate on replay. An uncertain mark stays visible and creates no candidate. A candidate does not establish truth, permission or fulfillment. Keep later corrections and reader judgments out of the evidence shown to a checker.

Each run appends a receipt to `passages/runs.jsonl` in the state directory with time, elapsed milliseconds, action ID, outcome, counts and error category. Messages and quotes stay out of the receipts.

A promise has scope `standing` for a change in how work will be done, or `next` for one action. An uncertain promise may omit scope. Include any condition verbatim in both the quote and `condition`. Only a confirmed standing promise is eligible for the practice check. A delegated step still needs follow-up in the hourly check. A scheduled run by itself promises no report. Do not reuse an earlier verdict when scope, conditions, uncertainty or evidence have changed. The tag identifies the passage, not the verdict.

Read `tags` once for subject grouping. Follow `check_work` for the obligation register, `check_practice` for a standing commitment, and `check_proof` for a factual point. These are requests for checks only. Resolve uncertainty before taking action. Keep each actor, action in `subject`, and source quote together. A statement that a step was delegated can supply both a state and a follow-up. A factual statement about a schedule can also have a state tag. A schedule alone asks for no progress report. A possibility alone needs no proof.

The exact earlier quote stays in `target`. Its surrounding lines are in `target_context`, so that a condition just after a heading stays visible. Editing a condition on that line changes the link ID. If terms extend across several lines, include them all in the target quote. Keep context local and exclude later evidence from model inputs.

Use `--obligations` to export an hourly register from a resolved `record`. Supply the exact saved thread path as `source` and a `window` with the same `thread_id` and its `messages` index (`ref`, `time`, `author`). The exporter selects work tags by speaker and timestamp. It skips messages outside the window and rejects ambiguous matches. Pass the resulting nine-column table and the existing carry file to `merge_obligations.py`. Export alone leaves the live register unchanged.

Keep the private correction index as one row per authenticated owner message within its thread. Each row in `corrections` contains only `message_id` and `reply_ids`. Supply the earlier rows for the same messages when adding links. The resolver unions repeated imports with the targets of linked correction and immateriality tags. An empty list means that the target still needs finding. Supply the original messages for the referenced IDs when reading the index, then use the linked passages to recover the evidence available before each reply. Do not use a scrubbed quote, a citation expansion or the nearest reply as an identity. A candidate link supplies no verdict.

Use `--split` on a single original message to generate candidate quotes and byte offsets before redaction. It splits at line breaks and sentence punctuation followed by whitespace, keeping a leading list number and decimal digits together. The reader can attach several kinds to one quote. A split does not decide what the passage means.

For a decision replay, pass a chronological reading with empty `marks` to `--plan`. The result contains a revision and numbered tasks. The caller handles privacy screening, sends each task with its own question and keeps its answer with this revision. Pass `--classify` the same `reading`, its `revision` and a `decisions` list of `{id, yes}` pairs. Missing, repeated or unexpected decisions and changed readings are rejected. One passage may supply both a report of delegation and a factual assertion. Candidate links must be checked against the original offer before acting. The replay commands do not contact a model or change live checks.

Only a complete `--classify` reading supplies `replies`. Each nonempty assistant message has one entry with its message and run IDs. `practice` lists the standing promise tag IDs for a single writer review of that reply. `proof` lists the claim tag IDs for the separate evidence check. Keep the original reply and turn evidence for verification and retries. An empty list within a completed entry means the reader found no matching passage. An absent entry gives no decision. A partial or manually marked reading cannot clear a reply. The replay does not start either check.

## Live record-only capture (personal Main)

`passages capture [--thread ID] [--db PATH] [--limit N] [--rebuild]` reads completed authenticated messages from T3's SQLite database read-only (WAL-safe, original messages unchanged), classifies each untagged message once via OpenRouter System One (`liquid/d1.3-ultra-20261130`, one narrow question per call, pinned HTTPS endpoint), and saves one private `0600` JSON `Record` per message under `~/.local/state/passages/threads/<hash>/messages/<hash>.json`. Passing `--rebuild` re-tags the window from the unmodified messages.

`passages hook --event user|stop` is wired on personal computers only (`UserPromptSubmit` and `Stop`). It runs only when `T3CODE_THREAD_ID` matches personal Main, reads hook stdin (`prompt` or `last_assistant_message`) so a reply's tags are ready when it ends, fails open (always exits `0` with empty stdout), and grants zero authority to any check or decision.

`passages read [--thread ID] [--message ID]` prints saved record JSON(s) from the private store for downstream checks. Receipts in `passages/runs.jsonl` never contain message text or quotes.
