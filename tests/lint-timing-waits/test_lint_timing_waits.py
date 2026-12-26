"""Black-box tests for scripts/lint-timing-waits: it finds waits in test code that depend on the clock.

Each file under cases/ is a small program in one language. A line that must be reported ends in `EXPECT: <kind>`; every other line must
not be reported. So a file is both the positive case (its EXPECT lines) and the negative case (its other lines) for the rule it is named
after, and the test fails on a missed finding, an extra finding and a wrong kind. The rest builds a scratch repository and runs the real
script over it: output format, exit codes, which files count as test code, the info list and the summary.

    python3 -m unittest discover -s tests/lint-timing-waits
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRIPT = ROOT / "scripts/lint-timing-waits"
CASES = HERE / "cases"
EXPECT = re.compile(r"EXPECT:\s*([\w-]+)")
FINDING = re.compile(r"^(?P<path>.+?):(?P<line>\d+) (?P<kind>[\w-]+) ")
# The wait names are built here so this file holds no wait itself: the last test lints it.
SLEEP = "time.s" "leep"
SLEEPING = "import time\n" + SLEEP + "(1)\n"
JS_WAIT = "await new Promise((r) => setTime" "out(r, 5));\n"
SLOW_ASSERT = "self.assertLess(time.mono" "tonic() - started, 3)\n"
SH_WAIT = "s" "leep 1\n"
PS_WAIT = "Start-" "Sleep -Seconds 1\n"


def load():
    loader = importlib.machinery.SourceFileLoader("lint_timing_waits", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    sys.modules[loader.name] = module  # the worker pool pickles the module's functions by name
    loader.exec_module(module)
    return module


LINT = load()


def run(*args):
    """The script's main(), called in this process (an interpreter start per test would cost more CPU than the checks): (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = LINT.main(list(args))
    return code, out.getvalue(), err.getvalue()


def found(stdout):
    """{(line, kind)} from the finding lines of an output."""
    return {(int(m["line"]), m["kind"]) for m in map(FINDING.match, stdout.splitlines()) if m}


def expected(path):
    return {(n, m.group(1)) for n, line in enumerate(path.read_text().splitlines(), 1) for m in [EXPECT.search(line)] if m}


class Cases(unittest.TestCase):
    """One test per file in cases/: the findings are the EXPECT lines, nothing more."""


def add_case(path):
    def test(self):
        code, out, err = run(str(path))
        self.assertEqual(found(out), expected(path), out + err)
        self.assertEqual(code, 1 if expected(path) else 0, out + err)
        self.assertEqual(out.splitlines()[-1], "TIMING-WAITS %d" % len(expected(path)))

    setattr(Cases, "test_" + re.sub(r"\W", "_", path.name), test)


for case in sorted(CASES.glob("*.fixture")):
    add_case(case)


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import gitcopy as _gitcopy  # noqa: E402


class Ratchet(unittest.TestCase):
    """--baseline: a file's count may not rise, and when it falls the entry must be lowered, so freed room cannot be used again."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        _gitcopy.init_empty(self.root)
        self.baseline = self.root / "waits.baseline"
        self.put("tests/a/test_a.py", "import time\n" + (SLEEP + "(1)\n") * 3)
        self.put("tests/b/test_b.py", SLEEPING)

    def put(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, *args):
        return run("--root", str(self.root), "--baseline", str(self.baseline), *args)

    def write(self):
        code, out, _ = self.check("--write-baseline")
        self.assertEqual(code, 0, out)
        return out

    def test_write_baseline_lists_each_file_with_its_count_and_the_total(self):
        out = self.write()
        self.assertEqual(out, "wrote %s: 4 findings in 2 files\nTIMING-WAITS 4\n" % self.baseline)
        entries = [line for line in self.baseline.read_text().splitlines() if not line.startswith("#")]
        self.assertEqual(entries, [
            "3 tests/a/test_a.py fixed-sleep " + SLEEP + "(1)",
            "1 tests/b/test_b.py fixed-sleep " + SLEEP + "(1)",
        ])

    def test_write_baseline_alone_writes_the_default_file_under_the_root(self):
        code, out, _ = run("--root", str(self.root), "--write-baseline")
        self.assertEqual(code, 0)
        self.assertTrue((self.root / "scripts/lint-timing-waits.baseline").is_file())

    def test_counts_equal_to_the_baseline_pass_and_print_the_total(self):
        self.write()
        code, out, _ = self.check()
        self.assertEqual((code, out), (0, "TIMING-WAITS 4\n"))

    def test_line_number_shifts_in_a_listed_file_still_pass(self):
        self.write()
        self.put("tests/b/test_b.py", "# header\n\n\n" + SLEEPING)
        self.assertEqual(self.check(), (0, "TIMING-WAITS 4\n", ""))

    def test_a_new_wait_cannot_replace_an_old_wait_in_the_same_file(self):
        self.write()
        # Same total count (1) in tests/b/test_b.py, but time.sleep(1) was replaced by time.sleep(9).
        self.put("tests/b/test_b.py", "import time\n" + SLEEP + "(9)\n")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("tests/b/test_b.py:2 fixed-sleep " + SLEEP + "(9)", out.splitlines())
        self.assertTrue(any("unlisted wait" in ln and SLEEP + "(9)" in ln and "real-clock:" in ln for ln in out.splitlines()), out)
        self.assertTrue(any("fell" in ln and SLEEP + "(1)" in ln for ln in out.splitlines()), out)
        # --write-baseline against an existing baseline must also refuse to record the swapped wait.
        wcode, wout, _ = self.check("--write-baseline")
        self.assertEqual(wcode, 1)
        self.assertIn("refusing to add 1 unlisted wait(s)", wout)
        self.assertNotIn(SLEEP + "(9)", self.baseline.read_text())

    def test_a_rise_fails_and_shows_the_findings_of_that_file(self):
        self.write()
        self.put("tests/b/test_b.py", SLEEPING + SLEEP + "(2)\n")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        lines = out.splitlines()
        self.assertEqual(lines[:2], [
            "tests/b/test_b.py:2 fixed-sleep " + SLEEP + "(1)",
            "tests/b/test_b.py:3 fixed-sleep " + SLEEP + "(2)",
        ])
        self.assertTrue(lines[2].startswith("RATCHET tests/b/test_b.py: 1 unlisted wait(s) (fixed-sleep " + SLEEP + "(2))"), lines[2])
        self.assertIn("FakeClock", lines[2])
        self.assertEqual(lines[-1], "TIMING-WAITS 5")

    def test_a_second_copy_of_an_already_listed_wait_fails_with_rose_by(self):
        self.write()
        self.put("tests/b/test_b.py", SLEEPING + SLEEP + "(1)\n")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertTrue(any("baseline 1 (rose by 1: fixed-sleep " + SLEEP + "(1))" in ln for ln in out.splitlines()), out)
        wcode, wout, _ = self.check("--write-baseline")
        self.assertEqual(wcode, 1)
        self.assertIn("refusing to raise baseline from 1 to 2", wout)

    def test_loop_body_edits_and_edits_past_110_chars_fail_the_baseline(self):
        sl = "s" "leep"
        pad = "x" * 120
        self.put("tests/d/test_loop.py", "\n".join([
            "import time",
            "for _ in range(6):",
            f"    time.{sl}(0.25)",
            f"s = '{pad}'; time.{sl}(1)",
        ]) + "\n")
        self.write()
        self.assertEqual(self.check()[0], 0)
        # Adding a second sleep inside the listed loop changes the loop signature and fails.
        self.put("tests/d/test_loop.py", "\n".join([
            "import time",
            "for _ in range(6):",
            f"    time.{sl}(0.25)",
            f"    time.{sl}(9)",
            f"s = '{pad}'; time.{sl}(1)",
        ]) + "\n")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertTrue(any("unlisted wait" in ln and f"time.{sl}(9)" in ln for ln in out.splitlines()), out)
        # Restoring the loop and changing only past column 110 still fails.
        self.put("tests/d/test_loop.py", "\n".join([
            "import time",
            "for _ in range(6):",
            f"    time.{sl}(0.25)",
            f"s = '{pad}'; time.{sl}(99)",
        ]) + "\n")
        code2, out2, _ = self.check()
        self.assertEqual(code2, 1)
        self.assertTrue(any("unlisted wait" in ln and f"time.{sl}(99)" in ln for ln in out2.splitlines()), out2)

    def test_a_new_file_with_findings_fails(self):
        self.write()
        self.put("tests/c/test_c.py", SLEEPING)
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertTrue(any(ln.startswith("RATCHET tests/c/test_c.py: 1 unlisted wait(s) (fixed-sleep " + SLEEP + "(1))") for ln in out.splitlines()), out)
        self.assertIn("tests/c/test_c.py:2 fixed-sleep " + SLEEP + "(1)", out.splitlines())

    def test_a_new_file_without_findings_passes(self):
        self.write()
        self.put("tests/c/test_c.py", "x = 1\n")
        self.assertEqual(self.check()[0], 0)

    def test_a_stale_high_entry_fails_and_says_to_lower_it(self):
        self.write()
        self.put("tests/a/test_a.py", "import time\n" + SLEEP + "(1)\n")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), [
            "RATCHET tests/a/test_a.py: 1 findings, baseline 3 (fell: lower the entry to 1, or remove it at 0, with --write-baseline: fixed-sleep " + SLEEP + "(1))", "TIMING-WAITS 2"])
        self.write()
        self.assertEqual(self.check()[0], 0)

    def test_an_entry_for_a_file_that_is_clean_or_gone_fails(self):
        self.write()
        self.put("tests/b/test_b.py", "x = 1\n")
        (self.root / "tests/a/test_a.py").unlink()
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(sum(1 for line in out.splitlines() if line.startswith("RATCHET") and "fell" in line), 2)
        self.assertEqual(out.splitlines()[-1], "TIMING-WAITS 0")

    def test_a_bad_or_missing_baseline_exits_2(self):
        for text in ("three tests/a/test_a.py fixed-sleep x\n", "0 tests/a/test_a.py fixed-sleep x\n",
                     "1 tests/a/test_a.py\n",
                     "1 a.py fixed-sleep x\n1 a.py fixed-sleep x\n"):
            self.baseline.write_text(text)
            code, out, err = self.check()
            self.assertEqual((code, out), (2, ""), text)
            self.assertTrue("want `COUNT PATH KIND TEXT`" in err or "duplicate baseline entry" in err, err)
        self.baseline.unlink()
        self.assertEqual(self.check()[0], 2)

    def test_comments_and_blank_lines_in_the_baseline_are_ignored(self):
        self.baseline.write_text("# why\n\n3 tests/a/test_a.py fixed-sleep " + SLEEP + "(1)\n  \n1 tests/b/test_b.py fixed-sleep " + SLEEP + "(1)\n")
        self.assertEqual(self.check(), (0, "TIMING-WAITS 4\n", ""))


class Repo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        _gitcopy.init_empty(self.root)

    def put(self, rel, text, mode=None):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if mode:
            path.chmod(mode)
        return path

    def lint(self, *args):
        return run("--root", str(self.root), *args)

    def test_a_clean_repository_exits_0_and_says_so_on_the_last_line(self):
        self.put("tests/a/test_a.py", "def test():\n    return 1\n")
        code, out, _ = self.lint()
        self.assertEqual((code, out), (0, "TIMING-WAITS 0\n"))

    def test_a_finding_line_is_path_line_kind_text_and_the_last_line_counts_them(self):
        self.put("tests/a/test_a.py", "import time\n\n\ndef test():\n    " + SLEEP + "(1)\n    " + SLEEP + "(2)\n")
        code, out, _ = self.lint()
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["tests/a/test_a.py:5 fixed-sleep " + SLEEP + "(1)", "tests/a/test_a.py:6 fixed-sleep " + SLEEP + "(2)", "TIMING-WAITS 2"])

    def test_only_test_code_is_linted_and_product_code_is_not_counted(self):
        self.put("bin/tool.py", SLEEPING + "x = run(timeout=30)\n")
        self.put("tests/a/test_a.py", "x = 1\n")
        code, out, _ = self.lint()
        self.assertEqual((code, out), (0, "TIMING-WAITS 0\n"))
        code, out, _ = self.lint("--info")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["info bin/tool.py:2 product-timeout " + SLEEP + "(1)", "info bin/tool.py:3 product-timeout x = run(timeout=30)", "TIMING-WAITS 0"])

    def test_which_files_are_test_code(self):
        for rel in ("tests/x/helper.py", "pkg/tests/helper.py", "pkg/test_thing.py", "pkg/thing_test.py", "pkg/thing.test.mjs", "pkg/fake_server.py",
                    "pkg/harness.py", "pkg/fakes/a.py", "pkg/__tests__/a.py"):
            self.put(rel, SLEEPING if rel.endswith(".py") else JS_WAIT)
        self.put("pkg/thing.py", SLEEPING)  # not test code
        self.put("pkg/thing.test.mjs", JS_WAIT)
        code, out, _ = self.lint()
        self.assertEqual(code, 1)
        self.assertEqual(sorted(p.split(":")[0] for p in out.splitlines()[:-1]), sorted([
            "pkg/__tests__/a.py", "pkg/fake_server.py", "pkg/fakes/a.py", "pkg/harness.py", "pkg/test_thing.py", "pkg/tests/helper.py",
            "pkg/thing.test.mjs", "pkg/thing_test.py", "tests/x/helper.py"]))

    def test_skipped_folders_and_unreadable_or_other_files(self):
        for rel in ("tests/fixtures/a.py", "tests/a/b.py.fixture", "climb-holdout/tests/a.py", ".hill-climb/tests/a.py", "node_modules/tests/a.py"):
            self.put(rel, SLEEPING)
        self.put("tests/a/data.json", '{"x": "' + SLEEP + '(1)"}')
        self.put("tests/a/notes.md", SLEEP + "(1)\n")
        (self.root / "tests/a/blob.py").write_bytes(b"\0\1\2 " + SLEEP.encode() + b"(1)")
        code, out, _ = self.lint()
        self.assertEqual((code, out), (0, "TIMING-WAITS 0\n"))

    def test_manual_live_proofs_under_tests_live_are_not_linted_but_can_be_named(self):
        proof = self.put("tests/live/proof.py", SLEEPING)
        self.put("tests/live/sub/proof.py", SLEEPING)
        self.put("tests/a/test_a.py", "x = 1\n")
        code, out, _ = self.lint()
        self.assertEqual((code, out), (0, "TIMING-WAITS 0\n"))
        code, out, _ = run(str(proof))
        self.assertEqual(code, 1)

    def test_a_file_without_an_extension_is_read_by_its_first_line(self):
        self.put("tests/a/fake-py", "#!/usr/bin/env python3\nimport time\n" + SLEEP + "(3)\n")
        self.put("tests/a/fake-node", "#!/usr/bin/env node\n" + JS_WAIT)
        self.put("tests/a/fake-ps", "#!/usr/bin/env pwsh\n" + PS_WAIT)
        self.put("tests/a/fake-sh", "#!/bin/bash\n" + SH_WAIT)
        self.put("tests/a/fake-other", "#!/usr/bin/env ruby\n" + SH_WAIT)
        self.put("tests/a/fake-plain", SH_WAIT)
        code, out, _ = self.lint()
        self.assertEqual(sorted(p.split(":")[0] for p in out.splitlines()[:-1]), ["tests/a/fake-node", "tests/a/fake-ps", "tests/a/fake-py", "tests/a/fake-sh"])

    def test_a_folder_that_is_not_a_git_repository_is_walked(self):
        with tempfile.TemporaryDirectory() as plain:
            sub = Path(plain, "tests/a")
            sub.mkdir(parents=True)
            (sub / "test_a.py").write_text(SLEEPING)
            (Path(plain) / "tests/fixtures").mkdir()
            (Path(plain) / "tests/fixtures/test_b.py").write_text(SLEEPING)
            code, out, _ = run("--root", plain)
            self.assertEqual(out.splitlines(), ["tests/a/test_a.py:2 fixed-sleep " + SLEEP + "(1)", "TIMING-WAITS 1"])

    def test_a_missing_root_exits_2(self):
        code, out, err = run("--root", str(self.root / "nowhere"))
        self.assertEqual(code, 2)
        self.assertIn("no such root", err)

    def test_the_summary_counts_per_kind_and_per_suite_before_the_last_line(self):
        self.put("tests/a/test_a.py", "import time\n\n\ndef t(self, started):\n    " + SLEEP + "(1)\n    " + SLOW_ASSERT)
        self.put("tests/b/test_b.py", SLEEPING)
        self.put("pkg/tests/test_c.py", SLEEPING)
        self.put("tests/top_test.py", SLEEPING)
        self.put("pkg/fake_d.py", SLEEPING)
        code, out, _ = self.lint("--summary", "--top", "3")
        lines = out.splitlines()
        self.assertEqual(lines[-1], "TIMING-WAITS 6")
        self.assertIn("by kind: fixed-sleep 5, deadline-wait 0, quiet-deadline 0, timeout-passes 0, elapsed-assert 1", lines)
        suites = {x.split()[1]: int(x.split()[2]) for x in lines if x.startswith("suite ")}
        self.assertEqual(len(suites), 3)
        self.assertEqual(suites["tests/a"], 2)

    def test_the_summary_names_every_suite_a_file_can_belong_to(self):
        for rel in ("tests/b/test_b.py", "pkg/tests/test_c.py", "tests/top_test.py", "pkg/fake_d.py"):
            self.put(rel, SLEEPING)
        _, out, _ = self.lint("--summary")
        self.assertEqual(sorted(x.split()[1] for x in out.splitlines() if x.startswith("suite ")), ["pkg", "tests", "tests/b"])

    def test_files_named_on_the_command_line_are_linted_wherever_they_are(self):
        other = self.put("elsewhere/plain.py", SLEEPING)
        code, out, _ = run(str(other))
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines()[-1], "TIMING-WAITS 1")

    def test_the_jobs_option_gives_the_same_findings_as_the_default(self):
        for i in range(70):
            self.put("tests/s%d/test_x.py" % i, SLEEPING)
        self.assertEqual(self.lint("--jobs", "1"), self.lint("--jobs", "3"))
        self.assertEqual(self.lint("--jobs", "3")[1].splitlines()[-1], "TIMING-WAITS 70")

    def test_help_prints_the_rules(self):
        code, out, _ = run("--help")
        self.assertEqual(code, 0)
        self.assertIn("safety-deadline:", out)

    def test_the_command_line_runs_end_to_end(self):
        self.put("tests/a/test_a.py", SLEEPING)
        proc = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root)], capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stdout), (1, "tests/a/test_a.py:2 fixed-sleep " + SLEEP + "(1)\nTIMING-WAITS 1\n"))

    def test_real_clock_marker_excuses_only_one_wait_with_non_empty_reason(self):
        # Same line or comment-only line directly above excuses that wait; empty reason, two lines above,
        # a trailing comment on a code line above, multiple sleeps on one line, strings pretending to be
        # comments, and a second wait below one comment line must still fail.
        sl = "s" "leep"
        ar = "assert" "Raises"
        self.put("tests/a/test_rc.py", "\n".join([
            "import subprocess, time",
            f"time.{sl}(1)  # real-clock: deliberate kernel wait",                 # line 2: ok (same line)
            f"time.{sl}(2)",                                                      # line 3: FAIL (line 2 was code, not comment-only!)
            "# real-clock: deliberate wait on next line",                         # line 4: comment-only
            f"time.{sl}(3)",                                                      # line 5: ok (directly below comment-only)
            f"time.{sl}(4)",                                                      # line 6: FAIL (one reason excuses one wait)
            "# real-clock: too far above",                                        # line 7
            "",                                                                   # line 8
            f"time.{sl}(5)",                                                      # line 9: FAIL (two lines above)
            f"time.{sl}(6)  # real-clock:",                                       # line 10: FAIL (empty reason)
            f"time.{sl}(7)  # real-clock:   ",                                    # line 11: FAIL (whitespace-only reason)
            f"with self.{ar}(subprocess.Timeout" "Expired):  # real-clock: real timeout",  # line 12: ok
            "self.assertLess(time.mono" "tonic() - started, 3)  # real-clock: timing check",    # line 13: ok
            f"time.{sl}(8); time.{sl}(9)  # real-clock: only one wait allowed",  # line 14: FAIL (2 waits on one line)
            f"print('# real-clock: inside string'); time.{sl}(10)",               # line 15: FAIL (marker in string, not comment)
        ]) + "\n")
        self.put("tests/a/test_rc.sh", "\n".join([
            "#!/bin/sh",
            f"{sl} 1  # real-clock: one shell wait",                              # line 2: ok
            f"{sl} 1; {sl} 2  # real-clock: wait for first tick",                 # line 3: FAIL (2 sleeps on one line)
        ]) + "\n")
        code, out, _ = self.lint()
        self.assertEqual(code, 1)
        by_file = {}
        for line in out.splitlines():
            m = FINDING.match(line)
            if m:
                by_file.setdefault(m["path"], set()).add((int(m["line"]), m["kind"]))
        self.assertEqual(by_file["tests/a/test_rc.py"], {
            (3, "fixed-sleep"), (6, "fixed-sleep"), (9, "fixed-sleep"),
            (10, "fixed-sleep"), (11, "fixed-sleep"), (14, "fixed-sleep"), (15, "fixed-sleep"),
        })
        self.assertEqual(by_file["tests/a/test_rc.sh"], {(3, "fixed-sleep")})

    def test_real_clock_marker_in_js_and_block_comments(self):
        st = "setTime" "out"
        self.put("tests/a/a.test.mjs", "\n".join([
            f"/* real-clock: deliberate delay */ await new Promise((r) => {st}(r, 5));",  # line 1: ok (same line)
            f"await new Promise((r) => {st}(r, 6));",                                     # line 2: FAIL (line 1 had code after */)
            "// real-clock: deliberate delay",                                             # line 3: comment-only
            f"await new Promise((r) => {st}(r, 7));",                                     # line 4: ok
            f"await new Promise((r) => {st}(r, 8));  /* real-clock:   */",                # line 5: FAIL (empty block comment)
            f"const u = 'https://real-clock:nope'; await new Promise((r) => {st}(r, 9));",  # line 6: FAIL (URL, not comment)
            f"{st}(() => console.log('# real-clock: tick'), 1000);",                       # line 7: FAIL (string, not comment)
        ]) + "\n")
        code, out, _ = self.lint()
        self.assertEqual(code, 1)
        self.assertEqual(found(out), {(2, "fixed-sleep"), (5, "fixed-sleep"), (6, "fixed-sleep"), (7, "fixed-sleep")})

    def test_full_path_and_subprocess_sleep_calls_are_caught_without_false_positives(self):
        sl = "s" "leep"
        ev = "Event"
        self.put("tests/a/test_sub.py", "\n".join([
            "import asyncio, subprocess, threading",
            f'subprocess.run(["{sl}", str(seconds)])',            # line 2: FAIL (computed duration)
            f'subprocess.Popen(["/bin/{sl}", "5"])',              # line 3: FAIL (full path)
            f'subprocess.Popen(["/usr/bin/{sl}", "5"])',          # line 4: FAIL (full path)
            f'cmd = "exec /bin/{sl} 8"',                          # line 5: FAIL (shell string full path)
            f'subprocess.Popen(["{sl}", "infinity"])',            # line 6: ok (infinity)
            f'subprocess.Popen(["{sl}", "0"])',                   # line 7: ok (zero)
            f'self.assertEqual(c["command"], ["{sl}", "86400"])', # line 8: ok (data assertion, not subprocess call)
            f'await asyncio.create_subprocess_exec("{sl}", "5")', # line 9: FAIL (positional async subprocess)
            "subprocess.run(",                                     # line 10: FAIL (multi-line subprocess call)
            f'    ["{sl}", "5"],',                                # line 11
            ")",                                                   # line 12
            f'self.run_kgate("--", "{sl}", "5")',                 # line 13: FAIL (helper-forwarded -- sleep)
            f'self.run_sh(argv=("{sl}", "1"))',                   # line 14: FAIL (helper-forwarded argv=sleep)
            f"threading.{ev}().wait(delay)",                       # line 15: FAIL (unreferenced Event().wait)
            f'tools = ("rm", "{sl}", "tr")',                      # line 16: ok (tool list, not sleep argv)
        ]) + "\n")
        self.put("tests/a/test_sh.sh", f"#!/bin/sh\n/bin/{sl} 5\n/usr/bin/{sl} \"$n\"\n/bin/{sl} infinity\n")
        self.put("tests/a/test_js_sh.test.ts", "\n".join([
            f'runPlaybook("{sl} 5; echo late");',                 # line 1: FAIL (shell sleep inside TS string)
            f'runPlaybook("exec {sl} 600");',                     # line 2: FAIL (exec sleep inside TS string)
            f'// comment mentioning {sl} 5',                      # line 3: ok (comment)
        ]) + "\n")
        code, out, _ = self.lint()
        self.assertEqual(code, 1)
        by_file = {}
        for line in out.splitlines():
            m = FINDING.match(line)
            if m:
                by_file.setdefault(m["path"], set()).add((int(m["line"]), m["kind"]))
        self.assertEqual(by_file["tests/a/test_sub.py"], {
            (2, "fixed-sleep"), (3, "fixed-sleep"), (4, "fixed-sleep"), (5, "fixed-sleep"),
            (9, "fixed-sleep"), (10, "fixed-sleep"), (13, "fixed-sleep"), (14, "fixed-sleep"), (15, "fixed-sleep"),
        })
        self.assertEqual(by_file["tests/a/test_sh.sh"], {(2, "fixed-sleep"), (3, "fixed-sleep")})
        self.assertEqual(by_file["tests/a/test_js_sh.test.ts"], {(1, "fixed-sleep"), (2, "fixed-sleep")})

    def test_write_baseline_preserves_comments_for_kept_entries_and_drops_cleared_ones(self):
        self.put("tests/a/test_keep.py", SLEEPING)
        self.put("tests/a/test_gone.py", "x = 1\n")
        base = self.root / "baseline.txt"
        base.write_text(
            "# Timing waits baseline (old header)\n"
            "# Regenerate with: ...\n"
            "# keep-reason: deliberate wait that stays\n"
            "1 tests/a/test_keep.py fixed-sleep " + SLEEP + "(1)\n"
            "# gone-reason: old wait that was cleared\n"
            "1 tests/a/test_gone.py fixed-sleep " + SLEEP + "(1)\n"
        )
        code, _out, _err = self.lint("--baseline", str(base), "--write-baseline")
        self.assertEqual(code, 0)
        text = base.read_text()
        self.assertIn("# keep-reason: deliberate wait that stays\n1 tests/a/test_keep.py fixed-sleep " + SLEEP + "(1)\n", text)
        self.assertNotIn("gone-reason", text)
        self.assertNotIn("test_gone.py", text)

    def test_safety_deadline_recognizes_unittest_asserts_after_loop_and_multiline_defs(self):
        sl = "s" "leep"
        mono = "time.mono" "tonic"
        self.put("tests/a/test_loud.py", "\n".join([
            "import time",
            "def multi(",
            "    a,",
            "    b,",
            "):",
            f"    end = {mono}() + 5",
            f"    while {mono}() < end:  # safety-deadline: hang guard inside multiline def",
            f"        time.{sl}(0.05)",
            "    raise RuntimeError('timed out')",
            "",
            "def test_assert_methods_after_loop(self):",
            f"    end = {mono}() + 5",
            f"    while {mono}() < end:  # safety-deadline: hang guard checked by assertTrue",
            f"        time.{sl}(0.05)",
            "    self.assertTrue(ready)",
            "",
            "def test_assert_inside_loop_is_still_quiet_deadline(self):",
            f"    end = {mono}() + 5",
            f"    while {mono}() < end:  # safety-deadline: unrelated in-loop assert must not hide silent timeout",
            "        self.assertIsNone(proc.poll())",
            "        if ready():",
            "            break",
            f"        time.{sl}(0.05)",
        ]) + "\n")
        code, out, _ = self.lint()
        self.assertEqual(code, 1)
        self.assertEqual(found(out), {(19, "quiet-deadline")})

    def test_this_test_file_follows_the_rules(self):
        code, out, _ = run(str(Path(__file__)))
        self.assertEqual((code, out), (0, "TIMING-WAITS 0\n"))


if __name__ == "__main__":
    unittest.main()
