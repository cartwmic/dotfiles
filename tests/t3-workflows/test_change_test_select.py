#!/usr/bin/env python3
"""Selective tests in dotfiles change runs (docs/test-select.md). Each journey runs the real `change` workflow in a fixture repo that holds the real
scripts/test-changed, scripts/ci-linux.sh and seconds table, so the list or the full check the test turn gets comes from the real selector.

Journeys: (a) a shared-file change gets the full check and a `shared` refusal row; (b) a one-suite change gets only that suite and a `selective` row;
(c) CHANGE_TEST_SELECT=off gets the full check and an `off` row; (d) no selector script gets `missing-script`; (e) a non-dotfiles remote gets no step, no row
and the old prose; (g) a fix that touches a shared file gets the full check, and a fix inside one suite gets that suite.

    python3 -m unittest discover -s tests/t3-workflows   (this file runs with the rest of the suite)
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from harness_lib import CHANGE_COMMON, run_harness

ROOT = Path(__file__).resolve().parents[2]
SELECTOR_FILES = ["scripts/test-changed", "scripts/ci-linux.sh", "scripts/test-changed-seconds.txt", "scripts/check-untested-hunks.py", "scripts/commit_range.py"]
# The full check, word for word (change.ts FULL_CHECK; docs/kgate.md lines 77-80). The brief names it with the run's SUITE_RECEIPT_RUN prefix.
FULL = "kgate --cpu 4 --mem 4Gi --mem-limit 6Gi --wait 1800 -- scripts/ci-linux.sh"


def select_js(body: str, *, with_selector: bool = True) -> str:
    """One scenario per run. `with_selector` copies the real selector files into the fixture's base commit (before the run's base is taken).
    The run's worktree is dropped from the journey's own repo (CHANGE_COMMON's `done` drops it from the shared one)."""
    m = re.search(r"const (repo\w) = newRepo\(\)", body)
    if m:
        body = body.replace("await done(p)", "await runAt(" + m.group(1) + ", p)")
    copy = "const FULL = " + json.dumps(FULL) + ";\nconst SCRIPTS = " + json.dumps(SELECTOR_FILES if with_selector else []) + ";\nconst SRC = " + json.dumps(str(ROOT)) + ";\n"
    copy += (
        "// writes() in CHANGE_COMMON does not make folders; a journey writes into a suite folder that the fixture does not have yet\n"
        "const writesIn = (file, text = 'x\\n') => (name, opts, ctx) => { fs.mkdirSync(path.dirname(path.join(ctx.worktreePath, file)), { recursive: true }); return writes(file, text)(name, opts, ctx); };\n"
        "const runAt = async (dir, payload) => { const r = await runAsync('change', payload); dropWorktree(dir, r.result); return r; };\n"
        "function withSelector(dir) {\n"
        "  if (SCRIPTS.length === 0) return;\n"
        "  for (const f of SCRIPTS) { const dst = path.join(dir, f); fs.mkdirSync(path.dirname(dst), { recursive: true }); fs.copyFileSync(path.join(SRC, f), dst); }\n"
        "  gitIn(dir, 'add', '-A'); gitIn(dir, 'commit', '-q', '-m', 'selector scripts');\n"
        "}\n"
    )
    return CHANGE_COMMON + copy + "runScenario(async () => {\n" + body + "\nconsole.log(JSON.stringify({ ok: true }));\n});\n"


SHARED_JS = select_js(r"""
const repoA = newRepo(); withSelector(repoA);
scripted({ implement: writesIn('tests/support/journey_a.py') });
const p = changePayload(repoA, { ownerIntent: 'SELECT-A', bar: 'shared' });
const r = await done(p);
same(r.result.outcome, 'completed', 'the run completes');
const t = r.calls.find((c) => c.name === 'test');
if (!t) fail('no test turn after implement');
if (!t.opts.brief.includes('SUITE_RECEIPT_RUN=' + p.name + ' run-and-wake -- ' + FULL)) fail('the test brief lacks the full check, word for word');
if (t.opts.brief.includes('--suite ')) fail('a shared-file change got suite jobs');
const rows = logRows().filter((x) => x.run === p.name && x.stage === 'test-select');
same(rows.length, 1, 'one test-select row');
same([rows[0].outcome, rows[0].refused, rows[0].reason, rows[0].mode], ['full', true, 'shared', 'on'], 'the row: full, refused, shared');
""")

ONE_SUITE_JS = select_js(r"""
const repoB = newRepo(); withSelector(repoB);
scripted({ implement: writesIn('tests/agent-report/journey_b.py') });
const p = changePayload(repoB, { ownerIntent: 'SELECT-B', bar: 'shared' });
const r = await done(p);
same(r.result.outcome, 'completed', 'the run completes');
const t = r.calls.find((c) => c.name === 'test');
if (!t) fail('no test turn after implement');
const rows = logRows().filter((x) => x.run === p.name && x.stage === 'test-select');
same(rows.length, 1, 'one test-select row');
same([rows[0].outcome, rows[0].refused, rows[0].selected], ['selective', false, ['tests/agent-report']], 'the row: selective, one folder');
if (rows[0].commands.length !== 1) fail('the row does not hold one command');
const [folder, cmd] = rows[0].commands[0].split('\t');
same(folder, 'tests/agent-report', 'the command line names the folder, then a tab, then the command');
if (!t.opts.brief.includes('--suite tests/agent-report -- kgate -- ' + cmd)) fail('the test brief lacks the one suite command');
if (t.opts.brief.includes(FULL)) fail('a one-suite change got the full check');
""")

OFF_JS = select_js(r"""
const repoC = newRepo(); withSelector(repoC);
scripted({ implement: writesIn('tests/agent-report/journey_c.py') });
process.env.CHANGE_TEST_SELECT = 'off';
const p = changePayload(repoC, { ownerIntent: 'SELECT-C', bar: 'shared' });
const r = await done(p);
delete process.env.CHANGE_TEST_SELECT;
same(r.result.outcome, 'completed', 'the run completes');
const t = r.calls.find((c) => c.name === 'test');
if (!t || !t.opts.brief.includes('SUITE_RECEIPT_RUN=' + p.name + ' run-and-wake -- ' + FULL)) fail('CHANGE_TEST_SELECT=off did not give the full check');
const rows = logRows().filter((x) => x.run === p.name && x.stage === 'test-select');
same([rows.length, rows[0] && rows[0].outcome, rows[0] && rows[0].mode], [1, 'off', 'off'], 'one row, outcome off, mode off');
""")

MISSING_JS = select_js(r"""
const repoD = newRepo();
scripted({ implement: writesIn('tests/agent-report/journey_d.py') });
const p = changePayload(repoD, { ownerIntent: 'SELECT-D', bar: 'shared' });
const r = await done(p);
same(r.result.outcome, 'completed', 'the run completes');
const t = r.calls.find((c) => c.name === 'test');
if (!t || !t.opts.brief.includes('SUITE_RECEIPT_RUN=' + p.name + ' run-and-wake -- ' + FULL)) fail('no selector script gave no full check');
const rows = logRows().filter((x) => x.run === p.name && x.stage === 'test-select');
same([rows.length, rows[0] && rows[0].reason], [1, 'missing-script'], 'one row, reason missing-script');
""", with_selector=False)

PERSONAL_JS = select_js(r"""
const repoE = newRepo(); withSelector(repoE);
scripted({ implement: writesIn('tests/agent-report/journey_e.py') });
const p = changePayload(repoE, { ownerIntent: 'SELECT-E' });
const r = await done(p);
same(r.result.outcome, 'completed', 'the run completes');
if (r.calls.some((c) => c.name === 'test')) fail('a personal repo got a test-select turn');
if (logRows().some((x) => x.run === p.name && x.stage === 'test-select')) fail('a personal repo wrote a test-select row');
const b = r.calls.find((c) => c.name === 'implement').opts.brief;
if (!b.includes('Slow suites.') || b.includes('Do not pick or run test suites')) fail('a personal repo lost the old suite prose');
""")

# A fix turn gets the list for the diff as it stands before that turn, so a fix that touches a shared file is judged by the NEXT fix turn.
# Round 1 is a check-in gap fix that writes the shared file; the review then fails, and its fix (fix-review-f2) must get the full check.
GAPS_JS = "'VERDICT: GAPS\\nASK 1 | explicit | dropped | a.ts:1'"
FIX_JS = select_js(r"""
const repoG = newRepo(); withSelector(repoG);
scripted({
  implement: writesIn('tests/agent-report/journey_g.py'),
  'checkin-c1-*': GAPS_JS_TEXT,
  'fix-gaps-f1': writesIn('tests/support/journey_g_fix.py'),
  'diff-review-neon-f1': 'VERDICT: FAIL\\nneeds more',
  'fix-review-f2': writesIn('tests/agent-report/journey_g_f2.py'),
});
const p = changePayload(repoG, { ownerIntent: 'SELECT-G', bar: 'shared' });
const r = await runAt(repoG, p);
same(r.result.outcome, 'completed', 'the run completes');
const g1 = r.calls.find((c) => c.name === 'fix-gaps-f1');
const f2 = r.calls.find((c) => c.name === 'fix-review-f2');
if (!g1 || !f2) fail('the gap fix and the review fix did not both run');
if (g1.opts.brief.includes(FULL)) fail('the gap fix (before any shared file) got the full check');
if (!f2.opts.brief.includes('SUITE_RECEIPT_RUN=' + p.name + ' run-and-wake -- ' + FULL)) fail('a fix after a shared-file fix did not get the full check on re-select');
same(logRows().filter((x) => x.run === p.name && x.stage === 'test-select').length, 1, 'the fix re-selects write no row: one test-select row');
""".replace("GAPS_JS_TEXT", "'VERDICT: GAPS\\nASK 1 | explicit | dropped | a.ts:1'"))

FIX_SUITE_JS = select_js(r"""
const repoH = newRepo(); withSelector(repoH);
scripted({
  implement: writesIn('tests/agent-report/journey_h.py'),
  'checkin-c1-*': GAPS_JS_TEXT,
  'fix-gaps-f1': writesIn('tests/agent-report/journey_h_fix.py'),
  'diff-review-neon-f1': 'VERDICT: FAIL\\nneeds more',
  'fix-review-f2': writesIn('tests/agent-report/journey_h_f2.py'),
});
const p = changePayload(repoH, { ownerIntent: 'SELECT-H', bar: 'shared' });
const r = await runAt(repoH, p);
same(r.result.outcome, 'completed', 'the run completes');
const f2 = r.calls.find((c) => c.name === 'fix-review-f2');
if (!f2) fail('no review fix turn');
if (!f2.opts.brief.includes('--suite tests/agent-report -- kgate -- ')) fail('a fix after a one-suite fix did not get that suite');
if (f2.opts.brief.includes(FULL)) fail('a fix after a one-suite fix got the full check');
""".replace("GAPS_JS_TEXT", "'VERDICT: GAPS\\nASK 1 | explicit | dropped | a.ts:1'"))


def journey(js: str, name: str):
    run_harness(name, js)

TIMING_JS = select_js(r"""
const repoT = newRepo(); withSelector(repoT);
setUsage('hang');   // the usage reader hangs until CHANGE_THREAD_USAGE_TIMEOUT_MS (1.5 s): bookkeeping after the test turn
scripted({ implement: writesIn('tests/agent-report/journey_t.py') });
const p = changePayload(repoT, { ownerIntent: 'SELECT-T', bar: 'shared' });
const r = await done(p);
same(r.result.outcome, 'completed', 'the run completes');
const rows = logRows().filter((x) => x.run === p.name && x.stage === 'test-select');
same(rows.length, 1, 'one test-select row');
if (!(rows[0].seconds < 1.0)) fail('seconds ' + rows[0].seconds + ' includes the usage lookup, which hangs for 1.5 s');
""")


QUOTE_SUITE_JS = select_js(r"""
const repoQ = newRepo(); withSelector(repoQ);
scripted({ implement: writesIn('tests/agent-report/journey_q.py') });
const p = changePayload(repoQ, { ownerIntent: 'SELECT-Q', bar: 'shared', name: "it's a run" });
const r = await done(p);
same(r.result.outcome, 'completed', 'the run completes');
const t = r.calls.find((c) => c.name === 'test');
if (!t) fail('no test turn after implement');
const lines = t.opts.brief.split('\n').filter((l) => l.includes('suite-receipt run --suite'));
same(lines.length, 1, 'one suite command line');
if (!lines[0].includes("SUITE_RECEIPT_RUN='it'\\''s a run' run-and-wake -- ")) fail('the run name is not one quoted shell word: ' + lines[0]);
try { execFileSync('sh', ['-n', '-c', lines[0].trim()], { stdio: 'pipe' }); } catch (e) { fail('sh -n rejects the suite command: ' + e.stderr); }
""")

QUOTE_FULL_JS = select_js(r"""
const repoU = newRepo(); withSelector(repoU);
scripted({ implement: writesIn('tests/support/journey_u.py') });
const p = changePayload(repoU, { ownerIntent: 'SELECT-U', bar: 'shared', name: "it's a full run" });
const r = await done(p);
same(r.result.outcome, 'completed', 'the run completes');
const t = r.calls.find((c) => c.name === 'test');
if (!t) fail('no test turn after implement');
const lines = t.opts.brief.split('\n').filter((l) => l.includes('run-and-wake -- ' + FULL));
same(lines.length, 1, 'one full-check line');
if (!lines[0].includes("SUITE_RECEIPT_RUN='it'\\''s a full run' run-and-wake -- ")) fail('the run name is not one quoted shell word: ' + lines[0]);
try { execFileSync('sh', ['-n', '-c', lines[0].trim()], { stdio: 'pipe' }); } catch (e) { fail('sh -n rejects the full command: ' + e.stderr); }
""")


class ChangeTestSelectTests(unittest.TestCase):
    def test_a_shared_file_change_gets_the_full_check_and_a_shared_row(self):
        journey(SHARED_JS, "select-shared")

    def test_b_one_suite_change_gets_only_that_suite_and_a_selective_row(self):
        journey(ONE_SUITE_JS, "select-one-suite")

    def test_c_switch_off_gets_the_full_check_and_an_off_row(self):
        journey(OFF_JS, "select-off")

    def test_d_a_missing_selector_script_gets_the_full_check_and_a_missing_script_row(self):
        journey(MISSING_JS, "select-missing")

    def test_e_a_personal_repo_gets_no_step_no_row_and_the_old_prose(self):
        journey(PERSONAL_JS, "select-personal")

    def test_h_the_row_seconds_do_not_include_the_usage_lookup(self):
        journey(TIMING_JS, "select-timing")

    def test_i_a_run_name_with_a_space_and_an_apostrophe_stays_one_shell_word_in_the_suite_command(self):
        journey(QUOTE_SUITE_JS, "select-quote-suite")

    def test_i_a_run_name_with_a_space_and_an_apostrophe_stays_one_shell_word_in_the_full_command(self):
        journey(QUOTE_FULL_JS, "select-quote-full")

    def test_g_a_fix_that_touches_a_shared_file_gets_the_full_check(self):
        journey(FIX_JS, "select-fix-shared")

    def test_g_a_fix_inside_one_suite_gets_that_suite(self):
        journey(FIX_SUITE_JS, "select-fix-suite")


if __name__ == "__main__":
    unittest.main()
