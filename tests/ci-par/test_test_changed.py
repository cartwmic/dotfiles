"""scripts/test-changed: it picks the suites a change can affect, runs them, never runs fewer without saying so, and logs each run."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAIL = "import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail('marker-from-bad')\n"
RUNNER = """#!/bin/sh
echo FULL-SUITE-RAN
exit "${FULL_EXIT:-0}"
: <<'NOTRUN'
node --test tests/nodes/a.test.mjs
node --experimental-strip-types --test \\
  ext/axon/index.test.ts ext/other/index.test.ts
python3 scripts/ci-par.py \\
  tests/alpha \\
  tests/beta \\
  tests/libs \\
  tests/support \\
  tests/skillish \\
  --per-test tests/heavy \\
  'tools/gamma:test_*.py' || status=1
(cd tests/kgateish && exec python3 -m unittest -v $ids) >"$logs/k.log" 2>&1 &
python3 -m unittest discover -s tests/lazy -v >"$logs/l.log" 2>&1 &
python3 scripts/ci-par.py --shards 4 tests/kgateish --hold-file "$timing" || status=1
NOTRUN
"""
FILES = {
    "dot_local/bin/executable_alpha-tool": "#!/usr/bin/env python3\nprint(1)\n",
    "dot_local/bin/executable_orphan": "#!/bin/sh\n:\n",
    "dot_local/bin/executable_kg": "#!/bin/sh\n:\n",
    "dot_local/bin/executable_lz": "#!/bin/sh\n:\n",
    "dot_zsh_plugins.txt": "plugin\n",
    "tests/support/shared_lib.py": "X = 1\n",
    "tests/libs/helper_lib.py": "X = 1\n",
    "tests/libs/test_libs.py": PASS,
    "tests/alpha/test_alpha.py": PASS + "# covers executable_alpha-tool\n",
    "tests/beta/test_beta.py": PASS + "import helper_lib\n# reads ref.md\n",
    "tests/heavy/test_heavy.py": PASS,
    "tests/skillish/test_skill.py": PASS,
    "tests/kgateish/test_k.py": PASS + "# covers executable_kg\n",
    "tests/lazy/test_l.py": PASS + "# covers executable_lz\n",
    "tests/nodes/a.test.mjs": "// covers pi_thing.mjs\n",
    "tests/nodes/pi_thing.mjs": "export {}\n",
    "ext/axon/index.ts": "export {}\n",
    "ext/axon/index.test.ts": "// covers ext/axon/index.ts\n",
    "ext/other/index.ts": "export {}\n",
    "ext/other/index.test.ts": "// covers ext/other/index.ts\n",
    "tools/gamma/test_gamma.py": PASS,
    "docs/notes.md": "words\n",
    "skills/skillish/references/ref.md": "ref\n",
    "skills/skillish/SKILL.md": "skill\n",
}


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True)


class TestChanged(unittest.TestCase):
    template = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.template = Path(cls.tmp.name) / "template"
        for name in ("test-changed", "check-untested-hunks.py", "commit_range.py", "ci-par.py"):
            (cls.template / "scripts").mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / "scripts" / name, cls.template / "scripts" / name)
        (cls.template / "scripts/ci-linux.sh").write_text(RUNNER)
        (cls.template / "scripts/test-changed-seconds.txt").write_text("# comment\ntests/slowpoke 90\ntests/alpha 5\n")
        for name, text in FILES.items():
            (cls.template / name).parent.mkdir(parents=True, exist_ok=True)
            (cls.template / name).write_text(text)
        git(cls.template, "init", "-q", "-b", "main")
        git(cls.template, "add", "-A")
        git(cls.template, "commit", "-q", "-m", "seed")

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=self.tmp.name))
        shutil.rmtree(self.root)
        shutil.copytree(self.template, self.root, symlinks=True)
        self.state = Path(tempfile.mkdtemp(dir=self.tmp.name))

    def run_it(self, *args):
        env = {**os.environ, "XDG_STATE_HOME": str(self.state)}
        return subprocess.run([sys.executable, "scripts/test-changed", *args], cwd=self.root, capture_output=True, text=True, timeout=120, env=env)

    def log(self):
        path = self.state / "test-changed/runs.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def edit(self, name, text=None):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text is not None else (path.read_text() + "\n# edit\n" if path.exists() else "x\n"))

    def test_a_changed_script_selects_only_the_suite_whose_test_names_it(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tests/alpha", r.stdout)
        self.assertNotIn("tests/beta", r.stdout)
        self.assertIn("1 suite(s) selected, 1 run, 0 skipped as slow, 0 only in the merge check", r.stdout)

    def test_a_changed_file_in_a_suite_folder_selects_that_suite_and_the_suites_that_import_it(self):
        self.edit("tests/libs/helper_lib.py")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("tests/libs", r.stdout)
        self.assertIn("tests/beta", r.stdout)
        self.assertNotIn("tests/alpha", r.stdout)

    def test_a_shared_file_is_refused_not_answered_with_a_few_suites_and_the_full_command_is_named(self):
        for name in ("tests/support/shared_lib.py", "scripts/ci-linux.sh", "scripts/test-changed", ".github/workflows/ci.yml", ".chezmoiignore"):
            with self.subTest(name):
                self.setUp()
                self.edit(name)
                for args in (("--list", "main"), ("main",)):
                    r = self.run_it(*args)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn("shared file changed: " + name, r.stdout)
                    self.assertIn("Run the whole check: scripts/ci-linux.sh", r.stdout)
                    self.assertNotIn("suite(s) selected", r.stdout)

    def test_a_file_no_suite_holds_names_or_is_named_for_is_refused_whatever_its_type(self):
        for name in ("dot_local/bin/executable_orphan", "docs/notes.md", "dot_zsh_plugins.txt"):
            with self.subTest(name):
                self.setUp()
                self.edit(name)
                r = self.run_it("main")
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("no suite holds or names it: " + name, r.stdout)
                self.assertIn("Run the whole check: scripts/ci-linux.sh", r.stdout)

    def test_a_file_under_a_folder_named_like_a_suite_selects_that_suite_even_when_another_suite_names_it(self):
        self.edit("skills/skillish/references/ref.md")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("tests/skillish", r.stdout)
        self.assertIn("tests/beta", r.stdout, "beta's test names ref.md, so it is selected too; the folder rule must not be a fallback")
        self.edit("skills/skillish/SKILL.md")
        r = self.run_it("--list", "main")
        self.assertIn("tests/skillish", r.stdout)

    def test_list_prints_the_selection_rule_the_script_uses(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        r = self.run_it("--list", "main")
        mod = load_module()
        self.assertIn(mod.RULE, r.stdout)
        self.assertIn("sits under a folder named for the suite", r.stdout)

    def test_a_generic_file_name_is_matched_by_its_folder_so_one_index_ts_does_not_select_every_index_test(self):
        self.edit("ext/axon/index.ts")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("ext/axon", r.stdout)
        self.assertNotIn("ext/other", r.stdout)

    def test_the_suites_that_only_the_merge_check_runs_are_selectable_and_named_not_run_here(self):
        for name, folder in (("dot_local/bin/executable_kg", "tests/kgateish"), ("dot_local/bin/executable_lz", "tests/lazy"),
                             ("ext/axon/index.ts", "ext/axon"), ("tests/nodes/pi_thing.mjs", "tests/nodes")):
            with self.subTest(name):
                self.setUp()
                self.edit(name)
                r = self.run_it("main")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(folder, r.stdout)
                self.assertEqual(r.stdout.count("!! NOT RUN HERE: " + folder), 1, r.stdout)  # nothing ran, so the banner is already last
                self.assertIn("!!   the merge check (CI `tests`) runs every suite: scripts/ci-linux.sh", r.stdout)
                self.assertEqual(r.stdout.rstrip().splitlines()[-1], "!!   the merge check (CI `tests`) runs every suite: scripts/ci-linux.sh")

    def test_a_new_untracked_file_counts(self):
        self.edit("tests/alpha/test_new.py", PASS)
        r = self.run_it("--list", "main")
        self.assertIn("tests/alpha", r.stdout)
        self.assertIn("tests/alpha/test_new.py", r.stdout)

    def test_a_passing_selection_exits_0_and_a_failing_one_exits_1_with_the_failure_printed(self):
        self.edit("tests/alpha/test_alpha.py", PASS + "# edited\n")
        ok = self.run_it("main")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.edit("tests/beta/test_beta.py", FAIL)
        bad = self.run_it("main")
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("marker-from-bad", bad.stdout + bad.stderr)

    def test_a_pattern_suite_and_a_per_test_suite_run_with_their_ci_arguments(self):
        self.edit("tools/gamma/test_gamma.py", PASS + "# edited\n")
        self.edit("tests/heavy/test_heavy.py", PASS + "# edited\n")
        r = self.run_it("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tools/gamma", r.stdout)
        self.assertIn("tests/heavy", r.stdout)

    def slowpoke(self, text):
        (self.root / "tests/slowpoke").mkdir()
        (self.root / "tests/slowpoke/test_slow.py").write_text(text)
        runner = (self.root / "scripts/ci-linux.sh").read_text().replace("  tests/beta \\\n", "  tests/beta \\\n  tests/slowpoke \\\n")
        (self.root / "scripts/ci-linux.sh").write_text(runner)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "slowpoke")

    def test_a_selected_suite_over_the_limit_is_skipped_and_named_and_slow_runs_it(self):
        self.slowpoke(FAIL)
        self.edit("tests/slowpoke/test_slow.py", FAIL + "# edited\n")
        skipped = self.run_it("main")
        self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
        self.assertIn("!! NOT RUN, SLOW: tests/slowpoke (90 s)", skipped.stdout)
        self.assertIn("scripts/test-changed --slow", skipped.stdout)
        self.assertIn("1 suite(s) selected, 0 run, 1 skipped as slow", skipped.stdout)
        ran = self.run_it("--slow", "main")
        self.assertEqual(ran.returncode, 1, ran.stdout + ran.stderr)
        self.assertIn("marker-from-bad", ran.stdout + ran.stderr)

    def test_the_skipped_slow_suites_are_a_banner_with_the_slow_command_before_the_run_and_again_as_the_last_lines(self):
        self.slowpoke(PASS + "# covers executable_alpha-tool\n")
        self.edit("dot_local/bin/executable_alpha-tool", "#!/usr/bin/env python3\nprint(3)\n")
        r = self.run_it("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        banner = "!! NOT RUN, SLOW: tests/slowpoke (90 s)"
        self.assertEqual(r.stdout.count(banner), 2, r.stdout)
        self.assertEqual(r.stdout.rstrip().splitlines()[-3:], [banner, "!!   run them too:  scripts/test-changed --slow", "!!   the merge check (CI `tests`) runs every suite: scripts/ci-linux.sh"])
        self.assertLess(r.stdout.index(banner), r.stdout.index("tests/alpha:"), "the banner comes before the run as well")

    def test_every_call_appends_one_json_line_whatever_its_outcome_a_misused_call_too(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        calls = [("--list", "main"), ("main",), ("--slwo",), ("main", "extra")]
        for i, args in enumerate(calls, 1):
            self.run_it(*args)
            self.assertEqual(len(self.log()), i, "no line appended by %r" % (args,))
        self.edit("dot_local/bin/executable_orphan")
        self.run_it("main")
        lines = self.log()
        self.assertEqual([line["outcome"] for line in lines], ["listed", "passed", "misused", "misused", "refused"])
        self.assertEqual(lines[0]["selected"], ["tests/alpha"])
        self.assertEqual(lines[2]["args"], ["--slwo"])
        self.assertEqual(lines[3]["args"], ["main", "extra"])
        self.assertEqual(lines[4]["unmapped"], ["dot_local/bin/executable_orphan"])
        self.assertEqual(lines[4]["exit"], 2)
        self.assertRegex(lines[0]["head"], r"^[0-9a-f]{40}$")
        self.assertTrue(all("ts" in line for line in lines))

    def test_a_run_that_passes_and_one_that_fails_are_logged_with_their_exit_code_and_seconds(self):
        self.edit("tests/alpha/test_alpha.py", PASS + "# edited\n")
        self.run_it("main")
        self.edit("tests/beta/test_beta.py", FAIL)
        self.run_it("main")
        done = [(line["outcome"], line["exit"]) for line in self.log()]
        self.assertEqual(done, [("passed", 0), ("failed", 1)])
        self.assertTrue(all(isinstance(line["seconds"], float) for line in self.log()))

    def test_a_mistyped_flag_or_a_second_base_prints_usage_and_exits_2_not_a_traceback(self):
        for args in (("--slwo",), ("main", "extra"), ("-x",)):
            r = self.run_it(*args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("usage: scripts/test-changed [--list] [--slow] [BASE]", r.stdout)
            self.assertNotIn("Traceback", r.stdout + r.stderr)
        r = self.run_it("--list", "no-such-ref")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage: scripts/test-changed", r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_an_unwritable_log_is_said_and_does_not_fail_the_run(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        blocker = self.state / "test-changed"
        blocker.write_text("a file where the folder should be")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("could not write the run log", r.stderr)

    def run_ci(self, *args, env=None):
        out = self.state / "gh-output"
        page = self.state / "gh-summary"
        extra = {"GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(page), **(env or {})}
        r = subprocess.run([sys.executable, "scripts/test-changed", "--ci", *args], cwd=self.root, capture_output=True, text=True, timeout=120,
                           env={**os.environ, "XDG_STATE_HOME": str(self.state), **extra})
        return r, (out.read_text() if out.exists() else ""), (page.read_text() if page.exists() else "")

    def test_ci_runs_only_the_suites_the_change_selects_prints_the_rest_as_left_out_and_does_not_run_the_whole_suite(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        r, out, page = self.run_ci("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FULL-SUITE-RAN", r.stdout)
        self.assertIn("1 suite(s) run,", r.stdout)
        self.assertIn("left out because no changed file maps to them", r.stdout)
        self.assertIn("::group::the", r.stdout)
        self.assertIn("tests/beta", r.stdout.split("::group::")[1], "the left-out suites are named")
        self.assertIn("mode=selected\n", out)
        self.assertIn("Left out (", page)
        self.assertIn("tests/beta", page)
        self.assertEqual(self.log()[-1]["mode"], "ci")

    def test_ci_runs_a_slow_suite_too_and_fails_when_it_fails(self):
        self.slowpoke(FAIL)
        self.edit("tests/slowpoke/test_slow.py", FAIL + "# edited\n")
        r, out, _ = self.run_ci("main")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("marker-from-bad", r.stdout + r.stderr)
        self.assertNotIn("NOT RUN, SLOW", r.stdout)

    def test_ci_runs_the_whole_suite_and_says_why_when_it_cannot_map_the_change(self):
        cases = {
            "shared file": (lambda: self.edit(".github/workflows/ci.yml"), "!! WHOLE SUITE: shared file changed: .github/workflows/ci.yml"),
            "tests/support": (lambda: self.edit("tests/support/shared_lib.py"), "!! WHOLE SUITE: shared file changed: tests/support/shared_lib.py"),
            "no suite names it": (lambda: self.edit("dot_local/bin/executable_orphan"), "!! WHOLE SUITE: no suite holds or names it: dot_local/bin/executable_orphan"),
            "a suite only the whole check runs": (lambda: self.edit("dot_local/bin/executable_kg"), "!! WHOLE SUITE: suites that only the whole check runs: tests/kgateish"),
            "an empty selection": (lambda: None, "!! WHOLE SUITE: no suite is selected for this change"),
        }
        for name, (make, line) in cases.items():
            with self.subTest(name):
                self.setUp()
                make()
                r, out, page = self.run_ci("main")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(line, r.stdout)
                self.assertIn("FULL-SUITE-RAN", r.stdout)
                self.assertIn("mode=full\n", out)
                self.assertIn("The whole suite ran", page)
                self.assertEqual(self.log()[-1]["outcome"], "whole-suite")

    def test_ci_passes_on_the_whole_suites_result_and_never_on_an_empty_selection(self):
        self.edit(".github/workflows/ci.yml")
        r, _, _ = self.run_ci("main", env={"FULL_EXIT": "1"})
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("FULL-SUITE-RAN", r.stdout)
        r, _, _ = self.run_ci("no-such-ref")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("!! WHOLE SUITE: the change against no-such-ref cannot be read", r.stdout)
        self.assertIn("FULL-SUITE-RAN", r.stdout)

    def test_ci_list_says_what_it_would_do_and_runs_nothing(self):
        self.edit(".github/workflows/ci.yml")
        r, out, _ = self.run_ci("--list", "main")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("!! WHOLE SUITE: shared file changed", r.stdout)
        self.assertNotIn("FULL-SUITE-RAN", r.stdout)
        self.assertEqual(out, "")

    def test_ci_says_when_it_cannot_write_the_step_outputs_and_still_runs_the_suites(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        r, _, _ = self.run_ci("main", env={"GITHUB_OUTPUT": str(self.state), "GITHUB_STEP_SUMMARY": str(self.state)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("could not write the step outputs", r.stderr)

    def test_ci_needs_a_base_and_takes_no_slow(self):
        for args in ((), ("--slow", "main")):
            r, _, _ = self.run_ci(*args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("--ci needs the pull request's base and takes no --slow", r.stdout)
            self.assertIn("usage:", r.stdout)
        self.assertEqual([line["outcome"] for line in self.log()], ["misused", "misused"])

    def test_every_suite_in_the_seconds_file_is_a_suite_the_ci_runner_runs(self):
        mod = load_module()
        suites, apart = mod.ci_commands((REPO / "scripts/ci-linux.sh").read_text())
        seconds = mod.suite_seconds((REPO / "scripts/test-changed-seconds.txt").read_text())
        self.assertEqual(sorted(set(seconds) - set(suites)), [])

    def test_the_real_ci_runner_lists_every_kind_of_test_command_this_script_can_read(self):
        mod = load_module()
        suites, apart = mod.ci_commands((REPO / "scripts/ci-linux.sh").read_text())
        self.assertIn("tests/leak-guard", suites)
        self.assertEqual(suites["tests/heavy-gate"], "--per-test tests/heavy-gate")
        self.assertEqual(suites["dot_local/share/session-recap"], "dot_local/share/session-recap:test_*.py")
        self.assertEqual(apart["tests/kgate"], "tests that ci-linux.sh deals to shards")
        self.assertEqual(apart["tests/pi-mcp-lazy"], "a unittest run of its own")
        self.assertEqual(apart["dot_pi/private_agent/extensions/axon-playbook"], "node or bun tests")
        self.assertEqual(apart["tests/pi-patches"], "node or bun tests")
        self.assertEqual(set(suites) & set(apart), set())


def load_module():
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    loader = SourceFileLoader("test_changed", str(REPO / "scripts/test-changed"))
    mod = module_from_spec(spec_from_loader("test_changed", loader))
    loader.exec_module(mod)
    return mod


if __name__ == "__main__":
    unittest.main()
