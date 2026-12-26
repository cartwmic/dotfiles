"""Exercise the compiled reader against a synthetic home. No live services."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
TABLE = "orchestration_v2_projection_messages"


class FindAsk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = os.getenv("BLOOD_BIN") or shutil.which("blood")
        if not compiler or not shutil.which("sqlite3") or not shutil.which("clang"):
            if os.getenv("BLOOD_BIN"):
                raise RuntimeError("Blood command tests need sqlite3 and clang")
            raise unittest.SkipTest("Blood, sqlite3 or clang unavailable")
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.binary = Path(scratch.name) / "find-ask"
        db = cls.binary.parent / "build"
        db.mkdir()
        subprocess.run([compiler, "--db", db, "build", "--release", "-o", cls.binary],
                       cwd=ROOT / "blood/find-ask", check=True, timeout=180)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        config = self.home / ".t3/workflows"
        config.mkdir(parents=True)
        (config / "decision.ts").write_text('const MAIN_THREAD_ID = "primary";\n')
        data = self.home / ".t3/userdata"
        data.mkdir()
        (data / "environment-id").write_text("fixture")
        self.db = sqlite3.connect(data / "statev2.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute(f"create table {TABLE}(thread_id, message_id, role, run_id, created_at, streaming, payload_json)")
        self.db.execute(f"create index {TABLE}_run_idx on {TABLE}(run_id)")
        self.cache = self.home / "find-ask"
        self.cache.mkdir()
        (self.cache / "board").write_text("2025-01-02T11:00:00Z\nTASK-1\tDone Compass\t m65 \n")
        qmd = self.home / ".local/bin/qmd"
        qmd.parent.mkdir(parents=True)
        qmd.write_text("""#!/bin/sh
echo "$*" >> "$HOME/calls"
printf '%s\\n' '[{"file":"qmd://sample/b","snippet":"@@ -1 @@\\nGreen hill"},{"file":"qmd://sample/a","snippet":"private key"}]'
""")
        qmd.chmod(0o700)

    def add(self, n, text, role="user", author="user", thread="primary"):
        self.db.execute(f"insert into {TABLE} values (?,?,?,?,?,0,?)",
                        (thread, f"m{n:02}", role, "run", "2025-01-02T10:00:00Z",
                         json.dumps(dict(createdBy=author, creationSource="mobile", text=text))))

    def search(self, *args):
        self.db.commit()
        return subprocess.run([self.binary, *args], text=True, capture_output=True, check=True,
                              env={**os.environ, "HOME": str(self.home), "XDG_STATE_HOME": str(self.home)},
                              timeout=10).stdout

    def test_same_timestamp_across_batches_and_attribution(self):
        for i in range(64):
            self.add(i, "ordinary")
        self.add(64, "compass password example")
        self.add(65, "follow the compass")
        self.add(66, "compass quote", author="agent")
        self.add(67, "go north", role="assistant", author="assistant")
        self.add(68, "wrong answer", role="assistant", author="assistant", thread="secondary")
        result = self.search("compass")
        for text in ("follow the compass", "go north", "TASK-1", "Done", "as of 2025-01-02"):
            self.assertIn(text, result)
        self.assertNotIn("wrong answer", result)
        self.assertFalse((self.home / "calls").exists())
        cache = self.cache / "words"
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("password", cache.read_text())
        self.assertNotIn("quote", cache.read_text())
        self.assertEqual(result, self.search("compass"))
        self.assertEqual(cache.read_text().count("follow the compass"), 1)

    def test_explicit_scopes_and_automatic_fallback(self):
        for option in ("--docs", "--chats"):
            result = self.search(option, "green hill")
            self.assertLess(result.index("sample/b"), result.index("sample/a"))
            self.assertIn("Green hill", result)
            self.assertNotIn("private key", result)
        self.search("green hill")
        docs, chats, *fallback = (self.home / "calls").read_text().splitlines()
        self.assertNotIn("-c ", docs)
        self.assertIn("-c sessions -c claude-sessions -c codex-sessions -c cursor-sessions -c antigravity-sessions", chats)
        self.assertEqual(fallback, [docs, chats])
