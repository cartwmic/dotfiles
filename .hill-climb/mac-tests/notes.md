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

## Correction, 22:58Z: one test failed, not two
"errors n=2" is the counter's own sum: 1 failed test + 1 for "the job did not end green". Only one test failed in the 22:23Z run:
test_no_focus_steal.NoFocusSteal.test_the_frontmost_app_never_changes_across_launch_and_background_tabs (run 46525856654, line above).
Later runs showed a second test of the same class failing the same way:
test_no_focus_steal.NoFocusSteal.test_a_steal_at_launch_is_met_with_a_hand_back_attempt
  (run 46530994423: "'took the front at launch' not found in <agent-chrome.log>" - the sampler saw the front leave Finder, but Chrome never took it).
Both read the machine's one frontmost app, and both fail when something other than the agent Chrome takes the front.
Step 6 (launcher and focus test in turn) did not fix it: 1 of 4 runs failed (run 46530994423), and 1 of 3 in the relock below
(run 46531720453). Step 6 was kept with errors 2 because the guard compares with the baseline's 2; that step's row is not clean.

## Check now takes 3 runs at once (relock 22:58Z)
gh_score.py starts 3 workflow dispatches together, one branch each (mac-climb-run-0..2; the concurrency group is per ref), no warm-up run.
Output: median seconds, worst errors, fewest tests, and one RUN line per run with queue seconds (job start minus run creation).
GitHub ran the 3 macOS jobs side by side: queued 12 s, 16 s and 17 s. A check now takes about 3.5 min (was 8 to 35).
Spread on the step-6 tree: 166, 191, 193 s (16%). The score is the median (191); min-gain stays 5%.
If a run is cancelled or never gets a runner, it is dropped; fewer than 2 finished runs ends the check with exit 4.

## The focus flake: cause and fix (23:30Z)
Runs of the focus test next to the other suites: relock 1 red of 3, step 6 1 of 4, step 8 (focus first in a chain) 3 of 3, step 9/10 3 of 3.
Alone after the pool (step 7): 0 red of 3 (runs 46532343288, 46532343660, 46532343784).
Step 9 failure report (run 46534906009): "front went from Finder to Google Chrome 4.18 s into the run, for 4.54 s; front went from
Finder to UserNotificationCenter 9.48 s into the run and is still away". UserNotificationCenter was spawned by launchd "because ipc (mach)"
and macOS TCC (WindowServer checking access for it). The tccd lines in run 46535865974 show Calendar, Reminders, AddressBook, Microphone
and ListenEvent requests. The runner VM had been up 4 minutes. So a permission prompt on a freshly booted runner takes the front; the test
sees "front left Finder and did not come back". It is not the launcher and not a suite that starts a process in our tree.
Not found: which process asks for those permissions. Fix chosen: no skip, no retry, assertion unchanged; the test runs alone after the
pool (commit 476339c8, +about 43 s of wall). Then one relock (why above) so the errors baseline is measured on the green tree.
How the baseline gets back to 0: the relock re-measures with the focus test alone; its row must read errors 0; the next kept step
then writes counts from its own row.
Still owed: a faster way to keep the focus test off the shared front (a smaller test or a quieter moment) so the 43 s tail shrinks.

Relock 23:36Z on the green tree: 3 runs 205, 227, 238 s, errors 0 in all three, ran 786. Baseline: 227 s, errors 0.

## Step 12 kept (197 s, errors 0 in all 3 runs, 23:47Z)
focus test now runs inside the pool after SafetyTests (about 2 min in): 0 red in 3 runs. Runs: 127, 197, 218 s. The same image gave 252, 380 and 434 cpu-s for the same work: the runner hardware varies by 1.7x, so the median of 3 is the right score and a single run proves nothing.
Step 5 (adoption seed once) retried on the green baseline: 228 vs 227, no gain, undone.
Earlier cancelled try 5 (run 46526640612) was a runner that never came, not the idea.

## Diagnostic 16:20Z (run 46540780486, mac-diag branch, one runner, nothing else running)
Process start costs on macos-15: sh 8 ms, sed/awk/cp 3.5-4 ms, git 6 ms (Apple /usr/bin/git shim 28 ms), chezmoi 23-26 ms (46 ms with the repo as source), python3 26 ms, node 104 ms.
One work-mac-instances test: setUp 325 ms + script run 819 ms (DataTests) to 1196 ms (EnableTests); a run executes about 280-350 traced shell lines: 9 chezmoi (through the sh stub), 9 git, 8 sed, 7 tmpl, and about 100 forks in all.
So each of the ~160 script runs costs ~0.8 s of CPU by design; 160 x 0.8 = 128 cpu-s, a third of the 399 cpu-s. Step 13 (git stub runs real git, not Apple shim): 201 vs 197, no gain, undone. Step 5 (seed once): no gain.
Floor with these tests: 3 cores, 399 cpu-s => 133 s of pool + 10 s setup = about 143 s. A 60 s job needs about 120 cpu-s in all, a 3.3x cut that no single step gets: every suite is process-per-call by design.

## Top costs by CPU-s (00:35Z, mean of the 3 step-12 runs 46539025357/46539025925/46539026013; total 356 cpu-s, pool 117-203 s wall)
| cpu-s | wall s | command |
| 36 | 144 | work-mac-instances SafetyTests (+ focus test chained) |
| 28 | 87 | work-mac-instances DerivedFromTheLiveUnitTests |
| 28 | 60 | agent-events (287 chezmoi --source calls, 25-46 ms each) |
| 24 | 82 | t3-hub FizzyGrove..Default classes |
| 21 | 71 | work-mac-instances DataTests |
| 20 | 100 | agent-browser login_fill (35 node starts at 104 ms, real headless Chrome) |
| 19 | 64 | work-mac-instances EnableTests |
| 18 | 76 | instances |
| 17 | 64 | work-mac-instances PreflightTests |
| 15 | 42 | t3-hub WorkModeTest |
work-mac-instances is ~150 cpu-s of 356 (42%): ~160 runs of the script at ~0.8 s CPU each (diag 46540780486), setUp 0.33 s each.
Concurrency is done: 5, 8 and 12 at a time gave 251, 197, 246 (steps 14, 15).
Step 16 idea: the six pass-through fault stubs (awk cp git mv date id) cost one extra sh start (~8 ms) per call, ~23 calls per run; they now
go on PATH only for runs that set a STUB_ variable. Expect ~180 ms of 819 ms per run, ~30 cpu-s of 356, 197 -> about 180.
Holdout: the 00:24Z holdout dispatch (run 46544947559) lost its local watcher in the session restart; read its log by hand when it ends.

Relock 00:47Z: focus test alone after the pool (commit on climb branch); best 229 s, errors 0 in 3 of 3. The 197 of step 12 was a layout red in ~1 run of 3.

## 01:05Z: steps 16-20 and where the floor is
- 16 stubs (on step-12 layout): 192, undone (errors 2: focus flake again in the pool, run 46545608230).
- 17 focus alone + stubs (--fix): 231, undone (worse than the flaky 197).
- relock 00:47Z: focus test alone after the pool, 229 s, errors 0 3 of 3.
- 18 fault stubs only when a STUB_ var is set: KEPT 211 (205/211/267).
- 19 seed repo once per process: 207, undone (<5%).
- 20 slim chezmoi render source for agent-events (126 -> 90 ms per render, outputs byte-equal) + seed once: 215, undone; one run scored ran=0 (log not ready) -> check fixed (relock 5).
Run-to-run spread on the same tree is 160-270 s (hardware varies 1.7x in cpu-s for the same work). Cuts of 3-8% each cannot clear the 5% gain bar on a median of 3.
Floor: 356 cpu-s of test work on 3 cores = 119 s + ~10 s setup + ~40 s focus test alone = ~170 s with today's tests.
60 s needs about 150 cpu-s in all: a 2.4x cut. 42% of cpu is work-mac-instances (~160 end-to-end runs of a 531-line sh script, ~100 process
starts each, 9 chezmoi calls at ~40 ms with stub and hook). Reaching 60 s means re-designing that suite (fewer end-to-end runs, the rest as
unit checks of the script's functions) and batching chezmoi renders across agent-events/t3-hub. That is a test redesign, not a climb step.

Holdout on the step-12 tree (run 46544947559, read by hand after the watcher died): 54 mutants seen, 50 of 50 baseline kills still killed, lost none.

## 01:15Z PLATEAU (review logged)
Step 21 (slim render source + seed once) 229 vs 236: undone. Pool cpu-s for identical work varies 323-425 between runners, so even cpu-s is
not a steady per-step measure on GitHub's macOS runner. Host-verified cuts kept in try patches, not landed.
Honest floor now: ~170 s. Bar 60 s needs a test redesign of work-mac-instances; that is the next thing to try, one class at a time.

## 01:26Z calibration tried and dropped
Relock 6 added a fixed calibration step (300 process starts + Python loop) and scaled job time by it. It does not track the suite:
calib 1.58 / 4.48 / 3.73 s against raw 167 / 232 / 230 s (run 46552687917/891/8116), giving 420/203/243. Reverted to the plain
median-of-3 check (relock 7). Step 22 (split SafetyTests and Derived classes in halves) scored 235 vs 236 with runs 184/235/330.

## 01:37Z relock 7 (clean) and the next target
Relock 7 was racing the undo-calibration relock, so best (323) came from the calibrated check. One clean relock with the plain median-of-3 check:
216 / 231 / 245 s (runs 46554027628 / 46554027110 / 46554027044), errors 0, ran 786. Best = 231.
Step times in all three: setup ~6 s, pool 160-186 s, focus test alone 42-43 s ("Ran 3 tests in 42.2s"), post ~5 s.
The focus test is ~19% of the job and is almost all wait, not CPU: one GUI Chrome launch through `open` plus a 2 s settle. That is the one
cut big enough to clear the noise. Diag run 46554831470 (mac-diag branch) runs it 3 times in a row with the launcher timed, to see whether the
time is a cold Chrome start (then start a throwaway Chrome early, during the pool, so the test's launch is warm) or the launcher's own waits.
Diag 46554831470 (focus test alone, 3 times in a row, fresh runner): 46.3 s FAILED (1 failure, first run, ~1 min after job start),
48.9 s OK, 42.5 s OK; user 2.3 s + sys 4.3-5.4 s each: the test is wait, not CPU. The launcher (Chrome answers + hand-back) takes
7.4 / 10.1 s; Chrome's updater (GoogleUpdater) starts ~20 s into each run. So ~35 s of each run is after the launch, in drive/tests/teardown.
The focus test fails alone too when it runs in the first minute of a fresh runner: the flake is the runner's start-up, not the pool.
Diag 2 prints the test's own marks to find the 35 s.
Diag 2 (run on mac-diag, marks printed): launch end +7.0 / +5.1 s, then "launch done" mark +42.1 / +40.1 s. Between the two the test only
binds ThreadingHTTPServer and reads /json/list: HTTPServer.server_bind calls socket.getfqdn('127.0.0.1'), a reverse lookup that stalls
~35 s on the runner. The repo already avoids it in test_focus, test_launcher and test_browse_setup_helper (TCPServer, same comment).
Still on HTTPServer in the macOS job: test_no_focus_steal and test_login_fill (login_fill's 100 s wall in the top-10 table).
t3-hub test_seat_env_binary / test_bundled_skills_binary also use it but skip in CI (no claude binary), so they are left alone.
Step 23: both agent-browser tests on socketserver.ThreadingTCPServer. Expect 231 -> about 195.
The first focus run on a fresh runner failed alone in both diags (~1 min after job start): the flake is the runner's first minute.

## 02:00Z steps 23-25
- 23 KEPT 192 (176/192/205, was 231): getfqdn stall gone. Focus step 42 -> 8 s; login_fill 100 -> 81 s wall.
- Pool timeline of run 46555913950 (start/end per command): cpu 344 s in all, floor 115 s on 3 cores; pool ended at 155 s because
  instances (64 s) started at +89 s and homelab_chat_standing (15 cpu-s) at +140 s.
- 24 KEPT 181 (was 192): pool list re-sorted longest first by that run's walls.
- 25 (running): work-mac-instances seed once per process + agent-events slim render source; expect 181 -> ~168.
Where 60 s stands: setup ~6 s + focus 8 s + post ~5 s = ~19 s fixed, leaving ~41 s of pool = ~123 cpu-s on 3 cores; today 344 cpu-s.
- 25 undone 181 (171/181/190): work-mac-instances cpu did not move (~147 vs ~137 cpu-s), so setUp's git is not the cost; the script runs are.
- Host: chezmoi CPU per call, small source 36.6 ms plain / 29.9 GOMAXPROCS=1 / 26.8 GOGC=off / 25.0 both; repo as source 205 plain /
  109 GOMAXPROCS=1 / 125 GOGC=400 / 90 both (GOGC=400) / 86 both (off); max RSS 39-41 MB. Go's parallel GC and threads, not chezmoi's work.
- 26 (running): GOMAXPROCS=1 GOGC=400 on the pool step. Expect 181 -> ~155.
- 26 undone 172 vs 181 (146/172/195; 5.0% is just under the bar). Pool cpu 379/333/276 vs step 25's 379/351/336: a smaller cut on the
  3-core runner than on the host, inside the runner spread.
- 27 (running): 25 + 26 stacked. Expect 181 -> ~160.
- 27 KEPT 159 (152/159/188, was 181): pool cpu 305 (was ~344). Top now: t3-hub FizzyGrove.. 24, work-mac Safety 24, Derived 23,
  login_fill 21, Data 18, agent-events 18, instances 17.
- Holdout on the step-27 tree (run 46558920695): 54 mutants seen, 50 of 50 baseline kills still killed, lost 0. (climb.py exits 1 after
  it only because the holdout prints no SCORE line; the HOLDOUT line is the result.)
- Host profile of t3-hub classes (cpu-s): SeatFilesRefreshTest 24.2 (chezmoi through the helper's own calls; 4 real applies across 2
  profiles), WorkModeTest 16.6, LinuxSettingsTest 4.3, FizzyGroveTest 1.6. These are real-apply journeys; cutting them means fewer journeys.

## 02:45Z review: 159 s, floor ~121 s with today's tests
setup ~6 + pool ~138 + focus 8 + post ~5. Pool cpu 305 -> floor ~102 s on 3 cores. 60 s needs pool cpu ~120 (2.5x less). What is left is
CPU inside end-to-end journeys by design (work-mac-instances ~104 cpu-s, ~160 script runs; t3-hub real applies; agent-events renders;
login_fill real Chrome). 60 s needs fewer journeys (one per behaviour, the rest as unit checks of the script's functions): a test redesign.
- Diag (mac-diag, wrapper logs each chezmoi call): 1798 calls in the pool: 1314 execute-template, 132 apply, 111 source-path, 67 managed,
  45 cat. ~1030 are work-mac-instances (no --source, small seed), ~770 against full-repo copies. Roughly 100 of 305 cpu-s; the sh
  wrapper that adds --cache is ~14 cpu-s more (1798 x ~8 ms).
- 28 (running): MISE_TESTS_JOBS 8 -> 10. Pool 138 s against a 102 s cpu floor; Go now runs one thread per chezmoi, so 8 jobs no longer
  oversubscribe the 3 cores the way they did when 12 was tried (step 14).
- 28 KEPT 119 (115/119/153, was 159). 29 (running): 12 jobs.
- 29 undone 162 (162/162/245): 12 jobs is worse than 10. Relock 8 re-measures the 10-job tree to see whether 119 was a lucky draw.
- Relock 8 (10-job tree, kept step 28): 135/157/159 -> best 157. The 119 of step 28 was a lucky draw of fast runners: the same tree
  measures 115-159 s. 10 jobs vs 8 is not shown to matter. Honest standing: ~157 s median, start 518, bar 60.

## 03:35Z coordinator: redesign approved; score is pool CPU-s
Check scores the median of the pool's per-command cpu sums (3 runs at once); target 120 cpu-s. Relock 9 sets the baseline.
Order: work-mac-instances, agent-events, t3-hub applies. Mutants per family: work-mac m12-m17 (6), agent-events m26-m30 (5), t3-hub m35-m42 (8).
Each step keeps test ids and the test count; the holdout runs on each step's tree; a lost kill undoes the step.
- Relock 9 (CPU-s score): cpu 217/338/338 with walls 116/176/176 -> best 338 cpu-s. CPU is not steadier than wall: the runners come in
  (at least) two speeds, and the same work costs 217 or 338 cpu-s. Only cuts of ~30%+ will show; each step also logs its chezmoi-call
  and script-run counts, which are deterministic.
- Family share of the untouched suites' cpu, relock 9 (217/338/338 cpu runs): work-mac 1.10/1.08/1.18, agent-events 0.17/0.16/0.17,
  t3-hub 0.75/0.75/0.75. Steady across runner speeds: this ratio is each redesign step's evidence. agent-events is now only 12-18 cpu-s,
  so the order is work-mac, t3-hub, agent-events.
- Cost diag (DataTests, EnableTests, alone): as-is 11.2/10.9 cpu-s; no hook in config 12.2/9.9; chezmoi stub as symlink 11.9/15.5. The
  stub and the hook are not the cost; the script runs are (~0.7 cpu-s each).

- 03:13Z step 30 (work-mac redesign) launched: try30, holdout30, mutate.py on the step tree (mac-diag2) vs baseline (mac-diag). 5 script runs cut of about 150 (3 layouts, flow, merge to direct yaml_edit checks; 2 shared runs); 786 ids kept.
- 03:20Z step 30 undone by the climb: 342 cpu-s (300/342/398) vs best 338; 786 ran, 0 errors. work-mac/other cpu ratio 1.11/1.08/1.03 (median 1.08) vs untouched 1.10/1.08/1.18: about 2%, inside noise, as expected for 5 of ~150 script runs. Mutant evidence pending (holdout30, mutate-s30). Finding: most work-mac cases are distinct main-flow scenarios; only yaml_edit's layouts sit in a named function, so the direct-check lever is about 3% of the family without changing the product script.
- Ceiling (step 30 shares, cpu-s): work-mac 109-140, t3-hub 76-101, agent-events 17-21, other 98-136. Even with agent-events at 0, t3-hub halved and work-mac -2%, the pool stays about 260-300 cpu-s. Family-by-family redesign cannot reach 120 cpu-s, nor 60 s of wall. Next lever: measure what one chezmoi call costs per suite (a shim on PATH) and what 'other' is made of, then slim the sources and memoise identical test-side renders. Order: t3-hub before agent-events (biggest CPU first; t3-hub is about 4x agent-events).
- 03:22Z diag mac-diag3 launched: a timing shim on chezmoi logs suite, args and user+sys per call; aggregated per suite, per subcommand and per source.
- 03:27Z diag (chezmoi shim) result: chezmoi is 97 of 279 pool cpu-s (1,798 calls, 54 ms/call; execute-template 1,314 calls 60 cpu-s, apply 132 calls 21 cpu-s; t3-hub's 20 real applies 10.5 cpu-s at 526 ms). In the work-mac suites chezmoi is ~39 of ~105 cpu-s; the other ~66 is outside chezmoi. Even zero chezmoi leaves the pool at ~180. Next diag: a timing shim on common tools (git, sh, awk, plutil and more) for the work-mac and t3-hub commands.
- 03:32Z diag (tool shim, work-mac and t3-hub only): 6,950 tool calls. t3-hub WorkModeTest is 133 sh runs at 220 ms each (29 cpu-s inclusive; 1,227 jq calls inside). t3-hub's suite 2 is 29 sh runs at 454 ms (13 cpu-s) plus 956 basename and 688 ln calls (the skill link script). Work-mac's script runs with SYSTEM_PATH, so the shim does not see its tools; git is only ~1 cpu-s per work-mac suite. Next diag: python self vs children rusage per suite.
- 03:37Z diag (rusage, python self vs the processes it starts): work-mac suites self 15.6, children 101.7 cpu-s; t3-hub suite 2 self 1.6, children 35.7; WorkModeTest self 1.1, children 30.0; agent-events self 1.4, children 16.3. Python is not the cost; the processes are. In work-mac, chezmoi is ~39 of the ~102; the other ~60 is the product script's own forks (sh and coreutils on SYSTEM_PATH, ~0.4 cpu-s a run at ~3 ms a fork on macOS) and git. The stubs are already plain sh.
- Where that leaves the bar: the pool's cpu is ~70% product-script and chezmoi process starts over ~150 work-mac runs, ~165 t3-hub script runs and ~1,800 chezmoi calls, nearly all distinct end-to-end scenarios. Keeping one end-to-end run per behaviour (the coordinator's rule) holds the pool near 250-300 cpu-s. 120 cpu-s (60 s of wall) needs either a cheaper product script (fewer forks per run in work-mac-instances.sh and modify_settings.json.tmpl's work mode: a product change, outside this climb) or fewer behaviours run end to end (needs the owner). Neither is mine to choose.
- 03:45Z agent-events and t3-hub looked at for a test-side lever: none worth a step. agent-events' 278 renders are mostly test_a_bad_value_fails_every_render (38 bad values x 3 files = 114 renders, 4.4 cpu-s, 1.5% of the pool); each file must fail alone, and one chezmoi call stops at the first failing template, so they cannot be grouped without weakening what it shows. Duplicate renders are ~10 (0.4 cpu-s). t3-hub's cost is the work-mode modify script (133 runs, 9 jq each) and 20 real applies at 526 ms plus the skill-link script (956 basename, 688 ln): all product code, each run a distinct behaviour. The family redesign is done: step 30 (work-mac) was its only real lever and scored inside noise.
- mutate.py baseline (run 46565534819, step 28 tree): 70 mutations, 70 caught (logs/mutate-base.log).
- mutate.py on step 30's tree (mac-diag2): 70 mutations, 70 caught, identical per mutation to the baseline. Step 30 lost no kill; it was undone for noise, not for evidence. Patch kept at scratch step30.patch.
- holdout on step 30's tree (run 46566907480): killed 50 of baseline 50, lost 0, 54 seen. With mutate.py's 70/70, step 30 is clean on evidence; it is undone only because 5 runs of ~150 is inside the noise.
- 04:1xZ owner (via coordinator, 04:08Z): the climb may make work-mac-instances.sh and the work mode of modify_settings.json.tmpl cheaper if a golden test shows identical outputs and commands and no mutant kill is lost. Golden guard built first: tests/support/golden_effects.py records every run of either script under GOLDEN_EFFECTS_DIR (argv, stdin, rc, stdout, stderr, git argv via a logging shim, every file under the run's scratch root incl. the stub logs of chezmoi and launchctl; paths, times and commit ids normalised); scripts/golden-effects.py merge/check. Capture launched on mac-diag4 (two passes, to show it is deterministic). Reading: git and chezmoi argv lists are effects and stay fixed; only internal jq and coreutils calls may merge.
- 04:3xZ product cuts drafted (not yet scored), all anchors of mutate.py's 70 mutations unchanged and the 14 work-mac and t3 holdout patches still apply:
  work mode of modify_settings.json.tmpl: the four shape guards in one jq (-3 jq), the duplicate-key guard counts events inside jq (-2 wc, no temp files), the merge's two lines split in the shell (-2 sed), keys and values read with one jq (-1 jq). About 8 fewer process starts a run, ~133 runs.
  work-mac-instances.sh: tmpl's sed | tail as one sed, plist_path/plist_wd/SRCDIR sed | head as one sed each, EDIT_STATUS read with the read builtin (no cat), write_config's grep | sed as one sed. About 8-10 fewer a run, ~150 runs. git and chezmoi calls unchanged (they are the commands the golden locks).
  Expected: ~8 cpu-s, about 3% of the pool; with step 30 about 5%.
- capture rounds 1-3 (mac-diag4, two passes each) found what was not yet normalised: short commit ids that are all digits, the diff -u header times, chezmoi's state db (now path and mode only), the reconcile's unit-sha (sha256 of a file holding the scratch path). Files over 256 bytes are kept as the sha256 of their normalised text (48 MB -> ~4 MB). Round 4 running.
- 04:30Z golden locked: capture round 4, two passes byte-identical, 258 runs (125 work-mac, 133 work mode). Committed as 9d5d1183 (guard only; scripts unchanged); the golden is copied into the check and gh_score refuses a tree whose tests/golden-effects differs, and counts a missing 'GOLDEN ok' as an error. Relock 10 running. Step 31 (product cuts + step30.patch) evidence started on its tree: holdout (run 46576289388) and mutate.py (run 46576317731).
- 04:4xZ relock 10 (guard in): best 335 cpu-s (211/338/367); GOLDEN ok, 258 records, in all three runs of the full job. Step 31 try launched on the same tree as its holdout and mutate runs.
- step 31 (product cuts + step30) undone: 377 vs 335, errors=2, GOLDEN DIFF in all 3 runs, 9 of 258 records. All 9 come from step30's test reshaping: 8 records missing (shared runs in ApplyAndCompare/Preflight, DataTests layouts now direct yaml_edit), and one DataTests run fed a different chezmoi.yaml. None shows a product-cut byte change. Step30 cannot pass a per-test golden as written: it removes and re-attributes script runs, and the golden is locked, so step30 is dropped from the product-cut stack (its own evidence was 70/70 and 50/50 at step 30, but it scored as noise). Holdout31 and mutate-s31 cancelled (stack dropped).
- step 32: product cuts alone on 9d5d1183. try, holdout (run 46578534000) and mutate.py (run 46578566209) on the same tree, started.
- step 32 undone 329 vs 335 (294/329/345), errors=0: GOLDEN ok in all 3 runs, so the product cuts are byte-identical on all 258 records. The win is real but small (the ~8 cpu-s / 3% estimate) and inside the 5% keep bar on a 15-25% spread, so the climb does not keep it. Holdout 46578534000 and mutate.py 46578566209 still running on the same tree, for the record.
- 05:2xZ coordinator: keep step 32's cuts in the tree and stack; score paired; then class-level cuts, largest CPU-s first.
  Paired plan: Linux pairs inside one kgate pod. Here the 3 runs are 3 different hosted VMs, and the VM-to-VM spread is the noise, so climb.py's --paired (old and new trees as separate checks, i.e. separate VMs) would not cancel it. The check instead runs base,step,step,base pools in ONE job on ONE VM (the snapshot carries the base commit as its parent; the job reruns the pool from a worktree of it), score = best x median(step)/median(base), median over the 3 VMs. Relock with that reason, then 1-2 no-change tries to measure the drift, and set min-gain just above it.
  Next step idea (step 33, stacked on the step-32 cuts): largest files first. Diag4 per-suite CPU: t3-hub chezmoi classes 36, WorkModeTest 32, work-mac SafetyTests 25, DerivedFromTheLiveUnitTests 23 (116 of ~330). Step 33 targets WorkModeTest: each of its ~133 runs renders modify_settings.json.tmpl with its own chezmoi execute-template before the sh -c run; render once per distinct data set (cache by template+data hash in the class), so the sh -c work-mode runs, and the golden records, stay the same and only chezmoi render calls go. Then the same render cache for the t3-hub chezmoi classes, then SafetyTests/DerivedFromTheLive (work-mac seed and git setup per test -> per class template copy).
  Correction (checked the code): WorkModeTest already renders once per class (setUpClass execute-template). Its 32 cpu-s is the ~133 sh -c runs and their jq/coreutils calls, which step 32 already cuts. So step 33 targets the next file instead: the t3-hub chezmoi classes (36 cpu-s: FizzyGrove/CodexBlock/ApplyPath/SeatFilesRefresh/SkillRequires/ProfileGate/SeatFilesFirstApply/Default), share one chezmoi init/apply per distinct source+data across tests in a class where the tests only read the result. Read the code before building.
- 05:3xZ step 32 holdout 46578534000: killed 50 of 50, lost 0, 54 seen. Paired check written (gh_score add_pairs/pair_step; YAML checked locally); relock 11 running with the step-32 cuts set aside (relock takes check changes only; product-cuts.patch is reapplied for step 33). Durations diag (run 46581647833, unittest --durations 40 on every pool line) running to rank the tests inside the top files before choosing step 33's cut.
- 05:4xZ where the cpu is (durations diag 46581647833 + chezmoi diag): chezmoi execute-template is ~1,314 of 1,798 calls, ~60 of its 97 cpu-s. ~723 have no --source: work-mac-instances.sh reads each data key with its own `chezmoi execute-template "@@key@@"` (line 108), ~5 per run. That is ~30 cpu-s that the golden locks (chezmoi calls are effects, per the owner's rule). The rest are spread over tests at ~45 ms each, each a different data set or an expected failure (agent-events BAD values), so batching them into one render changes failure semantics. Slim source for t3-hub: dead end (a chezmoi call costs ~50 ms on full or slim source on the host, and slim changes `managed`: docs/ is a target). The slowest tests (SeatFilesRefresh 48/38 s, SeatFilesFirstApply 19 s) are a few full applies of every seat template, each asserting a behaviour.
  So the reachable test-side cuts are a few % each. 120 needs either fewer end-to-end runs (a coverage call) or merging the work-mac script's per-key chezmoi reads into one (the golden locks chezmoi argv today; the owner's rule names chezmoi as an effect). Both are not mine to decide; noted here for the coordinator.
  Next try (step 33), as ordered: the step-32 cuts reapplied under paired scoring (the relock's own 3 ratios are base-vs-base, so they are the drift measure). Set min-gain just above the drift, then stack the next cut.
- step 32 mutate.py (run 46578566209): 70 of 70 caught, the same list as the baseline. Step 32's cuts now have all three: golden ok (3 runs), holdout 50/50, mutate 70/70.
- relock 11 (paired check) best 340. Base-vs-base ratios 1.0000/1.0152/1.0381 (median 1.015): that is the drift with no code change. Per VM pools b1/s1/s2/b2: 317/318/309/287, 365/364/327/326, 340/328/340/318; later pools run cheaper, so B,S,S,B balances it. Wall 577-653 s per check run (4 pools). min-gain 5% -> 2% (card.json), just above the 1.5% median drift.
- step 33 try: the step-32 cuts (golden ok, holdout 50/50, mutate 70/70) under paired scoring.
- 05:5xZ the BSSB check is biased (review): by position, pools average ~341, 337, 325, 310 (cheaper later, not linearly), so B,S,S,B reads an unchanged tree +1.5% (all 3 relock ratios >= 1). With the 2% min-gain, a step must read < 0.98, so a real 3% cut reads ~0.985 and is undone. If step 33 comes back undone at 0.98-1.0, that is the check's bias, not noise. Relock 12 (after step 33): 4 VMs, 2 BSSB + 2 SBBS (order by run index), which cancels the curve (on relock 11's own pools SBBS gives 0.963/1.000/0.985). Each pair pool now also prints its Ran total and failures; the check errors when step 2 ran != the main pool or a base pool differs or fails, so a pool that dies early cannot read as cheap. Then re-measure base vs base and set min-gain just above the spread. Built; parked at scratch gh_score.counterbalanced.py so the running try's lock holds.
- 06:0xZ PR prep (branch mac-tests-speedup in worktree dotfiles-mac-pr, from origin/main, which moved 18 commits): net diff of steps 2-28 applied 3-way. Main added a "chezmoi refuses every connection" step and moved tests onto source_tree's offline copy, so the climb's download-cache step is dropped (kept main's offline step). Merged agent-events Chezmoi.run(source=None -> source_tree.source()). New scripts/mise-tests-cover.py as a step before the pool: loads every test id of the pooled suites and fails on one no pool command selects or two do (786 ids, each once; dropping the WorkModeTest line fails it, rc 1). Guard patch applied; golden recapture on the PR tree (main's tests changed) running on mac-diag4 run 46583866178.
- step 33 kept 340 -> 313 (b76c9b5c): ratios 0.8465/0.9217/0.9830, golden ok, errors 0. The cut is ~3% by its own count; the 8% median is mostly within-VM pool spread (b1 vs b2 differ by up to 10%), so read 313 as "a real cut of a few %", not 8%. Relock 12 next: counterbalanced 2 BSSB + 2 SBBS and pair-pool validation, then base-vs-base to size the spread.
- 06:2xZ next-cut census. Work mode after step 33: ~20 processes per happy-path run (cat, jq -c ., 3x grep|wc for U+FFFD counts, 2 stream-count jq, shape jq, merge jq, kv jq, post-condition jq, 2x jq -S, jq ., tail|wc, date, mkdir). Merges that are equivalent on every input, not just the golden's: kv folded into the merge jq, tail|wc -> one tail, mkdir only when the dir is missing; ~3 processes a run, ~1.5%. Merging the two stream-count jq or the jq -S compare is NOT exactly equivalent (stream vs normal parser depth limits; jq -S keeps number literals while == compares values), so not done. work-mac-instances.sh: 65 chezmoi and 34 git mentions vs a few coreutils; its children cpu is chezmoi+git, which the golden locks. So the approved product cuts are nearly spent at ~4-5% total. Bigger moves need the coordinator's call (see 05:4xZ).
- relock 12 (counterbalanced, 4 VMs, pair pools validated): base-vs-base ratios 0.8752/0.9512/0.9749/1.0200, median 0.963, best 313 -> 301 with no code change. Pools: b1/s1/s2/b2 = 300/310/302/300, 309/244/324/340, 335/317/342/341, 322/300/324/334. Two pools of the same tree on one VM differ by up to 25% (244 vs 324), so the median of 4 moves about +-4% with no change (relock 11 +1.5%, relock 12 -3.7%). Pairing took the spread from ~20% to ~5%, not to 2%. min-gain 2% -> 5% (card.json), just above the measured drift. A cut under ~5% needs either more pools (cost: each pool ~2.5 min wall, the check is already ~10 min) or must be stacked with others before it can be seen.
WHOLE 05:58Z head=b76c9b5c wall=140 cpu=261 tests=786 run=46586405946
- 07:1xZ step 34 sent (census merges: kv into the merge jq, one tail, mkdir only when missing). Work mode happy path now 18 processes:
  mktemp, cat, iconv, jq -c ., 3x (grep|wc) = 6, 2 stream-count jq, shape jq, merge jq, cat+post-condition jq, 2x jq -S, jq ., date, tail, rm.
- Floor per process class (coordinator 06:55Z), today's design, no check dropped. Estimates from the diag4 census and WHOLE cpu 261:
  | class | now | floor | why that floor |
  | chezmoi, work-mac script's per-key reads | ~723 calls, ~39 cpu-s | same | the golden locks every chezmoi argv (owner rule 04:08Z) |
  | chezmoi, test side (t3-hub classes, renders) | ~1,075 calls, ~58 cpu-s | ~45 | renders are already once per class; what is left are real applies the tests assert on |
  | git, work-mac script | ~34 call sites per run | same | effects, golden-locked |
  | work-mode jq | 9 per run x ~133 runs | 4 | UTF-8 rewrite, guards, merge, post-condition; folding the stream counts or the jq -S compare is not equivalent on every input (06:2xZ) |
  | work-mode grep/wc | 6 per run | 1 | one awk can count both U+FFFD forms in both files |
  | work-mode coreutils | 7 per run | 5 | mktemp, cat, iconv, date, rm have no builtin |
  | python test runners, setup, focus test alone | ~6+8 s wall | same | |
  Sum: about 261 -> 235 cpu-s at the floor. 120 is below it.
- Design changes that would lower the floor (each needs the owner or coordinator, not the climb):
  1. work-mac-instances.sh reads its data once (one `chezmoi data --format json`, then the shell or one jq picks the keys) instead of one
     chezmoi execute-template per key. Changes the commands it runs, so the golden must be re-taken with owner approval. ~39 cpu-s.
  2. Fewer end-to-end runs: SafetyTests and DerivedFromTheLiveUnitTests (~48 cpu-s) run the whole script per test. Keep a few journeys
     end to end and test the rest against the script's functions. A coverage call; mutants must stay killed. ~30 cpu-s.
  3. Work mode as one jq program (guards, merge, post-condition in one run, the reasons kept in order), with the golden proving the
     output and log bytes identical. ~15 cpu-s.
  1+2+3 reach roughly 150 cpu-s; 120 also needs the t3-hub applies shared across classes (one apply, many readers).
- step 34 undone: 289 vs best 301 (-4%, under min-gain 5%). Stacked as step 35 with one awk for the U+FFFD guard (3 grep|wc -> 1 awk).
  Host note: the shell tool here turns a typed backslash-u-fffd into the raw character, and host grep is ugrep (reads \u escapes):
  compare counts with /usr/bin/grep and build the backslash with printf '\134' (/tmp/fffd-compare.sh). Counts equal on 6 inputs.
- 07:3xZ step 35 undone at 307, but void: WorkModeTest.test_the_corpus_would_catch_a_broken_post_condition failed on every VM. Its
  wrong-merge mutant finds the merge's emit line by text, and step 34 changed that line, so the mutant was not planted. Step 34's 289
  is void for the same reason. Fix: the anchor names the new line (same mutant, same assertions); the test passes on the host. Retried as 35b.
  Lesson: before a try, grep tests for text the edit changes (the mutants plant by string replace).
- 08:0xZ step 35b (census merges + one awk, valid run: 786 ran, 0 errors, golden ok) undone at 317: paired ratios 0.89 1.04 1.07 1.09,
  median 1.05. Runner queue was 470-900 s (PR CI ran at the same time), and the step pools ran slower on 3 of 4 VMs. Read: the 7
  processes a run saved (~133 runs, well under 1 cpu-s each) are below what paired scoring can see. Work-mode process cuts are done:
  the rest of that class is under the noise. Not retried.
  Next step idea (test side, no product change): the t3-hub chezmoi classes (36 cpu-s) each run their own chezmoi init/apply into a
  fresh home. Where tests only read the applied tree, apply once per class in setUpClass and share it read-only; tests that mutate keep
  their own. Read the classes first and list which tests mutate.
- 08:1xZ read the t3-hub chezmoi classes (SeatFilesFirstApply, SeatFilesRefresh, ...): each is 1-3 tests, and each test is its own
  journey that writes into its own home (apply, stage a skill, link, refresh, apply again, per profile). No test only reads a shared
  apply, so "apply once per class" saves nothing without merging journeys, which drops what each one checks. Idea dropped.
  Where the climb stands: the approved product cuts and the test-side sharing are spent (steps 32-35b). The best stays 301 (paired).
  What is left needs one of the design changes above (one data read in work-mac, fewer end-to-end runs, work mode as one jq),
  each a coordinator or owner call. Until one is approved, more tries here measure noise.
- 08:2xZ coordinator 08:06Z: one-jq work mode and one data read approved under the owner's 04:08Z "identical output"; fewer end-to-end
  runs only under the 03:44Z mutant rule (kill table in the commit).
  One data read in work-mac does NOT fit that bar, so it is not started. The work-mac tests put a chezmoi wrapper first on PATH that
  appends every call's argv to chezmoi_calls, and the golden records that file; the fault stubs also match single keys in the argv
  (STUB_CHEZMOI_LIE_EXTRA on '"extraPath"', STUB_CHEZMOI_LIE_REPO on '"repo"', STUB_LIE_TOUCH edits the config between reads). One
  read changes the chezmoi argv and their count, which the owner's 04:08Z rule fixes ("git and chezmoi calls are effects and stay
  fixed"), and it removes the per-key reads those fault tests exercise. It needs the owner to reopen that door, not the climb.
  So the biggest approved move is fewer end-to-end runs (~30 cpu-s est.). Started: kill table run 46604121117 (diag 9fd7764c,
  tests/work-mac-instances/killmatrix.py): every work-mac test under each of mutate.py's 70 mutants, plus each test's cpu unmutated.
  Selection uses mutate.py only; the holdout (50 killed) stays a blind check at try time.
- Noise: paired pools share one VM, but in step 35b the step pools ran slower on 3 of 4 VMs (s2 up to +25% over its neighbours) while
  the runner queue was 470-900 s because PR CI ran at the same time. Pairs in one VM still drift over a 10-minute job. Fixes, cheapest
  first: (1) before a try, refuse to dispatch while a ci.yml run that is not mac-climb-* is queued or running on macOS (a check in
  gh_score's dispatch, a relock); (2) interleave finer inside one VM: run the base and step pools in alternating halves (B S S B B S S B)
  so slow drift cancels; (3) score by the per-command cpu of the same command id in base and step pools (paired per command, median of
  ratios) rather than pool totals, which a few slow commands dominate. (1) is a scheduling rule; (2) and (3) need a relock with reason.
- 08:5xZ MEASURED (PR head run 46600488847, pool cpu 303 s over 41 commands): work-mac-instances classes 113 cpu-s (Safety 24,
  Derived 22, Data 17, Enable 16, Preflight 14, DryRun+Usage 10, ApplyAndCompare 10) = 37% of the pool; t3-hub WorkModeTest 13 cpu-s
  (4.3%), and that includes its python and chezmoi render. So "work mode as one jq" has a ceiling of about 13 cpu-s even if every
  jq went, and realistically a third of it (~4 cpu-s, ~1.4%), under the 5% min-gain and under the noise: not worth a step now.
  The approved move with room is in work-mac (37%): fewer end-to-end runs under the mutant rule (kill table run 46604121117 in flight).
  One data read stays blocked: the golden records the chezmoi argv (chezmoi_calls), so it cannot be byte-identical (see 08:2xZ).
  Relock 13 started (wait for a quiet runner before scoring); it will also wait for the kill table run to end.
- 09:1xZ relock 13 redone (coordinator 09:08Z): no queue wait (the first relock 13 waited 30 min and was stopped; its 4 runs cancelled,
  not read). Pairs were already inside one VM job; the run ratio is now per command (r_c = (s1+s2)/(b1+b2), base-cpu-weighted
  geometric mean over the 41 pool commands; pairsum.py). Offline: all 41 commands parse in all four pools.
  MEASURED reminder for the step choice: work-mac classes 113 of 303 pool cpu-s (37%); WorkModeTest 13 (4.3%).
  The step after the relock: fewer end-to-end work-mac runs from the kill table (run 46604121117, still running).
  On the coordinator's 09:08Z "run the approved jq/data-read change as a step": one jq is capped at ~13 cpu-s (4%) and one data read
  cannot be byte-identical (the golden records chezmoi argv). I will try one jq as a step only if the work-mac cut is not ready when
  the relock ends.

09:3xZ MEASURED (kill table, run 46604121117, 70 mutants, 0 errors): work-mac suite 95 tests = 106.7 child cpu-s. Keep every ApplyAndCompare and Usage test (journeys) and every sole killer, then cover the other mutants greedily: 54 kept, 41 removable = 51.1 cpu-s (48% of the suite; 51.1/303 = 17% of the pool). Next step is that cut, not one jq: 08:06Z said start with the biggest; one jq is at most 13 cpu-s (4.3%, WorkModeTest total); one data read can't be byte-identical because the golden records every chezmoi argv. jq comes after. Relock 13 (per-command ratios, no queue wait, verified removal credit) started 09:3xZ.

09:4xZ step 36 built (not yet tried; relock 13 runs first). Kill table made on mac-diag4 9fd7764c, where work-mac-instances.sh, the test file and mutate.py are the same git blobs as climb head b76c9b5c (bf708718, d99172d3, b18d5eed), so it holds for this tree. Kept as journeys, beyond the class rule: Enable...adopts_the_running_service..., DryRun...with_everything_to_do... Result: 95 -> 56 tests, 39 removed, 48.0 child cpu-s of 106.7 (16% of 303 pool cpu-s); every class keeps tests (Safety 16/22, Derived 9/17, Data 5/12, Preflight 4/13, Enable 6/11, DryRun 3/7, ApplyAndCompare 9/9, Usage 4/4). Golden work-mac records 125 -> 72 (only the removed ids' records). Coverage guard is pool cover only (the card has no line-coverage measure). Check changes folded into relock 13 (restarted twice before any number was read): kill table locked in check/, tree copy must match; golden lock lets a step drop exactly the records of ids in removed.tsv. Tested on host: 39 verified removals credit 39; a sole killer removed -> error; edited table -> error; tampered golden -> refused; pruned golden without the list -> refused. Holdout of the reduced suite running on branch mac-step36-holdout (run 46616471042).

09:48Z STATUS: relock 13 is running, not gated: it already scores base and step inside each VM job (no quiet wait; the gate is gone from the check). This attempt started 09:26Z (the two before it were stopped at 09:1xZ and 09:2xZ to fold in the kill-table and golden locks, no numbers read). Runs 1 and 2 finished at 09:41Z and 09:46Z; runs 0 and 3 are in progress. Relock number expected about 10:00Z, then step 36 is tried at once: its number lands about 10:30Z. Step 36 holdout (run 46616471042) is still queued for a macOS runner.

10:0xZ relock 13 attempt 3 failed at 09:57Z on my parser, not the queue: pool log files keep the raw "::group::" prefix, so no command matched in all 4 pools (ratio None). Also 2 of 4 jobs were cancelled after the 15 min runner wait (queued 822 and 1214 s). Fixed pairsum.py to strip ::group::, raised the runner wait to 40 min (pairing makes queue time harmless). Replay of the fixed parser on run 46616430514's log: 41 of 41 commands paired; base vs identical base ratio 1.065 (pool totals b1 346, s1 346, s2 364, b2 319 cpu-s: (346+364)/(346+319) = 1.068). The other finished run's totals give 658/704 = 0.935. So the noise inside one VM job is about +-6%, at the 5% min gain; step 36's expected 16% is clear of it. Relock restarted 10:0xZ; number about 10:30Z, step 36's about 11:00Z.

10:1xZ step 36 holdout (run 46616471042): killed 40 of 50. 8 of the 10 "lost" are t3-hub mutants (m35-m42) that never ran: that holdout job was cancelled (seen=46 of 54), not a loss. 2 are real work-mac losses the 70-mutant kill table did not cover: m12 (an untracked file stops the script) and m15 (COORDINATOR_DIR overrides --coordinator). The holdout drove this choice: added back PreflightTests.test_untracked_files_alone_do_not_stop_it and ...test_the_environment_and_the_argument_choose_the_checkout_argument_first, the tests named for exactly those behaviours. Step 36 now: 95 -> 58 tests, 37 removed, 45.2 child cpu-s (15% of 303); golden 125 -> 75. Holdout rerun started.
Lesson: the kill table's mutants miss behaviours the holdout covers, so a mutant-rule cut needs the holdout before the try, every time.

10:2xZ relock 13 done: new best 290 under per-command paired scoring. Step 36 try started 10:2xZ (58 tests, 37 removed); its number about 10:55Z. Step 36 holdout rerun is run 46624495341 (queued; my local watcher crashed after dispatch, so I read the run directly). The step is kept only if that holdout also has every baseline mutant killed.

10:35Z step 36 holdout rerun (run 46624495341, the 58-test tree): killed 50 of baseline 50, lost 0, all 54 mutants seen, all 5 holdout jobs green. Step 36 try is running; its number about 11:00Z.

10:44Z STEP KEPT (climb numbers it step 37; it is the step 36 cut): score 290 -> 250 (-13.8%), head fa5adfe8. Expected -15% (45.2 of 303 cpu-s); measured 40 of 290. Holdout 50/50 (run 46624495341). 37 tests removed, each listed in removed.tsv and credited by the locked kill table. WHOLE line follows when whole.py finishes. Next: one jq in work mode (at most 13 cpu-s, about 5% of 250), then the next mutant-rule cut (Safety 16/22 and Derived 9/17 are the biggest kept groups).
WHOLE 10:47Z head=fa5adfe8 wall=149 cpu=271 tests=749 run=46629609327

10:5xZ WHOLE went up (149 s/271 cpu vs 140/261). Only one commit lies between b76c9b5c and fa5adfe8, the step 37 test cut (steps 34 and 35 were undone), so nothing else could cost more. Same-VM evidence from the step 37 try (each job ran base b76c9b5c and step fa5adfe8 pools, cpu-s):
  run 46624854239: base 317+310=627, step 275+279=554, ratio 0.88
  run 46624853217: base 325+321=646, step 258+265=523, ratio 0.81
  run 46624852813: base 321+303=624, step 277+304=581, ratio 0.93
  run 46624853968: base 316+311=627, step 316+302=618, ratio 0.99
The step is cheaper inside every one of the 4 jobs. Across jobs the same step tree's main pool ranged 258-316 cpu-s (22%), so 261 vs 271 in two single runs on different VMs is inside VM noise. Three more WHOLE runs started at the same moment on separate branches (2 at fa5adfe8, 1 at b76c9b5c); numbers about 11:20Z.
WHOLE 10:53Z head=fa5adfe8 wall=128 cpu=229 tests=749 run=46630594302
WHOLE 10:53Z head=fa5adfe8 wall=159 cpu=290 tests=749 run=46630592554
WHOLE 10:52Z head=b76c9b5c wall=109 cpu=205 tests=786 run=46630593516
11:0xZ VERDICT: the head is not slower; WHOLE single runs are VM noise. The four WHOLE numbers asked for (all plain runs, one per VM):
  fa5adfe8: 149 s/271 cpu (10:47Z), 128/229, 159/290;  b76c9b5c: 109 s/205 cpu (started with the two above).
  The same tree fa5adfe8 gave 128 and 159 s in runs started at the same moment (24% apart), so one run per tree cannot rank them.
Same-VM wall (pool step durations from the GitHub job steps API, step 37 try; base = b76c9b5c pools, step = fa5adfe8 pools, in the same job):
  run 46624854239: base 146+135=281 s, step 123+134=257 s, 0.91
  run 46624853217: base 152+141=293 s, step 119+114=233 s, 0.80
  run 46624852813: base 145+128=273 s, step 122+145=267 s, 0.98
  run 46624853968: base 154+136=290 s, step 150+132=282 s, 0.97
  total: base 1137 s, step 1039 s, 0.914 (-8.6% pool wall). Faster in all 4 jobs, as is its cpu (0.81-0.99).
No step needs bisecting: there is one commit between the two heads. Lesson: WHOLE as one plain run carries +-15% VM noise; quote it as a median of runs started together, and compare trees only inside one job.

11:24Z step 38 (work mode: 3 of 10 jq folded into the merge jq) UNDONE: 242 vs best 250 (-3.2%), under the 5% gain bar, as expected (WorkModeTest is 13 cpu-s in all). Identical output was shown (host differential: 4410 runs, 0 differ; a planted bug differs in 152). Its patch is at the builder scratch jqdiff/step38.patch, with the differential test jqdiff/diff.py. One data read was not tried: the golden records every chezmoi argv, so it cannot be identical. Both approved script ideas are now spent; the remaining lever is the next mutant-rule cut and the other big suites.
WHOLE 11:25Z head=82ff804f wall=141 cpu=257 tests=749 run=46634571935
WHOLE 11:26Z head=82ff804f wall=144 cpu=259 tests=749 run=46634571133
WHOLE 11:30Z head=82ff804f wall=193 cpu=344 tests=749 run=46634572395
WHOLE-MEDIAN 11:30Z head=82ff804f (PR #1280 head: main + pool + scripts + 37-test cut) wall=144 cpu=259 of 3 runs started together (141, 144, 193 s).

11:5xZ CORRECTION to 11:24Z: step 38 was not only under the gain bar; all 4 of its runs failed WorkModeTest.test_the_corpus_would_catch_a_broken_post_condition (its injected fault anchors on "  | $new, $log'", the emit line step 38 changed: the same trap as step 35). My host check ran the differential test but not the existing test that touches that line. Lesson, again: run every test that string-matches the script text before a try (grep the tests for the edited lines).
Min-gain question (coordinator 11:51Z): min-gain 5% dates from the earlier paired checks (relock 11/12: base-vs-base 0.875-1.020). Relock 13's own same-tree paired ratios (per-command, runs 46621886332/87766/87814/88442): 0.907, 0.963, 0.964, 0.980; median 0.963, spread 7.3 points. Step 38's runs: 0.925, 0.945, 0.993, 1.074 (median 0.969, with the failing test). The paired drift is not smaller than 5%, so min-gain stays; lowering it would let noise in.
Step 39 = step 38 with the test anchor moved (same fault), tried 11:5xZ. The other 7 work-mode jq cannot fold without changing which refusal a bad input logs (UTF-8, duplicate-key, shape guards) or folding the post-condition into the merge it checks (the test above injects a fault in the merge and needs the separate check to catch it). If 39 shows no gain, work mode is spent; the next lever is a second mutant-rule cut and the other suites.
PR #1280: description updated 11:4xZ (removals, kill table run 46604121117, 144 s median of 11:25-11:30Z runs, new head proofs); review round 3 running.

12:23Z step 39 (step 38 with its test anchor fixed) UNDONE: 252 vs best 250, no gain. Work mode is spent: the 3-jq fold costs the check nothing it can see, and the other 7 cannot fold without changing logged refusals or weakening the post-condition. Patch kept in builder scratch jqdiff/. Next climb lever: a second mutant-rule cut (the next largest suites by pool cpu), after PR #1280 merges.

12:4xZ MEASURED (second mutant-rule cut, coordinator 12:33Z). Work-mac is spent under the guards: on the locked kill table (run 46604121117) the 58 kept tests leave 15 that no mutant pins (19.9 child cpu-s), and all 15 are the ones kept on purpose: 8 ApplyAndCompare + 3 Usage journeys, 2 named journeys (enable adopts; dry run with everything), and the m12/m15 tests the holdout needs. Next by pool CPU (step 39 runs 46640758399/46640757302, cpu per pool line, two runs): t3-hub apply group (FizzyGrove..Default) 26/28, homelab_chat_standing 16/19 (real seats: stays), WorkModeTest 15/16, FleetFiles..HomelabChatSeat 13/15, SettingsScript+LinuxSettings 5/6, token_cuts 4/3, binaries 0; instances 19/19 (has a 47-mutation mutate.py). t3-hub has no mutant set. Plan: write the keep rule (journeys = tests that run a real apply) before any kill table, then mutants from each source's stated rules, committed before kills are seen; tests killing nothing are a mutant-set gap, not removals. If t3-hub's removable part is under ~12.5 cpu-s (5% of 250), the step adds instances. Climb merges PR head 7aae6583 first so the kill table's blobs match the stacked PR. PR #1280: round 5 review running; CI 46645973850 still queued at 12:36Z.
12:5xZ climb now sits on PR #1280's head: commit 6f26980f has the tree of 7aae6583 exactly (main merge + review fixes; the climb tree had no change the PR lacks). The tree's golden differs from check/golden (the PR's review fixes renumber ids), so one relock comes before the next try, folding in the new base, golden, and per-suite kill tables. New tests/support/killmatrix.py: any suite with a mutate.py, each mutant in its own copy of the repo (so in-place mutants of templates run in parallel); host toy-suite check right. Instances kill table dispatched: run 46648265598 (branch mac-diag6). macOS queue: PR CI 46645973850 has waited since 12:25Z with no other run in the repo.
12:4xZ t3-hub keep rule, written before any t3-hub kill table: every test that runs a real chezmoi apply stays (ApplyPathTest x5, SeatFilesFirstApplyTest, SeatFilesRefreshTest's two apply tests, FleetFilesTest first-apply test), and test_homelab_chat_standing.py and the *_binary.py files stay (real starts). Removal candidates are the render and static tests in test_t3_hub.py and test_token_cuts.py (survey: 115 methods in test_t3_hub.py, 8 APPLY). A test that kills no mutant is a gap in the mutant set and stays. Mutants are written from the stated rules in each template's comments and committed before any kill is seen.
12:5xZ t3-hub mutation set committed before any kill was seen: climb b1d5f51c, tests/t3-hub/mutate.py, 81 mutations from the stated rules of the settings modify script (work mode 23, personal mode 22, seat table 13), the Codex config script (7), fleet_seat (12) and the link/refresh scripts (4); host check: each applies exactly once. killmatrix.py gained --skip (kept tests left out of the table: that can only under-credit kills to the kept set, never over-credit) and drops __pycache__ in each copy (a host toy run showed a same-size edit in the same second losing to the cached .pyc; fixed and re-run 3x clean). Instances run 46648265598 cancelled; both tables now come from one job: run 46648926853 (mac-diag7), t3-hub without its apply tests, standing and binary files; instances without ApplyTests.
12:5xZ check prepared for relock 14 (not yet run): removed_credit now reads one locked table per suite (check/kill-tables/<suite>.json; work-mac's moved there unchanged), finds a removed id's method inside its own class, and refuses a removal that kills no mutant. Host: the 37 work-mac removals still credit 37, no errors. Relock 14 waits for the t3-hub/instances tables (run 46648926853) so the base change (PR head tree, new golden) and the tables land in one relock.
13:0xZ PR #1280 CI 46645973850: tests, plan, release-pins passed; mise-tests was cancelled at 12:40:35Z while still queued, never given a runner (not by me); re-run of that job started. Kill-table run 46648926853 has its macOS job running.
13:0xZ PR #1280 review round 5 at 7aae6583: PASS, 4 notes, 0 blocking; logged (review verify ok). Merge waits on the macOS job re-run of CI 46645973850.
13:09Z PR #1280 MERGED (36fc0398) at reviewed head 7aae6583: macOS job re-run passed (CI 46645973850: job 116 s, pool 41 commands 96 s wall 211 cpu-s, GOLDEN ok 208, every suite covered once); Proven claims remade at the head; review round 5 pass; description recorded; gates (merge-gate, pr-body-check, review verify) passed.
13:11Z relock 14 first try stopped at the CI-freeze guard (its base 55240293 predates main's manual-only ci.yml); base moved to 36fc0398 (main with #1280), guard ok; relock 14 restarted. Kill tables (run 46648926853): t3-hub 115 candidate tests, 81 mutants, 66 killed, 0 errors; greedy cut 49 tests, 14.3 of 29.7 in-process child cpu-s. instances 121 candidates (ApplyTests left out), 45 mutants all killed, 2 do not apply on main (.chezmoiignore pattern found twice: a bug in tests/instances/mutate.py since main moved, to fix in the stacked PR); greedy cut 50 tests, 7.6 of 13.0. Earlier lines in this block had clock times about an hour ahead; corrected.
13:17Z second cut built in a side worktree (dotfiles-mac-cut2, commit 915384a9, not yet in the climb tree: relock 14 is scoring the climb tree). Greedy on the two tables: t3-hub 40 tests (9.3 of 29.7 in-process child cpu-s), instances 50 (7.6 of 13.0); all of WorkModeTest kept by choice (a greedy pass that allowed it took 9 more, 5.0 cpu-s, and 63 of the 133 work-mode golden records, the owner's identical-output guard). No golden record moves. Two classes emptied (DefaultTest, HelperModelTest; the DefaultTest pool selector dropped); two helpers left unused removed. Host: test_t3_hub.py 80 OK (18 macOS skips), test_token_cuts.py 4 OK, test_instances.py 43 OK. instances mutate.py's two non-applying mutants anchored. After-checks running: holdout on the cut (run-and-wake job 20261201T131603Z-154245), whole reduced suites under every mutant (run 46654509435). Relock 14: job 20261201T131229Z-4971c8.
13:26Z waiting on the macOS queue: diag8 (mutants vs reduced suites) running; relock 14's 4 runs and the holdout queued behind it (the account seems to get one or two macOS runners at a time today).
13:46Z relock 14 done: best 259 at climb 34eb9841 (new base: main with #1280). Holdout on cut 915384a9 (run 46654541913): t3-hub job kept every catch; instances job lost m07 (named for the NOT-READY reason text); work-mac and agent-browser jobs were cancelled waiting for a runner (suites the cut does not touch), so their 13 count as unseen. Put back WorkMatrixTests.test_setup_script_exit_3_is_not_ready_with_its_reason_and_the_next_apply_retries (chosen from the mutant's name, as m12/m15 were); cut now 89 tests (650a457c); holdout re-run started.
13:48Z cut2 (89 ids) staged uncommitted in the climb tree on 34eb9841; host credit check 126 removed ids credited, 0 errors; golden locked ok; ci frozen ok. Waiting on holdout (cut2 650a457c) and diag8 run 46654509435 before climb try.
14:08Z cut2 650a457c proven. Holdout run 46660007966: killed=50 of baseline 50, lost=0, mutants seen=54 (no job cancelled). Re-check run 46654509435 on the reduced suites: t3-hub mutate.py 67 caught of 81 (every one of the 66 killed at baseline still caught; 14 survive, all in the baseline 15); instances killmatrix 47 mutants, every one killed (min 1 killer), 0 errors, incl. the 2 fixed patterns. Run fails only by the diag step's own exit 1. Next: climb try.
14:09Z decision #8726 logged: keep all of WorkModeTest in the second cut (feeds 63 of 133 work-mode golden records). Step 40 scoring (run-and-wake job 20261201T140908Z-01fd34).
WHOLE 14:32Z head=2d53056f wall=133 cpu=242 tests=660 run=46667963820
WHOLE 14:40Z head=2d53056f wall=123 cpu=210 tests=660 run=46667975057
14:40Z WHOLE-MEDIAN head=2d53056f (step 40: second mutant-rule cut) wall=128 cpu=226 of 2 runs started together (123, 133 s; cpu 210, 242); the third (46667969368) was cancelled before its job started, so 2 not 3. Step 40 kept: score 259 -> 230.
14:42Z PR #1288 opened (head b90d2a55): the second cut as main + 3 commits, Refs #1287 (opened for the 60 s goal; #1279 closed with #1280). Correction: decision #8726 says WorkModeTest feeds 63 of 133 work-mode golden records; it feeds all 133 (the 63 is what the greedy extra cut would have dropped).
14:54Z PR #1288 review round 1 FAIL (F1 no run record from mutate.py, F2 description said every test ran but tables used --skip; 5 notes). Fixed in 0e87a197: killmatrix prints selection + JSON run log + timeout as error + toy test (3 planted fixes caught), work-mac killmatrix copy removed, commit msg error count fixed. CI 46672754233 at 0e87a197 running.
14:58Z CI 46672754233 at 0e87a197: mise-tests success; Linux tests failed in learnings-monitor capture.test.mjs (timing wait, file untouched by this PR, passes 3/3 on the host). Filed #1289 (flaky test); re-running the failed job.
15:36Z CI 46674908994 at 58ff626a: Linux tests failed again in learnings-monitor capture.test.mjs (another timing test, "shutdown cancels owned work..."; same flaky file as #1289); re-run of the old head passed its tests job, confirming flake. Re-running. Coordinator: main red after #1276 (.chezmoiignore hash in 75 work-mode golden records); another thread regenerates; do not touch goldens in #1288, rebase after.
15:39Z PR #1288 review round 3 PASS at 58ff626a (3 notes, residual); description recorded. Waiting: CI 46674908994 mise-tests queued, then re-run of its Linux tests job (flaky node test); main red until the golden-regenerate PR lands, then merge main into #1288.
16:10Z CI 46674908994 at 58ff626a green after re-running failed jobs (Linux tests: flaky node test, passed on re-run; macOS job had been cancelled in the queue): mise-tests job 142 s, pool 41 commands 116 s wall 251 cpu-s, GOLDEN ok 208. Merge waits for #1292 (golden regenerate for #1276), per coordinator; then merge main into #1288, CI, merge gate.
17:04Z merged main (#1276, #1292) into #1288: ce4dab77, clean; review verify passes through the merge; CI 46698855031 dispatched.
17:48Z CI 46698855031 at ce4dab77: Linux tests success; mise-tests cancelled twice after 15 min with no macos-15 runner assigned (GitHub queue); third attempt started.
17:55Z PR #1288 MERGED a38c6e4515f8a4c06d85e00cabab8b1a1379d4f3 at head ce4dab77 (round 4 pass on the merge; CI 46698855031 green: mise-tests job 114 s, pool 93 s wall 202 cpu-s, GOLDEN ok 208; gates passed). Next: relock the climb on main a38c6e45, then the next cut toward 60 s.
17:56Z relock 15 started: climb tree = main a38c6e45 (commit a32b87f8), golden copy relocked from main (#1292), CI-freeze BASE a38c6e45; host: frozen ok, golden ok, credit 126.
17:57Z GAP (sent to coordinator): job 114 s = pool 93 s + about 21 s outside (checkout 4, cover 2, focus alone 7, setup/teardown about 8). Goal 60 s worst of 3 at about 15% spread needs a pool of about 33-39 s. CPU floor 202 cpu-s / 3 cores = 67 s; even 120 cpu-s / 3 = 40 s + 21 = 61 s. Pool wall is set by waits (t3-hub batch 86 s wall/19 cpu; login_fill 67/16; launcher 37/2), which a CPU score cannot keep. Asked whether wall-only steps may land outside the score on WHOLE medians or the check is relocked to wall (recommended). Meanwhile: CPU cuts; agent-browser, agent-events and hub have no mutate.py.
18:07Z coordinator 18:01Z: 60 s bar stays; CPU 202 -> about 100 cpu-s, biggest per-test fixed costs first (process starts, shell init, mise/env setup); duplicate cuts under the mutant rule still allowed; squeeze the 21 s outside the pool (cacheable or parallel); send any change bigger than a step (e.g. restructuring the job) to the coordinator first.
18:14Z relock 15 attempt 1: 3 of 4 runs cancelled with no runner (macos-15 queue); the one that ran: ratio 1.0185, cpu 223, ran 660, 0 errors. Retrying.
18:16Z profiler built (sitecustomize: one JSON line per process a test starts, with test id, command, wall, child cpu; plus per-test self/child cpu; nested processes marked). Checked on the host on tests/ci-par. Diag run 46712694154 (branch mac-diag9 = climb a32b87f8 + profiler) dispatched. Relock 15 retry running (job 20261201T181431Z-414287).
18:42Z relock 15 done: best 231 (check relocked; base a38c6e45). Profile (diag9 run 46712694154, 657 tests): self cpu 28.3 + child cpu 189.5. Top per-start costs: work-mac script 75 runs x 723 ms = 54.2 cpu; chezmoi 677 starts = 54.5 cpu (t3-hub 112 x 178 ms = 20.0; test_config 51 ms/start with its slim source); sh -c 592 starts = 27 cpu; node 38 starts = 10.6. Next: slim chezmoi source for t3-hub.
19:10Z measured on host (chezmoi 2.71, GOMAXPROCS=1 GOGC=400, median of 7): managed 150 ms cpu, execute-template 95 ms; GOGC=off 143/94 (no lever). Trimming ignored dirs (tests, docs, ...) from the source copy: managed output identical (909 entries), cpu unchanged (chezmoi skips them cheaply): no lever. Shared templates cost about 4 ms each to parse on the host (38 ms empty source -> 160 with all 30). work-mac golden records hash every fixture file (all .chezmoitemplates in the seed) and stub/chezmoi_calls, so the seed and chezmoi call list are locked; only the script's own non-git, non-chezmoi tools and forks are free. Main run 46715175540 mac job: 125 s = pool 103 + focus 7 + checkout 3 + setup 2 + install 2 + cover 2 + post 2 + gaps. Diag10 (time every tool work-mac-instances.sh starts) queued for a macOS runner; first try showed one script run = 0.66 user + 0.56 sys with wrappers.
19:35Z host count (fake Darwin via a scratch sitecustomize, wrappers that log each tool; 69 script runs): 2930 tool starts = 42 per run: sed 7.6, git 7.6, chezmoi 7.5, cp 3.9, awk 2.2, rm 2.1, grep 1.8, cmp 1.6, cat 1.1, others under 1. git and chezmoi calls are in the golden records (git log, stub/chezmoi_calls), so about 15 of 42 per run are locked; the rest are the script's own. Work-mac kill table: 12 of 58 remaining tests each have every mutant killed by another kept test, but every work-mac test makes a golden-recorded run, so cutting any changes the golden set (a check change, not taken). Diag10 cancelled by the runner queue; re-run waiting (job 20261201T193123Z-ecde4c).
19:57Z diag run 46729450812 (macos-15, 200 starts each, cpu = user+sys per start): /usr/bin/true 2.4 ms, sh -c : 5.4, sed 3.2, jq 4.7, git --version 5.3, python3 -c pass 21.8 (-I -S 16.3), node -e 0 64, chezmoi --version real 13.1, through scripts/ci-offline/chezmoi 18.7 (the sh hop = 5.6 ms). work-mac suite alone, unwrapped: 58 tests, 31.75 user + 30.15 sys = 61.9 cpu-s, 81 s wall. With a timing wrapper on each tool: chezmoi execute-template 400 calls at 33 ms (incl. the stub and offline sh), apply 45 at 72, dump-config 67 at 12, source-path 62 at 11; git 579 at 4. Step 41 tried: C build of the offline guard (expected about 6.7 cpu-s, 3%; may miss the 5% bar alone). Projection: the free levers I can see (offline guard 7, work-mac script's own forks about 7, work-mode script jq merges about 4, small fixture costs about 3) total about 21 cpu-s, 230 -> about 209, nowhere near 100. The rest is chezmoi and git calls locked by the golden records, real starts (Chrome 9, node 10), and tests the mutant rule keeps.
