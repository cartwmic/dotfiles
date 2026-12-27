# Passage references

`resolve` joins a reading to a single conversation. Run it from this package with `blood run passages.main` and one JSON object on standard input. It is a library with a replay command. It has no live subscription, model or permission to act.

The caller authenticates the speaker, excludes work material and supplies the unmodified messages for this conversation. An automated notice that uses the user role is not a human reply. The caller must resolve that distinction before constructing a reading.

A reading contains `thread_id`, a list of `messages` and a list of `marks`. Each message supplies `message_id`, `run_id`, `role`, `created_at` and `text`. Each mark has a `kind` and a `quote` containing the source message ID and exact words. Supply `start_byte` when words occur more than once. A `target` is a second quote from an earlier message. Repeat the mark with a different target for a single answer to several questions. Leave unresolved links absent. Record the `subject`, `board_items` and `links` only when known.

Output spans use UTF-8 bytes with an exclusive end. An edit to the quoted words, position, kind or target changes the tag ID. Repeated identical marks, dates out of order on a link, missing sources or mismatched quotes invalidate the reading. Rebuild it from the original messages. Nothing is emitted for a rejected reading.

A linked human correction or statement that something does not matter creates two pending questions about the earlier passage. Each question collects all its corrections within the supplied reading. Its stable ID lets the caller replace the same candidate on replay. An uncertain mark stays visible and creates no candidate. A candidate does not establish truth, permission or fulfillment. Keep later corrections and reader judgments out of the evidence shown to a checker.

Each run appends a receipt to `passages/runs.jsonl` in the state directory with time, elapsed milliseconds, action ID, outcome, counts and error category. Messages and quotes stay out of the receipts.

A promise has scope `standing` for a change in how work will be done, or `next` for one action. An uncertain promise may omit scope. Include any condition verbatim in both the quote and `condition`. Only a confirmed standing promise is eligible for the practice check. A delegated step still needs follow-up in the hourly check. A scheduled run by itself promises no report. Do not reuse an earlier verdict when scope, conditions, uncertainty or evidence have changed. The tag identifies the passage, not the verdict.

Read `tags` once for subject grouping. Follow `check_work` for the obligation register, `check_practice` for a standing commitment, and `check_proof` for a factual point. These are requests for checks only. Resolve uncertainty before taking action. Keep each actor, action in `subject`, and source quote together. A statement that a step was delegated can supply both a state and a follow-up. A factual statement about a schedule can also have a state tag. A schedule alone asks for no progress report. A possibility alone needs no proof.

The exact earlier quote stays in `target`. Its surrounding lines are in `target_context`, so that a condition just after a heading stays visible. Editing a condition on that line changes the link ID. If terms extend across several lines, include them all in the target quote. Keep context local and exclude later evidence from model inputs.

Use `--obligations` to export an hourly register from a resolved `record`. Supply the exact saved thread path as `source` and a `window` with the same `thread_id` and its `messages` index (`ref`, `time`, `author`). The exporter selects work tags by speaker and timestamp. It skips messages outside the window and rejects ambiguous matches. Pass the resulting nine-column table and the existing carry file to `merge_obligations.py`. Export alone leaves the live register unchanged.
