# Gather: helper prompts

Each helper reads one chunk file and returns what is in it. It judges nothing. Start helpers with the cheapest read-only agent type (Claude Code: `subagent_type: reader`, which can read files and nothing else, `model: haiku`). A reader cannot write a file, run a command or call a tool that asks the user for anything; that is why it is the type to use. Where a helper must run a read-only command (a page tool, `gh`, a repository read), use a general-purpose helper and say in its prompt that it may not call any tool that shows or asks the user anything, and writes no file.

At most ten helpers at once. Save each helper's returned text to `OUT/gather/<chunk name>.md` yourself before starting the next wave, so nothing lives only in your context.

Every prompt starts with the seat line (`Seat: scout, <model>.`), then the shell rules, then: "Read-only. Report what you found with the file and line. Judge nothing. Quote exactly." Then the part for the stream.

## user-NNN.md (the owner and everyone else who spoke to the agent)

> Read <file> whole. Turns are headed `## line N at TIME`, and the first line of each turn says who wrote it: `[written by: owner]`, `[written by: agent]` or `[written by: cannot tell]`. Trust that line: a turn is the owner's own only when it says `owner`; a `cannot tell` turn is listed apart, with its quote, and is not counted as the owner's. A turn is one of: the owner (usually unlabelled, sometimes dictated speech, sometimes a quote of the agent's words followed by their reply); a coordinator or other agent (starts with a role or a thread id; it may relay the owner's words: keep those, marked relayed); a child agent's report; a system notice. For every turn that is the owner's own: quote it word for word and whole with its line and time, split it into its separate parts (one turn often carries three or four things), mark each part explicit or implicit and state the wish read in it. Also list every place another speaker quotes or relays the owner's words. Do not skip a quiet part: <the owner's ten cares>.

## lead-NNN.md (what the agent wrote to the owner)

> Read <file> whole. List, each with line and time and quoted exactly: every promise to the owner ("I will", "next", "then", "after that", "owed", "comes to you"), including implied ones; every claim of done, fixed, merged, installed or seen working; every number given; every question put to the owner and whether it came with a link to an answerable page; every admission of an error; every denial.

## sent-NNN.md (what the agent sent to other agents and the ledger)

> Read <file> whole. List every place the owner's words or wishes are passed on, or a rule is called the owner's: quote what was sent and to whom. List every ledger ask, decision and owed row with its words.

## Evidence batches

> For each row below, find what was done about it. Places: <list>. Report for each: what you found with file and line or id, or "found nothing". Do not give a verdict.

A helper's "found nothing" never settles anything: open the place yourself before calling a row dropped. A helper that returns less than its chunk plainly holds (a chunk with owner turns and no rows) is asked again.
