"""scripts/test-changed: it picks the suites a change can affect, runs them, never runs fewer without saying so, and logs each run."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import gitcopy  # noqa: E402
import inproc  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAIL = "import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail('marker-from-bad')\n"
RUNNER = """#!/bin/sh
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
    "tests/alpha/test_literal.py": PASS + "# reads a+b[1].data and folder (v2)/index.ts\n",
    "tests/beta/test_boundary.py": PASS + "# reads pre-a+b[1].data and folder v2/index.ts\n",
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
        for name in ("test-changed", "ci-par.py", "ci-par-fork.py", "ci-par-suites.py"):
            (cls.template / "scripts").mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / "scripts" / name, cls.template / "scripts" / name)
        (cls.template / "scripts/ci-linux.sh").write_text(RUNNER)
        (cls.template / "scripts/test-changed-seconds.txt").write_text("# comment\ntests/slowpoke 90\ntests/alpha 5\n")
        for name, text in FILES.items():
            (cls.template / name).parent.mkdir(parents=True, exist_ok=True)
            (cls.template / name).write_text(text)
        import runpy
        runpy.run_path(str(Path(__file__).with_name("selector_fixture.py")))["install_fixture"](cls.template)
        git(cls.template, "init", "-q", "-b", "main")
        git(cls.template, "add", "-A")
        git(cls.template, "commit", "-q", "-m", "seed")

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=self.tmp.name))
        shutil.rmtree(self.root)
        if os.environ.get("CI_OLD_SUITE") == "1":
            shutil.copytree(self.template, self.root, symlinks=True)
        else:
            gitcopy.copytree(self.template, self.root)
        self.state = Path(tempfile.mkdtemp(dir=self.tmp.name))

    def run_it(self, *args):
        env = {**os.environ, "XDG_STATE_HOME": str(self.state)}
        if hasattr(self, "download"):
            env.update(CI_TOOL_BASE_URL=self.download.as_uri(), XDG_CACHE_HOME=str(self.state / "cache"))
        if os.environ.get("CI_OLD_SUITE") == "1" or "--list" not in args:
            return subprocess.run([sys.executable, "scripts/test-changed", *args], cwd=self.root, capture_output=True, text=True, timeout=120, env=env)
        return inproc.run(self.root / "scripts/test-changed", *args, cwd=self.root, env=env, command="test-changed", timeout=120, isolated=False)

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
        self.assertEqual(self.log()[-1]["selector"], "blood" if os.environ.get("TEST_CHANGED_FIXTURE") else "python")
        self.assertIn("1 suite(s) selected, 1 run, 0 skipped as slow, 0 only in the merge check", r.stdout)

    def test_literal_punctuation_after_stripping_prefixes_and_for_generic_paths(self):
        for path in ("bin/private_executable_a+b[1].data.py.tmpl", "docs/folder (v2)/index.ts"):
            with self.subTest(path):
                self.setUp()
                self.edit(path)
                result = self.run_it("--list", "main")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("tests/alpha", result.stdout)
                self.assertNotIn("tests/beta", result.stdout)

    @unittest.skipUnless(os.environ.get("TEST_CHANGED_FIXTURE"), "needs the compiled selector")
    def test_failed_download_retries_and_damaged_cache_is_never_run(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        self.download = self.state / "release"
        name, tag, _, repo, filename, digest, _ = (self.root / "scripts/ci-tool-pins.txt").read_text().split()
        archive = self.download / repo / "releases/download" / tag / filename
        archive.parent.mkdir(parents=True)
        good = Path(os.environ["XDG_CACHE_HOME"]) / "blood" / name / f"{digest}.tar.gz"
        cache = self.state / "cache/blood" / name / good.name
        original = self.run_it("--list", "main")
        self.assertEqual(original.returncode, 0, original.stderr)
        self.assertEqual(self.log()[-1]["selector"], "python")
        for data, route in [(b"changed", "python"), (good.read_bytes(), "blood"),
                            (b"changed", "python"), (good.read_bytes(), "blood")]:
            if cache.exists():
                cache.write_bytes(b"damaged")
            archive.write_bytes(data)
            result = self.run_it("--list", "main")
            self.assertEqual((result.stdout, result.stderr, result.returncode), (original.stdout, original.stderr, 0))
            self.assertEqual(self.log()[-1]["selector"], route, self.log()[-1])
        archive.unlink()
        self.run_it("--list", "main")
        self.assertEqual(self.log()[-1]["selector"], "blood")

    @unittest.skipUnless(os.environ.get("TEST_CHANGED_FIXTURE"), "needs the compiled selector")
    def test_staging_refusals_stop_before_selection(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        for event in ("open", "os.chmod"):
            for flag in ("--list", "--plain"):
                with self.subTest(event=event, flag=flag):
                    code = """
import runpy, sys
event, flag = sys.argv[1:]
def protect(name, args):
    if name == event and str(args[0]).endswith("/test-changed") and (name == "os.chmod" or args[1] == "w"):
        raise PermissionError("blocked by policy")
sys.addaudithook(protect)
sys.argv = ["scripts/test-changed", flag, "main"]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
                    r = subprocess.run([sys.executable, "-IB", "-c", code, event, flag],
                                       cwd=self.root, text=True, capture_output=True,
                                       env=dict(os.environ, XDG_STATE_HOME=str(self.state)))
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(r.stdout, "")
                    self.assertIn("Report this failure", r.stderr)
                    self.assertIn("blocked by policy", self.log()[-1]["selector_error"])
                    self.assertEqual(self.log()[-1]["outcome"], "refused")

    def test_installer_edit_still_selects_tests_that_name_it(self):
        self.edit("tests/alpha/test_literal.py", "# blood.py")
        git(self.root, "commit", "-qm", "installer test", "tests/alpha/test_literal.py")
        self.edit("scripts/blood.py", "# update\n" + (REPO / "scripts/blood.py").read_text())
        result = self.run_it("--list", "main")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("tests/alpha", result.stdout)

    @unittest.skipUnless(os.environ.get("TEST_CHANGED_FIXTURE"), "needs the compiled selector")
    def test_next_update_retries_a_failed_download_before_an_offline_listing(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        self.download = self.state / "release"
        name, tag, _, repo, filename, digest, _ = (self.root / "scripts/ci-tool-pins.txt").read_text().split()
        original = self.run_it("--list", "main")
        self.assertEqual(self.log()[-1]["selector"], "python")
        self.assertTrue((self.state / "blood/retry").is_file())
        archive = self.download / repo / "releases/download" / tag / filename
        archive.parent.mkdir(parents=True)
        empty = self.state / "empty"
        empty.mkdir()

        def retry():
            return subprocess.run([sys.executable, "-IB", "scripts/blood.py", "apply", str(empty)],
                                  cwd=self.root, check=True, capture_output=True, text=True,
                                  env=dict(os.environ, HOME=str(self.state), XDG_STATE_HOME=str(self.state),
                                           XDG_CACHE_HOME=str(self.state / "cache"), CI_TOOL_BASE_URL=self.download.as_uri(),
                                           BLOOD_CC="/missing"))

        archive.write_bytes(b"changed")
        self.assertIn("[blood] WARN: fallback: test-changed", retry().stderr)
        shutil.copy(Path(os.environ["XDG_CACHE_HOME"]) / "blood" / name / f"{digest}.tar.gz", archive)
        self.assertNotIn("WARN", retry().stderr)
        rows = [json.loads(line) for line in (self.state / "blood/install.jsonl").read_text().splitlines()]
        self.assertEqual([row["outcome"] for row in rows if row.get("package") == name], ["fallback", "cached"])
        archive.unlink()
        result = self.run_it("--list", "main")
        self.assertEqual(result.stdout, original.stdout)
        self.assertEqual(self.log()[-1]["selector"], "blood")

    def test_blocked_execution_stops_instead_of_selecting_with_python(self):
        binary = self.state / "blocked"
        binary.write_text("#!/bin/sh\nexit 77\n")
        binary.chmod(0o755)
        import runpy
        fixture = runpy.run_path(str(Path(__file__).with_name("selector_fixture.py")))
        if (self.root / "blood/test-changed").exists():
            shutil.rmtree(self.root / "blood/test-changed")
            (self.root / "scripts/ci-tool-pins.txt").unlink()
        self.download = self.state / "release"
        fixture["seed"](self.root, binary, self.state / "cache")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "blocked selector")
        self.edit("dot_local/bin/executable_alpha-tool")
        for flag in ("--list", "--plain"):
            r = self.run_it(flag, "main")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertEqual(r.stdout, "")
            self.assertIn("77", r.stderr)
            self.assertEqual(self.log()[-1]["outcome"], "refused")

    def test_a_non_utf8_test_can_still_name_a_file(self):
        (self.root / "tests/beta/test_boundary.py").write_bytes(b"# \xff alpha-tool\n")
        git(self.root, "commit", "-qm", "encoded test", "tests/beta/test_boundary.py")
        self.edit("dot_local/bin/executable_alpha-tool")
        r = self.run_it("--list", "main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tests/beta", r.stdout)

    def test_checkout_rules_and_stale_binary(self):
        self.edit("dot_local/bin/executable_alpha-tool")
        self.edit("tests/beta/test_boundary.py", "# alpha-tool")
        git(self.root, "commit", "-qm", "new rule", "tests/beta/test_boundary.py")
        r = self.run_it("--list", "main")
        self.assertIn("tests/beta", r.stdout)
        if os.environ.get("TEST_CHANGED_FIXTURE"):
            self.edit("blood/test-changed/main.blood")
            git(self.root, "commit", "-qam", "change selector")
            self.edit("dot_local/bin/executable_alpha-tool")
            r = self.run_it("--list", "main")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("tests/alpha", r.stdout)
            self.assertIn("tests/beta", r.stdout)
            self.assertEqual(self.log()[-1]["selector"], "python")
            self.assertIn("does not match", self.log()[-1]["selector_error"])

    def test_an_uncovered_literal_name_still_refuses_a_partial_run(self):
        self.edit("bin/executable_a+b[2].data.py.tmpl")
        result = self.run_it("--list", "main")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no suite holds or names it: bin/executable_a+b[2].data.py.tmpl", result.stdout)
        self.assertIn("Run the whole check: scripts/ci-linux.sh", result.stdout)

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

    def test_all_file_patterns_reach_the_pool(self):
        text = (REPO / "scripts/ci-linux.sh").read_text()
        suites, _ = load_module().ci_commands(text)
        for folder in ("dot_local/share/agent-alert/tests", "tests/mise"):
            with self.subTest(folder=folder):
                expected = [word for word in text.split() if word.startswith(folder + ":")]
                self.assertEqual(suites[folder].split(), expected)

    def test_every_suite_in_the_seconds_file_is_a_suite_the_ci_runner_runs(self):
        mod = load_module()
        suites, apart = mod.ci_commands((REPO / "scripts/ci-linux.sh").read_text())
        seconds = mod.suite_seconds((REPO / "scripts/test-changed-seconds.txt").read_text())
        self.assertEqual(sorted(set(seconds) - set(suites)), [])

    def test_the_real_ci_runner_lists_every_kind_of_test_command_this_script_can_read(self):
        mod = load_module()
        suites, apart = mod.ci_commands((REPO / "scripts/ci-linux.sh").read_text())
        self.assertIn("tests/leak-guard", suites)
        self.assertEqual(suites["tests/heavy-gate"], "--split 4 tests/heavy-gate")
        self.assertEqual(suites["dot_local/share/session-recap"], "dot_local/share/session-recap:test_*.py")
        self.assertEqual(apart["tests/kgate"], "tests that ci-linux.sh deals to shards")
        self.assertEqual(suites["tests/qmd"], "--split 4 tests/qmd")
        self.assertFalse([f for f in suites if f.startswith("-") or f.isdigit()], "a flag or its number read as a folder")
        self.assertEqual(suites["tests/pi-mcp-lazy"], "--split 2 tests/pi-mcp-lazy")   # in the pool, with the others
        self.assertEqual(apart["dot_pi/private_agent/extensions/axon-playbook"], "node or bun tests")
        self.assertEqual(apart["tests/node-no-leak"], "node or bun tests")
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
