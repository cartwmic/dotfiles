#!/usr/bin/env python3
"""Zero-mock tests for the shared ~/.local/bin/blood-exec dispatcher.

Proves that invoking a wrapper in ~/.local/bin runs the compiled Blood binary from
~/.local/share/blood/bin/<name> regardless of PATH order (including bash -c, bash -lc,
and sessions where ~/.local/bin precedes ~/.local/share/blood/bin or where the Blood
folder is absent from PATH), and falls back to Python only when the Blood binary is absent.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

BLOOD_EXEC = ROOT / "dot_local/bin/executable_blood-exec"
AGENT_REFUSE = ROOT / "dot_local/bin/executable_agent-refuse"
DMAT_SHIM = ROOT / "dot_local/bin/executable_design-matrix"


def make_exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


class BloodExecDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="blood-exec-test-")
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.home = self.tmp / "home"
        self.local_bin = self.home / ".local/bin"
        self.blood_bin = self.home / ".local/share/blood/bin/.native"
        self.local_bin.mkdir(parents=True)
        shutil.copy2(BLOOD_EXEC, self.local_bin / "blood-exec")
        (self.local_bin / "blood-exec").chmod(0o755)
        self.fallback = make_exe(
            self.tmp / "fallback.sh",
            'printf "FALLBACK|%d" "$#"; for a in "$@"; do printf "|%s" "$a"; done; printf "\\n"\n',
        )
        self.wrapper = make_exe(
            self.local_bin / "demo-tool",
            f'exec "$HOME/.local/bin/blood-exec" demo-tool "{self.fallback}" --fb-flag -- "$@"\n',
        )

    def _run_bash(self, cmd: str, path_entries: list[str]) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": ":".join([*path_entries, "/usr/bin", "/bin"]),
            "TMPDIR": str(self.tmp),
        }
        return subprocess.run(["/bin/bash", "-c", cmd], env=env, capture_output=True, text=True, timeout=30)

    def _install_blood_binary(self, name: str, body: str, *, expected_hash: str = "abc123", stamp_hash: str | None = "abc123") -> Path:
        exe = make_exe(self.blood_bin / name, body)
        expected_file = self.home / ".local/share/blood/expected.txt"
        expected_file.parent.mkdir(parents=True, exist_ok=True)
        existing = [
            line for line in (expected_file.read_text(encoding="utf-8").splitlines() if expected_file.exists() else [])
            if not line.endswith(f" {name}")
        ]
        existing.append(f"{expected_hash} {name}")
        expected_file.write_text("\n".join(existing) + "\n", encoding="utf-8")
        stamp_file = self.blood_bin / f".{name}.stamp"
        if stamp_hash is not None:
            stamp_file.write_text(f"{stamp_hash}\n", encoding="utf-8")
        elif stamp_file.exists():
            stamp_file.unlink()
        return exe

    def test_resolve_only_reports_a_current_native_program(self):
        def resolve():
            result = self._run_bash("blood-exec --resolve true -- shx-waiting", [str(self.local_bin)])
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()
        self.assertEqual(resolve(), "")
        self._install_blood_binary("shx-waiting", "exit 1", stamp_hash="old")
        self.assertEqual(resolve(), "")
        program = self._install_blood_binary("shx-waiting", "exit 1")
        self.assertEqual(resolve(), str(program))

    def test_reverting_report_restores_python_with_matching_native_stamps(self):
        shutil.copy2(ROOT / "dot_local/bin/executable_repo-facts", self.local_bin / "repo-facts")
        self._install_blood_binary("repo-facts", 'echo native')
        script = Path(".local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/repo_facts.py")
        report = self.home / script
        report.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "dot_local" / script.relative_to(".local"), report)
        paths = [str(self.local_bin), str(Path(sys.executable).parent)]
        if sys.version_info >= (3, 11):
            current = self._run_bash("repo-facts --summary", paths)
            self.assertEqual(current.stdout, "native\n", current.stderr)
        report.write_text("import sys\nprint('original', *sys.argv[1:])\n")
        reverted = self._run_bash("repo-facts --summary", paths)
        self.assertEqual(reverted.returncode, 0, reverted.stderr)
        self.assertEqual(reverted.stdout, "original --summary\n")

    def test_blood_binary_wins_regardless_of_path_order(self) -> None:
        self._install_blood_binary(
            "demo-tool",
            'printf "BLOOD|%d" "$#"; for a in "$@"; do printf "|%s" "$a"; done; printf "\\n"\n',
        )
        # Case 1: ~/.local/bin BEFORE ~/.local/share/blood/bin (Claude Code / bash -lc order)
        r1 = self._run_bash('demo-tool "" "two words" -- -dash', [str(self.local_bin), str(self.blood_bin)])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r1.stdout, "BLOOD|4||two words|--|-dash\n")

        # Case 2: ~/.local/share/blood/bin NOT on PATH at all (plain bash -c)
        r2 = self._run_bash("demo-tool", [str(self.local_bin)])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout, "BLOOD|0\n")

        # Case 3: login shell (bash -lc) with ~/.local/bin ahead of ~/.local/share/blood/bin
        # Write ~/.profile so Debian's /etc/profile (which resets PATH) still mirrors a real user login shell.
        (self.home / ".profile").write_text(
            'export PATH="$HOME/.local/bin:$HOME/.local/share/blood/bin:$PATH"\n',
            encoding="utf-8",
        )
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.local_bin}:{self.blood_bin}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
        }
        r3 = subprocess.run(["/bin/bash", "-lc", "demo-tool one two"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(r3.stdout, "BLOOD|2|one|two\n")

    def test_falls_back_when_blood_binary_missing_or_not_executable(self) -> None:
        # Missing Blood binary -> runs fallback with all args (including empty string, spaces, and --) preserved.
        r1 = self._run_bash('demo-tool "" "two words" -- -dash', [str(self.local_bin)])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r1.stdout, "FALLBACK|5|--fb-flag||two words|--|-dash\n")

        # Zero user args still works in fallback mode.
        r0 = self._run_bash("demo-tool", [str(self.local_bin)])
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertEqual(r0.stdout, "FALLBACK|1|--fb-flag\n")

        # Non-executable file in blood/bin -> falls back instead of failing.
        non_exe = self.blood_bin / "demo-tool"
        non_exe.parent.mkdir(parents=True, exist_ok=True)
        non_exe.write_text("#!/bin/sh\necho NO\n", encoding="utf-8")
        non_exe.chmod(0o644)
        r2 = self._run_bash("demo-tool ok", [str(self.local_bin)])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout, "FALLBACK|2|--fb-flag|ok\n")

        # Broken symlink in blood/bin -> falls back instead of failing.
        non_exe.unlink()
        non_exe.symlink_to(self.tmp / "missing-target")
        r3 = self._run_bash("demo-tool sym", [str(self.local_bin)])
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(r3.stdout, "FALLBACK|2|--fb-flag|sym\n")

        # Unset HOME and BLOOD_INSTALL_BIN -> falls back cleanly instead of unbound-variable error.
        r4 = subprocess.run(
            [str(BLOOD_EXEC), "demo-tool", str(self.fallback), "--fb-flag", "--", "nohome"],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertEqual(r4.stdout, "FALLBACK|2|--fb-flag|nohome\n")

    def test_stale_or_unstamped_blood_binary_falls_back_to_python(self) -> None:
        # Stale stamp (built from old source hash, expected.txt moved to new source hash) -> fallback runs.
        self._install_blood_binary("demo-tool", 'echo "STALE-BLOOD"\n', expected_hash="new-hash", stamp_hash="old-hash")
        r_stale = self._run_bash("demo-tool arg1", [str(self.local_bin)])
        self.assertEqual(r_stale.returncode, 0, r_stale.stderr)
        self.assertEqual(r_stale.stdout, "FALLBACK|2|--fb-flag|arg1\n")

        # Missing .stamp file -> fallback runs.
        self._install_blood_binary("demo-tool", 'echo "UNSTAMPED-BLOOD"\n', expected_hash="new-hash", stamp_hash=None)
        r_nostamp = self._run_bash("demo-tool arg2", [str(self.local_bin)])
        self.assertEqual(r_nostamp.returncode, 0, r_nostamp.stderr)
        self.assertEqual(r_nostamp.stdout, "FALLBACK|2|--fb-flag|arg2\n")

        # Missing expected.txt -> fallback runs even if .stamp exists.
        self._install_blood_binary("demo-tool", 'echo "NO-MANIFEST-BLOOD"\n', expected_hash="h1", stamp_hash="h1")
        (self.home / ".local/share/blood/expected.txt").unlink()
        r_noexp = self._run_bash("demo-tool arg3", [str(self.local_bin)])
        self.assertEqual(r_noexp.returncode, 0, r_noexp.stderr)
        self.assertEqual(r_noexp.stdout, "FALLBACK|2|--fb-flag|arg3\n")

        # Matching stamp without trailing newline -> Blood binary runs.
        self._install_blood_binary("demo-tool", 'echo "FRESH-BLOOD"\n', expected_hash="h2", stamp_hash="h2")
        (self.blood_bin / ".demo-tool.stamp").write_text("h2", encoding="utf-8")
        r_fresh = self._run_bash("demo-tool", [str(self.local_bin)])
        self.assertEqual(r_fresh.returncode, 0, r_fresh.stderr)
        self.assertEqual(r_fresh.stdout, "FRESH-BLOOD\n")

        # Pointing BLOOD_INSTALL_NATIVE at ~/.local/bin (wrapper dir) breaks recursion via BLOOD_EXEC_SEEN.
        (self.local_bin / ".demo-tool.stamp").write_text("h2\n", encoding="utf-8")
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.local_bin}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "BLOOD_INSTALL_NATIVE": str(self.local_bin),
        }
        r_loop = subprocess.run(["/bin/bash", "-c", "demo-tool loop"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_loop.returncode, 0, r_loop.stderr)
        self.assertEqual(r_loop.stdout, "FALLBACK|2|--fb-flag|loop\n")

    def test_rejects_bad_usage_and_path_traversal(self) -> None:
        # Install sibling agent-refuse next to blood-exec and omit ~/.local/bin from PATH to prove
        # full-path invocation still logs and exits 2 without AGENT_REFUSE set.
        shutil.copy2(AGENT_REFUSE, self.local_bin / "agent-refuse")
        (self.local_bin / "agent-refuse").chmod(0o755)
        guard_log = self.tmp / "guard.jsonl"
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "AGENT_HARNESS_GUARD_LOG": str(guard_log),
        }
        for bad_args in ([], ["a", "b"], ["bad/name", "echo", "--"], ["..", "echo", "--"], ["demo", "--"], ["demo", "echo", "no-sep"]):
            r = subprocess.run([str(self.local_bin / "blood-exec"), *bad_args], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2, (bad_args, r.stderr))
            self.assertIn("blood-exec:", r.stderr)
        rows = [json.loads(line) for line in guard_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row["tool"] == "blood-exec" and row["exit"] == 2 for row in rows))

    def test_design_matrix_wrapper_uses_blood_when_present_and_python_when_absent(self) -> None:
        shutil.copy2(DMAT_SHIM, self.local_bin / "design-matrix")
        (self.local_bin / "design-matrix").chmod(0o755)
        self._install_blood_binary("design-matrix", 'echo "BLOOD-DMAT-HELP"\n')
        r_bl = self._run_bash("design-matrix --help", [str(self.local_bin)])
        self.assertEqual(r_bl.returncode, 0, r_bl.stderr)
        self.assertEqual(r_bl.stdout, "BLOOD-DMAT-HELP\n")

        (self.blood_bin / "design-matrix").unlink()
        py_script = ROOT / "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/design_matrix.py"
        state_home = self.tmp / "state"
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.local_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "XDG_STATE_HOME": str(state_home),
            "DESIGN_MATRIX_SCRIPT": str(py_script),
        }
        r_py = subprocess.run(["/bin/bash", "-c", "design-matrix --help"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r_py.returncode, 0, r_py.stderr)
        self.assertIn("design_matrix", r_py.stdout)
        log_file = state_home / "designing-the-smallest-version/log.jsonl"
        self.assertTrue(log_file.is_file())


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class BloodExecProfileIsolationTests(unittest.TestCase):
    def test_personal_and_work_mac_manage_blood_exec(self) -> None:
        for label, profile, data, want in (
            ("personal-desktop", "personal", {"chezmoi": {"os": "linux"}}, True),
            ("personal-container", "personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}}, True),
            ("work", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}}, True),
            ("work-linux", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "linux"}}, False),
            ("termux", "termux", {"chezmoi": {"os": "linux"}}, False),
        ):
            cm = source_tree.ScratchChezmoi(profile)
            managed = set(cm.run("managed", "--override-data", json.dumps(data), "--path-style=relative", text=True, check=True).stdout.splitlines())
            if want:
                self.assertIn(".local/bin/blood-exec", managed, label)
                self.assertIn(".local/share/blood/expected.txt", managed, label)
            else:
                self.assertNotIn(".local/bin/blood-exec", managed, label)
                self.assertNotIn(".local/share/blood/expected.txt", managed, label)


if __name__ == "__main__":
    unittest.main()
