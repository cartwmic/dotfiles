"""End-to-end tests for the review-gaps Blood command (WAL SQLite, bundles, chat reviews, traces, floor)."""
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "blood/review-gaps"


def _find_blood() -> str | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    cand = Path.home() / ".local/bin/blood"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return shutil.which("blood")


def _build_binary(out_dir: Path) -> Path:
    binary = out_dir / "review-gaps"
    blood = _find_blood()
    if not blood:
        raise unittest.SkipTest("blood compiler not on PATH")
    res = subprocess.run(
        [blood, "build", "-o", str(binary)],
        cwd=str(PKG),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0:
        raise AssertionError(f"blood build failed:\n{res.stdout}\n{res.stderr}")
    return binary


class ReviewGapsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.binary = _build_binary(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _make_wal_db(self, path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "CREATE TABLE workflow_runs (run_id TEXT PRIMARY KEY, workflow TEXT, input_json TEXT, result_json TEXT)"
        )
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, created_at TEXT)"
        )
        conn.execute(
            "INSERT INTO workflow_runs VALUES (?, ?, ?, ?)",
            (
                "r1",
                "review",
                json.dumps({"repo": "cartwmic/dotfiles", "pr": 3003}),
                json.dumps({"outcome": "reviewed"}),
            ),
        )
        conn.execute(
            "INSERT INTO workflow_runs VALUES (?, ?, ?, ?)",
            (
                "r2",
                "review",
                json.dumps({"repo": "cartwmic/dotfiles", "pr": 3002}),
                json.dumps({"outcome": "failed"}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
            ("t1", "Review dotfiles #3004", "2026-12-26T10:00:00Z"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?)",
            ("t2", "Unrelated dotfiles #3002 deploy", "2026-12-26T10:00:00Z"),
        )
        conn.commit()
        return conn

    def test_end_to_end_wal_bundles_traces_chats_and_floor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "statev2.sqlite"
            conn = self._make_wal_db(db)
            try:
                traces = root / "traces"
                (traces / "dotfiles#3001").mkdir(parents=True)
                (traces / "dotfiles#3001" / "findings.jsonl").write_text("{}\n")
                (traces / "dotfiles#3002").mkdir(parents=True)
                (traces / "dotfiles#3002" / "body.src.md").write_text("draft\n")
                (traces / "dotfiles#3002" / "pr-record.md").write_text("record\n")

                prs_file = root / "prs.json"
                prs_file.write_text(
                    json.dumps(
                        [
                            {
                                "number": 3010,
                                "title": "Land #3001, #3003",
                                "mergedAt": "2026-12-28T12:00:00Z",
                                "body": "Integrates #3001 at aaaa\nIntegrates #3003 at bbbb",
                                "reviews": [],
                            },
                            {
                                "number": 3001,
                                "title": "Trace reviewed",
                                "mergedAt": "2026-12-28T12:00:01Z",
                                "body": "",
                                "reviews": [],
                            },
                            {
                                "number": 3002,
                                "title": "Missing real review",
                                "mergedAt": "2026-12-27T12:00:00Z",
                                "body": "",
                                "reviews": [],
                            },
                            {
                                "number": 3003,
                                "title": "Workflow reviewed",
                                "mergedAt": "2026-12-28T12:00:02Z",
                                "body": "",
                                "reviews": [],
                            },
                            {
                                "number": 3004,
                                "title": "Chat reviewed",
                                "mergedAt": "2026-12-26T12:00:00Z",
                                "body": "",
                                "reviews": [],
                            },
                            {
                                "number": 3005,
                                "title": "GitHub reviewed",
                                "mergedAt": "2026-12-25T12:00:00Z",
                                "body": "",
                                "reviews": [{"state": "APPROVED"}],
                            },
                            {
                                "number": 2500,
                                "title": "Before Dec 22",
                                "mergedAt": "2026-12-21T23:59:59Z",
                                "body": "",
                                "reviews": [],
                            },
                        ]
                    )
                )

                env = {**os.environ, "XDG_STATE_HOME": str(root / "state")}
                res = subprocess.run(
                    [
                        str(self.binary),
                        "--repo",
                        "cartwmic/dotfiles",
                        "--since",
                        "2026-12-10",
                        "--db",
                        str(db),
                        "--traces-dir",
                        str(traces),
                        "--prs-file",
                        str(prs_file),
                        "--json",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                reports = json.loads(res.stdout)
                self.assertEqual(len(reports), 1)
                rep = reports[0]
                self.assertEqual(rep["since"], "2026-12-22T00:00:00")
                self.assertEqual(rep["bundles"], 1)
                self.assertEqual(rep["merged"], 5)
                self.assertEqual(rep["reviewed"], 4)
                self.assertEqual([g["number"] for g in rep["gaps"]], [3002])

                log_file = root / "state/review-gaps/log.jsonl"
                self.assertTrue(log_file.exists())
                row = json.loads(log_file.read_text().splitlines()[-1])
                self.assertEqual((row["outcome"], row["merged"], row["gaps"]), ("ok", 5, 1))
            finally:
                conn.close()

    def test_fails_closed_when_db_cannot_be_opened(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = {**os.environ, "XDG_STATE_HOME": str(root / "state")}
            res = subprocess.run(
                [
                    str(self.binary),
                    "--repo",
                    "cartwmic/dotfiles",
                    "--db",
                    str(root / "missing.sqlite"),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("cannot open", res.stderr)


if __name__ == "__main__":
    unittest.main()
