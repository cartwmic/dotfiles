"""scripts/check-refusal-log.py fails a shell command in dot_local/bin that refuses with a literal non-zero `exit` and leaves no record.

The real tree must pass it, and the real past cases must fail it: tests/refusal-log/fixtures holds the finding-sweep shim as first opened (dotfiles#898) and
the pr-body-check shim as first opened (dotfiles#1044), each copied from git at the commit the reviewer judged.

    python3 tests/refusal-log/test_shape_check.py -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts/check-refusal-log.py"
BASELINE = ROOT / "scripts/refusal-log-baseline.txt"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
# dotfiles#898 at 6bc519fd (shim added; its missing-script refusal wrote stderr only) and dotfiles#1044 at 608da723 (the Known limits gate added to pr-body-check).
PAST = {"executable_finding-sweep": FIXTURES / "executable_finding-sweep.898", "executable_pr-body-check": FIXTURES / "executable_pr-body-check.1044"}

ALLOWED = r'''#!/bin/sh
# exit 2 in a comment is not a refusal
echo "exit 2 inside a string"; echo 'exit 3 in single quotes'
msg="a multi-line string
exit 4 on a line of its own"
cat <<'EOF'
usage text: exit 5
EOF
cat <<-END
	exit 6
	END
trap 'reason=interrupted; exit 130' INT TERM HUP
trap "exit 143" TERM
rc=$(printf '%s' "$x" | tr -d '"\\')
other=${1#-}
run_thing || exit $?
run_thing || exit "$rc"
[ -f x ] || exec agent-refuse forms script-missing 2 "the script is missing"
echo "$(printf '%s' "$msg" | wc -c)" "after a nested string"
exit 0
'''


class Check(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="refusal-check-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.root = self.dir / "root"
        (self.root / "dot_local/bin").mkdir(parents=True)
        self.baseline = self.dir / "baseline.txt"
        self.baseline.write_text("")

    def put(self, name, text, base=None):
        (self.root / "dot_local/bin" / name).write_text(text, encoding="utf-8")
        if base is not None:
            with self.baseline.open("a") as f:
                f.write("%s: %d\n" % (name, base))

    def run_check(self, baseline=None):
        return subprocess.run([sys.executable, str(CHECK), "--root", str(self.root), "--baseline", str(baseline or self.baseline)], capture_output=True, text=True, timeout=60)

    def test_real_tree_passes(self):
        result = subprocess.run([sys.executable, str(CHECK)], capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "check-refusal-log: OK (the baseline was not compared with a base: pass --base REF)"), result.stdout + result.stderr)

    def test_fails_on_the_real_898_and_1044_code(self):
        for name, fixture in PAST.items():
            self.put(name, fixture.read_text(encoding="utf-8"))
            result = self.run_check()  # an empty baseline: neither shim was on the real one as it was then
            self.assertEqual(result.returncode, 1, name + "\n" + result.stdout + result.stderr)
            self.assertIn("dot_local/bin/%s:" % name, result.stdout)
            (self.root / "dot_local/bin" / name).unlink()
        # the same finding-sweep shim with its refusal made through agent-refuse (the form the failure message asks for) passes
        fixed = PAST["executable_finding-sweep"].read_text(encoding="utf-8").replace("exit 2", 'exec agent-refuse finding-sweep script-missing 2 "m"')
        self.put("executable_finding-sweep", fixed)
        self.assertEqual(self.run_check().returncode, 0)

    def test_message_names_the_fix(self):
        self.put("executable_finding-sweep", PAST["executable_finding-sweep"].read_text(encoding="utf-8"))
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stdout, r"dot_local/bin/executable_finding-sweep:\d+: .*exit 2")
        self.assertIn("exec agent-refuse COMMAND RULE CODE MESSAGE", result.stdout)

    def test_fails_on_new_additions_only(self):
        # a baselined command with exactly its count passes
        self.put("executable_old", "#!/bin/sh\n[ -f x ] || { echo no >&2; exit 2; }\n", base=1)
        self.assertEqual(self.run_check().returncode, 0)
        # one more literal exit in it fails
        self.put("executable_old", "#!/bin/sh\n[ -f x ] || { echo no >&2; exit 2; }\n[ -f y ] || exit 3\n")
        self.assertEqual(self.run_check().returncode, 1)
        # a command that is not in the baseline fails on its first, and the baselined one is not named
        self.put("executable_old", "#!/bin/sh\n[ -f x ] || { echo no >&2; exit 2; }\n")
        self.put("executable_new", "#!/bin/sh\necho no >&2; exit 2\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("executable_new", result.stdout)
        self.assertIn("is not in the baseline", result.stdout)
        self.assertNotIn("executable_old", result.stdout)

    def test_stale_baseline_fails(self):
        self.put("executable_x", "#!/bin/sh\ntrue || exit 2\n", base=2)
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("lower the number to 1", result.stdout)
        self.put("executable_x", "#!/bin/sh\nexec agent-refuse x r 2 m\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("delete the line", result.stdout)
        (self.root / "dot_local/bin/executable_x").unlink()
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("executable_x", result.stdout)

    def test_allowed_forms_pass(self):
        self.put("executable_forms", ALLOWED)
        self.put("executable_py", '#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n# exit 2\nprint("exit 2")\n')
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("check-refusal-log: OK"), result.stdout)

    def test_a_literal_exit_after_each_allowed_form_is_still_caught(self):
        for tail in ('echo "a"; exit 2', 'x=$(printf "%s" "$y"); exit 2', "cat <<EOF\ntext\nEOF\nexit 2", "echo 'a' && exit 75", 'true || { echo "m" >&2; exit 127; }',
                     ALLOWED + "exit 2"):
            self.put("executable_t", "#!/bin/sh\n# exit 9\n%s\n" % tail)
            result = self.run_check()
            self.assertEqual(result.returncode, 1, tail)
            self.assertIn("executable_t:", result.stdout, tail)


QMD2 = "#!/bin/sh\n[ -f x ] || exit 2\n[ -f y ] || exit 4\n"
QMD3 = QMD2 + "[ -f z ] || exit 3\n"
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": os.environ.get("GIT_CONFIG_SYSTEM", "/dev/null")}


class Ratchet(unittest.TestCase):
    """--base REF: the baseline may not gain a line or raise a count since the merge base (dotfiles#1049 review round 1: a change added `exit 3` to a baselined command and raised its count 2 to 3, and the check said OK)."""
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="refusal-ratchet-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "dot_local/bin").mkdir(parents=True)
        (self.root / "scripts").mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("executable_qmd", QMD2, "executable_qmd: 2\nexecutable_other: 1\n")
        self.write("executable_other", "#!/bin/sh\ntrue || exit 9\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

    def git(self, *args):
        r = subprocess.run(["git", "-C", str(self.root), *args], env={**os.environ, **GIT_ENV}, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def write(self, name, text, baseline=None):
        (self.root / "dot_local/bin" / name).write_text(text)
        if baseline is not None:
            (self.root / "scripts/refusal-log-baseline.txt").write_text(baseline)

    def run_check(self, base="main"):
        return subprocess.run([sys.executable, str(CHECK), "--root", str(self.root), "--base", base], capture_output=True, text=True, timeout=60)

    def branch(self, name="change"):
        self.git("checkout", "-q", "-b", name)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def test_an_unchanged_baseline_passes(self):
        self.branch()
        result = self.run_check()
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "check-refusal-log: OK"), result.stdout + result.stderr)

    def test_a_raised_count_fails_and_names_the_file(self):   # the reviewer's case, in one commit
        self.branch()
        self.write("executable_qmd", QMD3, "executable_qmd: 3\nexecutable_other: 1\n")
        self.commit()
        self.assertEqual(subprocess.run([sys.executable, str(CHECK), "--root", str(self.root)], capture_output=True, text=True).returncode, 0)  # alone, the same tree passes: that was the hole
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("scripts/refusal-log-baseline.txt: executable_qmd was 2 at ", result.stdout)
        self.assertIn("is 3 here: the baseline only shrinks", result.stdout)
        self.assertIn("exec agent-refuse COMMAND RULE CODE MESSAGE", result.stdout)
        self.assertNotIn("executable_other", result.stdout)

    def test_a_new_line_fails(self):
        self.branch()
        self.write("executable_fresh", "#!/bin/sh\ntrue || exit 2\n", "executable_qmd: 2\nexecutable_other: 1\nexecutable_fresh: 1\n")
        self.commit()
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("executable_fresh is new in the baseline", result.stdout)

    def test_a_lowered_count_and_a_deleted_line_pass(self):
        self.branch()
        self.write("executable_qmd", "#!/bin/sh\n[ -f x ] || exit 2\n", "executable_qmd: 1\n")
        self.write("executable_other", "#!/bin/sh\ntrue\n")
        self.commit()
        result = self.run_check()
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "check-refusal-log: OK"), result.stdout + result.stderr)

    def test_the_merge_base_is_the_reference_not_the_tip_of_the_base(self):
        self.branch()
        self.git("checkout", "-q", "main")
        self.write("executable_qmd", "#!/bin/sh\n[ -f x ] || exit 2\n", "executable_qmd: 1\nexecutable_other: 1\n")  # main moved on and lowered a count
        self.commit()
        self.git("checkout", "-q", "change")
        result = self.run_check()  # the branch still has 2: it was 2 where it left main
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "check-refusal-log: OK"), result.stdout + result.stderr)

    def test_a_base_with_no_baseline_file_lets_the_change_that_creates_it_stand(self):
        self.branch("old")
        (self.root / "scripts/refusal-log-baseline.txt").unlink()
        self.commit()
        self.git("checkout", "-q", "-b", "creates")
        self.write("executable_qmd", QMD2, "executable_qmd: 2\nexecutable_other: 1\n")
        self.commit()
        result = self.run_check("old")
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "check-refusal-log: OK"), result.stdout + result.stderr)

    def test_a_ref_that_does_not_resolve_is_an_error_that_says_to_fetch(self):
        result = self.run_check("origin/nowhere")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("--base origin/nowhere", result.stderr)
        self.assertIn("fetch-depth: 0", result.stderr)

    def test_a_root_that_is_not_a_git_checkout_is_an_error(self):
        shutil.rmtree(self.root / ".git")
        result = self.run_check()
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("--base main", result.stderr)

    def test_the_pull_request_job_runs_the_check_against_the_base_commit(self):   # the wiring: a check nothing runs with --base leaves the hole open
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        step = [part for part in workflow.split("      - name:") if "check-refusal-log.py" in part]
        self.assertEqual(len(step), 1, "one workflow step runs scripts/check-refusal-log.py")
        self.assertIn("github.event_name == 'pull_request'", step[0])
        self.assertRegex(step[0], r"check-refusal-log\.py --base \"\$BASE_SHA\"")
        self.assertIn("github.event.pull_request.base.sha", step[0])


if __name__ == "__main__":
    unittest.main()
