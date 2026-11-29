# The page

One page, for a reader on a phone who has not read the thread. The owner's rule for these pages: plain English, short, most important first. `scripts/page_check.py` enforces the numbers below; the rest is for you and the reader to judge.

## Limits (the script fails a page that breaks one)

- At most 700 words. A link counts as one word.
- At most 30 words in a sentence.
- No backtick and no file name (a word ending in .md, .py, .json, .jsonl, .tsv, .toml, .sh, .yml, .yaml, .html, .txt or .log). Links are not read for file names.
- These six `##` sections, in this order, none missing: Needs you, You should know, Decided without you, Done, Running now, Waiting.
- Each of the owner's messages in the window has a row in `OUTCOMES.tsv`: its id, a tab, and the exact words of the page that say what came of it. A message with no row, or whose words are not on the page, fails.

## Rules for the writing

- Open with one line: the window's start and end times, the as-at time, and "Checked by one fresh reader (not the full three-check set)." (The full check is kept for pages he signs.)
- Needs you: only what waits on him. An ask that is open for him, with its page link; a decision only he can make that has no page yet; an answer of his that the lead may have read differently from how he meant it. If the lead or the coordinator can do it, it is not here. If nothing, write "Nothing".
- You should know: something the lead got wrong and said so; something told to him earlier that turned out wrong or changed; a risk that appeared; a thing done on his machines or data.
- Decided without you: a choice the lead or the coordinator made that he did not, with the reason given.
- Done: merged, installed, published or proven, and say what was seen against what was only reported.
- Running now: in flight, and which agent has it. Waiting: stopped, and on whom or what.
- Most important first in every section. Full sentences. An ask or a pull request is named by what it is, with its full link; no ids otherwise.
- Every number shows its source in words. If something does not fit, say how many items are only in `FULL.md`.
- Close with one line saying what you opened yourself and when you read the live state.
- Keep the source sentence beside each page line while you shorten it: in `FULL.md`, a row for each page line with the source sentence it came from. The errors found in the first run came in where a source sentence was compressed ("we read it differently" became "read it alike").
