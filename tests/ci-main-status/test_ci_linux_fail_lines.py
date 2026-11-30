"""The merge gate reads the failed suites of a red main from `FAIL <suite> (...)` lines (ci-main-status, FAIL_LINE; dotfiles issue 1129).

scripts/ci-par.py prints one for each suite it runs. scripts/ci-linux.sh also runs test sets outside ci-par (tests/kgate's timing-bound tests, tests/pi-mcp-lazy); one of
those failing used to leave no FAIL line, and the gate judged the red as if only the other suites had failed. These tests keep that from coming back: `ci_wait` prints the
line, and the script may not gain a test run that neither goes through ci-par nor waits with `ci_wait`.
"""
import importlib.machinery
import importlib.util
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local" / "bin" / "executable_ci-main-status"
CI_LINUX = (ROOT / "scripts" / "ci-linux.sh").read_text()
CI_WAIT = ROOT / "scripts" / "ci-wait.sh"
RUNNERS = re.compile(r"\b(pytest|bun test|cargo test|go test|npm (run )?test|npx|vitest|jest|mocha)\b")


def fail_line():
    loader = importlib.machinery.SourceFileLoader("ci_main_status_fail_line", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module.FAIL_LINE


def code_lines():
    return [(n, line) for n, line in enumerate(CI_LINUX.splitlines(), 1) if line.strip() and not line.lstrip().startswith("#")]


class CiWait(unittest.TestCase):
    def sh(self, body):
        script = f". {CI_WAIT}\nstatus=0\nSECONDS=0\n{body}\necho status=$status\n"
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60)

    def test_a_failed_run_prints_the_line_the_gate_reads_and_sets_the_status(self):
        r = self.sh("sh -c 'exit 3' &\npid=$!\nci_wait tests/pi-mcp-lazy \"$pid\" 0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("status=1", r.stdout)
        found = fail_line().findall(r.stdout)
        self.assertEqual([name.partition(":")[0] for name in found], ["tests/pi-mcp-lazy"], r.stdout)
        self.assertIn("(exit 3,", r.stdout)

    def test_a_run_that_passed_prints_nothing_and_leaves_the_status(self):
        r = self.sh("true &\npid=$!\nci_wait tests/kgate \"$pid\" 0")
        self.assertEqual(r.stdout.strip(), "status=0", r.stdout)


class CiLinuxKeepsTheRule(unittest.TestCase):
    def test_the_script_stops_at_the_first_failed_command_so_a_node_test_leaves_no_half_report(self):
        self.assertRegex(CI_LINUX, r"(?m)^set -eu$")

    def test_every_test_run_outside_ci_par_waits_with_ci_wait(self):
        lines = code_lines()
        outside = [(n, line) for n, line in lines if re.search(r"\bunittest\b", line) and "ci-par.py" not in line]
        self.assertTrue(outside, "the script has no test run outside ci-par any more: this test can be removed")
        text = CI_LINUX.splitlines()
        for n, line in outside:
            with self.subTest(line=n):
                self.assertTrue(line.rstrip().endswith("&"), f"line {n} runs tests in the foreground outside ci-par: a failure leaves no FAIL line; run it in the background and ci_wait it, or put it in ci-par: {line.strip()}")
                pid = re.fullmatch(r"(\w+)=\$!", text[n].strip())   # the next line (text is 0-based, n is 1-based)
                self.assertTrue(pid, f"line {n + 1} must be `<name>_pid=$!`")
                folder = re.search(r"(?:cd|-s) (tests/[\w-]+)", line)
                self.assertTrue(folder, f"line {n} names no tests/<folder> to report")
                waits = [w for _, w in lines if re.search(rf'ci_wait {re.escape(folder.group(1))} "\${pid.group(1)}"', w)]
                self.assertEqual(len(waits), 1, f"no `ci_wait {folder.group(1)} \"${pid.group(1)}\" ...` for line {n}")
                self.assertFalse([w for _, w in lines if re.match(rf'\s*wait "\${pid.group(1)}"', w)], f"line {n}'s run is waited for with a plain wait")

    def test_no_other_test_runner_is_added_without_a_fail_line(self):
        for n, line in code_lines():
            with self.subTest(line=n):
                self.assertFalse(RUNNERS.search(line), f"line {n} runs a new kind of test runner; make it print a ci-par FAIL line when it fails (ci_wait), then list it here: {line.strip()}")

    def test_the_script_sources_the_helper_that_prints_the_line(self):
        self.assertIn(". scripts/ci-wait.sh", CI_LINUX)
        self.assertTrue(CI_WAIT.exists())


if __name__ == "__main__":
    unittest.main()
