# mac-tests climb notes

## 2 errors in the 22:23Z relock row (run 46525856654), found 22:35Z
The relock re-measured the kept step-4 tree and the job failed: ERRORS n=2 = 1 failed test + 1 for "job not green".
The failing test:

    FAIL: test_the_frontmost_app_never_changes_across_launch_and_background_tabs (test_no_focus_steal.NoFocusSteal)
    AssertionError: the journey (steps at launch done +46.2s, ... settled +48.7s) left the frontmost app away from the baseline
    Finder: front went from Finder to UserNotificationCenter 0.36s into the run and is still away

Cause: the test reads the machine's one frontmost app. Run next to other suites that start apps (test_launcher.py starts
fake .app bundles through the real open(1)), some other app took the front 0.36 s in. The launcher's hand-back then
returned the front to that app ("handed it back to the app that was front before"), not to Finder. The serial baseline never
overlapped them. Steps 2 and 4 passed it by luck (2 of 3 parallel runs).
Fix (step 6): the two tests that touch the one global front (test_launcher.py, test_no_focus_steal.py) run one after the
other in one command of the parallel step. No skip, no retry, assertion unchanged.
Errors baseline back to 0: the script resets `counts` to the counters of the next kept step (climb.py cmd_try, card["counts"] = counts),
so the first kept step with ERRORS n=0 puts the guard back to 0. No second relock needed.

## Spread
Same code (step-4 tree): 204 s (step 4 run 46522206549) and 234 s (relock run 46525856654, with a failed test) = 15%.
Card changed at 22:40Z: runs 1 -> 3 (median of 3 measured runs after one warm-up; min_gain stays 5%) so one noisy runner sample does not
keep or undo a step. A step now takes about 4 runner jobs (~35 min).
