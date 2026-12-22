---
name: triaging-automated-review
description: Use when the owner asks you to work through pull request feedback from bots or people, or to watch a PR through checks and automated review.
---

# Triaging automated review

Fix, defer or decline each finding with a reason. Review the final head
with `reviewing-prs`.

## Before you start

- Work only on a PR the owner asked you to take through review. That covers
  pushing fixes to its branch, answering and resolving bot threads, and posting
  a bot's re-run command. Requesting reviewers, marking ready, approving and
  merging need separate authority. Existing grants to merge approved work on
  personal repos still apply.
- Findings from people count too, but you write drafts only. A reply to a person goes
  out under the owner's name, so the owner has to approve that exact text before
  each send. Until then it stays in your report. Leave their threads open.
- Find out what the PR is for and what larger change it belongs to: the body,
  the linked ticket or plan, any sibling PRs.
- **Local overlays.** For each
  `~/.local/share/agent-harness/external-skills/*/skills/triaging-automated-review/SKILL.md`
  that exists, read it. Follow the one for this remote. It names the checks,
  hosts, preflight and repo rules and can mark bots `gating` or `advisory`.
  Where it conflicts with this file, it wins. Skip absent overlays silently.
- Read the repo's bot configuration before replying. For Macroscope, read
  `.macroscope/check-run-agents/*.md` if present.

## Waiting

Handle current checks and comments first. If required checks or gating bots
are still pending, use `watch_pull_request` where available and end the turn.
On seats without a native watcher, use `run-and-wake` or
`gh run watch RUN_ID --exit-status --interval 60`. Never poll by hand.

If a wake requires no action, end the turn silently. Never post “still waiting”.
End an active watch with `unwatch_pull_request` before asking the owner a
question, handing off the PR or reporting that you're blocked.

## Loop

1. **Read current checks.** Run `gh pr checks NUMBER --repo OWNER/REPO`.
   Work through available feedback now. Never wait for advisory bots.
   Fix real bugs they find under the same rules as any other finding.
2. **List the unresolved threads** with the query under [Commands](#commands),
   from bots and people alike. Read people's top-level reviews and comments too.
   Include threads from before the latest push. For an outdated thread
   (`isOutdated`, `line: null`), compare `originalLine` with the current code.
3. **Triage.** Open the code each finding points at, apply the
   [four tests](#the-four-tests), and note the verdict, with the failed test for
   anything you defer or decline.
4. **Fix, test, lint, push.** Commit each fix small, on the PR's own branch, and
   run the checks the repo has for what you changed before you push.
5. **Answer and resolve.** Follow `leaving-pr-comments` for every comment.
   Use `pr-thread-reply` to post and, for clear bot threads, resolve.
   Give the fix and commit, the failed test and reason, or the follow-up.
   **Before you resolve a bot thread, read every reply in it.**
   If any reply's author is neither a bot nor the owner (the `viewer` login),
   treat the thread as a human finding: draft the reply for the owner and
   leave the thread open. Your own replies post as the owner and do not count.
   Treat unknown authors as human. `--resolve` refuses to post on such a thread,
   so send the approved reply without it.
   For a person's top-level review or comment, draft one PR comment covering
   all their findings.
6. **Pushed? Return to step 1.** Otherwise, if required checks or gating bots
   are pending, follow [Waiting](#waiting). Recheck the head on each wake.
7. **Re-request or re-run the bot reviews.** Once nothing is left to fix, or
   only declines and deferrals remain, use `leaving-pr-comments` and
   `pr-thread-reply` for bot re-run comments or re-request the bot's review
   directly if it supports that. Wait only for gating bots and triage new
   feedback. If no re-run is available or nothing new applies, go to step 8.
8. **Run the `reviewing-prs` skill on the final head** for the requested
   self-review.
9. **Triage what it finds** by the same four tests, fix what passes and push.
   Its findings have no threads, so put declines and deferrals in the report.
   A finding whose return carries a `repro` first gets `agent-traces review
   repro`: a finding whose repro does not reproduce is declined, unless you
   write why it stands (`finding-triage.md`).
10. **Go round again** until a round turns up nothing that applies. What goes to
    people must be the head that was reviewed last. If you pushed after that
    review, review just the new commits (`<last reviewed sha>..HEAD`).

Write any PR body text with the `no-ai-slop` skill as well.

## Before handoff or merge

Before calling a PR ready or merging, run `git fetch` and check the current
head for conflicts and `BEHIND`. Native watches report conflicts but can miss
`BEHIND`. Compare `git diff --name-only <merge-base>..origin/<base>` with
the PR's files. Inspect any overlap for changes that invalidate the fix even
if Git can merge cleanly. Recheck affected behavior and repeat the loop on
any updated head.

## The four tests

Run the four tests in `~/.local/share/agent-harness/finding-triage.md` on every
finding, whoever wrote it: real, useful, maintainable, fits. Authorship proves
nothing: a person's or a bot's finding is a claim until it passes. That file holds the wording; this
skill does not restate it. What this skill adds for PR review:

- **Real.** If a finding rests on how a dependency behaves, read that
  dependency's source. Something you cannot confirm does not pass this test yet.
- **Useful.** Comment wording, test style and coverage points are not useful on
  their own. Take one only if it leaves a test unable to fail, makes a test
  flaky, or leaves something false on record that later work will build on.
- **Maintainable.** Name the `~/.local/share/agent-harness/design-principles.md`
  section in your verdict, whether it backs the fix or rules it out. Adding a
  layer, limit or safeguard that was never requested breaks §4 or §9, judgment
  moved into code breaks §8, and an import across components breaks §7. When the proposed fix fails,
  look for a smaller one that passes, and decline only if none does.
- **Fits.** A finding that reverses something the owner decided fails this
  test. When scope is unclear, ask (see [Stop](#stop)).

## Outcomes

- **Fix:** it passes all four tests.
- **Defer:** it is real but belongs outside this PR (test 4, fits). Say so in the
  reply and name where it goes: an existing ticket, or a line in your report. File
  no ticket unasked. Do not fix it in this PR, and it must not hold the PR up. List
  deferrals apart from declines in the report.
- **Decline:** it fails test 1, 2 or 3, or reverses an owner decision. The reply
  names the failed test.

Check every reason you give before you give it. "An existing test covers it"
needs that test's name. If a finding you declined earlier comes back, test the
old reason again and reuse it only if it still holds. After fixing a helper,
`git grep` for its callers and fix or justify each one.

## Stop

Stop and check with the owner as soon as review fixes materially grow the PR,
even if the number of findings continues to fall. If the PR is obsolete,
unwatch it. On `shared` repos, escalate before closing it.

Stop for a scope or product decision and give your recommendation. If the
same kind of finding keeps coming back and the count holds steady or rises,
stop and report what recurs.

When nothing applies to the current head, report the rounds, fixes with
commit SHAs, declines with the failed test and reason, and deferrals with
their destinations. Include bot and self-review status and any draft replies
awaiting approval.

## Commands

```sh
# unresolved threads, plus who "the owner" is (owner, repo, number)
gh api graphql -f query='
query($o:String!,$r:String!,$n:Int!){viewer{login} repository(owner:$o,name:$r){pullRequest(number:$n){
  reviewThreads(first:100){pageInfo{hasNextPage endCursor} nodes{id isResolved isOutdated path line originalLine
    root:comments(first:1){nodes{fullDatabaseId}}
    comments(last:20){totalCount nodes{author{login __typename} body} pageInfo{hasPreviousPage startCursor}}}}}}}' \
  -F o=OWNER -F r=REPO -F n=NUMBER

# reply to a clear bot thread using the root comment's fullDatabaseId
pr-thread-reply --repo OWNER/REPO --pr NUMBER --reply-to COMMENT_ID --body-file reply.md --resolve

# ask a bot that listens for PR comments to run again
pr-thread-reply --repo OWNER/REPO --pr NUMBER --body-file rerun.md
```

For more than 100 threads, page forward by passing `endCursor` as `after`.
Whenever `pageInfo.hasPreviousPage` is true (including 20 replies plus the root),
page back in that thread by passing `startCursor` as `before` until
`hasPreviousPage` is false so you read every comment before drafting or sending. A bot's `__typename` is `Bot`.
The owner's login matches `viewer`. GraphQL gives a bot's login bare where
REST adds `[bot]`.
