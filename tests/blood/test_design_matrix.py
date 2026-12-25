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
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402
SKILL_DIR = REPO / "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version"
PKG_DIR = REPO / "blood/design-matrix"
ORIG_TEST_PATH = REPO / "tests/designing-the-smallest-version/test_design_matrix.py"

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
    if (PKG_DIR / "package.lock").is_file() or (PKG_DIR.parent / "package.lock").is_file():
        rf = subprocess.run([blood_bin, "pkg", "fetch"], cwd=PKG_DIR, capture_output=True, text=True, timeout=180)
        if rf.returncode != 0:
            raise RuntimeError(f"blood pkg fetch failed:\n{rf.stdout}\n{rf.stderr}")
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


_SKIP_REASON: str | None = None


def setUpModule() -> None:
    global _SKIP_REASON
    try:
        binary = _ensure_binary()
    except unittest.SkipTest as exc:
        _SKIP_REASON = str(exc)
        return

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


def _blood_setup_class(cls) -> None:
    if _SKIP_REASON is not None:
        raise unittest.SkipTest(_SKIP_REASON)
    super(cls, cls).setUpClass()


# Subclass every TestCase from tests/designing-the-smallest-version/test_design_matrix.py
# into this module so unittest shares one setUpModule/tearDownModule lifecycle across all 59 tests.
for _name, _obj in list(vars(ORIG_TESTS).items()):
    if isinstance(_obj, type) and issubclass(_obj, unittest.TestCase) and _obj is not unittest.TestCase:
        globals()[_name] = type(_name, (_obj,), {"__module__": __name__, "setUpClass": classmethod(_blood_setup_class)})
del _name, _obj


class DesignMatrixPythonParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if _SKIP_REASON is not None:
            raise unittest.SkipTest(_SKIP_REASON)
    def _run_both(self, *args: str) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
        assert _BINARY is not None
        py_state = tempfile.mkdtemp(prefix="dmat-py-state-")
        bl_state = tempfile.mkdtemp(prefix="dmat-bl-state-")
        self.addCleanup(lambda: shutil.rmtree(py_state, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(bl_state, ignore_errors=True))
        py = subprocess.run(
            [sys.executable, "-I", str(ORIG_TESTS.SCRIPT), *args],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, "XDG_STATE_HOME": py_state},
        )
        bl = subprocess.run(
            [str(_BINARY), *args],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, "XDG_STATE_HOME": bl_state},
        )
        return py, bl

    def test_byte_for_byte_parity_across_as_found_target_multi_dp_and_stress_inputs(self):
        with tempfile.TemporaryDirectory(prefix="dmat-parity-") as td:
            d = Path(td)
            as_found = d / "as-found.md"
            as_found.write_text(ORIG_TESTS.build(
                [("FR1", "DP1"), ("FR2", "DP2"), ("FR3", "DP3")],
                ["DP1", "DP2", "DP3"],
                [("FR1", "DP2"), ("FR2", "DP3")],
            ), encoding="utf-8")
            target = d / "target.md"
            target.write_text(
                ORIG_TESTS.build(
                    [("FR1", "DP1"), ("FR2", "DP2"), ("FR3", "DP3")],
                    ["DP1", "DP2", "DP3"],
                    [("FR1", "DP2")],
                    ev="D1",
                ) + "\n## Removed\n| fr | dp | by |\n|---|---|---|\n| FR2 | DP3 | D2 |\n",
                encoding="utf-8",
            )
            multi_dp = d / "multi-dp.md"
            multi_dp.write_text(ORIG_TESTS.build(
                [("FR1", "DP2"), ("FR2", "DP2"), ("FR3", "DP1"), ("FR4", "DP1")],
                ["DP1", "DP2"],
            ), encoding="utf-8")
            # 20-FR / 41-X stress input with two cycles and a topological tail.
            stress = d / "stress-20.md"
            s_frs = [(f"FR{i}", f"DP{i}") for i in range(1, 21)]
            s_dps = [f"DP{i}" for i in range(1, 21)]
            s_xs = [(f"FR{i}", f"DP{i + 1}") for i in range(1, 20)]
            s_xs += [("FR3", "DP1"), ("FR8", "DP5")]
            s_xs += [(f"FR{i}", f"DP{i + 2}") for i in range(1, 19)]
            s_xs += [("FR1", "DP10"), ("FR4", "DP12")]
            stress.write_text(ORIG_TESTS.build(s_frs, s_dps, s_xs), encoding="utf-8")

            for label, args in (
                ("as-found-md", (str(as_found), "--label", "As found")),
                ("target-json", (str(target), "--as-found", str(as_found), "--label", "Target", "--json")),
                ("target-md", (str(target), "--as-found", str(as_found), "--label", "Target")),
                ("multi-dp-order-md", (str(multi_dp),)),
                ("multi-dp-order-json", (str(multi_dp), "--json")),
                ("stress-20-json", (str(stress), "--json")),
                ("stress-20-md", (str(stress),)),
            ):
                with self.subTest(label=label):
                    py, bl = self._run_both(*args)
                    self.assertEqual(bl.returncode, py.returncode, bl.stderr)
                    self.assertEqual(bl.stdout, py.stdout)

            # Equals-sign flags, --help table format, Unicode NBSP/LS/em-dash/arrow, no-space ##X, 7-# heading, and empty flags parity.
            nbsp_md = d / "nbsp.md"
            nbsp_md.write_text(
                "##FRs\n| id | text | dp |\n|---|---|---|\n| FR1 | a—b | DP1 |\u2028| FR2 | c→d | DP2 |\n\n"
                "##\u00a0DPs\n| id | text | parts |\n|---|---|---|\n| DP1 | p1 | a.py |\n| DP2 | p2 | b.py |\n\n"
                "##X\n| fr | dp | reason | evidence |\n|---|---|---|---|\n| FR1 | DP2 | r1 — arrow → | src/a.py:1\u00a0src/b.py:2 |\n| FR2 | DP1 | r2 | src/b.py:3 |\n"
                "####### trailing note\n| ignored | row |\n",
                encoding="utf-8",
            )
            py_nbsp, bl_nbsp = self._run_both(str(nbsp_md), "--json", "--out=", "--as-found=")
            self.assertEqual(bl_nbsp.returncode, py_nbsp.returncode, bl_nbsp.stderr)
            self.assertEqual(bl_nbsp.stdout, py_nbsp.stdout)
            self.assertIn("\\u2014", bl_nbsp.stdout)
            self.assertIn("\\u2192", bl_nbsp.stdout)

            out_file = d / "out.md"
            bl_eq = ORIG_TESTS.cli(str(target), f"--as-found={as_found}", "--label=Target", f"--out={out_file}")
            self.assertEqual(bl_eq.returncode, 0, bl_eq.stderr)
            self.assertTrue(out_file.is_file())
            bl_help = ORIG_TESTS.cli("--help")
            self.assertEqual(bl_help.returncode, 0)
            self.assertIn("## FRs", bl_help.stdout)
            self.assertIn("## Removed", bl_help.stdout)

            # Missing option value followed by another flag must exit 2 without creating a file named --json.
            py_miss, bl_miss = self._run_both(str(target), "--out", "--json")
            self.assertEqual(py_miss.returncode, 2)
            self.assertEqual(bl_miss.returncode, 2)
            self.assertFalse((Path.cwd() / "--json").exists())
            py_lbl, bl_lbl = self._run_both(str(target), "--label", "-neg")
            self.assertEqual(py_lbl.returncode, 2)
            self.assertEqual(bl_lbl.returncode, 2)

            # End-of-options marker (`--`) accepts leading-dash filenames.
            dash_md = d / "-draft.md"
            dash_md.write_text(ORIG_TESTS.build([("FR1", "DP1")], ["DP1"]), encoding="utf-8")
            py_dash, bl_dash = self._run_both("--", str(dash_md))
            self.assertEqual(bl_dash.returncode, py_dash.returncode, bl_dash.stderr)
            self.assertEqual(bl_dash.stdout, py_dash.stdout)
            # Trailing `--` after file + option must exit 2 without overwriting `--out` (matches Python argparse).
            keep_out = d / "keep.md"
            keep_out.write_text("KEEP-ME\n", encoding="utf-8")
            py_trail, bl_trail = self._run_both(str(dash_md), "--out", str(keep_out), "--")
            self.assertEqual(py_trail.returncode, 2)
            self.assertEqual(bl_trail.returncode, 2)
            self.assertEqual(keep_out.read_text(encoding="utf-8"), "KEEP-ME\n")
            py_ok_trail, bl_ok_trail = self._run_both(str(dash_md), "--")
            self.assertEqual(bl_ok_trail.returncode, py_ok_trail.returncode, bl_ok_trail.stderr)
            self.assertEqual(bl_ok_trail.stdout, py_ok_trail.stdout)
            py_dbl, bl_dbl = self._run_both("--", str(dash_md), "--")
            self.assertEqual(py_dbl.returncode, 2)
            self.assertEqual(bl_dbl.returncode, 2)
            # Empty positional filename counts as a supplied positional arg (matches Python argparse).
            py_empty_pos, bl_empty_pos = self._run_both("", "--out", str(keep_out), "--", str(dash_md))
            self.assertEqual(py_empty_pos.returncode, 2)
            self.assertEqual(bl_empty_pos.returncode, 2)
            self.assertEqual(keep_out.read_text(encoding="utf-8"), "KEEP-ME\n")
            py_empty_only, bl_empty_only = self._run_both("")
            self.assertEqual(py_empty_only.returncode, 1)
            self.assertEqual(bl_empty_only.returncode, 1)
            old_cwd = os.getcwd()
            try:
                os.chdir(d)
                py_rel, bl_rel = self._run_both("--", "-draft.md")
                self.assertEqual(py_rel.returncode, 0, py_rel.stderr)
                self.assertEqual(bl_rel.returncode, 0, bl_rel.stderr)
                self.assertEqual(bl_rel.stdout, py_rel.stdout)
            finally:
                os.chdir(old_cwd)

    def test_failed_stdout_write_exits_non_zero_and_logs_failed(self):
        assert _BINARY is not None
        devfull = Path("/dev/full")
        if not devfull.exists():
            self.skipTest("/dev/full not available")
        with tempfile.TemporaryDirectory(prefix="dmat-full-") as td:
            p = Path(td) / "m.md"
            p.write_text(ORIG_TESTS.build([("FR1", "DP1")], ["DP1"]), encoding="utf-8")
            state = Path(td) / "state"
            with open(devfull, "wb") as sink:
                r = subprocess.run(
                    [str(_BINARY), str(p)],
                    stdout=sink,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                    env={**os.environ, "XDG_STATE_HOME": str(state)},
                )
            self.assertEqual(r.returncode, 1)
            log_line = (state / "designing-the-smallest-version/log.jsonl").read_text(encoding="utf-8").splitlines()[-1]
            self.assertIn('"outcome": "failed"', log_line)
            self.assertIn('"reason": "stdout write failed"', log_line)


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class DesignMatrixProfileIsolation(unittest.TestCase):
    def test_personal_desktop_uses_blood_while_work_and_container_keep_python(self):
        skill_tmpl = (SKILL_DIR / "SKILL.md.tmpl").read_text(encoding="utf-8")
        ref_tmpl = (SKILL_DIR / "references/axiomatic-design.md.tmpl").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="dmat-skill-") as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")
            for label, override, want_skill, forbid_skill, want_ref in (
                ("personal-desktop", {"profile": "personal", "chezmoi": {"os": "linux"}}, "Run `design-matrix TABLE.md", "design_matrix.py", "shown by `design-matrix --help`"),
                ("personal-container", {"profile": "personal", "chezmoi": {"os": "linux"}, "container": {"enabled": True}}, "Run `python3 <skill-dir>/scripts/design_matrix.py TABLE.md", "`design-matrix ", "at the head of `scripts/design_matrix.py`"),
                ("work", {**WORK_DATA, "profile": "axon-work-computer", "chezmoi": {"os": "darwin"}}, "Run `python3 <skill-dir>/scripts/design_matrix.py TABLE.md", "`design-matrix ", "at the head of `scripts/design_matrix.py`"),
            ):
                for name, tmpl, want, forbid in (
                    ("SKILL.md", skill_tmpl, want_skill, forbid_skill),
                    ("axiomatic-design.md", ref_tmpl, want_ref, None),
                ):
                    out = subprocess.run(
                        ["chezmoi", "--source", str(REPO), "--config", str(cfg), "execute-template", "--override-data", json.dumps(override)],
                        input=tmpl, capture_output=True, text=True, check=True, timeout=60,
                    ).stdout
                    self.assertIn(want, out, (label, name))
                    if forbid:
                        self.assertNotIn(forbid, out, (label, name))

        py_rel = ".local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/design_matrix.py"
        shim_rel = ".local/bin/design-matrix"
        for label, profile, data, expect_shim in (
            ("personal-desktop", "personal", {"chezmoi": {"os": "linux"}}, True),
            ("personal-container", "personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}}, False),
            ("work", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}}, False),
        ):
            cm = source_tree.ScratchChezmoi(profile)
            managed = set(cm.run("managed", "--override-data", json.dumps(data), "--path-style=relative", text=True, check=True).stdout.splitlines())
            # Python copy stays in place on every profile so no machine loses design-matrix if Clang 16+ is missing.
            self.assertIn(py_rel, managed, label)
            if expect_shim:
                self.assertIn(shim_rel, managed, label)
            else:
                self.assertNotIn(shim_rel, managed, label)

        # Wrapper runs design_matrix.py cleanly when no Blood binary is built, and dispatches to Blood when present.
        shim = REPO / "dot_local/bin/executable_design-matrix"
        blood_exec = REPO / "dot_local/bin/executable_blood-exec"
        self.assertTrue(shim.is_file() and os.access(shim, os.X_OK))
        self.assertTrue(blood_exec.is_file() and os.access(blood_exec, os.X_OK))
        with tempfile.TemporaryDirectory(prefix="dmat-fb-") as td:
            empty_blood = Path(td) / "no-blood"
            r_fb = subprocess.run(
                [str(shim), "--help"],
                capture_output=True, text=True, timeout=60,
                env={
                    **os.environ,
                    "BLOOD_EXEC": str(blood_exec),
                    "BLOOD_INSTALL_BIN": str(empty_blood),
                    "DESIGN_MATRIX_SCRIPT": str(SKILL_DIR / "scripts/design_matrix.py"),
                },
            )
            self.assertEqual(r_fb.returncode, 0, r_fb.stderr)
            self.assertIn("design_matrix", r_fb.stdout)

    def test_wrapper_end_to_end_matches_python_with_negative_label_and_off_path_blood(self):
        if _BINARY is None:
            self.skipTest(_SKIP_REASON or "Blood binary unavailable")
        py_script = SKILL_DIR / "scripts/design_matrix.py"
        table = (
            "## FRs\n| id | text | dp |\n|---|---|---|\n| FR-1 | Do one thing | DP-1 |\n\n"
            "## DPs\n| id | text | parts |\n|---|---|---|\n| DP-1 | Part one | p1 |\n\n"
            "## X\n| fr | dp | reason | evidence |\n|---|---|---|---|\n"
        )
        with tempfile.TemporaryDirectory(prefix="dmat-e2e-") as td:
            tmp = Path(td)
            home = tmp / "home"
            local_bin = home / ".local/bin"
            blood_bin = home / ".local/share/blood/bin"
            local_bin.mkdir(parents=True)
            blood_bin.mkdir(parents=True)
            for src, name in (
                (REPO / "dot_local/bin/executable_blood-exec", "blood-exec"),
                (REPO / "dot_local/bin/executable_design-matrix", "design-matrix"),
            ):
                dst = local_bin / name
                shutil.copy2(src, dst)
                dst.chmod(0o755)
            tbl = tmp / "table.md"
            tbl.write_text(table, encoding="utf-8")

            def run_via_wrapper(state_dir: Path, extra_args: list[str]) -> subprocess.CompletedProcess[str]:
                env = {
                    "HOME": str(home),
                    "PATH": f"{local_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
                    "TMPDIR": str(tmp),
                    "XDG_STATE_HOME": str(state_dir),
                    "DESIGN_MATRIX_SCRIPT": str(py_script),
                }
                return subprocess.run(
                    ["/bin/bash", "-c", 'design-matrix "$@"', "_", str(tbl), *extra_args],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            shutil.copy2(_BINARY, blood_bin / "design-matrix")
            (blood_bin / "design-matrix").chmod(0o755)
            for args in (["--json"], ["--label", "-1"], ["--label", "-"], ["--label", "-foo"]):
                st_bl = tmp / f"state-bl-{len(args)}-{args[-1].replace('-', 'm')}"
                st_py = tmp / f"state-py-{len(args)}-{args[-1].replace('-', 'm')}"
                shutil.copy2(_BINARY, blood_bin / "design-matrix")
                (blood_bin / "design-matrix").chmod(0o755)
                r_bl = run_via_wrapper(st_bl, args)
                (blood_bin / "design-matrix").unlink()
                r_py = run_via_wrapper(st_py, args)
                self.assertEqual(r_bl.returncode, r_py.returncode, (args, r_bl.stderr, r_py.stderr))
                if r_py.returncode == 0:
                    self.assertEqual(r_bl.stdout, r_py.stdout, args)
                    self.assertEqual(r_bl.stderr, r_py.stderr, args)
                log_bl = (st_bl / "designing-the-smallest-version/log.jsonl").read_text(encoding="utf-8").splitlines()
                log_py = (st_py / "designing-the-smallest-version/log.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(log_bl), 1, args)
                self.assertEqual(len(log_py), 1, args)
                self.assertEqual(json.loads(log_bl[0])["exit"], r_bl.returncode, args)


if __name__ == "__main__":
    unittest.main()
