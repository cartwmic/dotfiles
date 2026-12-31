#!/usr/bin/env python3
"""Shared Blood wrapper enforcement and Python-vs-Blood parity harness.

1. BloodWrapperEnforcementTests (runs on every host, no Blood compiler needed):
   Fails whenever any Blood entry package under blood/<name>/ has a start command at
   dot_local/bin/executable_<name> that does not dispatch through ~/.local/bin/blood-exec,
   or is missing from scripts/blood-changed.py.

2. BloodPythonParityTests (runs when Blood + Clang 16+ are already installed, or fails
   closed when CI sets BLOOD_BIN):
   Shared paired runner verifying identical exit codes, byte-for-byte identical stdout
   (including --help/-h and all documented options), and matching JSONL run-log outcomes,
   since, first, operation, path, and action_id between Blood (both direct and via
   blood-exec with ~/.local/share/blood/bin off PATH) and the Python fallback.

   Parity contract:
   - Exit codes and stdout (including --help/-h) must match byte-for-byte.
   - Stderr wording on non-zero exits (1 or 2) may differ between Blood and Python;
     tests check only that both emit non-empty diagnostic text on stderr.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from blood_toolchain import BLOOD_CLI, require_compiler

REPO = Path(__file__).resolve().parents[2]
BLOOD_EXEC = REPO / "dot_local/bin/executable_blood-exec"
MAIN_THREAD = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BLOOD_CHANGED = _load_module("blood_changed_parity", REPO / "scripts/blood-changed.py")


def _make_probe(path: Path, tag: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nprintf "{tag}|%d" "$#"; for a in "$@"; do printf "|%s" "$a"; done; printf "\\n"\n', encoding="utf-8")
    path.chmod(0o755)


class BloodWrapperEnforcementTests(unittest.TestCase):
    def test_every_blood_wrapper_dispatches_via_blood_exec_and_triggers_ci(self) -> None:
        entry_pkgs = [p.name for p in BLOOD_CLI.find_packages(REPO) if BLOOD_CLI.has_entry(p)]
        wrapped = [name for name in entry_pkgs if (REPO / f"dot_local/bin/executable_{name}").exists()]
        self.assertIn("design-matrix", wrapped)

        with tempfile.TemporaryDirectory(prefix="blood-wrap-enforce-") as td:
            tmp = Path(td)
            home = tmp / "home"
            local_bin = home / ".local/bin"
            blood_bin = home / ".local/share/blood/bin/.native"
            local_bin.mkdir(parents=True)
            skills = home / ".local/share/agent-harness/canonical/skills"
            skills.parent.mkdir(parents=True)
            skills.symlink_to(REPO / "dot_local/share/agent-harness/canonical/skills", target_is_directory=True)
            shutil.copy2(BLOOD_EXEC, local_bin / "blood-exec")
            (local_bin / "blood-exec").chmod(0o755)

            for name in wrapped:
                with self.subTest(program=name):
                    rel = f"dot_local/bin/executable_{name}"
                    wrapper_src = REPO / rel
                    self.assertTrue(wrapper_src.is_file() and os.access(wrapper_src, os.X_OK), rel)
                    self.assertTrue(
                        BLOOD_CHANGED.paths_touch_blood([rel]),
                        f"{rel} must trigger the blood CI job in scripts/blood-changed.py",
                    )

                    dst = local_bin / name
                    shutil.copy2(wrapper_src, dst)
                    dst.chmod(0o755)
                    _make_probe(blood_bin / name, f"BLOOD:{name}")
                    (home / ".local/share/blood/expected.txt").write_text(f"probe-{name} {name}\n", encoding="utf-8")
                    (blood_bin / f".{name}.stamp").write_text(f"probe-{name}\n", encoding="utf-8")

                    # With ~/.local/share/blood/bin omitted from PATH, invoking the plain command
                    # from ~/.local/bin must still run the Blood binary through blood-exec.
                    env = {
                        "HOME": str(home),
                        "PATH": f"{local_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
                        "TMPDIR": str(tmp),
                        "XDG_STATE_HOME": str(tmp / f"state-{name}"),
                    }
                    r = subprocess.run(
                        ["/bin/bash", "-c", f'{name} "arg one" --flag'],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(r.returncode, 0, (name, r.stderr))
                    self.assertEqual(
                        r.stdout,
                        f"BLOOD:{name}|2|arg one|--flag\n",
                        f"{rel} did not dispatch to ~/.local/share/blood/bin/{name} via blood-exec",
                    )


class BloodPythonParityTests(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory[str] | None = None
    _bins: dict[str, Path] = {}

    @classmethod
    def setUpClass(cls) -> None:
        blood_bin = require_compiler()

        cls._build_dir = tempfile.TemporaryDirectory(prefix="blood-parity-bins-")
        root = Path(cls._build_dir.name)
        cls._bins = {}
        for name in ("repo-facts", "shx-waiting", "test-changed", "unread-results"):
            pkg = REPO / "blood" / name
            if not BLOOD_CLI.fetch_locked_deps(blood_bin, pkg):
                cls._build_dir.cleanup()
                raise RuntimeError(f"blood pkg fetch failed for {name}")
            out = root / name
            db = root / f"db-{name}"
            r = subprocess.run(
                [blood_bin, "--db", str(db), "build", "--release", "-o", str(out)],
                cwd=pkg,
                capture_output=True,
                text=True,
                timeout=300,
            )
            if r.returncode != 0:
                cls._build_dir.cleanup()
                raise RuntimeError(f"blood build failed for {name}:\n{r.stdout}\n{r.stderr}")
            out.chmod(0o755)
            cls._bins[name] = out

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._build_dir is not None:
            cls._build_dir.cleanup()
            cls._build_dir = None

    def test_selector_distinguishes_malformed_requests(self):
        for data, diagnostic in [(b"!", b"invalid selector request"), (b"\xff", b"invalid UTF-8")]:
            with self.subTest(data=data):
                result = subprocess.run([self._bins["test-changed"]], input=data,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertIn(diagnostic, result.stderr)

    @unittest.skipUnless(Path("/dev/full").is_char_device(), "requires a full output device")
    def test_sync_reports_lost_output(self):
        with tempfile.TemporaryDirectory() as d, open("/dev/full", "wb") as full:
            helper = Path(d) / "sync.py"
            helper.write_text("print('synced')\n")
            result = subprocess.run([self._bins["unread-results"], "sync"], stdout=full,
                                    env={**os.environ, "UNREAD_RESULTS_PY": str(helper)}, timeout=10)
            self.assertEqual(result.returncode, 1)

    def test_selector_names_unreadable_file(self):
        missing = "tests/alpha/gone.py"
        request = dict(changes=[dict(path="alpha", literal="alpha", generic=False)],
                       prefixes=[], suites=[dict(folder="tests/alpha", files=[missing])])
        binary = self._bins["test-changed"]
        result = subprocess.run([binary], input=json.dumps(request), text=True,
                                cwd=binary.parent, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn(missing, result.stderr)

    def test_compiled_test_selector(self):
        binary = self._bins["test-changed"]
        subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests/ci-par",
             "-p", "test_test_changed*.py"], cwd=REPO,
            env=dict(os.environ, TEST_CHANGED_FIXTURE=str(binary), XDG_CACHE_HOME=str(binary.parent)),
            check=True, timeout=180,
        )

    def test_compiled_waiting_selector(self):
        native = self._bins["shx-waiting"].parent
        stamp = BLOOD_CLI.expected_source_hashes(REPO)["shx-waiting"]
        (native / ".shx-waiting.stamp").write_text(stamp + "\n")
        subprocess.run(
            [sys.executable, "-IB", REPO / "tests/shx/test_waiting.py"],
            env=dict(os.environ, BLOOD_INSTALL_NATIVE=str(native), BLOOD_EXEC=str(BLOOD_EXEC),
                     BLOOD_EXPECTED_STAMPS=str(REPO / "dot_local/share/blood/expected.txt"),
                     SHX_EXPECT_NATIVE="1"),
            check=True, timeout=180,
        )

    def _run_pair(
        self,
        name: str,
        py_script: Path,
        argv: list[str],
        tmp: Path,
        label: str,
        *,
        via_wrapper: bool = False,
        expect_log_rel: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
        home = tmp / f"home-{label}"
        local_bin = home / ".local/bin"
        blood_bin = home / ".local/share/blood/bin/.native"
        state_bl = tmp / f"state-bl-{label}"
        state_py = tmp / f"state-py-{label}"
        local_bin.mkdir(parents=True, exist_ok=True)
        blood_bin.mkdir(parents=True, exist_ok=True)

        shutil.copy2(BLOOD_EXEC, local_bin / "blood-exec")
        (local_bin / "blood-exec").chmod(0o755)
        shutil.copy2(REPO / f"dot_local/bin/executable_{name}", local_bin / name)
        (local_bin / name).chmod(0o755)

        py_env = {
            "HOME": str(home),
            "PATH": f"{local_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "TMPDIR": str(tmp),
            "XDG_STATE_HOME": str(state_py),
            "CHEZMOI_SOURCE_DIR": str(REPO),
        }
        bl_env = {**py_env, "XDG_STATE_HOME": str(state_bl)}

        if via_wrapper:
            shutil.copy2(self._bins[name], blood_bin / name)
            (blood_bin / name).chmod(0o755)
            (home / ".local/share/blood/expected.txt").write_text(f"parity-{name} {name}\n", encoding="utf-8")
            (blood_bin / f".{name}.stamp").write_text(f"parity-{name}\n", encoding="utf-8")
            r_bl = subprocess.run(["/bin/bash", "-c", f'{name} "$@"', "_", *argv], env=bl_env, capture_output=True, text=True, timeout=30)
            (blood_bin / name).unlink()
            (blood_bin / f".{name}.stamp").unlink()
            r_py = subprocess.run(["/bin/bash", "-c", f'{name} "$@"', "_", *argv], env=py_env, capture_output=True, text=True, timeout=30)
        else:
            r_bl = subprocess.run([str(self._bins[name]), *argv], env=bl_env, capture_output=True, text=True, timeout=30)
            r_py = subprocess.run([sys.executable, str(py_script), *argv], env=py_env, capture_output=True, text=True, timeout=30)

        self.assertEqual(r_bl.returncode, r_py.returncode, (name, label, r_bl.stderr, r_py.stderr))
        if r_py.returncode == 0:
            self.assertEqual(r_bl.stdout, r_py.stdout, (name, label))
            self.assertEqual(r_bl.stderr, r_py.stderr, (name, label))
        elif r_py.returncode == 1:
            self.assertEqual(r_bl.stdout, r_py.stdout, (name, label))
            # Stderr wording on exit 1 may differ by contract; both must print a diagnostic.
            self.assertTrue(r_bl.stderr.strip(), (name, label, "blood stderr empty"))
            self.assertTrue(r_py.stderr.strip(), (name, label, "python stderr empty"))
        elif r_py.returncode == 2:
            # Stderr wording on exit 2 may differ by contract; both must print a diagnostic.
            self.assertTrue(r_bl.stderr.strip(), (name, label, "blood stderr empty"))
            self.assertTrue(r_py.stderr.strip(), (name, label, "python stderr empty"))

        if expect_log_rel and not any(flag in argv for flag in ("-h", "--help")):
            bl_lines = (state_bl / expect_log_rel).read_text(encoding="utf-8").splitlines()
            py_lines = (state_py / expect_log_rel).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(bl_lines), 1, (name, label))
            self.assertEqual(len(py_lines), 1, (name, label))
            bl_row = json.loads(bl_lines[0])
            py_row = json.loads(py_lines[0])
            self.assertTrue(bl_row.get("action_id"), (name, label))
            self.assertTrue(py_row.get("action_id"), (name, label))
            for key in ("outcome", "since", "first", "operation", "path"):
                self.assertEqual(bl_row.get(key), py_row.get(key), (name, label, key, bl_row, py_row))
            if r_py.returncode != 0:
                self.assertTrue(bl_row.get("error"), (name, label, bl_row))
                self.assertTrue(py_row.get("error"), (name, label, py_row))
        return r_bl, r_py

    def test_repo_facts_matches_python(self) -> None:
        subprocess.run(
            [sys.executable, str(REPO / "tests/blood/repo_facts_cases.py")],
            env={**os.environ, "REPO_FACTS_BIN": str(self._bins["repo-facts"])},
            check=True, timeout=300,
        )

    def test_unread_results_matches_python(self) -> None:
        subprocess.run(
            [
                sys.executable, "-m", "unittest", "discover", "-s", str(REPO / "tests/unread-results"),
                "-p", "test_unread_results.py", "-k", "test_full_journey_and_byte_for_byte_parity_including_wal_live_writer",
            ],
            env={**os.environ, "UNREAD_RESULTS_BIN": str(self._bins["unread-results"])},
            check=True, timeout=300,
        )


if __name__ == "__main__":
    unittest.main()
