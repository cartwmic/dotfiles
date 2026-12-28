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
    cand = Path.home() / ".local/bin/blood"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return shutil.which("blood")


def _make_probe(path: Path, tag: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nprintf "{tag}|%d" "$#"; for a in "$@"; do printf "|%s" "$a"; done; printf "\\n"\n', encoding="utf-8")
    path.chmod(0o755)


class BloodWrapperEnforcementTests(unittest.TestCase):
    def test_every_blood_wrapper_dispatches_via_blood_exec_and_triggers_ci(self) -> None:
        entry_pkgs = [p.name for p in BLOOD_CLI.find_packages(REPO) if BLOOD_CLI.has_entry(p)]
        wrapped = [name for name in entry_pkgs if (REPO / f"dot_local/bin/executable_{name}").exists()]
        self.assertIn("decision-measures", wrapped)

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

    def test_phone_notice(self) -> None:
        suite = REPO / "tests/t3-workflows/test_phone_notice.py"
        binary = self._bins["phone-notice"]
        subprocess.run([sys.executable, str(suite), "PhoneNoticeTests"],
                       env={**os.environ, "PHONE_NOTICE_TEST_BIN": str(binary)}, check=True, timeout=120)

        cases = _load_module("phone_cases", suite)
        fixture = cases.Fixture()
        self.addCleanup(fixture.close)
        local = fixture.root / ".local/bin"
        local.mkdir(parents=True)
        stamps = fixture.root / "expected.txt"
        stamps.write_text("paired phone-notice\n")
        (binary.parent / ".phone-notice.stamp").write_text("paired\n")
        env = {"BLOOD_EXEC": str(BLOOD_EXEC), "BLOOD_INSTALL_BIN": str(binary.parent),
               "BLOOD_INSTALL_NATIVE": str(binary.parent), "BLOOD_EXPECTED_STAMPS": str(stamps), "COLUMNS": "80"}
        wrapper = REPO / "dot_local/bin/executable_phone-notice"
        state = fixture.state_dir / "agent-ops/phone-notice-state.json"
        now = 1800000000000
        for args in [
            *(prefix + [flag] for prefix in ([], ["on"], ["off"], ["status"], ["check"]) for flag in ("-h", "--help")),
            [], ["status", "--urgent"], ["check", "--kind", "invalid"],
            ["status"], ["status", "--json"], ["off"], ["check", "--json"], ["on"],
            ["check", "--json"], ["check", "--urgent", "--key=test", "--question", "Ship?", "--json"],
        ]:
            with self.subTest(args=args):
                before = state.read_bytes() if state.exists() else None
                py = fixture.run(*args, now_ms=now, PHONE_NOTICE_TEST_BIN=str(cases.PHONE_NOTICE_BIN))
                expected = json.loads(state.read_bytes()) if state.exists() else None
                if before is None:
                    state.unlink(missing_ok=True)
                else:
                    state.write_bytes(before)
                native = fixture.run(*args, now_ms=now, PHONE_NOTICE_TEST_BIN=str(wrapper), **env)
                self.assertEqual((native.returncode, native.stdout, bool(native.stderr)),
                                 (py.returncode, py.stdout, bool(py.stderr)))
                self.assertEqual(json.loads(state.read_bytes()) if state.exists() else None, expected)
                if state.exists():
                    self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        (local / "phone-notice.py").symlink_to(cases.PHONE_NOTICE_BIN)
        for width in ("45", "118"):
            py = fixture.run("check", "--help", COLUMNS=width, PHONE_NOTICE_TEST_BIN=str(cases.PHONE_NOTICE_BIN))
            wrapped = fixture.run("check", "--help", PHONE_NOTICE_TEST_BIN=str(wrapper), **{**env, "COLUMNS": width})
            self.assertEqual((wrapped.returncode, wrapped.stdout), (0, py.stdout))
        log = fixture.state_dir / "agent-ops/workflows.jsonl"
        records = [json.loads(line) for line in log.read_text().splitlines()]
        actions = [row for row in records if "action_id" in row]
        self.assertEqual(len({row["action_id"] for row in actions}), len(actions))
        self.assertTrue(any(row["outcome"] == "refused" for row in actions))
        self.assertTrue(any(row["outcome"] == "sent" for row in actions))
        self.assertNotIn("Ship?", log.read_text())
        self.assertEqual([r["body"] for r in fixture.ntfy.requests], ["Ship?", "Ship?"])


    @classmethod
    def setUpClass(cls) -> None:
        blood_bin = _find_blood()
        cc_ok, _, cc_detail = BLOOD_CLI.check_clang()
        if not blood_bin or not cc_ok:
            if os.environ.get("BLOOD_BIN"):
                raise RuntimeError(f"BLOOD_BIN is set but blood or clang 16+ is unusable ({blood_bin=}, {cc_detail})")
            raise unittest.SkipTest(f"blood toolchain or clang 16+ unavailable ({blood_bin=}, {cc_detail})")

        cls._build_dir = tempfile.TemporaryDirectory(prefix="blood-parity-bins-")
        root = Path(cls._build_dir.name)
        cls._bins = {}
        for name in ("decision-measures", "phone-notice", "repo-facts", "shx-waiting", "test-changed", "unread-results"):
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

    def test_decision_measures_matches_python_direct_and_via_wrapper(self) -> None:
        py_script = REPO / "scripts/decision-measures.py"
        with tempfile.TemporaryDirectory(prefix="dm-parity-") as td:
            tmp = Path(td)
            log = tmp / "workflows.jsonl"
            db = tmp / "statev2.sqlite"
            rows = [
                {"utc": "2026-12-21T23:00:00Z", "workflow": "decision", "stage": "decision", "run": "r0", "key": "k0", "outcome": "answered", "choice": "yes", "waitMs": 500, "answeredBy": "Main", "choiceValid": True},
                {"utc": "2026-12-22T09:00:00Z", "workflow": "decision", "stage": "decision", "run": "r1", "key": "k1", "outcome": "answered", "choice": "yes", "waitMs": 1200, "answeredBy": "Main", "choiceValid": True},
                {"utc": "2026-12-22T09:05:00Z", "workflow": "decision", "stage": "decision", "run": "r2", "key": "k2", "outcome": "answered", "choice": "other", "waitMs": 2400, "answeredBy": "page", "choiceValid": True},
                {"utc": "2026-12-22T09:10:00Z", "workflow": "decision", "stage": "decision", "run": "r3", "key": "k3", "outcome": "answered", "choice": "dismissed", "waitMs": 800, "answeredBy": "Main", "choiceValid": True},
                {"utc": "2026-12-22T09:14:00Z", "workflow": "decision", "stage": "decision", "run": "r4", "key": "k4", "outcome": "opened", "postedIn": "nowhere"},
                {"utc": "2026-12-22T09:15:00Z", "workflow": "decision", "stage": "decision", "run": "r4", "key": "k4", "outcome": "answered", "choice": "bad", "waitMs": 500, "answeredBy": "Main", "choiceValid": False},
                {"utc": "2026-12-22T09:19:00Z", "workflow": "decision", "stage": "decision", "run": "r5", "key": "k5", "outcome": "answered", "choice": "yes", "waitMs": 900, "answeredBy": "Main", "choiceValid": True},
                {"utc": "2026-12-22T09:20:00Z", "workflow": "decision", "stage": "decision", "run": "r5", "key": "k5", "outcome": "reply-unconfirmed", "thread": "t-found", "detail": "timeout", "told": ["coordinator"]},
                {"utc": "2026-12-22T09:24:00Z", "workflow": "decision", "stage": "decision", "run": "r6", "key": "k6", "outcome": "answered", "choice": "yes", "waitMs": 900, "answeredBy": "Main", "choiceValid": True},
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

            log80 = tmp / "log80.jsonl"
            log80.write_text(
                "\n".join(
                    json.dumps(
                        {
                            "utc": f"2026-12-22T09:{i // 60:02d}:{i % 60:02d}Z",
                            "workflow": "decision",
                            "stage": "decision",
                            "run": f"r80-{i}",
                            "key": f"k80-{i}",
                            "outcome": "answered",
                            "choice": "dismissed" if i == 0 else "yes",
                            "waitMs": 100,
                            "answeredBy": "Main",
                            "choiceValid": True,
                        }
                    )
                    for i in range(80)
                )
                + "\n",
                encoding="utf-8",
            )

            bad_log = tmp / "bad-utf8.jsonl"
            bad_log.write_bytes(b"\xff\xfe\xfd\n")
            bad_schema_db = tmp / "bad-schema.sqlite"
            DM_TESTS.write_fixture_db(bad_schema_db, [(MAIN_THREAD, "user", "2026-12-22T10:00:00Z", "x")], table="wrong_table")

            cases = [
                ("help", ["--help"], True),
                ("help-short", ["-h"], False),
                ("full-wrapper", ["--log", str(log), "--db", str(db)], True),
                ("since-date", ["--log", str(log), "--db", str(db), "--since", "2026-12-22T09:10:00Z"], False),
                ("since-compact", ["--log", str(log), "--db", str(db), "--since", "20261222"], True),
                ("since-hour", ["--log", str(log), "--db", str(db), "--since", "2026-12-22T09"], False),
                ("since-hour-tz", ["--log", str(log), "--db", str(db), "--since", "2026-12-22T10+01"], False),
                ("since-comma-frac", ["--log", str(log), "--db", "/dev/null", "--since", "2026-12-22T09:00:00,5Z"], False),
                ("since-nanos", ["--log", str(log), "--db", "/dev/null", "--since", "2026-12-22T09:00:00.123456789Z"], False),
                ("since-compact-tz", ["--log", str(log), "--db", "/dev/null", "--since", "20261222T100000+0100"], False),
                ("since-lower-z", ["--log", str(log), "--db", "/dev/null", "--since", "20261222T1030z"], False),
                # Exotic Python fromisoformat forms handled directly by the Blood binary via python3 fallback.
                ("since-underscore-sep", ["--log", str(log), "--db", "/dev/null", "--since", "2026-12-22_10:30"], False),
                ("since-week-date", ["--log", str(log), "--db", "/dev/null", "--since", "2026W522"], False),
                ("since-hour-24", ["--log", str(log), "--db", "/dev/null", "--since", "2026-12-22T24:00:00Z"], False),
                ("since-year-9999", ["--log", str(log), "--db", "/dev/null", "--since", "9999-12-31T00:00:00Z"], False),
                ("since-submin-tz", ["--log", str(log), "--db", "/dev/null", "--since", "2026-12-22T10:15:30+01:00:00"], False),
                ("since-submin-compact-tz", ["--log", str(log), "--db", "/dev/null", "--since", "2026-12-22T10:15:30+010030"], False),
                ("first-2", ["--log", str(log), "--db", str(db), "--first=2"], False),
                ("first-neg1", ["--log", str(log), "--db", str(db), "--first", "-1"], True),
                ("first-neg99", ["--log", str(log), "--db", str(db), "--first", "-99"], False),
                ("first-zero", ["--log", str(log), "--db", str(db), "--first", "0"], False),
                ("share-1-of-80", ["--log", str(log80), "--db", "/dev/null"], True),
                ("no-db-devnull", ["--log", str(log), "--db", "/dev/null"], True),
                ("rel-missing-db", ["--log", str(log), "--db", "./missing.sqlite"], False),
                ("dir-paths", ["--log", str(tmp), "--db", str(tmp)], False),
                ("bad-log-utf8", ["--log", str(bad_log), "--db", "/dev/null"], False),
                ("bad-schema-db", ["--log", str(log), "--db", str(bad_schema_db)], False),
                ("bad-since", ["--log", str(log), "--db", str(db), "--since", "not-a-date"], False),
                ("missing-opt-val", ["--log", "--db=foo"], False),
            ]
            for label, argv, via_wrapper in cases:
                with self.subTest(case=label):
                    r_bl, _ = self._run_pair(
                        "decision-measures",
                        py_script,
                        argv,
                        tmp,
                        label,
                        via_wrapper=via_wrapper,
                        expect_log_rel="decision-measures/log.jsonl",
                    )
                    if label == "full-wrapper":
                        parsed = json.loads(r_bl.stdout)
                        self.assertEqual(len(parsed["m8_lost_answers"]), 1)
                        self.assertEqual(parsed["m8_lost_answers"][0]["key"], "k6")
                        self.assertEqual(parsed["m9_coordinator_not_told"], ["k4"])
                    elif label == "share-1-of-80":
                        self.assertEqual(json.loads(r_bl.stdout)["m7_dismissed_share"], 0.013)
                    elif label in ("since-compact", "since-hour", "since-hour-tz"):
                        self.assertEqual(json.loads(r_bl.stdout)["answered"], 6)
                    elif label == "since-nanos":
                        self.assertEqual(r_bl.returncode, 0)
                        self.assertEqual(json.loads(r_bl.stdout)["answered"], 6)
                    elif label in ("since-underscore-sep", "since-week-date", "since-hour-24", "since-year-9999", "since-submin-tz", "since-submin-compact-tz"):
                        self.assertEqual(r_bl.returncode, 0)
                    elif label == "first-neg1":
                        parsed = json.loads(r_bl.stdout)
                        self.assertEqual(parsed["window"], 6)
                        self.assertEqual(parsed["m6_bad_signals_of_window"], 1)

            # Paired /dev/full test: both Blood and Python must exit 1 (not Python's 120) and log write_stdout.
            devfull = Path("/dev/full")
            if devfull.exists():
                for mode, argv in (("report-devfull", ["--log", str(log), "--db", "/dev/null"]), ("help-devfull", ["--help"])):
                    st_bl = tmp / f"st-bl-{mode}"
                    st_py = tmp / f"st-py-{mode}"
                    with open(devfull, "wb") as sink_bl, open(devfull, "wb") as sink_py:
                        r_bl = subprocess.run([str(self._bins["decision-measures"]), *argv], stdout=sink_bl, stderr=subprocess.PIPE, text=True, timeout=30, env={**os.environ, "XDG_STATE_HOME": str(st_bl)})
                        r_py = subprocess.run([sys.executable, str(py_script), *argv], stdout=sink_py, stderr=subprocess.PIPE, text=True, timeout=30, env={**os.environ, "XDG_STATE_HOME": str(st_py)})
                    self.assertEqual((r_bl.returncode, r_py.returncode), (1, 1), (mode, r_bl.stderr, r_py.stderr))
                    bl_row = json.loads((st_bl / "decision-measures/log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
                    py_row = json.loads((st_py / "decision-measures/log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
                    self.assertEqual((bl_row["outcome"], bl_row["operation"]), ("failed", "write_stdout"), mode)
                    self.assertEqual((py_row["outcome"], py_row["operation"]), ("failed", "write_stdout"), mode)

            # Isolated python3 -I check: a poisoned datetime.py in cwd must not affect exotic --since parsing.
            poison_dir = tmp / "poison-cwd"
            poison_dir.mkdir()
            (poison_dir / "datetime.py").write_text('raise RuntimeError("cwd shadowed stdlib datetime")\n', encoding="utf-8")
            st_iso = tmp / "st-iso"
            r_iso = subprocess.run(
                [str(self._bins["decision-measures"]), "--log", str(log), "--db", "/dev/null", "--since", "2026W522"],
                cwd=poison_dir,
                capture_output=True,
                text=True,
                timeout=30,
                env={**os.environ, "XDG_STATE_HOME": str(st_iso)},
            )
            self.assertEqual(r_iso.returncode, 0, r_iso.stderr)
            self.assertEqual(json.loads(r_iso.stdout)["answered"], 6)


if __name__ == "__main__":
    unittest.main()
