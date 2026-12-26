#!/usr/bin/env python3
"""blood/decision-measures: M1 to M9 of the decision inbox, from fixture files (a workflows.jsonl and a copy of T3's table).

Runs against the compiled Blood `decision-measures` binary when Blood + Clang 16+ are available (the CI `blood` job and personal machines).

    python3 tests/blood/test_decision_measures.py
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG_DIR = REPO / "blood/decision-measures"
MAIN = "fixture-main"

_spec = importlib.util.spec_from_file_location("blood_cli", REPO / "scripts/blood.py")
BLOOD_CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CLI)


def write_fixture_db(path: Path, messages, table: str = "orchestration_v2_projection_messages") -> Path:
    if path.exists():
        path.unlink()
    with closing(sqlite3.connect(path)) as con:
        populate_fixture(con, messages, table)
    return path


def populate_fixture(con, messages, table="orchestration_v2_projection_messages"):
    con.execute(f"create table {table} (thread_id text, role text, created_at text, payload_json text)")
    for thread, role, at, text in messages:
        con.execute(f"insert into {table} values (?,?,?,?)", (thread, role, at, json.dumps({"text": text})))
    con.commit()


def _find_blood() -> str | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    cand = Path.home() / ".local/bin/blood"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return shutil.which("blood")


def d(**kw):
    return {"workflow": "decision", "stage": "decision", **kw}


class Measures(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory | None = None
    _state_dir: tempfile.TemporaryDirectory | None = None
    _binary: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        blood_bin = _find_blood()
        cc_ok, _, cc_detail = BLOOD_CLI.check_clang()
        if not blood_bin or not cc_ok:
            if os.environ.get("BLOOD_BIN"):
                raise RuntimeError(f"BLOOD_BIN is set but blood or clang 16+ is unusable ({blood_bin=}, {cc_detail})")
            raise unittest.SkipTest(f"blood toolchain or clang 16+ unavailable ({blood_bin=}, {cc_detail})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="dm-blood-test-")
        cls._state_dir = tempfile.TemporaryDirectory(prefix="dm-blood-state-")
        out = Path(cls._build_dir.name) / "decision-measures"
        db = Path(cls._build_dir.name) / "db"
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
        cls._binary = out

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._build_dir is not None:
            cls._build_dir.cleanup()
        if cls._state_dir is not None:
            cls._state_dir.cleanup()

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        workflow = self.dir / "dot_t3/workflows/decision.ts"
        workflow.parent.mkdir(parents=True)
        workflow.write_text(f'const MAIN_THREAD_ID = "{MAIN}"\n')
        self.log = self.dir / "workflows.jsonl"
        self.db = self.dir / "statev2.sqlite"

    def run_cmd(self, *args: str) -> subprocess.CompletedProcess[str]:
        assert self._binary is not None and self._state_dir is not None
        return subprocess.run(
            [str(self._binary), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "CHEZMOI_SOURCE_DIR": str(self.dir), "XDG_STATE_HOME": self._state_dir.name},
        )

    def write_log(self, rows) -> Path:
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n", encoding="utf-8")
        return self.log

    def write_db(self, messages, table: str = "orchestration_v2_projection_messages", name: str = "statev2.sqlite") -> Path:
        return write_fixture_db(self.dir / name, messages, table=table)

    def last_logged(self) -> dict:
        assert self._state_dir is not None
        return json.loads((Path(self._state_dir.name) / "decision-measures/log.jsonl").read_text(encoding="utf-8").splitlines()[-1])

    def test_answer_measures_from_the_log(self):
        self.write_log([
            d(run="r1", key="a", outcome="opened", urgent=False),
            d(run="r1", key="a", outcome="answered", choice="pick", choiceValid=True, reasonMissing=False, hasReason=True, waitMs=1000, answeredBy="Main"),
            d(run="r2", key="b", outcome="answered", choice="other", choiceValid=True, reasonMissing=False, hasReason=True, waitMs=3000, answeredBy="Michael"),
            d(run="r3", key="c", outcome="answered", choice="other", choiceValid=False, rawChoice="yse", reasonMissing=False, hasReason=False, waitMs=5000, answeredBy="Main"),
            d(run="r4", key="e", outcome="answered", choice="merge", choiceValid=True, reasonMissing=True, hasReason=False, waitMs=7000, answeredBy="Main"),
            d(run="r5", key="f", outcome="timeout", waitMs=9),
            d(run="r6", key="g", outcome="withdrawn", waitMs=47000),
            d(run="r6", key="g", outcome="withdrawn", waitMs=47050),
            {"workflow": "vouch", "stage": "decision", "outcome": "answered"},
        ])
        r = self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite"))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["opened"], out["answered"], out["withdrawn"], out["timeouts"]), (1, 4, 1, 1))
        self.assertEqual(out["m1_wait_ms_median"], 4000)
        self.assertEqual(out["m1_wait_ms_per_key"]["b"], 3000)
        self.assertEqual(out["m2_other_of_window"], 1, "a bad choice recorded as other is not counted as other")
        self.assertEqual(out["m3_answered_by"], {"Main": 3, "Michael": 1})
        self.assertEqual(out["m6_bad_signals_of_window"], 2)
        self.assertEqual(
            out["m6_note"],
            "0 expected: T3 refuses a bad choice, a missing required reason and a non-JSON value at signal time (probed on T3 0.1.16); it is an assumption, not probed, that a bare string, null or array answer is refused too; this only counts a bad answer that got past T3",
        )
        self.assertNotIn("above 2", (PKG_DIR / "core.blood").read_text(encoding="utf-8").lower(), "M6 has no change-course trigger")
        first2 = json.loads(self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite"), "--first", "2").stdout)
        self.assertEqual((first2["window"], first2["m3_answered_by"]), (2, {"Main": 1, "Michael": 1}))

    def test_only_a_card_the_owner_dismissed_counts_as_dismissed(self):
        rows = [d(run=f"r{i}", key=f"k{i}", outcome="answered") for i in range(4)] + [d(run="r4", key="k4", outcome="answered", choice="dismissed")]
        rows += [d(run="expired", key="expired", outcome="timeout"), d(run="withdrawn", key="withdrawn", outcome="withdrawn"), d(run="replaced", key="replaced", outcome="withdrawn")] + [
            d(run="r1", key="k1", outcome="opened", postedIn="main"),
            d(run="r2", key="k2", outcome="opened", postedIn="coordinator"),
            d(run="r3", key="k3", outcome="opened", postedIn="nowhere"),
            d(run="r4", key="k4", outcome="opened"),
        ]
        self.write_log(rows)
        out = json.loads(self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)
        self.assertEqual(
            (out["m7_dismissed"], out["m7_dismissed_share"], out["m8_lost_answers"], out["m8_check"], out["m9_coordinator_not_told"], out["change_course"]),
            (["k4"], 0.2, [], [], ["k1", "k3"], False),
            "1 in 5 is not above it",
        )
        self.write_log(rows + [d(run="r5", key="k5", outcome="answered", choice="dismissed")])
        self.assertTrue(json.loads(self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)["change_course"], "2 of 6 is")
        self.write_log(rows + [rows[4], rows[-2]])
        again = json.loads(self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)
        self.assertEqual((again["m7_dismissed"], again["m9_coordinator_not_told"], again["change_course"]), (["k4"], ["k1", "k3"], False), "a restart writes a row twice: it is one card")
        self.write_log([])
        none = json.loads(self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)
        self.assertEqual((none["m7_dismissed_share"], none["change_course"]), (None, False), "no cards yet")

    def test_an_answer_t3_does_not_show_after_an_hour_is_lost(self):
        answered = d(run="r1", key="k1", outcome="answered")
        old = "2026-12-22T09:59:59Z"
        young = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        unsure = d(run="r1", key="k1", outcome="reply-unconfirmed", thread="t", utc=old)
        absent = {**unsure, "outcome": "reply-undelivered"}
        forward = {**d(run="r1", key="k1", outcome="card-answer-forward-failed", utc=old), "stage": "forward-gate"}
        t_unrelated = [("t", "user", "2026-12-22T10:00:00Z", "unrelated")]
        for name, rows, db_msgs, lost, check in (
            ("it did not arrive", [answered, absent], t_unrelated, 1, 0),
            ("it timed out", [answered, unsure], t_unrelated, 1, 0),
            ("a restart ran the step again and wrote a second row", [answered, unsure, {**absent, "detail": "again"}], t_unrelated, 1, 0),
            ("the second row is the one that counts", [answered, absent, {**unsure, "utc": young}], t_unrelated, 0, 1),
            ("it reached neither the lead nor its gate", [answered, unsure, {**forward, "thread": "t"}], t_unrelated, 2, 0),
            ("a restart ran the gate's step again: first its gate was not found, then the send failed", [answered, forward, {**forward, "thread": "t"}], t_unrelated, 1, 0),
            ("it never reached its gate", [answered, {**forward, "thread": "t"}], t_unrelated, 1, 0),
            ("it is in the thread: late, or passed on", [answered, unsure], [("t", "user", "2026-12-22T10:00:00Z", "Decision k1: yes.")], 0, 0),
            ("the hour is not over", [answered, {**unsure, "utc": young}], t_unrelated, 0, 1),
            ("nothing here can tell", [answered, absent], None, 0, 1),
            ("it failed for everyone and there is no thread to look in", [answered, {**absent, "told": [{"thread": "c", "state": "absent"}]}], None, 1, 0),
            ("one of the others may have it", [answered, {**absent, "told": [{"thread": "c", "state": "unknown"}]}], None, 0, 1),
            ("a notice failed, there was no answer", [d(run="r1", key="k1", outcome="off"), absent], t_unrelated, 0, 0),
        ):
            with self.subTest(name):
                self.write_log(rows)
                db_arg = str(self.write_db(db_msgs, name="m8.sqlite")) if db_msgs is not None else str(self.dir / "none.sqlite")
                r = self.run_cmd("--log", str(self.log), "--db", db_arg)
                self.assertEqual(r.returncode, 0, r.stderr)
                out = json.loads(r.stdout)
                self.assertEqual((len(out["m8_lost_answers"]), len(out["m8_check"]), out["change_course"]), (lost, check, lost > 0))

    def test_a_time_without_a_zone_is_utc(self):
        self.write_log([])
        for text, want in (
            ("2026-12-22", "2026-12-22T00:00:00"),
            ("2026-12-22 10:15", "2026-12-22T10:15:00"),
            ("2026-12-22T11:15+01:00", "2026-12-22T10:15:00"),
            ("2026-12-22T10:15Z", "2026-12-22T10:15:00"),
        ):
            r = self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite"), "--since", text)
            self.assertEqual(r.returncode, 0, (text, r.stderr))
            self.assertEqual(self.last_logged()["since"], want, text)
        bad = self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite"), "--since", "yesterday")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("yesterday", bad.stderr)

    def test_the_command_reads_since_the_log_and_t3s_record_together(self):
        def failed(run_id, outcome, thread, utc="2026-12-22T00:10:00Z"):
            return [d(utc=utc, run=run_id, key=run_id, outcome="answered"), d(utc=utc, run=run_id, key=run_id, outcome=outcome, thread=thread, detail="x", told=[])]

        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write_log([
            *failed("old", "reply-undelivered", "lead", "2026-12-01T00:00:00Z"),
            *failed("passed-on", "reply-undelivered", "lead"),
            *failed("came-late", "reply-unconfirmed", "mcp:lead"),
            *failed("unseen", "reply-unconfirmed", "lead"),
            *failed("no-thread", "reply-undelivered", ""),
            *failed("just-now", "reply-unconfirmed", "lead", now),
            *failed("gate", "card-answer-forward-failed", "coord"),
            *failed("elsewhere", "reply-unconfirmed", "far"),
        ])
        self.write_db([
            ("mcp:lead", "user", "2026-12-22T10:05:00Z", "Passed on by the Coordinator:\nDecision passed-on: pick.\n(answered by Main)"),
            ("mcp:lead", "user", "2026-12-22T10:05:00Z", "Decision came-late: pick.\n(answered by Main)"),
            ("mcp:lead", "assistant", "2026-12-22T10:05:00Z", "Decision unseen: not a message to the thread"),
            ("other", "user", "2026-12-22T10:05:00Z", "Decision unseen: another thread"),
            ("coord", "user", "2026-12-22T10:05:00Z", "Card gate answers gate run-9:ask (ask ask):\nx"),
        ])
        r = self.run_cmd("--log", str(self.log), "--db", str(self.db), "--since", "2026-12-22")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(([x["key"] for x in out["m8_lost_answers"]], [x["key"] for x in out["m8_check"]], out["change_course"]), (["unseen", "no-thread"], ["just-now", "elsewhere"], True))
        logged = self.last_logged()
        self.assertEqual([logged[k] for k in ("outcome", "since", "answered", "m7_dismissed", "m8_lost_answers", "m8_check")], ["change-course", "2026-12-22T00:00:00", 7, 0, 2, 2])
        self.assertEqual(self.run_cmd("--log", str(self.log), "--since", "yesterday").returncode, 2)

    def test_m2_checks_any_20_answers_not_just_the_first_20(self):
        rows = [d(run=f"r{i}", key=f"k{i}", outcome="answered", choice="pick", choiceValid=True, answeredBy="Main") for i in range(20)]
        rows += [d(run=f"o{i}", key=f"o{i}", outcome="answered", choice="other", choiceValid=True, answeredBy="Main") for i in range(15)]
        self.write_log(rows)
        out = json.loads(self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)
        self.assertEqual(out["answered"], 35)
        self.assertEqual(out["m2_other_of_window"], 15)
        self.assertEqual(out["window"], 20)

    def test_per_day_counts_count_each_message_once(self):
        self.write_log([])
        self.write_db([
            (MAIN, "user", "2026-12-07T10:00:00Z", "Coordinator: fyi one"),
            (MAIN, "user", "2026-12-07T11:00:00Z", "Coordinator: fyi two"),
            (MAIN, "user", "2026-12-07T12:00:00Z", "Coordinator: URGENT: the thing"),
            (MAIN, "user", "2026-12-07T13:00:00Z", "URGENT: plain"),
            (MAIN, "user", "2026-12-08T09:00:00Z", "Coordinator: today"),
            (MAIN, "user", "2026-12-08T09:05:00Z", "Coordinator, on #1456 the thing"),
            (MAIN, "user", "2026-12-08T09:06:00Z", "urgent: the owner's own lowercase chat"),
            (MAIN, "user", "2026-12-08T09:07:00Z", "coordinator: the owner's own lowercase chat"),
            (MAIN, "assistant", "2026-12-08T09:01:00Z", "Coordinator: not a user message"),
            ("other-thread", "user", "2026-12-08T09:02:00Z", "Coordinator: another thread"),
        ])
        r = self.run_cmd("--log", str(self.log), "--db", str(self.db))
        self.assertEqual(r.returncode, 0, r.stderr)
        days = {x["day"]: (x["m4"], x["m5"]) for x in json.loads(r.stdout)["m4_m5_per_day"]}
        self.assertEqual(days, {"2026-12-07": (2, 2), "2026-12-08": (2, 0)})

    def test_read_only_wal_matches_python_before_checkpoint(self):
        self.write_log([])
        args = ["--log", str(self.log), "--db", str(self.db)]
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute("pragma journal_mode=wal").fetchone(), ("wal",))
            populate_fixture(writer, [(MAIN, "user", "2026-12-07T10:00:00Z", "Coordinator: pending")])
            files = [Path(str(self.db) + suffix) for suffix in ("", "-wal", "-shm")]
            for path in files:
                path.chmod(0o444)
            try:
                reference = subprocess.run(
                    [sys.executable, str(REPO / "scripts/decision-measures.py"), *args],
                    capture_output=True, text=True, check=True,
                    env={**os.environ, "CHEZMOI_SOURCE_DIR": str(self.dir), "XDG_STATE_HOME": str(self.dir)},
                )
                self.assertEqual(json.loads(reference.stdout)["m4_m5_per_day"][0]["m4"], 1)
                actual = self.run_cmd(*args)
                self.assertEqual(actual.returncode, 0, actual.stderr)
                self.assertEqual(actual.stdout, reference.stdout)
            finally:
                for path in files:
                    path.chmod(0o600)

    def test_db_uri_matches_python_with_and_without_the_decoded_file(self):
        self.write_log([
            d(run="r", key="k", outcome="answered"),
            d(run="r", key="k", outcome="reply-undelivered", thread="t", utc="2026-01-01T00:00:00Z"),
        ])
        path = self.write_db([], name="report%20copy.sqlite")
        args = ["--log", str(self.log), "--db", str(path)]
        for exists in (False, True):
            with self.subTest(decoded_file_exists=exists):
                if exists:
                    self.write_db([
                        ("mcp:t", "user", "2026-01-01T00:00:00Z", "Decision k: yes."),
                        (MAIN, "user", "2026-01-01T00:00:00Z", "Coordinator: status"),
                    ], name="report copy.sqlite")
                reference = subprocess.run(
                    [sys.executable, str(REPO / "scripts/decision-measures.py"), *args],
                    capture_output=True, text=True, timeout=60,
                    env={**os.environ, "CHEZMOI_SOURCE_DIR": str(self.dir), "XDG_STATE_HOME": str(self.dir)},
                )
                self.assertEqual(reference.returncode, 0 if exists else 1, reference.stderr)
                actual = self.run_cmd(*args)
                self.assertEqual((actual.returncode, actual.stdout), (reference.returncode, reference.stdout))

    @unittest.skipUnless(Path("/proc/self/io").is_file(), "Linux read counters")
    def test_thread_lookups_skip_unrelated_rows(self):
        def bytes_read():
            return int(dict(line.split(": ") for line in Path("/proc/self/io").read_text().splitlines())["rchar"])

        table = "orchestration_v2_projection_messages"
        rows = [(str(i), "assistant", "", "x" * 900) for i in range(20000)]
        rows.append(("mcp:t", "user", "", "Decision k: yes."))
        self.write_db(rows, table)
        with closing(sqlite3.connect(self.db)) as con:
            self.write_log([])
            before = bytes_read()
            control = self.run_cmd("--log", str(self.log), "--db", str(self.db))
            self.assertEqual(control.returncode, 0, control.stderr)
            self.assertGreater(bytes_read() - before, self.db.stat().st_size // 2,
                               "The unindexed control must detect the scan")
            con.execute(f"create index by_user on {table}(thread_id) where role = 'user'")

            def read_report():
                before = bytes_read()
                result = self.run_cmd("--log", str(self.log), "--db", str(self.db))
                read = bytes_read() - before
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout), read

            limit = self.db.stat().st_size // 2
            _, read = read_report()
            self.assertLess(read, limit, "The daily user count must use the partial index")

            # Thread existence checks include assistant messages. The user-only
            # index cannot answer this question. Verify the control catches it.
            self.write_log([
                d(run="r", key="k", outcome="answered"),
                d(run="r", key="k", outcome="reply-undelivered", thread="t", utc="2026-01-01T00:00:00Z"),
            ])
            unindexed, read = read_report()
            self.assertGreater(read, limit, "The all-role lookup has no applicable index")
            con.execute(f"create index by_thread on {table}(thread_id)")
            indexed, read = read_report()
            self.assertEqual(indexed, unindexed)
            self.assertEqual((indexed["m8_lost_answers"], indexed["m8_check"]), ([], []))
            self.assertLess(read, limit, "The two-name lookup must use the full thread index")

    def test_a_changed_schema_says_so_and_exits_non_zero(self):
        self.write_log([])
        self.write_db([(MAIN, "user", "2026-12-08T09:00:00Z", "x")], table="some_other_table")
        r = self.run_cmd("--log", str(self.log), "--db", str(self.db))
        self.assertEqual(r.returncode, 1)
        self.assertIn("schema changed", r.stderr)
        logged = self.last_logged()
        self.assertEqual(logged["outcome"], "failed")
        self.assertEqual(logged["operation"], "query_db")
        self.assertEqual(logged["path"], str(self.db))
        self.assertIn("schema changed", logged["error"])
        self.assertTrue(logged["action_id"])
        self.assertEqual(logged["first"], 20)

    def test_proof_rows_are_not_counted(self):
        self.write_log([
            d(run="r1", key="k1", outcome="answered", choice="pick", choiceValid=True, answeredBy="Main"),
            d(run="p1", key="proof-cli-20261209-1", outcome="answered", choice="other", choiceValid=True, answeredBy="Main"),
            d(run="p2", key="proof-cli-20261209-2", outcome="answered", choice="pick", choiceValid=False, answeredBy="Main"),
        ])
        out = json.loads(self.run_cmd("--log", str(self.log), "--db", str(self.dir / "none.sqlite")).stdout)
        self.assertEqual(out["answered"], 1, "only the real decision is counted")
        self.assertEqual(out["m2_other_of_window"], 0)
        self.assertEqual(out["m6_bad_signals_of_window"], 0)

    def test_unreadable_existing_log_fails_closed_and_equals_flags_and_help_work(self):
        # Invalid UTF-8 in an existing log must fail closed instead of silently printing 0 answers.
        bad_log = self.dir / "bad.jsonl"
        bad_log.write_bytes(b"\xff\xfe\xfd\n")
        r = self.run_cmd("--log", str(bad_log), "--db", str(self.dir / "none.sqlite"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot read", r.stderr)
        logged = self.last_logged()
        self.assertEqual(logged["outcome"], "failed")
        self.assertEqual(logged["operation"], "read_log")
        self.assertEqual(logged["path"], str(bad_log))
        self.assertTrue(logged["action_id"])
        self.assertEqual(logged["first"], 20)

        # Equals-sign flags and full --help output work.
        self.write_log([])
        r_eq = self.run_cmd(f"--log={self.log}", f"--db={self.dir / 'none.sqlite'}", "--since=2026-12-22")
        self.assertEqual(r_eq.returncode, 0, r_eq.stderr)
        self.assertEqual(self.last_logged()["since"], "2026-12-22T00:00:00")
        r_help = self.run_cmd("--help")
        self.assertEqual(r_help.returncode, 0)
        self.assertIn("M8", r_help.stdout)
        self.assertIn("change course", r_help.stdout)

    def test_failed_stdout_write_exits_non_zero_and_logs_failed(self):
        assert self._binary is not None and self._state_dir is not None
        self.write_log([])
        devfull = Path("/dev/full")
        if not devfull.exists():
            self.skipTest("/dev/full not available")
        with open(devfull, "wb") as sink:
            r = subprocess.run(
                [str(self._binary), "--log", str(self.log), "--db", str(self.dir / "none.sqlite")],
                stdout=sink,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                env={**os.environ, "XDG_STATE_HOME": self._state_dir.name},
            )
        self.assertEqual(r.returncode, 1)
        logged = self.last_logged()
        self.assertEqual(logged["outcome"], "failed")
        self.assertEqual(logged["operation"], "write_stdout")
        self.assertTrue(logged["action_id"])
        self.assertNotIn("path", logged)

    def test_large_threads_exceeding_initial_buffer_succeed(self):
        # Exercise dynamic buffer growth on both M4/M5 (>400 KB) and M8 (>150 KB).
        big_pad = "x" * 16384
        self.write_log([
            d(utc="2026-12-22T00:10:00Z", run="r-big", key="k-big", outcome="answered"),
            d(utc="2026-12-22T00:10:00Z", run="r-big", key="k-big", outcome="reply-unconfirmed", thread="big-thread", detail="x", told=[]),
        ])
        msgs = [(MAIN, "user", f"2026-12-{(i % 16) + 1:02d}T10:00:00Z", f"Coordinator: {big_pad}") for i in range(30)]
        msgs += [("big-thread", "user", "2026-12-22T10:00:00Z", f"noise {big_pad}") for _ in range(10)]
        msgs.append(("big-thread", "user", "2026-12-22T10:05:00Z", "Decision k-big: pick."))
        self.write_db(msgs)
        r = self.run_cmd("--log", str(self.log), "--db", str(self.db))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(len(out["m4_m5_per_day"]), 14)
        self.assertEqual(out["m4_m5_per_day"][0]["day"], "2026-12-16")
        self.assertEqual(out["m4_m5_per_day"][-1]["day"], "2026-12-03")
        self.assertEqual(out["m8_lost_answers"], [])
        self.assertEqual(out["m8_check"], [])

    def test_readme_keeps_python_command_in_container_mode_and_work_profile(self):
        if not shutil.which("chezmoi"):
            self.skipTest("chezmoi not installed")
        tmpl = (REPO / "dot_local/share/agent-harness/README.md.tmpl").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="dm-readme-") as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")
            for label, override, want in (
                ("personal-desktop", {"profile": "personal", "chezmoi": {"os": "linux"}}, "`decision-measures`."),
                ("personal-container", {"profile": "personal", "chezmoi": {"os": "linux"}, "container": {"enabled": True}}, "`decision-measures`."),
                ("work", {"profile": "axon-work-computer", "chezmoi": {"os": "darwin"}}, "`python3 scripts/decision-measures.py`."),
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

        # Wrapper in ~/.local/bin/decision-measures runs scripts/decision-measures.py when Blood is absent.
        shim = REPO / "dot_local/bin/executable_decision-measures"
        blood_exec = REPO / "dot_local/bin/executable_blood-exec"
        self.assertTrue(shim.is_file() and os.access(shim, os.X_OK))
        self.assertTrue(blood_exec.is_file() and os.access(blood_exec, os.X_OK))
        self.write_log([])
        r_fb = subprocess.run(
            [str(shim), "--log", str(self.log), "--db", str(self.dir / "none.sqlite")],
            capture_output=True, text=True, timeout=60,
            env={
                **os.environ,
                "BLOOD_EXEC": str(blood_exec),
                "BLOOD_INSTALL_BIN": str(self.dir / "no-blood"),
                "CHEZMOI_SOURCE_DIR": str(REPO),
                "XDG_STATE_HOME": self._state_dir.name,
            },
        )
        self.assertEqual(r_fb.returncode, 0, r_fb.stderr)
        self.assertEqual(json.loads(r_fb.stdout)["answered"], 0)

    def test_missing_or_flag_like_option_values_match_python(self):
        assert self._binary is not None and self._state_dir is not None
        py_script = REPO / "scripts/decision-measures.py"
        env = {**os.environ, "XDG_STATE_HOME": self._state_dir.name}
        for argv, want_rc in (
            (["--log", "--db=history.sqlite"], 2),
            (["--log", "-x"], 2),
            (["--db", "--since=2026-12-22"], 2),
            (["--main-thread", "-x"], 2),
            (["--since", "--first", "5"], 2),
            (["--first", "--db=history.sqlite"], 2),
            (["--log"], 2),
            (["--log=-nonexistent", "--db", str(self.dir / "none.sqlite")], 0),
        ):
            r_bl = subprocess.run([str(self._binary), *argv], capture_output=True, text=True, timeout=30, env=env)
            r_py = subprocess.run([sys.executable, str(py_script), *argv], capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(r_bl.returncode, want_rc, (argv, r_bl.stderr))
            self.assertEqual(r_py.returncode, want_rc, (argv, r_py.stderr))

    def test_non_regular_log_and_db_paths_match_python(self):
        assert self._binary is not None and self._state_dir is not None
        py_script = REPO / "scripts/decision-measures.py"
        env = {**os.environ, "XDG_STATE_HOME": self._state_dir.name}
        self.write_log([d(utc="2026-12-22T00:00:00Z", run="r1", key="k1", outcome="answered", waitMs=100)])
        sym_log = self.dir / "log-link.jsonl"
        sym_log.symlink_to(self.log)
        for argv in (
            ["--log", str(self.log), "--db", "/dev/null"],
            ["--log", str(self.dir), "--db", str(self.dir)],
            ["--log", str(sym_log), "--db", "/dev/null"],
        ):
            r_bl = subprocess.run([str(self._binary), *argv], capture_output=True, text=True, timeout=30, env=env)
            r_py = subprocess.run([sys.executable, str(py_script), *argv], capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(r_bl.returncode, 0, (argv, r_bl.stderr))
            self.assertEqual(r_py.returncode, 0, (argv, r_py.stderr))
            self.assertEqual(r_bl.stdout, r_py.stdout, argv)


if __name__ == "__main__":
    unittest.main()
