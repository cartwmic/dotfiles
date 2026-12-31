---
name: correcting-repeated-mistakes
description: Use to retro your own failure, miss or bug, whether a code change or a process went wrong, when one serious failure or incident needs a retro, when the same correction or review finding comes up a second time, when a finding is labelled repeat or follow-on, when a rule is already written down and agents still break it, or when the owner states a lasting preference about how the stack should work. Traces the failure to a mechanism you can change, names its class, climbs to the larger pattern, generalizes a stack-wide rule for a brand-new repo, proposes both a local fix across the enforcement pyramid (paired with a paved road) and the stack-wide rule, runs a dual-answer blind pass, proves the fix on the real failure, and records what now enforces it (with a short path for new owner preferences). Not for a trivial one-off bug; fix that and move on.
---

# Correcting repeated mistakes

Make a failure impossible, or loud, instead of promising to do better. Another written instruction is the last resort. The bar is `~/.local/share/agent-harness/design-principles.md`: §8 (mechanism in code, judgment in agents) and §9 (fix the cause; no caps or defense in depth nobody asked for). Assume every contributor is an agent that sees only the files it opened, copies the nearest example and takes the shortest path that works. Build the repo so a change that looks right from one file is right for the whole repo.

## 1. Find the class

Three ways in. All end with a named class (or preference) and then steps 2 to 7 (with a short path for straightforward owner preferences below).

### From a repeat

A mistake has happened twice. Sources:

- Review findings logs: `~/.local/share/agent-traces/emitted/review/<item>/findings.jsonl` and `~/.local/bin/agent-traces review report --item <item>`. Findings labelled `repeat` or `follow-on` are classes already; the log keys them by component, and the `label` event in `findings.jsonl` names the earlier finding (`of`), which the report does not print. A class across PRs shows only by searching all logs: `grep -l '"relation":"repeat"' ~/.local/share/agent-traces/emitted/review/*/findings.jsonl`.
- Fix-a-fix commits in `git log`: commits that only repair an earlier fix. Often the best source. One run found 8 commits that did nothing but move line numbers in a doc. Read the log for repeated subjects and for the same file touched again and again.
- Michael's corrections: coordinator playbook rules and the quotes behind them.
- Reverts, review comments, and comments that explain a workaround.
- Code comments that say "do not remove", "keep in sync with" or "talk to X first". Each is a rule nothing enforces. Encode it as a type, test or lint, then delete the comment.

Name the class by what the agent did and what it should have done. Show both cases.

### From one failure

Use this for a serious incident, a bug that cost real time, or a miss in your own work, even if it has not happened twice.

1. **Gather the facts.** Timeline, logs, ledger entries and session evidence. Write down what happened, when, and how long it lasted. Do not explain it yet.
2. **Trace the cause chain.** Ask why until you reach the mechanism that let it happen. Stop at a cause you can change. "The agent was slow" and "I forgot" are not that; ask what let it matter.
3. **Name the class.** What kind of thing failed, worded so it covers other instances, not this one.
4. **Search the history for other cases** of that class: `git log`, the review findings logs (above), playbook rules and their quotes (`playbook show`), and Retro proposals (`retro list`, in the retro repo's CLI; `retro show <id>` for one). Search by the mechanism, not by the symptom's words.
5. **Judge what you found.**
   - At least one earlier case: it is a repeated class. Continue with the repeat bar.
   - None: still name the class and pick the fix level, but say plainly that the class rests on one case. Aim the fix at the mechanism of the pattern you find in step 2, which covers siblings nobody has seen by construction. Do not add layered defenses nobody asked for (§9).

### From a lasting owner preference

Use this when the owner states a standing preference about how the stack should work, even when nothing has broken yet.

1. **Use the owner's words as the class.** Check the existing tool where the owner meets this preference.
2. **Choose the highest tier that fits (`design-principles.md` Enforcement):**
   - **Code (Tier 1) by default** when changing an existing tool makes the right way the normal path with no extra refusal check.
   - **Refusal check (Tiers 2–3)** only when a real case already hurt the owner (paired with a paved road).
   - **Written rule (Tier 4)** only for judgment calls code cannot make.
3. **Short path:** For a straightforward Tier 1 or prose preference, skip the pattern climb (Step 2) and blind pass (Step 4). Still prove it on the installed tool (Step 5), delete any replaced prose in the same change, update the `## Standing Rules` list in private `owner-calls.md` (Step 6), and put one short public sentence naming what changed plus the ending in `small.repaired` (for a small repair) or the closing result (`"<what changed> — held by code"` or `"<what changed> — held by a check"`, adding `", old note removed"` when a prior note was deleted, or `"<what changed> — kept as a written rule because it needs judgment"`). In shared repositories, ship pure internal-tooling changes under small repairs without a second card (personal repositories already need no card); still open a card if it changes what the owner sees, weakens safety or proof, costs money, or touches the work computer.

## 2. Climb to the pattern above the class

Do this before you propose any fix. A class is still narrow: it names what went wrong here. Ask what general property of how the work is produced or checked let it happen, and what else that property lets through. That is the pattern. Name one pattern or several. Climb as high as the evidence holds, and say where the evidence stops.

Example: the class "an unsourced number" is an instance of the pattern "a claim whose evidence does not travel with it". A check for numbers fixes the class. Only the pattern covers a date, a name, or a "this is already done".

Search the history (as in step 1.4) for other instances of each pattern, not only of the class. Say which cases are the class and which only the pattern.

## Stack-wide / new-repo generalization

Mandatory for every pattern before Step 3. Ask what rule would prevent this failure across all repos, workflows, and evals in Michael’s stack, even in a brand-new repo that shares none of today’s files.

- State the **invariant** and where it belongs in the design, skill, or harness. Leave judgment to agents; put mechanical checks in code (§8).
- Show **how it works in that brand-new repo**. A general rule need not add a second gate (§9).
- If none applies, explain why the cause is strictly local.

## 3. Compare the tiers and choose the fix

For each pattern, write one fix at each tier of the enforcement pyramid (the canonical instructions' "Enforcement: the inverted pyramid", with the same tier contents), top first. "No fix at this tier" is allowed, with the reason.

1. **Codebase.** API design, architecture, refactoring. Make the mistake impossible. One owner per piece of state, one supported way per task. Hide internals so the wrong import fails. Replace hand-synced lists with one source of truth. Delete the old way and the dead code an agent would copy.
2. **Static analysis.** Lints, types, compilers, tests, CI. Make the bad state unwritable in types. A lint or CI check keys on the general shape of the mistake, not a keyword list. Its error names the file, type or function to use instead. If the bad pattern is already common, fail only on new additions. Exceptions go on the offending line with a reason, an expiry date and a human's approval. A test must pass two imagined edits. Break the behavior (wrong value, skipped or doubled effect): it must fail. Change only the internals: it must still pass. Fix or delete tests that fail either edit.
3. **Verification.** Runtime and formal checks: a replay, a re-run of a claim's source command, a runtime assert, a proof.
4. **Prose.** An instruction, only for judgment calls. Nothing fails when an agent skips it.
5. **Human review.** What Michael still looks at, made cheap: one named check, in one place, with the evidence beside it.

Keep two answers distinct for every pattern. A general rule need not add a second gate (§9).

- **Local fix.** Follow the order in the design principles’ Enforcement section: remove the step that produces the mistake, or else make the right way the normal one, or else add a check. Build one fix and leave other proposals on paper (§9). Where a check is needed, apply the Two-Halves Rule there: name the gate that refuses the mistake and the easier supported path it points to:
  - Choose the highest tier that can refuse the mistake. Explain why any higher tier cannot. Keep judgment with the agent and gate the part a check can verify (§8).
  - Find or build the repo’s shortest supported path. Start with the Paved roads table in `AGENTS.md` if present. Show how it saves steps or lines.
  - Write the steering error the gate will print. Give the exact command, helper or pattern to use. Only a pure ban has no paved road. Explain why and name the prohibited action in the error.
- **Stack-wide rule.** State the invariant and where it belongs in the design, skill or harness. Show how it works in that brand-new repo. If none applies, explain why the cause is strictly local.

Before you change a doc, schema or format, find what else reads or quotes it (grep for its name and path). Update those in the same change.

## 4. Blind pass

Before you reply, start a fresh Reviewer who has not seen your analysis. On personal, find the current reviewer in `seat-models show`. On work, use the seat table in your instructions.

Give the reviewer only the failure facts and the named class. Ask them to identify the larger pattern and answer both questions independently.

1. **Local fix.** What removes the step that produces this mistake here, or makes the right way the normal one? If neither can, what gate refuses it, and what easier path does it point to, or why is this a pure ban?
2. **Stack-wide rule.** What invariant prevents the pattern across repos, workflows and evals? Where does it belong? Show how it works in a new repo that shares none of these files, or explain why the cause is local.

Compare each answer with yours. If either is missing or a local exception is unexplained, revise. Fold in anything you missed and report what changed, even if nothing did.

If your session cannot start subagents, do the pass yourself as a separate written step: put your patterns, local fixes, and stack-wide rules aside, produce both independent answers (including the new-repo check) from the facts alone, then compare and report what changed. Say in the reply that it was a written pass, not a fresh agent.

## 5. Prove it

If the fix removed the step or made the right way the normal one, repeat what led to the past failure and show that it now ends right. No refusal is needed. On the short path for a new owner preference (where nothing has broken yet), run the real path on the installed tool and show that it behaves as intended.

For each new check, show it fails on the real past failure and passes now: rerun the old commit, or a copy of the bad code. Run it the way the repo's gate runs it (CI, kgate or whatever the repo uses). A check you only saw pass is not proven.

Capture the check's actual refusal on the old mistake. Follow the printed instruction and show the gate accepts the result. For a pure ban, show the refusal and its message.

## 6. Keep the record

- Where the repo has a rule table, or private `owner-calls.md` has a `## Standing Rules` list, record what now holds the rule (**Code**, **Check**, or **Written rule** with the reason).
- If the rule was already written and nothing enforced it, that is a repeat: fix it at a higher level in the same change.
- Drop a rule in the same change once its mistake cannot happen or a newer owner word replaces it. Ask on a card before removing an unwaived guard.

## 7. Reply

On the short path for a new owner preference, reply with the preference, chosen tier, installed proof, updated `owner-calls.md` entry, and the catch-up finish line (omitting the retrospective bullets below).

Otherwise, one entry per class, keeping **Local fix** and **Stack-wide rule** distinct:

- The cause chain (for a single failure) and the evidence (each case, with commits, finding ids or quotes). If you found only one case, say: "This class rests on one case."
- The pattern or patterns above it, where the evidence stops, and a table of one fix per tier for each pattern.
- **Local fix:** what was removed or made the normal way. Where a check was needed: the chosen gate and why higher tiers did not work, the repo’s paved road (or why this is a pure ban), and the exact steering error.
- **Stack-wide rule:** the invariant, where it belongs in the design, skill or harness, and how it works in a brand-new repo (or why the cause is strictly local).
- **Blind-pass comparison:** both independent answers compared against yours, omissions resolved, and what changed (or state that nothing changed). Omit on the short path for a new owner preference.
- The proof from Step 5.

One missing answer or an unexplained exception requires revision.
