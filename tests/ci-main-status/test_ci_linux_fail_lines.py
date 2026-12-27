"""The merge gate reads the failed suites of a red main from `FAIL <suite> (...)` lines (ci-main-status, FAIL_LINE; dotfiles issue 1129).

scripts/ci-par.py prints one for each suite it runs (a failed part of a split suite as `FAIL <suite> [part N of M] (...)`). scripts/ci-linux.sh also runs test sets outside ci-par
(tests/kgate's timing-bound tests); one of those failing used to leave no FAIL line, and the gate judged the red as if only the other suites had failed. These tests keep that from coming back: `ci_wait` prints the
line (run under dash, the shell `#!/bin/sh` is on Ubuntu, the way ci-linux.sh runs it), and the script may not gain a test run that is neither inside ci-par, nor waited
for with `ci_wait`, nor a foreground run before the ci-par call (decision 8478: `set -e` stops the script there, no FAIL line is printed, and the gate refuses a log
with no FAIL line). The static check finds a run by the word `unittest` or a runner named below; a run written another way (`python3 tests/x/run.py`) is not seen.
"""
import importlib.machinery
import importlib.util
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local" / "bin" / "executable_ci-main-status"
CI_LINUX = (ROOT / "scripts" / "ci-linux.sh").read_text()
CI_WAIT = ROOT / "scripts" / "ci-wait.sh"
SH = shutil.which("dash") or "/bin/sh"   # ci-linux.sh is `#!/bin/sh`: dash on Ubuntu, with no $SECONDS
RUNNERS = re.compile(r"\b(unittest|pytest|bun test|cargo test|go test|npm (run )?test|npx|vitest|jest|mocha)\b")


def fail_line():
    loader = importlib.machinery.SourceFileLoader("ci_main_status_fail_line", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module.FAIL_LINE


def statements():
    """[(first line number, text)] of ci-linux.sh's commands: comments dropped, a command continued with a trailing backslash joined."""
    out, pending = [], None
    for n, line in enumerate(CI_LINUX.splitlines(), 1):
        if pending is None and (not line.strip() or line.lstrip().startswith("#")):
            continue
        if pending is None:
            pending = [n, ""]
        pending[1] += line.rstrip().removesuffix("\\") + " "
        if not line.rstrip().endswith("\\"):
            out.append((pending[0], pending[1].strip()))
            pending = None
    return out


class CiWait(unittest.TestCase):
    def sh(self, body, cwd=None):
        return subprocess.run([SH, "-c", f"set -eu\nstatus=0\n{body}\necho status=$status\n"], capture_output=True, text=True, timeout=60, cwd=cwd)

    def test_pi_terminal_runs_once_after_the_pool_and_its_failure_blocks_the_gate(self):
        path = "tests/pi-trim/runtime.test.mjs"
        self.assertEqual(CI_LINUX.count(path), 1)
        start = CI_LINUX.index("pi_started=")
        self.assertLess(CI_LINUX.index("python3 scripts/ci-par.py"), start)
        self.assertLess(CI_LINUX.index("ci_wait node-and-bun-tests"), start)
        snippet = CI_LINUX[start:CI_LINUX.index("vps_started=", start)]
        self.assertIn(path, snippet)
        result = self.sh(f". {CI_WAIT}\nnode_compile_cache=\nnode() {{ return 3; }}\n{snippet}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(fail_line().findall(result.stdout), ["pi-terminal"])
        self.assertIn("status=1", result.stdout)

    def test_skipped_or_missing_pi_startup_blocks_the_backup(self):
        start = CI_LINUX.index("pi_started=")
        snippet = CI_LINUX[start:CI_LINUX.index("vps_started=", start)]
        with tempfile.TemporaryDirectory() as tmp:
            test = Path(tmp) / "tests/pi-trim/runtime.test.mjs"
            test.parent.mkdir(parents=True)
            for body in ["", "import test from 'node:test'; test.skip('startup', () => {});"]:
                test.write_text(body)
                result = self.sh(f". {CI_WAIT}\nnode_compile_cache=\nfallback_dir=enabled\nlogs=.\n{snippet}", tmp)
                self.assertIn("status=1", result.stdout, result.stderr)
                self.assertEqual(fail_line().findall(result.stdout), ["pi-terminal"])

    def test_a_failed_run_prints_the_line_the_gate_reads_and_sets_the_status(self):
        r = self.sh(f". {CI_WAIT}\nstarted=$(date +%s)\nsh -c 'exit 3' &\npid=$!\nci_wait tests/pi-mcp-lazy \"$pid\" \"$started\"")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("status=1", r.stdout)
        found = fail_line().findall(r.stdout)
        self.assertEqual([name.partition(":")[0] for name in found], ["tests/pi-mcp-lazy"], r.stdout)
        self.assertIn("(exit 3,", r.stdout)

    def test_a_run_that_passed_prints_nothing_and_leaves_the_status(self):
        r = self.sh(f". {CI_WAIT}\nstarted=$(date +%s)\ntrue &\npid=$!\nci_wait tests/kgate \"$pid\" \"$started\"")
        self.assertEqual(r.stdout.strip(), "status=0", r.stdout + r.stderr)

    def test_the_lines_of_ci_linux_that_wait_name_both_runs_when_both_fail_under_the_shell_ci_uses(self):
        """The lines from sourcing the helper to the last wait (the pool run, which ci-par itself names, sits between), as ci-linux.sh has them, with
        `python3` a stub that fails: no $SECONDS is set by this test. The run outside ci-par that is waited for with ci_wait (the kgate tests held out of
        the shards) is named; the pool's own failure comes through `|| status=1` and ci-par names it."""
        lines = CI_LINUX.splitlines()
        first = next(i for i, line in enumerate(lines) if line.startswith(". scripts/ci-wait.sh"))
        last = max(i for i, line in enumerate(lines) if line.startswith("ci_wait tests/"))
        snippet = "\n".join(lines[first:last + 1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            shutil.copy(CI_WAIT, root / "scripts" / "ci-wait.sh")
            (root / "tests" / "kgate").mkdir(parents=True)
            (root / "tests" / "kgate" / "timing-bound.txt").write_text("test_a.A.test_one\n")
            (root / "tests" / "pi-mcp-lazy").mkdir()
            (root / "bin").mkdir()
            (root / "bin" / "python3").write_text("#!/bin/sh\nexit 1\n")
            (root / "bin" / "python3").chmod(0o755)
            body = f"PATH={root}/bin:$PATH\nTMPDIR={root}\nexport TMPDIR\n{snippet}"
            r = self.sh(body, cwd=root)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("status=1", r.stdout)
        self.assertEqual(sorted(name for name in fail_line().findall(r.stdout)), ["tests/kgate"], r.stdout)


class CiLinuxKeepsTheRule(unittest.TestCase):
    def test_the_script_stops_at_the_first_failed_command_so_a_foreground_run_leaves_no_half_report(self):
        self.assertRegex(CI_LINUX, r"(?m)^set -eu$")

    def test_every_test_run_is_inside_ci_par_waited_with_ci_wait_or_a_foreground_run_before_the_ci_par_call(self):
        stmts = statements()
        par = next(n for n, text in stmts if text.startswith("python3 scripts/ci-par.py"))
        outside = [(n, text) for n, text in stmts if RUNNERS.search(text) and "ci-par.py" not in text]
        self.assertTrue(outside, "the script has no test run outside ci-par any more: this test can be removed")
        for n, text in outside:
            with self.subTest(line=n):
                if not text.endswith("&"):
                    self.assertNotIn("||", text, f"line {n} is a foreground run that ends `|| ...`: that swallows the failure `set -e` must stop on, and no FAIL line is printed: {text}")
                    self.assertLess(n, par, f"line {n} runs tests in the foreground after the ci-par call, where a failure is only counted and leaves no FAIL line; background it and ci_wait it, or move it before the call: {text}")
                    continue
                nxt = next(t for m, t in stmts if m > n)
                found = re.fullmatch(r"(\w+)=\$!", nxt)
                self.assertTrue(found, f"line {n}: the next command must be `<name>_pid=$!`")
                folder = re.search(r"(?:cd|-s) (tests/[\w-]+)", text)
                self.assertTrue(folder, f"line {n} names no tests/<folder> to report")
                waits = [t for _, t in stmts if re.fullmatch(rf'ci_wait {re.escape(folder.group(1))} "\${found.group(1)}" "\$\w+"', t)]
                self.assertEqual(len(waits), 1, f"no `ci_wait {folder.group(1)} \"${found.group(1)}\" \"$started\"` for line {n}")
                self.assertFalse([t for _, t in stmts if re.match(rf'wait "\${found.group(1)}"', t)], f"line {n}'s run is waited for with a plain wait")

    def test_the_status_is_set_only_by_the_start_the_ci_par_calls_and_ci_wait(self):
        """A `|| status=1` on any other command would count a failure no FAIL line names."""
        for n, text in statements():
            if "status=" not in text:
                continue
            with self.subTest(line=n):
                self.assertTrue(text == "status=0" or (text.startswith("python3 scripts/ci-par.py") and text.endswith("|| status=1")),
                                f"line {n} sets status outside the ci-par calls and ci_wait: {text}")

    def test_the_script_sources_the_helper_that_prints_the_line_and_starts_the_clock_without_seconds(self):
        self.assertIn(". scripts/ci-wait.sh", CI_LINUX)
        self.assertTrue(CI_WAIT.exists())
        self.assertNotIn("$SECONDS", CI_LINUX.replace("\\$SECONDS", ""))   # dash has none
        self.assertNotIn("SECONDS", CI_WAIT.read_text().split("ci_wait()", 1)[1])


if __name__ == "__main__":
    unittest.main()
