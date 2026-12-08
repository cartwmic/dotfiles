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
UNITTEST_IDS = REPO / "scripts" / "unittest-ids.py"
CHECK = REPO / "scripts" / "check-test-ids.py"
JUNIT = '<testsuites><testsuite name="s"><testcase name="a"/>%s</testsuite></testsuites>'


def sidecar(folder, unit, ran, discovered=None, name="p1"):
    ids = [r[0] for r in ran]
    Path(folder, name + ".json").write_text(json.dumps({"unit": unit, "argv": ["x"], "discovered": ids if discovered is None else discovered, "ran": ran}))


def check(folder, skips="", platform="macos", extra=()):
    path = Path(folder, "skips.txt")
    path.write_text(skips)
    r = subprocess.run([sys.executable, str(CHECK), "--platform", platform, str(folder), "--skips", str(path), *extra], capture_output=True, text=True)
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
