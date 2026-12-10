"""scripts/unittest-ids.py records ids; scripts/check-test-ids.py fails on what it must: an empty folder, an omitted id, a duplicate, an unlisted skip, a missing junit file."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402  (check-test-ids.py after its first real start runs in this process: tests/support/inproc.py)
UNITTEST_IDS = REPO / "scripts" / "unittest-ids.py"
CHECK = REPO / "scripts" / "check-test-ids.py"
JUNIT = '<testsuites><testsuite name="s"><testcase name="a"/>%s</testsuite></testsuites>'


def sidecar(folder, unit, ran, discovered=None, name="p1"):
    ids = [r[0] for r in ran]
    Path(folder, name + ".json").write_text(json.dumps({"unit": unit, "argv": ["x"], "discovered": ids if discovered is None else discovered, "ran": ran}))


_STARTED = []


def check(folder, skips="", platform="macos", extra=()):
    path = Path(folder, "skips.txt")
    path.write_text(skips)
    argv = ["--platform", platform, str(folder), "--skips", str(path), *extra]
    if _STARTED:   # the first call starts the script for real; every later call runs it in this process with the same arguments and output
        r = inproc.run_script(CHECK, *argv, isolated=False)
    else:
        _STARTED.append(1)
        r = subprocess.run([sys.executable, str(CHECK), *argv], capture_output=True, text=True)
    return r.returncode, r.stdout


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "ids"
        self.dir.mkdir()
        self.addCleanup(self.tmp.cleanup)

    def test_a_clean_run_passes(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        rc, out = check(self.dir)
        self.assertEqual(rc, 0, out)

    def test_an_empty_folder_fails_instead_of_passing_vacuously(self):
        rc, out = check(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("no sidecar file", out)

    def test_an_id_discovered_but_not_run_fails(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]], discovered=["m.T.test_x", "m.T.test_lost"])
        rc, out = check(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("discovered but not run: tests/a::m.T.test_lost", out)

    def test_the_same_id_in_two_suites_is_fine_but_in_two_processes_of_one_suite_fails(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]], name="p1")
        sidecar(self.dir, "tests/b", [["m.T.test_x", "ok", ""]], name="p2")
        self.assertEqual(check(self.dir)[0], 0)
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]], name="p3")
        rc, out = check(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("run by two processes: tests/a::m.T.test_x", out)

    def test_an_unlisted_skip_fails_and_prints_the_line_to_paste(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "skipped", "needs a mac"]])
        rc, out = check(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("macos tests/a::m.T.test_x needs a mac", out)

    def test_a_listed_skip_passes_only_on_its_own_platform(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "skipped", "needs a mac"]])
        self.assertEqual(check(self.dir, "macos tests/a::m.T.test_x needs a mac\n")[0], 0)
        rc, out = check(self.dir, "linux tests/a::m.T.test_x needs a mac\n")
        self.assertEqual(rc, 1, "a skip listed for linux is not expected on macos")

    def test_a_listed_skip_that_ran_fails(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        rc, out = check(self.dir, "macos tests/a::m.T.test_x needs a mac\n")
        self.assertEqual(rc, 1)
        self.assertIn("did not skip", out)

    def test_linux_needs_its_three_junit_files_and_reads_their_skips(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        rc, out = check(self.dir, platform="linux")
        self.assertEqual(rc, 1)
        self.assertIn("node-isolated.xml is missing", out)
        for name in ("node-isolated.xml", "node-shared.xml", "bun.xml"):
            (self.dir / name).write_text(JUNIT % "")
        self.assertEqual(check(self.dir, platform="linux")[0], 0)
        (self.dir / "bun.xml").write_text(JUNIT % '<testcase name="b" classname="c" file="/x/f.test.ts"><skipped/></testcase>')
        rc, out = check(self.dir, platform="linux")
        self.assertEqual(rc, 1)
        self.assertIn("linux node::bun::f.test.ts::c::b skipped", out)
        (self.dir / "bun.xml").write_text("<testsuites/>")
        self.assertIn("holds no testcase", check(self.dir, platform="linux")[1])

    def test_same_named_test_in_two_extension_files_is_two_ids_and_a_repeat_is_flagged(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        (self.dir / "node-isolated.xml").write_text(JUNIT % "")
        (self.dir / "bun.xml").write_text(JUNIT % "")
        one = REPO / "dot_pi/private_agent/extensions/one/index.test.ts"
        two = REPO / "dot_pi/private_agent/extensions/two/index.test.ts"
        case = '<testcase name="registers" classname="test" file="%s"/>'
        dump = self.dir / "dump.txt"
        (self.dir / "node-shared.xml").write_text(JUNIT % (case % one + case % two))
        rc, out = check(self.dir, platform="linux", extra=["--dump", str(dump)])
        self.assertEqual(rc, 0, out)
        ids = dump.read_text().split("\n")
        self.assertIn("node::node-shared::dot_pi/private_agent/extensions/one/index.test.ts::test::registers", ids)
        self.assertIn("node::node-shared::dot_pi/private_agent/extensions/two/index.test.ts::test::registers", ids)
        (self.dir / "node-shared.xml").write_text(JUNIT % (case % one + case % one))
        rc, out = check(self.dir, platform="linux")
        self.assertEqual(rc, 1)
        self.assertIn("run twice (same junit id)", out)

    def test_relative_junit_file_paths_keep_their_directory(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        for name in ("node-isolated.xml", "node-shared.xml"):
            (self.dir / name).write_text(JUNIT % "")
        case = '<testcase name="registers" classname="test" file="%s"/>'
        (self.dir / "bun.xml").write_text(JUNIT % (case % "dot_pi/private_agent/extensions/one/index.test.ts" + case % "dot_pi/private_agent/extensions/two/index.test.ts"))
        dump = self.dir / "dump.txt"
        rc, out = check(self.dir, platform="linux", extra=["--dump", str(dump)])
        self.assertEqual(rc, 0, out)
        ids = dump.read_text().split("\n")
        self.assertIn("node::bun::dot_pi/private_agent/extensions/one/index.test.ts::test::registers", ids)
        self.assertIn("node::bun::dot_pi/private_agent/extensions/two/index.test.ts::test::registers", ids)

    def test_a_node_test_name_with_spaces_is_one_word_so_it_can_be_listed(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        for name in ("node-isolated.xml", "node-shared.xml"):
            (self.dir / name).write_text(JUNIT % "")
        (self.dir / "bun.xml").write_text(JUNIT % '<testcase name="two words" classname="c" file="/x/f.test.ts"><skipped/></testcase>')
        listed = "linux node::bun::f.test.ts::c::two_words skipped\n"
        self.assertEqual(check(self.dir, listed, platform="linux")[0], 0)

    def test_a_baseline_id_that_was_not_run_fails(self):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        base = self.dir / "base.txt"
        base.write_text("tests/a::m.T.test_x\ntests/a::m.T.test_gone\n")
        rc, out = check(self.dir, extra=["--baseline", str(base)])
        self.assertEqual(rc, 1)
        self.assertIn("in the baseline, not run: tests/a::m.T.test_gone", out)


    def moved_case(self, rows, other_ids, baseline="tests/a::m.T.test_x\ntests/a::m.T.test_moved\n"):
        sidecar(self.dir, "tests/a", [["m.T.test_x", "ok", ""]])
        base, moved, other = self.dir / "base.txt", self.dir / "moved.txt", self.dir / "other.txt"
        base.write_text(baseline)
        moved.write_text(rows)
        other.write_text(other_ids)
        return check(self.dir, extra=["--baseline", str(base), "--moved", str(moved), "--other-dump", str(other)])

    def test_a_moved_test_is_forgiven_only_when_the_other_platform_ran_it(self):
        row = "tests/a::m.T.test_moved macos linux owner decision 4\n"
        rc, out = self.moved_case(row, "tests/a::m.T.test_moved\n")
        self.assertEqual(rc, 0, out)
        rc, out = self.moved_case(row, "tests/a::m.T.something_else\n")
        self.assertEqual(rc, 1)
        self.assertIn("moved to linux but not run there: tests/a::m.T.test_moved", out)

    def test_a_missing_test_with_no_move_row_still_fails_and_a_stale_row_fails(self):
        rc, out = self.moved_case("# no moves\n", "")
        self.assertEqual(rc, 1)
        self.assertIn("in the baseline, not run: tests/a::m.T.test_moved", out)
        rc, out = self.moved_case("tests/a::m.T.nowhere macos linux was never there\n", "tests/a::m.T.nowhere\n", baseline="tests/a::m.T.test_x\n")
        self.assertEqual(rc, 1)
        self.assertIn("stale row", out)

    def test_a_row_that_moves_a_test_to_this_platform_needs_it_run_here(self):
        rc, out = self.moved_case("tests/a::m.T.test_new linux macos owner decision 4\n", "", baseline="tests/a::m.T.test_x\n")
        self.assertEqual(rc, 1)
        self.assertIn("moved here from linux but not run here: tests/a::m.T.test_new", out)

    def test_a_bad_moved_row_is_misuse(self):
        rc, out = self.moved_case("tests/a::m.T.test_moved macos macos same platform\n", "")
        self.assertEqual(rc, 2)


class UnittestIdsTest(unittest.TestCase):
    def test_it_prints_what_unittest_prints_records_the_ids_and_hides_the_folder_from_test_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            suite = Path(tmp) / "suite"
            suite.mkdir()
            (suite / "test_one.py").write_text(textwrap.dedent("""
                import os, unittest
                class T(unittest.TestCase):
                    def test_env_is_hidden(self):
                        self.assertNotIn("CI_IDS_DIR", os.environ)
                    @unittest.skip("not today")
                    def test_skipped(self):
                        pass
                """))
            ids = Path(tmp) / "ids"
            env = dict(os.environ, CI_IDS_DIR=str(ids))
            r = subprocess.run([sys.executable, str(UNITTEST_IDS), "discover", "-s", "suite", "-v"], cwd=tmp, env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Ran 2 tests", r.stderr)
            self.assertIn("OK (skipped=1)", r.stderr)
            (side,) = [json.loads(p.read_text()) for p in ids.glob("*.json")]
            self.assertEqual(sorted(side["discovered"]), ["test_one.T.test_env_is_hidden", "test_one.T.test_skipped"])
            self.assertIn(["test_one.T.test_skipped", "skipped", "not today"], side["ran"])
            stock = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "suite", "-v"], cwd=tmp, capture_output=True, text=True)
            plain = subprocess.run([sys.executable, str(UNITTEST_IDS), "discover", "-s", "suite", "-v"], cwd=tmp, capture_output=True, text=True)
            strip = lambda s: "\n".join(line for line in s.splitlines() if not line.startswith("Ran "))
            self.assertEqual(strip(stock.stderr), strip(plain.stderr), "without CI_IDS_DIR the output is stock unittest's")

    def test_a_failing_test_gives_the_same_exit_code_as_unittest(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "test_bad.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail('x')\n")
            env = dict(os.environ, CI_IDS_DIR=str(Path(tmp) / "ids"))
            r = subprocess.run([sys.executable, str(UNITTEST_IDS), "discover", "-s", "."], cwd=tmp, env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertIn("FAILED (failures=1)", r.stderr)


if __name__ == "__main__":
    unittest.main()
