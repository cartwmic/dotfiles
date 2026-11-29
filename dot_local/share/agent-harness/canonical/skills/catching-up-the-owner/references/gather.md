# Gather: the helper prompt

One helper per chunk file of `OUT/chunks/` (cut by the auditing-dropped-asks skill's `cut_window.py`), and one for each source that is not a chunk (the lead's record of its own steps in the window, a pages list, a measures file). Agent tool, `subagent_type: reader` for files, `general-purpose` when a command is needed, `model: haiku`. At most 6 at once; this machine is busy. Save each returned text to `OUT/gather/<name>.md` before you start the next helper.

Every prompt starts with the line `Seat: scout, Haiku 5.5 xhigh.`, then the shell rules, then: "Read-only. Call no tool that shows anything to the owner or asks him anything. Write no file. Report what you found with the file and line. Judge nothing. Quote exactly." Then:

> Read <file> whole. Turns are headed `## line N at TIME`. Return one row per thing, each row: what happened or was said, in one plain sentence; its kind; its time (UTC); where it is (file and line, or the command and its output). Kinds:
> 1. needs-him: waits on the owner and on nobody else. An ask that is open for him, with its page link; a decision only he can make that has no page yet; an answer of his the lead may have read differently from how he meant it. NOT needs-him: anything the lead or the coordinator can do, a builder asking the lead, a question the coordinator then answered.
> 2. should-know: something the lead got wrong and said so; something it told him earlier that turned out wrong or changed; a risk that appeared; a thing done on his machines or data.
> 3. decided-since: a choice the lead or the coordinator made that he did not make, with the reason given. A ledger ask is not a decision.
> 4. landed: merged, installed, published or proven, with what was actually seen (say "reported only" when the text only says it).
> 5. running: in flight, and which agent has it.
> 6. waiting: stopped, and on whom or what.
> When a time is the time of a page answer and the ledger records it later, give both and say which is which.

A helper's word never settles an item. You open its evidence yourself before the item goes on the page. For anything that says open, merged, installed, running or waiting, read the thing now and write the time. Helpers have erred in kind, not in content: they mark things "needs him" that wait on the lead, and read asks as decisions. Check those two first.
