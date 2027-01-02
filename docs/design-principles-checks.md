# How we check our design principles

Field notes · 29 December 2026

A test can tell when a cropping calculation depends on a browser library. Can it tell whether the tool needs another layer? That takes judgment.

These examples come from **dotfiles**, the repository for our tools and settings. **Program** names the specific behavior code checks there. **Review** means an independent reviewer gets the principle and the change to judge. For a full review, the workflow asks for a finding or explanation on every numbered principle. It can spot a missing entry, but it can’t tell whether the reviewer is right.

- [Parts · 1–4](#01-give-each-tool-one-job)
- [Contracts · 5–7](#05-write-down-what-callers-can-rely-on)
- [Decisions · 8–11](#08-give-judgment-to-the-reviewer)
- [Proof and upkeep · 12–16](#12-prove-the-result-from-outside)

## 01 Give each tool one job

Look for a second real use before making a part reusable. Our log writer records what happened during a code review and when changes merge. It doesn’t decide whether a change can merge.

**Review** · Can the same part serve both callers without learning their policies?

## 02 Keep the core independent

The rule for cropping a drawing works without a browser. A separate adapter opens the page and takes the picture.

**Program** · The drawing tool’s dependency test flags imports of browser packages and direct access to selected runtime features in the core.

## 03 Point dependencies inward

Check incoming data at the edge. Keep the rules inside. Our drawing tool reads a pen stroke, works out where it belongs and hands the picture to a file writer supplied by the caller.

**Program + review** · A test flags core code that imports the file adapter. Reviewers judge where validation belongs and whether the types express the rules.

## 04 Build only what the job needs

Count the cost of running and maintaining each part. When a page has no comments to check, our tool can finish without opening a browser or posting a result.

**Program + review** · A test covers the empty case. Reviewers ask whether an existing part can do a proposed new job.

## 05 Write down what callers can rely on

Keep inputs, operations, guarantees and log formats beside the code. Our log contract allows a fraction of a millisecond for elapsed time. A negative duration is invalid.

**Program + review** · The writer rejects negative durations. Reviewers check that the written contract still describes the code.

## 06 Give every implementation the same test

Two log writers use different languages. We feed both the same valid records and compare the files byte for byte. We also give them malformed records.

**Program** · The shared cases check agreement and rejection before merge. This suite covers those two writers.

## 07 Connect parts at the edge

Separate components communicate through public interfaces. The drawing command connects the browser, file store and drawing rules. The rules don’t reach into either service.

**Program + review** · The drawing core’s test flags imports from other components. The broader ban on direct links between components is a written rule. Reviewers check connections elsewhere, including circular dependencies.

## 08 Give judgment to the reviewer

Reviewers decide whether a change meets a request. Software keeps track of which parts they’ve answered and asks for missing answers. It passes earlier decisions along for the next review.

**Program + review** · The workflow can spot a missing answer. Only a reader can tell whether the answer makes sense.

## 09 Fix the cause before adding a limit

Remove checks that no longer prevent a real harm. A crashed browser may recover in a fresh process. A misspelled option won’t. The drawing tool retries a crash once and reports bad input straight away.

**Program + review** · Tests cover a crash, a second crash and bad input. Reviewers ask who pays for a false alarm or a miss, what can be undone and why a cutoff is justified. The tests alone can’t justify the retry count.

## 10 Match the standard to the users

A personal tool can assume one trusted operator. Shared work must meet the project’s rules. Both keep secrets out of source code and honor promised outcomes.

**Program + review** · Our review workflow tells each reviewer which standard applies. A finding that the change misses the request carries more weight on shared work.

## 11 Look for what already exists

Try the real interface before building a substitute. To find out whether the exact files being merged passed testing, our build reads the existing service’s run history and saved results.

**Review** · Reviewers ask what was tried and why it fits. The build can verify a past run. It can’t certify that we considered the right alternatives.

## 12 Prove the result from outside

Test calculations directly. For effects, start where the caller starts and follow through to the result. One test moves a marked element in a new page version and checks that the drawing follows it.

**Program + review** · The command test checks the picture. A build check flags new imports of known mocking libraries in tests. Reviewers judge whether the test would catch the wrong result and survive a rewrite.

## 13 Separate promises from design choices

When goals conflict, settle the trade-off before changing what was promised. We can change how we deliver a promise. Changing the promise needs the owner’s agreement. One review can cover part of a larger request. It must still check that the change leaves the other promises intact.

**Program + review** · The review brief lists the original requirements and the author’s claim about which ones the change covers. Reviewers compare the two with the actual change.

## 14 Leave a record you can follow

Log meaningful steps under one reference so the same records can answer “What happened?” and “How often did this fail?” Our review log ties each step and its duration to the change. Keep secrets out.

**Program + review** · The writer requires a time in UTC, an action, a change reference, a duration and an outcome. Reviewers judge whether the records explain what the user saw.

## 15 Make proof fast

Catch mistakes early, run independent tests together and avoid repeating work. After a merge, the build can reuse a complete passing run for exactly the same files.

**Program** · Tests require a fresh run if the files differ or a required job is missing. A failed job also forces a fresh run.

## 16 Leave the next change easier

Keep the design small and finish the cleanup. When we retired a search check, we removed its command, sample queries and tests in the same change.

**Review** · Look for leftover callers, duplicate rules and names that need an explanation. A comment alone never blocks a change.

## Where to put a check

First try to make the mistake impossible. If a program has to refuse something, show the caller the working alternative. For example, when a test imports a mocking library, the build suggests testing the calculation directly or running the real command.

[Back to the principles ↑](#how-we-check-our-design-principles)
