"""sqlite-backup.py makes a dated, integrity-checked copy of a scratch SQLite database and writes last_success; a glob that matches nothing fails.
Fails if the script is emptied. Run: python3 -m unittest discover -s tests/mac-backup
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/share/mac-backup/executable_sqlite-backup.py"


def run(src, dest, files):
    env = {**os.environ, "SRC_DIR": str(src), "SQLITE_FILES": files, "DEST_DIR": str(dest), "KEEP": "2"}
    return subprocess.run([sys.executable, "-B", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)


class SqliteBackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-sqlite-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src, self.dest = self.tmp / "src", self.tmp / "dest"
        self.src.mkdir()
        con = sqlite3.connect(self.src / "app.sqlite")
        con.execute("create table t (a)")
        con.execute("insert into t values (1)")
        con.commit()
        con.close()

    def test_makes_a_dated_copy_that_opens_and_records_success(self):
        r = run(self.src, self.dest, "app.sqlite")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        copies = [p for p in self.dest.iterdir() if p.name.startswith("app-") and p.suffix == ".sqlite"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(sqlite3.connect(copies[0]).execute("select count(*) from t").fetchone()[0], 1)
        self.assertTrue((self.dest / "last_success").exists())

    def test_a_glob_that_matches_nothing_exits_1(self):
        r = run(self.src, self.dest, "missing.sqlite")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
