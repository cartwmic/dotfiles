# Change and land

On `personal`, the `raw_merge` Bash rule requires `land` when the
target repository requires `land/reviewed` on main. The hook queries GitHub
only for merges. If protection is absent, unreadable or does not require
that status, the existing merge checks apply. Set `LAND_RAW_MERGE=1` in the
hook environment to require `land` everywhere on personal, or
`LAND_RAW_MERGE=0` to restore the existing checks everywhere.
`axon-work-computer` keeps its existing checks. Neither switch changes GitHub.

## Before code

Run `change intent intent.json` outside version control. Fill in the template
and run the command again. Add `--ask` for shared repositories,
except for a small repair (`small` below), and for changes to `shared_paths`
in personal repositories. Other personal changes need a hashed intent without an owner card. The command hashes the following
fields in order as compact UTF-8 JSON with SHA-256.

| Field | Required value |
| --- | --- |
| `repo` | GitHub owner/repo. A name or a URL will do, and an empty one becomes that of the checkout you are in |
| `source` | Original owner ask or message ID |
| `lines` | Verbatim strings starting with `1. `, `2. ` and so on |
| `exclusions` | One string per exclusion, or `[]` |
| `plane` | `Plane: PROJ-N`. The key or the link of the item will do |
| `design` | `design: reviewed <id>` or `design: skipped <one reversible sentence>` |
| `exceptions` | Any of `spend`, `protected-paths`, `one-way-door`, `work-machine`, or `[]` |
| `examples` | A few plain sentences on what the owner will be able to do. Each one becomes a test |
| `digest` | For an owner question, put `question` and `context` inside `digest`. Put `approve`, `reject` and `recommendation` alongside it. Older requests without a digest keep their original hash. |
| `small` | Only for a small repair of our own tests or agent set-up, or an update of an outside library that closes known security flaws, that the owner would not notice and that one step undoes: `{"reason": "why the owner would not notice it", "repaired": "what was repaired, in one plain sentence"}`. Leave it out otherwise |

A request with `small` needs no card, also in a shared repository, because the
owner does not want to be asked about such repairs. Personal work needs no
card anyway, so `small` is refused there. It is hashed when present.
It is refused when `reason` or `repaired` is empty, together with `exceptions`
or `--ask`, and on a path listed in `shared_paths`. `land` saves `repaired` from
the request for his next catch-up, where it stays until he has acknowledged it.
A cut of a small repair always goes to the owner. The reviewers get both
sentences and the list of what is never small (a cut, weaker safety or proof,
money, access, sign-ins, data, privacy, any other security change, a changed
promise, anything the owner would notice, anything not one-step reversible, or
touching the work computer in a new way). One of them who says it does not
fit is enough: the lead repairs that, or `land` asks the owner. If the repair
turns out differently, correct the request, run `change intent` and
`change brief` again and put the two lines that changed in the PR body. That
needs no card either while it stays small. Undo: revert the commit.

`examples` is hashed only when present, so an intent approved before
the field existed keeps its hash. `change intent` refuses a new or edited
intent without it. `change brief` prints the examples first, and
`change review` shows them to each reviewer.

`--ask` also needs `recommendation` and the four structured story fields
(`what`, `happened`, `his_words`, `today`). `recommendation` gives your advice and why on one line,
preferably in one sentence, for example "Yes: the
page gets shorter and one revert undoes it." `what` says what the thing is and
does for the owner (its first sentence is shown first on the card, so keep
internal dates, codes and commands out of that sentence); `happened` says what
happened and when (with real `YYYY-MM-DD` dates); `his_words` quotes the owner
with a `t3-citation://` or `t3-thread://` message link, or says
`"he has not said anything on this, looked in …"` (or
`"Origin not found in the records, looked in …"`) after checking; `today` says
what is true today. Keep the owner's words in `lines` verbatim, even when
they start with a long sentence. Write the short question in `digest.question`.
Its first sentence can have up to 120 characters. Put what happened, why it
matters and evidence in `digest.context` without repeating `what`.

For a formatted request, changing the question, context, either consequence
or the recommendation changes the approval key. Run `change intent <file> --ask`
again for the revised request. Editing only the four story fields leaves
the key unchanged (including `what`, even though its first sentence opens the
card; also adjust the question or context if an already-open card needs a new
opening line). Reusing a key leaves the existing card as it was.

When opening a new question, set the top-level `urgent` field to `true` for
a time-sensitive decision or leave it `false` for a routine one. Put any
deadline in `digest.context` in Pacific time. Changing only `urgent` leaves
the approval key unchanged. Asking again returns the same card with its
original priority. If an open question becomes urgent, tell the Coordinator,
who tells Main. Do not open a second question.

| Where a new decision opens | Priority |
| --- | --- |
| `decision-open` with ordinary or custom choices | The writer sets `urgent`. A correction is always urgent. |
| `change intent FILE --ask` | The request's `urgent` value. |
| `land PR` for spending, an irreversible action or both | The approved request's priority affects ordering only. Keep the existing release question and permission choices unchanged. |
| `land PR` for an objection to a change or a small repair | The request's priority. Use `--objection-urgent` or `--objection-routine` to change it for this objection alone. |
| `change settle PR FINDING` for a cut, declined finding or follow-up | The request's priority. Use `--urgent` or `--routine` to change it for this question alone. Put a new deadline in `--context`. |
| `land PR` after the merge differs from what was tested | Always urgent. |

These routes all enter the decision workflow. A priority change applies only
when opening a question. If timing changes before a separate release question,
update only `urgent` in the request and run `change verify-intent FILE` to
save it. This does not change an open card. The original build background
stays visible. Tell the Coordinator if a deadline has moved so Main can give
the current time with the question.

Before opening a new card, `change intent <file> --ask` runs a fresh reader
(`workflow_clients/words_check.py`) that reads the board item's `Said:` T3
message pointers (`plane-item show`), loads those exact owner messages and
one preceding context turn from T3's store (`words_check.read_t3_messages`,
accepting messages from the owner's configured `~/.config/agent-harness/owner-sign-in`
voice assistant as owner), strips tags from stored HTML pages, and compares
the request (`lines`, `exclusions`, `examples`, `exceptions`) against them.
`decision-open` runs the same check whenever `item` names a Plane board item
(`PROJ-N`, `Plane: PROJ-N`, suffixed `PROJ-N-slug`, or board URL) and `links`
contains one or more shartifacts page URLs. The reader's model comes from
`seat-models get lead --json` (never hardcoded in code); explicit `off-t3:`
items skip the comparison with owner messages. A source outside chat alone
cannot supply a message link. Ask the Coordinator to have Main confirm the
request with the owner in chat first. Cite the confirmation. Never invent a
source or say the owner said nothing when you know their words. The reader still checks
the visible wording and can suggest improvements without blocking the card. If the reader fails or takes over 60 seconds, the card
still opens and the log records `outcome: "reader-error"`. The first failure
adds nothing. A refused request keeps a random `retryRef` in its file until it opens.
Preserve it when editing the request. Cards with linked pages use their unique
card key. A matching reference survives changes to text, links and messages.
Treat a rewritten request without its reference as a new question, even if
the file, source and text match. An older log without a reference cannot
identify a retry. Log only the reference digest and whether a warning was returned.
A failed retry after a refusal (including a proposed repair) shows
“Missing: The earlier check found a gap. We couldn’t check this retry.”

What the reader finds goes to the author first (no card opens) so the author
can repair the text and run again. If the author intentionally leaves something
out and re-runs with `--send-with-missing` after seeing a refusal for that
same item, text, messages and reference (when both known), the reader
runs again and, if something is still missing, the card carries one short
`Missing:` line (at most 120 characters) without changing `recommendation`
(and folded gate cards preserve it in `open-items`/`fleet-view`, and
`decision-answer list` prints it). When nothing is missing, nothing extra is
added to the card. Each run appends one JSON line (timestamp, caller, item,
`text_sha256`, `pointers_sha256`, pointer count, model, effort, outcome, loss,
`cost_usd`, `duration_ms`, `seconds`, fixed safe error code; never owner text,
message IDs, voice sign-ins, or secrets) to `agent-ops/words-check.jsonl`. Known
limit: the reader catches losses in written plans and requests, not chat
misreadings, and does not evaluate CSS/JS visibility. Change course when the reader
lets a lost owner line through (the owner must repeat it, or it stays lost), or
when its refusals are sent past with `--send-with-missing` because they were
wrong; read each error for its cause. Its cost and seconds are logged, and a read
costs cents and seconds, so no average of them is a reason on its own. Way back
is `git revert`.

The file gains `sha256` and, with `--ask`, `card` (the decision run ID). No vouch round
rewrites the owner's words. The card shows the short question, context,
choices and advice. Full record opens the underlying request. The answer goes to the thread that ran `--ask`. The owner can
answer directly on desktop or mobile. Main can relay a listed choice with
`decision-answer send --question <card-key> --owner-message <id>` using a nonblank user message
sent in Main from mobile or web, or by the outside sign-in whose id is in
`~/.config/agent-harness/owner-sign-in` (the owner's voice assistant). T3
writes the sign-in into the message ID. Without that private file, or once it
is deleted, no outside sign-in counts. Main interprets natural language and T3
inline quotes. One message can answer several cards, also cards that opened
after it, if it arrived before each answer. The gate checks the recorded
choice for each card. Shared work requires fresh approval after any change
to a hashed field, except a small repair that stays small.

`change verify-intent intent.json` and `change brief intent.json` verify
the hash and any card and store the record under `coordinator/intents/<sha256>.json`
in the state directory. `change intent --ask` stores it there as soon as the card
is open, so a stored record is not an approval. Copy the brief's Builder and Intent lines
to each PR. `pr-open` adds the Plane line from the request, and takes the
repository from it when you give none. The builder supplies its own model ID. The gate checks the
reviewer's requested model against the seat and its executed model against
the completed T3 provider turn. A missing execution record blocks review.
The owner and reviewer check fidelity to the original request and any
undeclared exceptions.

The brief also asks for one line in the PR body that the owner's check-in
shows after the merge: `New for you: <one plain sentence>`, or `New for you:
nothing new`. The sentence has at most 120 characters and says what the owner
gets from the change, as a fact, with no ids, paths or code. Write what the
change gives, not "you can now", because merged is not installed. Nothing
refuses or stops a PR without the line; fleet-view only counts it. A small
repair takes the sentence from its request, and `change brief` prints it.

### The fault a repair names

The PR body of a repair has one line about the fault it repairs, in one of two
forms: `Caused by: #<number>, <what went wrong>. Serious: yes|no. A reviewer had named it: yes|no`,
or `Caused by: not a recent change`. The number is the PR that brought the fault
in, as `OWNER/REPO#N` in another repository. A merge is a repair when it has the
line, or when its title or its branch starts with the word fix, repair or revert.
Nothing refuses, asks or warns about a line that is missing or wrong. The page
"Failures that repeat" counts it as a gap.

## Closing out

Run `change brief intent.json` before review. It prints the private report path
`coordinator/closeouts/<sha256>.json` under the state folder. Review opens the
same report even when the author skipped the brief. Earlier reports remain
untouched. An old draft keeps its name and the new form goes beside it with
`.new.json` appended.

Use only `use`, `instructions` or `installation` as the kind. Each field of an observation is a single string. Include the full commit for each observed action. For example:

```json
{
  "saved": {
    "kind": "use",
    "version": "<full commit>",
    "action": "Saved Friday and reopened the form",
    "result": "Friday was selected"
  }
}
```

- On each line, example and owner request put the relevant names in
  `evidence`, for instance `["saved"]`. Keep the original lines and examples in
  order. Where work is missing leave the array empty and explain why and
  where it went in `not_done`.
- For `instructions`, include `reader` (a fresh reader’s role), `materials`
  (everything the intended reader gets), the real question they tried in
  `action` and what they could answer in `result`.
- For `installation`, give the planned action and leave `version` and `result` empty. Cite its name in `evidence` and leave `not_done` empty.
  After using the installed version, enter its commit and what happened.
  Until then the command prints the open checks and leaves the report open.
- Each example has a separate `test` with the command, full commit in
  `version` and reported result. The command checks references and commit
  objects at closeout. It does not run tests or decide what they prove.
- Keep private answers in `asked` only. The reviewer gets observations, lines,
  examples and test results and checks them against the version under review.
  If the complete message is too long, the reviewer reads that same extract
  in a private file under `coordinator/review-evidence`. It omits the owner's
  requests and observations cited only by them.
  The review log counts missing evidence, other versions, pending installations
  and test results. Give measured preparation time in `seconds` or leave it
  null if unknown. Compare these counts and review times with earlier reports.
  Revert the change if it adds delay without improving evidence.

Leave `asked` and `friction` blank before review. Keep the public summary under Proven free of private details. For several tests use the suite command and its combined result. Once live, reread the owner's messages, put each request in `asked` in their
own words, and enter `none` in `friction` or one line on what cost time.
Run `change closeout intent.json` from that repository. It also creates the
form if missing. It refuses wrong repositories, broken references, missing
answers, changed promises and repeat closeouts.

It then adds one line to the one log every repository shares
(`agent-harness/agent-reports.jsonl`, the log `agent-report` writes, stage
`closeout`): the repository and the friction, or `none`. That line is what
closes the intent, so a log that is switched off or cannot be written leaves
the intent open. The command writes it itself, while it holds a lock, so no
helper can write it later. If it is stopped at any point, run it again. Two closeouts at
the same moment cannot both log: the second is refused. Last, it prints the
report and the command that finishes the Plane item. That command,
`plane-item transition <item> --state Done --owner-has <text>`, refuses while a
part of the item, at any depth, is open or an approved or merged request of
it has no closeout. An approved request that was replaced later needs a closeout that says so.

## Review

The build brief uses the same line and exclusion numbers as the reviewers.
Before editing, the lead traces each affected promise through its callers
and existing tests, including the paths that should continue to work.
First the lead checks the diff against each approved line and fixes what does
not hold. A builder checks its own part before that, and the lead then checks it too.
Nothing records or blocks on these checks.

After that, after the tests pass and after one run on a real case (or, when
nothing real can run before the merge, with the reason in the PR body), run
`change review 42` from the checkout, on the same machine as `land`. The PR must not be a draft. It
starts the `review` workflow for that exact head. If the evidence changes, run
`change review` again. A change to the report shown to reviewers gets a fresh
reading even on the same commit. Changes only to private requests or timing
leave the review intact. Before that it shows the
owner's comments that no agent has marked as read. They do not stop a review;
`land` does stop on them.

A review may start as soon as the owner's card is open, before the answer. Until the yes, put the `Intent:` line that `change intent --ask`
prints in the PR body, with the Builder line. A "no" refuses the
review, and so does a request that has no card. `land` still needs the yes, and
then uses the review that is there. A request that is changed after the review
has another hash, so it needs a new review. Personal work needs no card, but if
its request has one, the same holds.

1. A small model first looks for lines the change may break, and
   `agent-check pragmatism` looks for work that is bigger than the request.
   Both only add hints to the full review. They cannot block it, and a hint
   that fails or abstains is only logged.
2. With `review_rule` absent or set to `any-two` in `seats/seats.json`, the allowance
   check chooses two different families from the reviewer seats. The writer's
   family can count. Prefer
   Codex and Gemini for the pair. Reserve expected use by Main, Coordinator
   and Homelab through renewal, plus work already started. Keep the preferred pair
   when both can pay for this review. A third joins when both its weekly
   and session budgets can sustain the higher of measured hourly use and
   expected standing work plus the review rate over the last two days. Set the rule to
   `three` to restore the full roster. The workflow records the choice against
   the change and head. The merge check verifies that record independently.
   A repair keeps its reviewers while they have allowance. A replacement gets
   the earlier findings, decisions and checks. Each replacement must answer
   the outstanding repair IDs even on its first whole review. Available
   reviewers who raised a fault still check first if another is replaced.
   Each review run reserves its actual selection until it ends. The first
   selection replaces the estimate held at job launch.

   The selected reviewers read the change in parallel, each
   in a fresh thread. Each runs in plan mode except the Claude reviewer:
   in that mode Claude asks a person before it uses a connected tool that is
   not marked read-only, and nobody answers. For Claude the brief alone says
   to change nothing. Each answers what would break for a user,
   what could be deleted, what it checked for every line, exclusion and
   numbered design principle, and whether the work fits what the owner
   approved. A reviewer that skips a key is asked once more, in the
   same form, and both answers count. The first is saved before it is asked
   again. If it skips a key again, it has not finished: its findings are kept, the notice names the reviewer and the
   keys, and `change review` runs it again. This checks only that there is
   a row for the key, never what the row says. The private review record
   keeps the reviewer's descriptions of the checks in `checks` with their
   keys. Older answers have no descriptions. The model that ran comes
   from T3's own record.
   The brief says that it is complete, and that a reviewer may open whatever
   else helps. It ends with the text of the design principles and of the diff, so
   nobody has to fetch them in pieces. T3 takes 120,000 characters in a message:
   when the brief would come near that, or the diff is not UTF-8, the diff is
   not in it and the reviewer reads it with git. Files that `.gitattributes` on
   main marks `linguist-generated` are always named and their text is left out.
   When the record gets a serious finding of this change from one reviewer while
   another one still reads, the lead's thread hears of it at once, one time in each run. The lead can
   start the repair. Marks wait for the end of the review.
   After a repair, the reviewers who raised serious findings marked fixed
   check them first. This includes serious doubts about fit. Each resumes
   its chat. For older answers the completed step of the run that saved
   each answer supplies the chat when available, including on retry.
   If all reviewers raised serious findings, even if some
   were declined, or the approved request or merge base changed, all read
   at once. This review system runs only on the personal profile. The work
   computer excludes it even after an update.

   An unfinished first look resumes with the missing answers. A new serious
   finding or doubt goes back to the lead. The others wait. Once the
   reviewers finish without open objections the same run starts a whole
   review. An interrupted whole review resumes there unless the lead
   has since marked a fix. The mark determines when a fix needs checking.
   The original finding identifies the reviewer and chat, even if an
   intervening review got no answers. Reviewers see the diff since their last whole
   review and the response to their most recent objection, including
   one from the first check. After a decline or follow-up, run `change review 42` again on
   the same commit to continue. A fix needs another check. All existing
   owner decisions and landing checks still apply.

   The record lists only the reviewers asked in `required`. The round
   and its answer log rows carry `look: "first"`. These checks count
   toward cost and elapsed time. Only whole rounds count in the weekly
   round total. Only a whole review can complete a change or reset the
   warning about repeated findings.
3. The record is a folder, `coordinator/reviews/<owner>-<repo>-<pr>/` in the
   state directory. Each opened round, each answer and each mark is a file of
   its own, `1.json`, `2.json` and so on, and none is ever overwritten. Two
   commands that write at once both keep what they wrote. `readRecord` adds
   the entries up to `rounds`, `findings` and `marks`. A gap in the numbers,
   a damaged entry or a folder that cannot be read is an error and stops
   `land`. Losing the newest file is not noticed. Nothing in this setup
   deletes these files.
   An answer counts only for the head and approved text it
   was asked about. If the record no longer has that round, the answer is
   dropped, and the log and the notice say so. The end notice says how many
   findings are left to mark, and how many need no mark.

   Outer workflows that poll `review` or `land` can set `CHANGE_SILENT_NOTICE=1`
   when invoking `change review` or `land` (passing `silentNotice: true` in the
   workflow payload). That skips routine end-notice and merge-receipt chat
   messages while keeping early review warnings (serious findings and circles),
   non-routine merge messages (open findings, overrides, left-out PRs, failed
   source closure, unfinished/unknown merges, catch-up digests), action and
   workflow logs, and owner decision cards unchanged.

One run at a time has a PR. `review` and `land` each take it with an entry in
the same folder, and `land` takes every PR of its batch before it reads their
reviews. The run has the PR until T3 says that it ended, so nothing has to give
it back after a crash, a cancel or a restart. A run that T3 lists as paused,
which is how it lists a crashed one, or as retired does not have it. Any other
`review`, `land` or `change settle` mark for that PR stops at the start and
names the run to wait for. If T3 cannot say whether the run ended, it stops too.
A mark, or another run that takes the PR, ends the hold of a run that stood
still, and that run never gets the PR back. T3 lets a cancelled run finish the
step it is in. So a run asks T3 whether it was ended, and checks that it still
has the PR, just before it saves an answer, before it publishes the status and
last of all before the merge call. If T3 restarts while a reviewer answers, run
`change review` again.

Each finding says in `happens` what somebody does in normal use so that it
occurs. If the reviewer leaves it empty, the finding is dropped: it gets no ID,
mark, recheck, owner card or line in the message after the merge. The stored
answer keeps it, and the review's log row counts it as `dropped`. T3 turns back
an answer in which a finding lacks the field, so it never counts as dropped. A
finding saved before the field existed is kept, and so is one the tool adds.

The reviewer says of each finding whether it is `serious`: it can lose data, leak
something private, cost money or stop the main use, or the reviewer cannot tell.
A fault from before the change is also serious when the owner would notice it in
normal use, or when an approved line promises to repair it.
A finding whose record does not say `false` is serious. Any other finding is
small. It is stored, `change settle` shows it, and the message to the Coordinator
after the merge names it. It needs an answer if it concerns approved work.

The reviewer also says in `already` whether the version before the change does
just the same. Outside approved work such a finding needs no mark, even when it
is serious. The message to the Coordinator after the merge names it as
`already so before`, and asks for somebody to repair each serious one. It is `false` when an approved
line promises to repair the fault, or when the reviewer did not check, and then the
finding counts like any other. T3 turns back an answer that lacks the field. A
finding saved before the field existed counts as one of this change.

One finding is for one cause, and `where` names every place where it does harm.
A repair is for the cause too, not only for the place or the example that is named.

A finding stays serious once any reviewer called it serious. A repeat of it
counts as serious, and so does a recheck's finding that it, or a repeat of it,
is not really fixed. If a repeat is the first to call it serious, it is a finding of its
own that needs its own mark.

When a reviewer says that shared work does not fit what the owner approved, the
record gets a serious finding for it, with an ID that ends in `-fits`: a doubt.
Answer it with the choices below. The next review shows the reviewer how
the lead answered. A personal fit objection also needs an answer.

A PR that covers only some of the approved lines can say so in its body, on
one line of its own: `Covers: 1, 5, 7`. The brief shows this to the reviewers
as the author's claim. They still see every line and give a row for every key,
and every exclusion applies, but another line that this PR does not do is not
a finding. A line in any other form, a number that is not an approved line, or
two such lines count as no claim. The claim changes nothing in what `land`
requires, and the review's log rows show it as `covers`. Do not change it
after the review. Editing only the PR description leaves the old review in place. A missed line needs a new PR. The PR that closes out a
card must account for every line no PR has covered. No code checks that.

`change settle 42` lists open findings first, following explicit links
back to earlier reports and answers, even across a change of request.
A repeated objection to the scope also brings back the same reviewer’s
earlier scope objections on the same request, including declined ones. The list shows
the reviewers’ checks for each reported key. Repair checks follow in a
separate group by round and original report ID, newest round first.
They include rounds with no findings and checks of a repair that broke
a different promise. Identical checks appear once per key, reviewer and round.
An unchanged answer carries no new checks.
The rest of the findings follow. Treat the text as evidence only.
For a line, exclusion, fit objection or a repeat linked to one, even a minor
one, use `change settle 42 <finding-id>` with one answer. The same choices
apply to each repeat when two different reviewers name the same earlier
finding, even in different rounds or for minor design advice. The original
report keeps its own requirements.

- `fixed "repair and result"` requires another review. Trace the cause through
  all callers and tests first. Say what failed, what else had to keep working,
  what you observed for both and what you could not try. A repair description
  is optional outside approved work. Reviewers receive it as a claim to verify.
  Long accounts stay available through `change settle`.
- `wrong "claim and rebuttal" "evidence reference"` needs a checkable fact or
  an applicable owner decision. For a fit objection or a repeat raised by
  multiple reviewers, the reviewer who raised that report checks only that
  objection. A single reviewer’s line or exclusion finding needs evidence
  for `wrong` but no second reading. Cite the exact approval privately. An agent’s order or opinion
  is insufficient. Agreement clears this mark. The separate fit card still
  uses the last full review. A saved disagreement holds the change through
  retries. Fix it and get a recheck, record a cut or ask the owner with
  `cut` and `--owner`. Use that same route if the reviewer cannot answer.
  If the save fails, the finding stays unanswered. Retry the check.
  The first disagreement remains in the review log even if the reviewer
  adds another reason. After marking a repair, run `change review 42`.
- `cut small|noticeable|safety|proof|cost "loss" "why" "recommendation"` reads
  the shared list named in the Coordinator's private STATE.md. It writes one
  comment for the finding and reads it back before completing the answer.
  A pending mark holds the change and keeps the card even if writing fails.
  Withdraw an unanswered question before replacing it. A correction links
  the comment it replaces, even after a repair or a changed objection.
  Keep only the newest version per finding. Group comments that say
  `Same delay as comment` once for the sitting. A correction to one finding
  leaves the others in that group open. Changed terms after approval need
  a fresh decision. An earlier refusal still requires a repair.
  Repeat the same command after a failure. It reuses the card and comment.
  The mark records the impact, list and comment ID. The action log records
  these references. The comment links the change and its approval if needed.
  Check the linked release and keep small delays on the list until answered.

For owner questions include `digest: {question, context}` in the request,
with `approve`, `reject` and `recommendation` describing consequences and advice.
The card opens with the first sentence of `what`, followed by `digest.context`
(what already exists, why it matters and the measured effect or unknowns), then
ONE short bold question sentence (`digest.question`), one-line choices (`approve`,
`reject`, with any steps in the choice line rather than the question), and
advice (`recommendation`). Never drop the effect, cost or way back to make it
shorter. For example, “An update broke the checks that prevent edits in
read-only chats. They also keep paused chats stopped. The checks work again.
You can undo this change.” The same text goes to the decision, catch-up and
Main. Keep internal dates, codes and commands in `happened`, `his_words`,
`today` and any later sentences of `what` for the linked record. Never include
secrets. The existing reader suggests clearer wording separately from checking
missing owner requests.
To update an already open question, keep its run and number. Import the lead's
finished Markdown including the full record link with `decision-open --import-stories`.
This changes the catch-up only. The original workflow title is fixed.

Only small cuts may land without approval. Serious risks, weaker proof or
safety, noticeable losses and added costs always need approval. When a `cut`
or `--owner` settlement opens an owner card, pass a plain-English question and
a short `--context` (why, current situation and evidence) and both answer meanings (`--question "..."`, `--approve "..."`, `--reject "..."`,
addressed to "you" with no repo names or PR numbers) alongside the story fields
`--happened "YYYY-MM-DD ..."` and `--today "..."` (plus optional `--what`,
`--his-words`, or `--story-file FILE`; `what` and `his_words` default from the
approved intent when present).

Unrelated advice keeps its existing handling. Use `fixed`, `declined` with
a reason or `follow-up` with a reason. An unrelated serious risk left for
later needs `--owner`. Keep checking for unreported cuts by hand, including
the weekly sample. Fix any unreported serious risk or raise it before landing. Run
`change settle <pr>` before release and at the next sitting. It compares
answers, approvals, list references and local merge receipts. Resolve missing
answers and lost or duplicate comments. A delay flag means no cut is holding
the change. Check for other reasons before calling the delay unnecessary.
For manual entries include the full pull request URL on its own line and
a line beginning with `Loss: `. Only exact loss wording groups duplicates.
Check paraphrases and answers by hand. An unavailable list is unknown.

The newest verified owner answer outranks agent notes. Refusals follow
repeated or linked faults across rounds. Check paraphrases by hand.
Withdrawals require a reason, even on timeout.

| Events in order | Result |
|---|---|
| Owner says no, reviewer adds a reason, agent says wrong | Hold for repair and recheck. |
| Yes, correction, withdrawal, correction | Ask again. The first yes cannot approve new terms. |
| Question open, correction | Wait for an answer or withdrawal. |
| Withdrawal without an answer, new mark | Clear that request and log its reason. |
| Yes, attempted repair, correction | Ask again using the original approval to identify the previous question. |
| No, retry identical list write | Record once without asking again. Keep release blocked. |
| Inbox off, later request approved | The unopened request neither authorizes nor blocks the replacement. |
| Yes, identical duplicate withdrawn | Use the verified yes only for the same risk with no open request. |
| No, repair | Wait for a later review. |
| No, repair, recheck finds the fault again | Keep the refusal. |
| No, repair, clean recheck | Allow release if otherwise ready. |

Every later brief lists the findings that were declined or left for a follow-up,
whoever raised them, with the reason. A reviewer gives one again, under its ID, only
if that answer is wrong or the new lines make it so.

Show a reported fault failing before you repair it. After a fix, run
`change review 42` again. Reviewers that finished an
earlier whole round under the same approved text read only the diff since then
and the findings marked fixed. A reviewer that has never finished reads
everything. If nothing changed since a reviewer last finished, as after a
clean merge of main, that reviewer is not asked: its earlier answer
completes the round and an `unchanged` row is logged. That holds only for a
merge git makes by itself. After a conflict, or when git cannot make the merge
for another reason, those reviewers read the PR's whole diff again, even when
nothing is left of it. A hand edit in a clean merge counts as a change.

After a later round, `circles` in `change/review.ts` checks stopping findings
(`needsAnswer`: approved findings, other new serious faults, and owner-card
findings) across all read rounds since the last complete clean (0-stopping-finding)
round (rewriting the request does not reset the cycle, an incomplete round never
resets it, and each round records its `required` seats so changing reviewers or models
later does not undo an earlier clean round; a round where no reviewer saved a
substantive answer yields no verdict). First, pure code checks whether any stopping
finding in the latest round links by `key` (or by `<id>:` in a `fits` doubt reason) to
any earlier finding in the current episode marked `fixed` before that round (including
small or pre-existing parents); if so, it logs `source: "links"` and alerts immediately
with zero model calls (independently of the first serious notice, including personal
non-serious fit doubts, and even if another reviewer is still reading or fails to
finish). Only when every reviewer asked for that round finished and links found nothing
across two or more consecutive failing rounds does the workflow invoke `agent-check
churn` with the full secret-scrubbed stopping findings of the episode (`source:
"model"`). When OpenRouter credit is empty or the model cannot
answer, `review` logs `outcome: "uncertain"` and keeps going; links continue working
alone and nothing blocks a review or a merge. The watchdog flags each PR once per stall
episode until a later round logs `progress` (even if a scan was missed). Operators mark
alerts `right` or `wrong` with `change circles-grade <pr> <round> right|wrong "<reason>"`
(logged under `action: "circles-grade"`) and inspect per-source counts (`links` vs
`model`) and the latest grading reasons with `change circles-counts`. Use those reasons to investigate time wasted on false alerts or repeated reviews. A count alone decides nothing.

The review is complete when the last round is for the PR's head and its
approved text and every required reviewer finished it. Every finding that
requires an answer must have one, including minor approved work and the
repeats described above. A fix for any of these needs a later review.
Minor fixes go to the full review after any first checks of serious fixes.

## Landing

Run `land` from the checkout, without a number. It looks at every open PR of the
repository, prints a `Ready:` line for each one it takes and a `Left out:` line
with the reason for each other one, and starts one run that merges the ready ones
together. A PR is ready when all of this holds:

- It is open, not a draft, from this repository and goes to main.
- The owner said yes to its request, the owner's comments are answered and its
  review is complete, as steps 1 and 2 below say.
- The required checks on its own head have passed. Checks that still run leave it out.
- No other run has it.
- It merges into main without a conflict, together with the ready PRs that have a
  lower number.

This form never opens a question for the owner. A question that has no answer yet
leaves the PR out, and the reason names `land 42`, the form that asks it. A PR
that should wait stays a GitHub draft. There is no other way to hold one.

`land --look` prints the same lines and stops there. Nothing is merged and no run
starts.

`land 42` takes one PR alone. It is for an exception, such as to ask a question
that needs the owner. It waits for that PR's checks and can open a card.

A PR that breaks the batch comes out and the rest merge. It comes out when a check
in the steps below refuses it by its number. When the tests fail on the combined
commit, `land` tests the first half of the PRs, and halves again until it knows
with which PR the failure starts. That one comes out and the rest is composed and
tested again. When no job failed and GitHub only cancelled one, no PR is to blame
and the run is refused.

Before it looks for that PR, `land` tests main alone, as an empty commit on the same
temporary branch, once for each commit of main. If that fails too, the run is refused
with "Main is red": nothing is merged and no PR comes out. Main's own `ci-ok` does not
show this, because a push to main reuses the result of the PR that was merged. A batch with the repair of main in it passes and merges.

Each PR that comes out has a `compose` row with step `left-out`, its number and the
reason. The message after the merge and the run's result name them too.

The launcher prints the workflow and change IDs. Read the run with
`t3 workflow show <run-id>` and use `change replay <id>` to print that
change's log records in append order. `land` starts no model and judges
no finding.

Everything up to the merge is one T3 step, and it does its work only once. If
T3 stops during it, T3 runs the step again after it starts. The step logs a
`started` row before anything else. When that row is already there, it carries
nothing on. It only looks up what became of the merge:

- No merge is on record: the run is refused with "Interrupted" and the
  temporary branch is deleted. Look at GitHub, then run `land` again.
- The merge was sent and GitHub shows it: the run goes on with step 5. It uses
  the note in the `sending` row, not the PRs as they are now.
- The merge was sent and GitHub does not show it or does not answer: the
  notice says that the merge status is unknown. Look at GitHub first.

Without that row in the log, T3's next try starts from the beginning. This
happens in two rare cases:

- The very first write to the log failed, for example on a full disk. Once the
  log works, the run can merge by itself, after all checks are done again.
- The run was cut off and the log file is gone too. If it was cut off in the
  seconds while it sent the merge and the PR is still open, the same merge can
  be sent a second time.

1. Load pins open, same-repository PRs targeting main. Each must still have
   the head it had when `land` was started. It then takes the PRs and checks their
   hashes, approvals and protected paths. A match in `shared_paths` raises
   the bar to shared. A declared `spend` or `one-way-door`
   needs an owner decision for the intent, PR and exact head. `work-machine`
   and `protected-paths` need none: the owner's yes to the request covers them
   (merging puts nothing on the work computer, and review and tests already check
   edits to safety-check files). The owner's comments must be answered:
   run `comment-sync check --pr OWNER/REPO#42 --from OWNER`, respond, then
   run `comment-sync ack --pr OWNER/REPO#42` and resolve the owner's
   threads. Comments from bots and other people do not block.
2. The review must be complete for each PR's head. On shared work an
   owner card opens when two different reviewers raised a doubt under the
   approved text (one is enough on a small repair) and one is still open: it is not marked `fixed`, has no owner
   card of its own, and its reviewer's latest answer still says that the work
   does not fit. The card shows only the open doubts, why the lead would merge
   all the same, and the number of other ones. Its key names every doubt
   raised and no head, so its answer holds for later versions until a reviewer
   raises a new doubt. A yes counts only if the card shows the text of every
   doubt that is open now. After an owner
   card is approved, run `land` again. Only `land 42` opens these cards.
3. Compose against current main. A single PR up to date with main can use
   its own head on dotfiles or with strict protection. Other protected
   repositories with missing or false `strict` always use an integration
   PR. Test the exact combined commit on `land/<runId>` and delete that
   temporary branch after merge or refusal if it still points to that
   commit. Cleanup failures appear in the action log.
   Wait for `ci-ok` on dotfiles and required CI checks on other protected
   repositories. If GitHub returns 404 for required checks on personal
   work, check the available runs and latest commit status per context
   instead. Pending checks wait and failures block. Exclude `land/reviewed`.
   On a combined GitHub commit with no results and no checks expected from
   the source changes, skip the wait only for a repository explicitly
   marked `no_ci` in the personal `ci-main-status` table and only when the
   complete workflow list confirms none are active. For other repositories
   keep waiting for external checks. Refuse the merge if a lookup fails.
   Recheck unprotected GitHub integration commits at the end of premerge.
   A newly pending, missing or failing check prevents the merge.
4. Stop if T3 ended this run or the run lost a PR. Then publish
   `land/reviewed=success` on the target head. It says only that the review is
   complete, and it stays when a later check stops the merge.
   Then recheck public text and live Plane keys on every source and
   integration PR, everything in steps 1 and 2, and each PR's head, title and
   body. Stop on any error. Then, in this order: check the owner's comments
   once more on every PR, read the approval of an override once more, stop if
   main moved, stop if T3 ended this run, and stop if the run lost a PR. Last,
   log a `merge` row with outcome `sending` and make the pinned merge. The row
   has each PR's number, head, title, Plane item and `Remaining:` text, and the
   override. If it cannot be written, no merge is sent.
   Read back the first parent and tree. A mismatch opens an urgent
   fix-forward card, or without a number the run is refused with that text. Record a merge receipt only after successful readback.
5. After the merge, comment on each cited Plane item what was merged and what a
   `Remaining: <what is left>` line in a PR body says, and move the item to
   In Progress. A merge never moves it to Done (see "Closing out").
   Log what each repair says of its fault as one `caused-by` row, and copy a
   fault with a number into the review log.
   Route receipts with unmarked findings (serious or small) and, when collection
   is on, routine receipts straight to the PR's open review lead, never waking a
   closed chat. Keep overrides, left-out PRs, missing or closed leads, failed
   deliveries and findings needing attention with the Coordinator. Each message names the findings that were not fixed. Those a reviewer called serious come first, whatever
   was decided about them, and are marked as serious. A declined doubt that its
   reviewer took back or said again later is only
   counted, in one line for each PR. Main gets no such line. Main gets a message
   in timed or direct mode only when a serious finding was declined or, after an override, not
   marked, or when a small repair landed. It names only those, with the reason, and
   what was repaired. In catch-up mode, Main saves every receipt with both. If
   that fails, the landing reports it, and Main gets only what was repaired, at once. When no open lead takes a PR with unmarked
   serious findings from the final review of the landed head, the Coordinator
   gets that warning at once. Declined
   serious findings and follow-ups stay in the Coordinator's regular bundle
   unless the merge also needs immediate attention. Log
   each declined serious finding as one `serious-declined` row. After an
   override, the first message says there was no review only when the PR has no review record.
   A failure here is logged and never changes the merge result. The messages
   and the rows use the marks as they were when `land` took the PR. After a
   restart, a part that the action log shows as done is not done again.

If a run ends without a merge, one notice goes to the thread that started
it, or to the Coordinator. It checks the action log for a merge by that run
first. When the log cannot be read, or shows that a merge was sent but not that
it went through, the notice says to check GitHub. A run that ends after its
merge but before every message about it was sent sends that notice too. It says
that the PR merged and that the last steps did not all run.

The answer to a card that `land` or `change settle --owner` opened goes to the
thread that started it, or to the Coordinator when there is none. If another
thread runs `land` while the card is open, it finds the same card, whose answer
still goes to the first thread. Risk and fit questions reach the Coordinator immediately. Ordinary request cards stay in the inbox when collection is on.

To override review, `land --override <card-id>` requires decision key
`land-override:OWNER/REPO#N@HEAD` (with the full head SHA in the key) and
question `Override review for OWNER/REPO#N?` (legacy
`Override review for OWNER/REPO#N@HEAD?` is also accepted), choice
`override` and a nonblank reason. This permits an administrative merge of
that PR only. It never publishes a review status or creates an integration
PR. A moved base or a head that needs recomposition blocks the override.
Intent, public text, owner comments, Plane, CI, pinning and readback still apply.
An override also wins over a missing or earlier answer about the review. It
opens no card about a finding or about work that does not fit. Only the owner's
later "no" stops it: the newest answer about a finding that is not marked
`fixed`, or about whether shared work fits, is not `approve` and came after the
override, or has no readable time. Asking again or marking the finding again
does not undo that "no". Reserved actions still need their own card.

## Action log v1

On the personal profile, call `appendAction(record, path?)` in TypeScript or
`append_action(record, path=None)` in Python. The optional path names a file.
The default is `${XDG_STATE_HOME:-$HOME/.local/state}/coordinator/actions.jsonl`.
Each call validates before opening, then appends one compact UTF-8 JSON object
and LF in one write. Errors propagate, including a short write.

| Required field | Value |
| --- | --- |
| `ts` | UTC calendar time `YYYY-MM-DDTHH:mm:ss` with optional 1–6 fractional digits and `Z` or `+00:00`. Hours run from 00 through 23. |
| `action`, `outcome`, `change_id` | Nonblank strings. Use the same change ID throughout the run, including refusals. |
| `duration_ms` | Finite nonnegative number of milliseconds. Fractions are allowed. |

Pass plain JSON data with unique keys, Unicode strings and finite numbers.
All integer values, including whole floats and nested values, must be between
`-9007199254740991` and `9007199254740991` inclusive. Use strings for larger
identifiers so both runtimes preserve every digit.

Each stage, ruling, override or refusal gets its own record. Include `stage`,
`pr`, `reason`, `fault` or nested `details` as needed to reconstruct the request,
steps and visible result. Keep credentials out. Count terminal results per
action and outcome for usage, excluding intermediate steps.

When `change` forwards to the kit, it records one `forward` result with
`command` (the subcommand or `protocol`), `exit` and outcome `ok` or `error`.
A signal adds `signal`, and a failed launch adds `error_code`. Both use
`exit` 1 when no exit status exists. Arguments and protocol input stay out of the log.

`validateAction` / `validate_action` throw on invalid input.
`formatAction` / `format_action` return the validated line including LF.
Both operations are pure. Run `python3 tests/log-probe/test_actionlog.py`
to compare both adapters on the same fixture.

Run `log-probe --changed --expect REGEX -- COMMAND` once per changed path.
The command gets scratch state. Only new action lines count. All must be
valid and at least one must match the optional expression. Older coordinator
lines can coexist in the file. The default probe keeps its broader JSON check.
`python3 tests/log-probe/test_replay.py` checks the recorded sequence, fault
and usage against known runs. A single missed fault fails the check.

For these commands only `stage=result` is terminal. Count once per
`(change_id, action)` by terminal outcome in a UTC interval including
the start and excluding the end. Keep refusals separate from successes.
A `change-land` result `ok` counts a launch, and `looked` a `land` that started none; its `look` is true for `land --look`. The workflow result counts a
landing attempt. Intermediate rows such as `load`, `hint`, `review`,
`circles`, `compose`, `merge` and `after-merge` never add usage. A missing or
duplicate terminal row needs investigation. A confirmed merge has
`action=land`, `outcome=merged` or `action=owner-override`,
`outcome=approved` with the card and reason. Both carry the full 40-digit
`merge_sha` and `attempts`: every run started for any of its PRs, counted
from the `change-land` rows, so a cancelled run counts too. A launch
alone gives no merge receipt.

`action=serious-declined` is one serious finding the lead declined on a PR
that merged. It has `pr`, `head` (the PR's own head), `reviewer`,
`finding` (the id `change settle` shows), `text` and `reason`. The rows
count serious findings that were declined, not risks that turned out real.
To find those, compare the rows with defects found later in the same code.

`action=caused-by` is one repair that merged, with its `pr`. Its outcome is
`fault`, `not-recent`, or `missing` when there is no line that can be read. A
`fault` has `cause` (`OWNER/REPO#N`), and `named` (true or false) when the line
says whether a reviewer had named it. The words are not in the row. They are in
the review log, as an `escape` of the change that brought the fault in
(`findings-contract.md`): `found_by` is the repair and `text` the line after the
number. `head` and `round` are those of that change's last review on this
machine, and are left out when there is none. One repair writes one of each,
also when a run is carried on after a stop. The page "Failures that repeat" counts the rows and
does not read the escape.

Investigate any readback mismatch or missed seeded fault immediately.
Change course when a merge waited on retries that a receipt should have
saved; read the attempts of such a merge for their cause. Profile CI when a
lead waited on it; no average over a number of PRs says more.
Roll back the source with `git revert <squash-commit>`.
