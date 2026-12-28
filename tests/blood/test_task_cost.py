#!/usr/bin/env python3
"""blood/task-cost: the whole command against a made-up T3 database, cost report, board and GitHub."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("blood_cli", REPO / "scripts/blood.py")
BLOOD_CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CLI)

OPUS, NEON = "claude-opus-5-6", "gemini-4-neon"


def find_blood() -> str | None:
    for candidate in (os.environ.get("BLOOD_BIN"), str(Path.home() / ".local/bin/blood")):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("blood")


def bucket(day: str, provider: str, model: str, dollars: float, output_tokens: int) -> dict:
    return {
        "day": day, "provider": provider, "model": model, "costUsd": dollars,
        "categoryCostUsd": {"input": 0, "cacheRead": 0, "cacheWrite": 0, "output": dollars},
        "totals": {"uncachedInputTokens": 0, "cachedInputTokens": 0, "cacheCreationTokens": 0, "outputTokens": output_tokens},
    }


class TaskCost(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        blood = find_blood()
        cc_ok, _, detail = BLOOD_CLI.check_clang()
        if not blood or not cc_ok:
            if os.environ.get("BLOOD_BIN"):
                raise RuntimeError(f"BLOOD_BIN is set but blood or clang 16+ is unusable ({blood=}, {detail})")
            raise unittest.SkipTest(f"blood toolchain or clang 16+ unavailable ({blood=}, {detail})")
        tmp = tempfile.TemporaryDirectory(prefix="task-cost-blood-test-")
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = Path(tmp.name) / "task-cost"
        (Path(tmp.name) / "db").mkdir()
        built = subprocess.run([blood, "--db", str(Path(tmp.name) / "db"), "build", "--release", "-o", str(cls.binary)],
                               cwd=REPO / "blood/task-cost", capture_output=True, text=True, timeout=180)
        if built.returncode != 0:
            raise RuntimeError(f"blood build failed:\n{built.stdout}\n{built.stderr}")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="task-cost-case-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "t3/userdata").mkdir(parents=True)
        self.db = sqlite3.connect(self.dir / "t3/userdata/statev2.sqlite")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            create table orchestration_v2_projection_threads (thread_id, title, created_at, updated_at, payload_json);
            create table orchestration_v2_projection_provider_threads (provider_thread_id, driver, updated_at);
            create table orchestration_v2_projection_provider_turns (provider_thread_id, thread_id, started_at, completed_at, payload_json);
            create table orchestration_v2_projection_messages (thread_id, created_at, role, payload_json);
        """)
        self.last = "2026-01-02T23:00:00.000Z"
        # Day 1: 80 of the 100 opus tokens are T3's; the rest was used outside it.
        self.costs = [bucket("2026-01-01", "claude", OPUS, 10.0, 100), bucket("2026-01-02", "claude", OPUS, 6.0, 60),
                      bucket("2026-01-02", "antigravity", NEON, 3.0, 30)]
        self.chat("lead", "Build it (AGENT-1)")
        self.turn("lead", "2026-01-01T10", 40)
        self.chat("helper", "Read files", parent="lead")
        self.turn("helper", "2026-01-01T11", 20)
        self.chat("review", "Review o/r#7 neon")
        self.turn("review", "2026-01-02T12", 30, "antigravity", NEON + "-medium")
        self.chat("main", "Main")
        self.turn("main", "2026-01-01T12", 20)
        self.chat("landing", "Land AGENT-1", workflow=True)
        self.turn("landing", "2026-01-02T09", 10)
        # Given one task the day before, then two in one message.
        self.chat("long", "Long chat")
        self.message("long", "2026-01-01T20", "AGENT-2: do this")
        self.turn("long", "2026-01-02T10", 20)
        self.message("long", "2026-01-02T11", "AGENT-3/4: do both")
        self.turn("long", "2026-01-02T12", 30)

    def chat(self, name: str, title: str, parent: str | None = None, workflow: bool = False) -> None:
        payload = {"lineage": {"parentThreadId": parent, "workflowStep": workflow}, "pullRequests": []}
        self.db.execute("insert into orchestration_v2_projection_threads values (?,?,?,?,?)",
                        (name, title, "2026-01-01T10:30:00.000Z", self.last, json.dumps(payload)))

    def turn(self, chat: str, hour: str, tokens: int, driver: str = "claudeAgent", model: str = OPUS) -> None:
        ref = f"{chat}-{hour}"
        usage = {"turnTokenUsage": {"usageStatus": "complete", "models": [model], "inputTokens": 0, "outputTokens": tokens}}
        self.db.execute("insert into orchestration_v2_projection_provider_threads values (?,?,?)", (ref, driver, self.last))
        self.db.execute("insert into orchestration_v2_projection_provider_turns values (?,?,?,?,?)",
                        (ref, chat, f"{hour}:10:00.000Z", f"{hour}:20:00.000Z", json.dumps(usage)))

    def message(self, chat: str, hour: str, text: str) -> None:
        self.db.execute("insert into orchestration_v2_projection_messages values (?,?,?,?)",
                        (chat, f"{hour}:00:00.000Z", "user", json.dumps({"text": text, "createdBy": "user"})))

    def run_it(self, *args: str, github: bool = True) -> subprocess.CompletedProcess:
        self.db.commit()
        bin_dir = self.dir / "bin"
        bin_dir.mkdir(exist_ok=True)
        # The made-up cost report answers for the days it is asked for, as T3's does.
        (self.dir / "costs.json").write_text(json.dumps(self.costs))
        programs = {
            "t3": "import json,sys\na=sys.argv\ns,u=a[a.index('--since')+1],a[a.index('--until')+1]\n"
                  f"b=[x for x in json.load(open({str(self.dir / 'costs.json')!r})) if s<=x['day']<=u]\n"
                  "print(json.dumps({'contractVersion':6,'timeZone':'UTC','costUsd':sum(x['costUsd'] for x in b),'unpricedRecords':0,'buckets':b}))",
            "gh": "print('[{\"number\":7,\"body\":\"Plane: AGENT-1\"}]')" if github else "raise SystemExit('no access')",
            "plane-item": "print('[]')",
        }
        for name, body in programs.items():
            (bin_dir / name).write_text(f"#!/usr/bin/env python3\n{body}\n")
            (bin_dir / name).chmod(0o755)
        env = {"HOME": str(self.dir), "T3CODE_HOME": str(self.dir / "t3"), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
        return subprocess.run([str(self.binary), *args], env=env, capture_output=True, text=True, timeout=60)

    def rows(self, *args: str) -> list[list[str]]:
        done = self.run_it(*args, "--rows")
        self.assertEqual(done.returncode, 0, done.stderr)
        return sorted(line.split("\t") for line in done.stdout.splitlines())

    def test_a_period_shows_every_task_with_its_models_and_adds_up(self) -> None:
        done = self.run_it("--since", "2026-01-01", "--until", "2026-01-02")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = " ".join(done.stdout.split())
        for part in ("T3's total $19.00", "Sum of the lines $19.00", "On one task $11.00", "Shared $3.00", "Cannot be told $5.00",
                     "all tasks $2.00", "checks $1.00", "several tasks $3.00", "no turn $2.00", "Tasks with cost: 2"):
            self.assertIn(part, text)
        # The lead, its helper and the review; both models. The landing names the task and is shared all the same.
        self.assertRegex(text, rf"AGENT-1 \$9\.00 (claude/{OPUS}, antigravity/{NEON}|antigravity/{NEON}, claude/{OPUS})")
        self.assertIn(f"AGENT-2 $2.00 claude/{OPUS}", text)

    def test_all_tasks_are_listed(self) -> None:
        self.costs.append(bucket("2026-01-01", "codex", "m", 40.0, 40))
        for n in range(100, 140):
            self.chat(f"c{n}", f"Work (AGENT-{n})")
            self.turn(f"c{n}", "2026-01-01T10", 1, "codex", "m")
        text = self.run_it("--since", "2026-01-01").stdout
        for n in range(100, 140):
            self.assertIn(f"AGENT-{n} ", text)

    def test_a_day_is_the_same_alone_and_in_a_period(self) -> None:
        alone = self.rows("--since", "2026-01-02")
        within = [r for r in self.rows("--since", "2026-01-01", "--until", "2026-01-02") if r[0] == "2026-01-02"]
        self.assertEqual(alone, within)
        self.assertIn("AGENT-2", [r[1] for r in alone])

    def test_unreadable_github_is_said_and_bad_days_are_refused(self) -> None:
        done = self.run_it("--since", "2026-01-02", "--rows", github=False)
        self.assertIn("GitHub could not read o/r", done.stderr)
        self.assertEqual(self.run_it("--since", "yesterday").returncode, 2)


if __name__ == "__main__":
    unittest.main()
