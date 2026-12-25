#!/usr/bin/env python3
"""blood/design-matrix: all 59 Axiomatic Design matrix CLI tests run against the compiled Blood binary, plus profile/work isolation checks.

Runs against the compiled Blood `design-matrix` binary when Blood + Clang 16+ are available (the CI `blood` job and personal machines).

    python3 tests/blood/test_design_matrix.py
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
PKG_DIR = REPO / "blood/design-matrix"
ORIG_TEST_PATH = REPO / "tests/designing-the-smallest-version/test_design_matrix.py"

sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

_blood_spec = importlib.util.spec_from_file_location("blood_cli", REPO / "scripts/blood.py")
BLOOD_CLI = importlib.util.module_from_spec(_blood_spec)
_blood_spec.loader.exec_module(BLOOD_CLI)

_orig_spec = importlib.util.spec_from_file_location("orig_design_matrix_tests", ORIG_TEST_PATH)
ORIG_TESTS = importlib.util.module_from_spec(_orig_spec)
_orig_spec.loader.exec_module(ORIG_TESTS)


def _find_blood() -> str | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    cand = Path.home() / ".local/bin/blood"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return shutil.which("blood")


_BUILD_DIR: tempfile.TemporaryDirectory | None = None
_BINARY: Path | None = None


def _ensure_binary() -> Path:
    global _BUILD_DIR, _BINARY
    if _BINARY is not None:
        return _BINARY
    blood_bin = _find_blood()
    cc_ok, _, cc_detail = BLOOD_CLI.check_clang()
    if not blood_bin or not cc_ok:
        if os.environ.get("BLOOD_BIN"):
            raise RuntimeError(f"BLOOD_BIN is set but blood or clang 16+ is unusable ({blood_bin=}, {cc_detail})")
        raise unittest.SkipTest(f"blood toolchain or clang 16+ unavailable ({blood_bin=}, {cc_detail})")
    _BUILD_DIR = tempfile.TemporaryDirectory(prefix="dmat-blood-test-")
    out = Path(_BUILD_DIR.name) / "design-matrix"
    db = Path(_BUILD_DIR.name) / "db"
    db.mkdir()
    r = subprocess.run(
        [blood_bin, "--db", str(db), "build", "--release", "-o", str(out)],
        cwd=PKG_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if r.returncode != 0:
        raise RuntimeError(f"blood build failed:\n{r.stdout}\n{r.stderr}")
    _BINARY = out
    return out


def setUpModule() -> None:
    binary = _ensure_binary()

    def blood_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(binary), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "XDG_STATE_HOME": ORIG_TESTS.STATE},
        )

    ORIG_TESTS.cli = blood_cli


def tearDownModule() -> None:
    global _BUILD_DIR, _BINARY
    if _BUILD_DIR is not None:
        _BUILD_DIR.cleanup()
        _BUILD_DIR = None
        _BINARY = None


# Subclass every TestCase from tests/designing-the-smallest-version/test_design_matrix.py
# into this module so unittest shares one setUpModule/tearDownModule lifecycle across all 59 tests.
for _name, _obj in list(vars(ORIG_TESTS).items()):
    if isinstance(_obj, type) and issubclass(_obj, unittest.TestCase) and _obj is not unittest.TestCase:
        globals()[_name] = type(_name, (_obj,), {"__module__": __name__})
del _name, _obj


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class DesignMatrixProfileIsolation(unittest.TestCase):
    def test_personal_desktop_uses_blood_while_work_and_container_keep_python(self):
        tmpl = (REPO / "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version/SKILL.md.tmpl").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="dmat-skill-") as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")
            for label, override, want, forbid in (
                ("personal-desktop", {"profile": "personal", "chezmoi": {"os": "linux"}}, "Run `design-matrix TABLE.md", "design_matrix.py"),
                ("personal-container", {"profile": "personal", "chezmoi": {"os": "linux"}, "container": {"enabled": True}}, "Run `python3 <skill-dir>/scripts/design_matrix.py TABLE.md", "`design-matrix "),
                ("work", {**WORK_DATA, "profile": "axon-work-computer", "chezmoi": {"os": "darwin"}}, "Run `python3 <skill-dir>/scripts/design_matrix.py TABLE.md", "`design-matrix "),
            ):
                out = subprocess.run(
                    ["chezmoi", "--source", str(REPO), "--config", str(cfg), "execute-template", "--override-data", json.dumps(override)],
                    input=tmpl,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=60,
                ).stdout
                self.assertIn(want, out, label)
                self.assertNotIn(forbid, out, label)

        py_rel = ".local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/design_matrix.py"
        for label, profile, data, expect_py in (
            ("personal-desktop", "personal", {"chezmoi": {"os": "linux"}}, False),
            ("personal-container", "personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}}, True),
            ("work", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}}, True),
        ):
            cm = source_tree.ScratchChezmoi(profile)
            managed = set(cm.run("managed", "--override-data", json.dumps(data), "--path-style=relative", text=True, check=True).stdout.splitlines())
            if expect_py:
                self.assertIn(py_rel, managed, label)
            else:
                self.assertNotIn(py_rel, managed, label)


if __name__ == "__main__":
    unittest.main()
