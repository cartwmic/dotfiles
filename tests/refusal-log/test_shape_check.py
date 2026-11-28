"""scripts/check-refusal-log.py fails a shell command in dot_local/bin that refuses with a literal non-zero `exit` and leaves no record.

The real tree must pass it, and the real past cases must fail it: tests/refusal-log/fixtures holds the finding-sweep shim as first opened (dotfiles#898) and
the pr-body-check shim as first opened (dotfiles#1044), each copied from git at the commit the reviewer judged.

    python3 -m unittest discover -s tests/refusal-log -p test_shape_check.py -v
"""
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
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "check-refusal-log: OK"), result.stdout + result.stderr)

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
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "check-refusal-log: OK"), result.stdout + result.stderr)

    def test_a_literal_exit_after_each_allowed_form_is_still_caught(self):
        for tail in ('echo "a"; exit 2', 'x=$(printf "%s" "$y"); exit 2', "cat <<EOF\ntext\nEOF\nexit 2", "echo 'a' && exit 75", 'true || { echo "m" >&2; exit 127; }',
                     ALLOWED + "exit 2"):
            self.put("executable_t", "#!/bin/sh\n# exit 9\n%s\n" % tail)
            result = self.run_check()
            self.assertEqual(result.returncode, 1, tail)
            self.assertIn("executable_t:", result.stdout, tail)


if __name__ == "__main__":
    unittest.main()
