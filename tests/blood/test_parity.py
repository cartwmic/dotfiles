#!/usr/bin/env python3
"""Shared Python-vs-Blood parity suite and blood-exec wrapper enforcement.

1. BloodWrapperEnforcementTests (runs on every host, no Blood compiler needed):
   Fails whenever any Blood entry package under blood/<name>/ has a start command at
   dot_local/bin/executable_<name> that does not dispatch through ~/.local/bin/blood-exec,
   or is missing from scripts/blood-changed.py.

2. BloodPythonParityTests (runs whenever Blood + Clang 16+ are available):
   Compiles each Blood rewrite with a Python counterpart (decision-measures, design-matrix)
   and runs old (Python) and new (Blood, both direct and through the installed blood-exec
   wrapper with ~/.local/share/blood/bin absent from PATH) side by side, asserting identical
   exit codes, byte-for-byte identical stdout, and matching run-log outcomes.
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

REPO = Path(__file__).resolve().parents[2]
BLOOD_EXEC = REPO / "dot_local/bin/executable_blood-exec"
MAIN_THREAD = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BLOOD_CLI = _load_module("blood_cli_parity", REPO / "scripts/blood.py")
BLOOD_CHANGED = _load_module("blood_changed_parity", REPO / "scripts/blood-changed.py")
DM_TESTS = _load_module("dm_tests_parity", REPO / "tests/blood/test_decision_measures.py")


def _find_blood() -> str | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    for cand in (Path.home() / ".local/bin/blood",):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    which = shutil.which("blood")
    if which:
        return which
    try:
        return BLOOD_CLI.ensure_cached_blood(REPO / "scripts/ci-tool-pins.txt")
    except Exception:
        return None


def _make_probe(path: Path, tag: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nprintf "{tag}|%d" "$#"; for a in "$@"; do printf "|%s" "$a"; done; printf "\\n"\n', encoding="utf-8")
    path.chmod(0o755)


class BloodWrapperEnforcementTests(unittest.TestCase):
    def test_every_blood_wrapper_dispatches_via_blood_exec_and_triggers_ci(self) -> None:
        entry_pkgs = [p.name for p in BLOOD_CLI.find_packages(REPO) if BLOOD_CLI.has_entry(p)]
        wrapped = [name for name in entry_pkgs if (REPO / f"dot_local/bin/executable_{name}").exists()]
        self.assertIn("decision-measures", wrapped)
        self.assertIn("design-matrix", wrapped)

        with tempfile.TemporaryDirectory(prefix="blood-wrap-enforce-") as td:
            tmp = Path(td)
            home = tmp / "home"
            local_bin = home / ".local/bin"
            blood_bin = home / ".local/share/blood/bin"
            local_bin.mkdir(parents=True)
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
        cc_ok, _, cc_detail = BLOOD_CLI.check_clang()
        if not cc_ok:
            raise unittest.SkipTest(f"Clang 16+ unavailable: {cc_detail}")
        blood_bin = _find_blood()
        if not blood_bin:
            raise unittest.SkipTest("blood compiler unavailable")

        cls._build_dir = tempfile.TemporaryDirectory(prefix="blood-parity-bins-")
        root = Path(cls._build_dir.name)
        cls._bins = {}
        for name in ("decision-measures", "design-matrix"):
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

    def _run_pair(
        self,
        name: str,
        argv: list[str],
        tmp: Path,
        label: str,
        *,
        via_wrapper: bool = False,
        expect_log_rel: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
        home = tmp / f"home-{label}"
        local_bin = home / ".local/bin"
        blood_bin = home / ".local/share/blood/bin"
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
            "DESIGN_MATRIX_SCRIPT": str(
                REPO / "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/design_matrix.py"
            ),
        }
        bl_env = {**py_env, "XDG_STATE_HOME": str(state_bl)}

        if via_wrapper:
            shutil.copy2(self._bins[name], blood_bin / name)
            (blood_bin / name).chmod(0o755)
            r_bl = subprocess.run(["/bin/bash", "-c", f'{name} "$@"', "_", *argv], env=bl_env, capture_output=True, text=True, timeout=30)
            (blood_bin / name).unlink()
            r_py = subprocess.run(["/bin/bash", "-c", f'{name} "$@"', "_", *argv], env=py_env, capture_output=True, text=True, timeout=30)
        else:
            py_cmd = (
                [sys.executable, str(REPO / "scripts/decision-measures.py"), *argv]
                if name == "decision-measures"
                else [sys.executable, "-I", py_env["DESIGN_MATRIX_SCRIPT"], *argv]
            )
            r_bl = subprocess.run([str(self._bins[name]), *argv], env=bl_env, capture_output=True, text=True, timeout=30)
            r_py = subprocess.run(py_cmd, env=py_env, capture_output=True, text=True, timeout=30)

        self.assertEqual(r_bl.returncode, r_py.returncode, (name, label, r_bl.stderr, r_py.stderr))
        if r_py.returncode == 0:
            self.assertEqual(r_bl.stdout, r_py.stdout, (name, label))
            self.assertEqual(r_bl.stderr, r_py.stderr, (name, label))
        elif r_py.returncode == 1:
            self.assertEqual(r_bl.stdout, r_py.stdout, (name, label))

        if expect_log_rel and r_py.returncode in (0, 1):
            bl_lines = (state_bl / expect_log_rel).read_text(encoding="utf-8").splitlines()
            py_lines = (state_py / expect_log_rel).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(bl_lines), 1, (name, label))
            self.assertEqual(len(py_lines), 1, (name, label))
            self.assertEqual(json.loads(bl_lines[0])["outcome"], json.loads(py_lines[0])["outcome"], (name, label))
        return r_bl, r_py

    def test_decision_measures_matches_python_direct_and_via_wrapper(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dm-parity-") as td:
            tmp = Path(td)
            log = tmp / "workflows.jsonl"
            db = tmp / "statev2.sqlite"
            rows = [
                {"utc": "2026-12-22T09:00:00Z", "workflow": "decision", "stage": "decision", "run": "r1", "key": "k1", "outcome": "answered", "choice": "yes", "waitMs": 1200, "answeredBy": "Main", "choiceValid": True},
                {"utc": "2026-12-22T09:05:00Z", "workflow": "decision", "stage": "decision", "run": "r2", "key": "k2", "outcome": "answered", "choice": "other", "waitMs": 2400, "answeredBy": "page", "choiceValid": True},
                {"utc": "2026-12-22T09:10:00Z", "workflow": "decision", "stage": "decision", "run": "r3", "key": "k3", "outcome": "answered", "choice": "dismissed", "waitMs": 800, "answeredBy": "Main", "choiceValid": True},
                {"utc": "2026-12-22T09:15:00Z", "workflow": "decision", "stage": "decision", "run": "r4", "key": "k4", "outcome": "answered", "choice": "bad", "waitMs": 500, "answeredBy": "Main", "choiceValid": False, "postedIn": "nowhere"},
                {"utc": "2026-12-22T09:20:00Z", "workflow": "decision", "stage": "decision", "run": "r5", "key": "k5", "outcome": "reply-unconfirmed", "thread": "t-found", "detail": "timeout", "told": ["coordinator"]},
                {"utc": "2026-12-22T09:25:00Z", "workflow": "decision", "stage": "decision", "run": "r6", "key": "k6", "outcome": "reply-unconfirmed", "thread": "t-lost", "detail": "timeout", "told": ["coordinator"]},
                {"utc": "2026-12-22T09:30:00Z", "workflow": "decision", "stage": "decision", "run": "r7", "key": "proof-cli-1", "outcome": "answered", "choice": "yes", "waitMs": 10},
            ]
            log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            DM_TESTS.write_fixture_db(
                db,
                [
                    (MAIN_THREAD, "user", "2026-12-22T10:00:00Z", "Coordinator: status update"),
                    (MAIN_THREAD, "user", "2026-12-22T11:00:00Z", "Coordinator: URGENT: check disk"),
                    (MAIN_THREAD, "user", "2026-12-23T12:00:00Z", "URGENT: server reboot"),
                    ("t-found", "user", "2026-12-22T09:21:00Z", "Decision k5: approved."),
                    ("t-lost", "user", "2026-12-22T09:26:00Z", "Unrelated chatter"),
                ],
            )

            cases = [
                ("full-wrapper", ["--log", str(log), "--db", str(db)], True),
                ("since-date", ["--log", str(log), "--db", str(db), "--since", "2026-12-22T09:10:00Z"], False),
                ("first-2", ["--log", str(log), "--db", str(db), "--first=2"], False),
                ("no-db-devnull", ["--log", str(log), "--db", "/dev/null"], True),
                ("dir-paths", ["--log", str(tmp), "--db", str(tmp)], False),
                ("bad-since", ["--log", str(log), "--db", str(db), "--since", "not-a-date"], False),
                ("missing-opt-val", ["--log", "--db=foo"], False),
            ]
            for label, argv, via_wrapper in cases:
                with self.subTest(case=label):
                    self._run_pair(
                        "decision-measures",
                        argv,
                        tmp,
                        label,
                        via_wrapper=via_wrapper,
                        expect_log_rel="decision-measures/log.jsonl",
                    )

    def test_design_matrix_matches_python_direct_and_via_wrapper(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dmat-parity-") as td:
            tmp = Path(td)
            decoupled = tmp / "decoupled.md"
            decoupled.write_text(
                "## FRs\n| id | text | dp |\n|---|---|---|\n"
                "| FR-1 | First | DP-1 |\n| FR-2 | Second | DP-2 |\n\n"
                "## DPs\n| id | text | parts |\n|---|---|---|\n"
                "| DP-1 | Part A | a.py |\n| DP-2 | Part B | b.py |\n\n"
                "## X\n| fr | dp | reason | evidence |\n|---|---|---|---|\n"
                "| FR-1 | DP-2 | reads B | a.py:10 |\n",
                encoding="utf-8",
            )
            coupled = tmp / "coupled.md"
            coupled.write_text(
                "## FRs\n| id | text | dp |\n|---|---|---|\n"
                "| FR-1 | First | DP-1 |\n| FR-2 | Second | DP-2 |\n\n"
                "## DPs\n| id | text | parts |\n|---|---|---|\n"
                "| DP-1 | Part A | a.py |\n| DP-2 | Part B | b.py |\n\n"
                "## X\n| fr | dp | reason | evidence |\n|---|---|---|---|\n"
                "| FR-1 | DP-2 | reads B | a.py:10 |\n"
                "| FR-2 | DP-1 | reads A | b.py:20 |\n",
                encoding="utf-8",
            )
            target = tmp / "target.md"
            target.write_text(
                "## FRs\n| id | text | dp |\n|---|---|---|\n"
                "| FR-1 | First | DP-1 |\n| FR-2 | Second | DP-2 |\n\n"
                "## DPs\n| id | text | parts |\n|---|---|---|\n"
                "| DP-1 | Part A | a.py |\n| DP-2 | Part B | b.py |\n\n"
                "## X\n| fr | dp | reason | evidence |\n|---|---|---|---|\n\n"
                "## Removed\n| fr | dp | by |\n|---|---|---|\n"
                "| FR-1 | DP-2 | D1 |\n",
                encoding="utf-8",
            )
            invalid = tmp / "invalid.md"
            invalid.write_text(
                "## FRs\n| id | text | dp |\n|---|---|---|\n| FR-1 | First | DP-1 |\n\n"
                "## DPs\n| id | text | parts |\n|---|---|---|\n| DP-1 | Part A | a.py |\n\n"
                "## X\n| fr | dp | reason | evidence |\n|---|---|---|---|\n| FR-1 | DP-9 | bad dp | a.py:1 |\n",
                encoding="utf-8",
            )

            cases = [
                ("decoupled-md-wrapper", [str(decoupled), "--label", "As found"], True),
                ("decoupled-json-wrapper", [str(decoupled), "--json"], True),
                ("coupled-json", [str(coupled), "--json"], False),
                ("as-found-target", [str(target), "--as-found", str(decoupled), "--label=Target"], True),
                ("invalid-exit1", [str(invalid)], False),
                ("missing-file-exit2", [], False),
            ]
            for label, argv, via_wrapper in cases:
                with self.subTest(case=label):
                    self._run_pair(
                        "design-matrix",
                        argv,
                        tmp,
                        label,
                        via_wrapper=via_wrapper,
                        expect_log_rel="designing-the-smallest-version/log.jsonl",
                    )


if __name__ == "__main__":
    unittest.main()
