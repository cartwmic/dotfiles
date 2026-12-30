#!/usr/bin/env python3
"""blood/task-cost: end-to-end tests of the installed launcher, compiled binary, SQLite queries, board reader and GitHub wiring.

    python3 tests/blood/test_task_cost.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from blood_toolchain import require_compiler

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

OPUS, NEON = "claude-opus-5-6", "gemini-4-neon"
LAUNCHER = REPO / "dot_local/bin/executable_task-cost"
BLOOD_EXEC = REPO / "dot_local/bin/executable_blood-exec"


def bucket(day: str, provider: str, model: str, dollars: float, output_tokens: int, t3_dollars: float | None = None) -> dict:
    row = {
        "day": day,
        "provider": provider,
        "model": model,
        "costUsd": dollars,
        "categoryCostUsd": {"input": 0, "cacheRead": 0, "cacheWrite": 0, "output": dollars},
        "totals": {"uncachedInputTokens": 0, "cachedInputTokens": 0, "cacheCreationTokens": 0, "outputTokens": output_tokens},
    }
    if t3_dollars is not None:
        row["t3CostUsd"] = t3_dollars
    return row


class TaskCostCli(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory | None = None
    _binary: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        blood = require_compiler()
        cls._build_dir = tempfile.TemporaryDirectory(prefix="task-cost-blood-test-")
        out = Path(cls._build_dir.name) / "task-cost"
        db = Path(cls._build_dir.name) / "db"
        db.mkdir()
        built = subprocess.run(
            [blood, "--db", str(db), "build", "--release", "-o", str(out)],
            cwd=REPO / "blood/task-cost",
            capture_output=True,
            text=True,
            timeout=180,
        )
        if built.returncode != 0:
            raise RuntimeError(f"blood build failed:\n{built.stdout}\n{built.stderr}")
        cls._binary = out

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._build_dir is not None:
            cls._build_dir.cleanup()

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="task-cost-case-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.t3_home = self.dir / "t3"
        self.last = "2026-01-02T23:00:00.000Z"

        # Install the compiled binary into the scratch HOME so dot_local/bin/executable_task-cost exercises blood-exec.
        native_dir = self.dir / ".local/share/blood/bin/.native"
        native_dir.mkdir(parents=True)
        shutil.copy2(self._binary, native_dir / "task-cost")
        stamp = "test-stamp-0001"
        (native_dir / ".task-cost.stamp").write_text(f"{stamp}\n", encoding="utf-8")
        (self.dir / ".local/share/blood/expected.txt").write_text(f"{stamp} task-cost\n", encoding="utf-8")

        # Day 1 claude/opus: $10 total, $8 T3 ($2 outside T3), 100 priced tokens, while recorded turns sum to 200 tokens.
        # Even though turns exceed priced tokens, the $2 outside T3 must stay on "no turn".
        self.costs = [
            bucket("2026-01-01", "claude", OPUS, 10.0, 100, t3_dollars=8.0),
            bucket("2026-01-02", "claude", OPUS, 10.0, 100, t3_dollars=10.0),
            bucket("2026-01-02", "antigravity", NEON, 3.0, 30, t3_dollars=3.0),
        ]
        self.board_items = [
            {
                "key": "AGENT-485",
                "text": "Board item",
                "comments": [{"created_at": "2026-01-01T14:00:00.000Z", "text": "Given to: late"}],
            }
        ]

        self.chat("lead", "Build it (AGENT-1)")
        self.turn("lead", "2026-01-01T10", 100)  # 100/200 of $8 = $4
        self.chat("helper", "Read files", parent="lead")
        self.turn("helper", "2026-01-01T11", 50)  # 50/200 of $8 = $2
        self.chat("main", "Main")
        self.turn("main", "2026-01-01T12", 25)  # 25/200 of $8 = $1

        self.chat("review", "Review o/r#7 neon")
        self.turn("review", "2026-01-02T12", 30, "antigravity", NEON + "-medium")  # $3 -> AGENT-1
        self.chat("landing", "Land AGENT-1", workflow=True)
        self.turn("landing", "2026-01-02T09", 10)  # $1 -> checks
        # Helper given "Item: AGENT-7/8" must stay "several tasks" rather than going to AGENT-7 or its parent.
        self.chat("multi_helper", "Helper brief", parent="lead")
        self.message("multi_helper", "2026-01-02T08", "Item: AGENT-7/8\nDo both")
        self.turn("multi_helper", "2026-01-02T09", 10)  # $1 -> several tasks
        # Neutral first message, then a mention of AGENT-485 before the dated board comment:
        # Turn 1 (11:00, before the 14:00 board comment) must stay "several tasks" (before the first known time);
        # Turn 2 (day 2, after the 14:00 board comment) can ONLY go to AGENT-485 via the dated board comment.
        self.chat("late", "Late chat")
        self.message("late", "2026-01-01T08", "Start looking at the logs")
        self.message("late", "2026-01-01T09", "Do not widen AGENT-485")
        self.turn("late", "2026-01-01T11", 25)  # 25/200 of $8 = $1 -> several tasks (before 14:00 board comment)
        self.turn("late", "2026-01-02T10", 20)  # $2 -> AGENT-485 (after 14:00 Given to comment)
        # Older parent updated before 2026-01-02 so single-day --since 2026-01-02 must still load its history.
        self.chat("old_parent", "Old lead", updated_at="2025-12-30T10:00:00.000Z", created_at="2025-12-30T09:00:00.000Z")
        self.message("old_parent", "2025-12-30T10", "AGENT-9: old parent task")
        self.chat("old_child", "Child of old", parent="old_parent", created_at="2025-12-30T11:00:00.000Z")
        self.turn("old_child", "2026-01-02T10", 10)  # $1 -> AGENT-9
        # Long chat given AGENT-2 on day 1, then AGENT-3/4 on day 2.
        self.chat("long", "Long chat")
        self.message("long", "2026-01-01T20", "AGENT-2: do this")
        self.turn("long", "2026-01-02T10", 20)  # $2 -> AGENT-2
        self.message("long", "2026-01-02T11", "AGENT-3/4: do both")
        self.turn("long", "2026-01-02T12", 30)  # $3 -> several tasks

    def chat(
        self,
        name: str,
        title: str,
        parent: str | None = None,
        workflow: bool = False,
        updated_at: str | None = None,
        created_at: str = "2026-01-01T10:30:00.000Z",
    ) -> None:
        payload = {"lineage": {"parentThreadId": parent, "workflowStep": workflow}, "pullRequests": []}
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_threads",
            thread_id=name,
            title=title,
            created_at=created_at,
            updated_at=updated_at or self.last,
            payload_json=json.dumps(payload),
        )

    def turn(self, chat: str, hour: str, tokens: int, driver: str = "claudeAgent", model: str = OPUS) -> None:
        ref = f"{chat}-{hour}-{tokens}"
        usage = {"turnTokenUsage": {"usageStatus": "complete", "models": [model], "inputTokens": 0, "cachedInputTokens": 0,
                                    "cacheCreationTokens": 0, "outputTokens": tokens}}
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_provider_threads",
            provider_thread_id=ref,
            driver=driver,
            provider_instance_id=driver,
            updated_at=self.last,
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_provider_turns",
            provider_turn_id=ref,
            provider_thread_id=ref,
            thread_id=chat,
            started_at=f"{hour}:10:00.000Z",
            completed_at=f"{hour}:20:00.000Z",
            payload_json=json.dumps(usage),
        )

    def message(self, chat: str, hour: str, text: str) -> None:
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            thread_id=chat,
            created_at=f"{hour}:00:00.000Z",
            message_id=f"{chat}-{hour}",
            role="user",
            payload_json=json.dumps({"text": text, "createdBy": "user"}),
        )

    def run_it(self, *args: str, github: bool = True, home: Path | None = None,
               command: Path = LAUNCHER) -> subprocess.CompletedProcess:
        bin_dir = self.dir / "bin"
        bin_dir.mkdir(exist_ok=True)
        (self.dir / "costs.json").write_text(json.dumps(self.costs), encoding="utf-8")
        (self.dir / "board.json").write_text(json.dumps(self.board_items), encoding="utf-8")
        self.plane_args_file = self.dir / "plane-args.json"
        programs = {
            "t3": (
                "import json, sys\n"
                "a = sys.argv\n"
                "s, u = a[a.index('--since') + 1], a[a.index('--until') + 1]\n"
                f"b = [x for x in json.load(open({str(self.dir / 'costs.json')!r})) if s <= x['day'] <= u]\n"
                "print(json.dumps({'contractVersion': 6, 'timeZone': 'UTC', 'costUsd': sum(x['costUsd'] for x in b), 'unpricedRecords': 0, 'buckets': b}))"
            ),
            "gh": "print('[{\"number\":7,\"body\":\"Plane: AGENT-1\"}]')" if github else "raise SystemExit('no access')",
            "plane-item": (
                "import json, sys\n"
                f"open({str(self.plane_args_file)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                f"print(open({str(self.dir / 'board.json')!r}).read())"
            ),
        }
        for name, body in programs.items():
            p = bin_dir / name
            p.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        env = {
            "HOME": str(home or self.dir),
            "T3CODE_HOME": str(self.t3_home),
            "BLOOD_EXEC": str(BLOOD_EXEC),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
        }
        if command != LAUNCHER:
            (bin_dir / "task-cost").symlink_to(LAUNCHER)
        return subprocess.run([str(command), *args], env=env, capture_output=True, text=True, timeout=60)

    def rows(self, *args: str) -> list[list[str]]:
        done = self.run_it(*args, "--rows")
        self.assertEqual(done.returncode, 0, done.stderr)
        return sorted(line.split("\t") for line in done.stdout.splitlines())

    def test_period_report_via_launcher_shows_tasks_models_and_reserves_outside_cost(self) -> None:
        done = self.run_it("--since", "2026-01-01", "--until", "2026-01-02")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = " ".join(done.stdout.split())
        # Total: $23.00. On one task: AGENT-1 ($9) + AGENT-2 ($2) + AGENT-485 ($2) + AGENT-9 ($1) = $14.
        # Shared: main ($1) + landing ($1) = $2. Cannot be told: several tasks ($5) + no turn ($2) = $7.
        for part in (
            "T3's total $23.00",
            "Sum of the lines $23.00",
            "On one task $14.00",
            "Shared $2.00",
            "Cannot be told $7.00",
            "all tasks $1.00",
            "checks $1.00",
            "several tasks $5.00",
            "no turn $2.00",
            "Tasks with cost: 4",
        ):
            self.assertIn(part, text)
        self.assertRegex(text, rf"AGENT-1 \$9\.00 (claude/{OPUS}, antigravity/{NEON}|antigravity/{NEON}, claude/{OPUS})")
        self.assertIn(f"AGENT-2 $2.00 claude/{OPUS}", text)
        self.assertIn(f"AGENT-485 $2.00 claude/{OPUS}", text)
        self.assertIn(f"AGENT-9 $1.00 claude/{OPUS}", text)
        self.assertNotIn("AGENT-7 ", text)
        self.assertEqual(json.loads(self.plane_args_file.read_text(encoding="utf-8")), ["list", "AGENT", "--comments-since", "2020-01-01"])
        # Confirm placement on both sides of the dated board comment in --rows output.
        rows = self.rows("--since", "2026-01-01", "--until", "2026-01-02")
        late_day1 = [r for r in rows if r[0] == "2026-01-01" and r[5] == "late"]
        late_day2 = [r for r in rows if r[0] == "2026-01-02" and r[5] == "late"]
        self.assertEqual(len(late_day1), 1)
        self.assertEqual(late_day1[0][1], "several tasks")
        self.assertIn("before the first known time: AGENT-485", late_day1[0][2])
        self.assertEqual(len(late_day2), 1)
        self.assertEqual(late_day2[0][1], "AGENT-485")
        self.assertEqual(late_day2[0][2], "given to")

    def test_breakdown_joins_both_days_across_a_dated_handoff(self) -> None:
        self.chat("switch", "Task AGENT-1")
        self.message("switch", "2026-01-01T11", "AGENT-1: begin")
        self.turn("switch", "2026-01-01T12", 2)
        self.board_items[0]["comments"].append({"created_at": "2026-01-02T02:00:00Z", "text": "Given to: switch"})
        self.turn("switch", "2026-01-02T03", 3)
        self.turn("switch", "2026-01-02T04", 5)
        result = self.run_it("--breakdown", "--since", "2026-01-01", "--until", "2026-01-02",
                             "--thread", "switch", "--through", "2026-01-02T03:20:00Z",
                             command=REPO / "dot_local/bin/executable_role-cost")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)["rows"]
        self.assertEqual([(r["day"], r["job"], r["tokens"]) for r in rows],
                         [("2026-01-01", "AGENT-1", 2), ("2026-01-02", "AGENT-485", 3)])

    def test_turn_export_uses_same_dated_assignment_across_models(self) -> None:
        self.chat("switch", "Task AGENT-1")
        self.message("switch", "2026-01-02T00", "AGENT-1: begin")
        self.turn("switch", "2026-01-02T01", 2)
        self.board_items[0]["comments"].append({"created_at": "2026-01-02T02:00:00Z", "text": "Given to: switch"})
        self.turn("switch", "2026-01-02T03", 3)
        t3_store.update(self.t3_home, "orchestration_v2_projection_provider_turns", "provider_turn_id",
                        "switch-2026-01-02T03-3", payload_json=json.dumps({"turnTokenUsage": {
                            "models": [OPUS, "other"], "outputTokens": 3, "usageStatus": "complete"}}))
        # Assignment lookup must not ask for prices a second time.
        self.costs = [{"unavailable": True}]
        result = self.run_it("--since", "2026-01-02", "--turns")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(line for line in result.stdout.splitlines() if line.startswith("switch-")),
                         ["switch-2026-01-02T01-2\tAGENT-1", "switch-2026-01-02T03-3\tAGENT-485"])
        self.assertEqual(self.run_it("--since", "2026-01-02", "--turns", "--rows").returncode, 2)

    def test_all_tasks_are_listed(self) -> None:
        self.costs.append(bucket("2026-01-01", "codex", "m", 40.0, 40, t3_dollars=40.0))
        for n in range(100, 140):
            self.chat(f"c{n}", f"Work (AGENT-{n})")
            self.turn(f"c{n}", "2026-01-01T10", 1, "codex", "m")
        done = self.run_it("--since", "2026-01-01")
        self.assertEqual(done.returncode, 0, done.stderr)
        for n in range(100, 140):
            self.assertIn(f"AGENT-{n} ", done.stdout)

    def test_single_day_matches_period_including_old_parent_and_board_comments(self) -> None:
        alone = self.rows("--since", "2026-01-02")
        within = [r for r in self.rows("--since", "2026-01-01", "--until", "2026-01-02") if r[0] == "2026-01-02"]
        self.assertEqual(alone, within)
        tasks = [r[1] for r in alone]
        self.assertIn("AGENT-2", tasks)
        self.assertIn("AGENT-485", tasks)
        self.assertIn("AGENT-9", tasks)

    def finished(self, name: str, title: str, runs: list[tuple[str, str]], parent: str | None = None, closed: bool = True) -> None:
        payload = {"lineage": {"parentThreadId": parent, "workflowStep": False}, "pullRequests": [], "settledAt": self.last if closed else None}
        t3_store.add(self.t3_home, "orchestration_v2_projection_threads", thread_id=name, title=title,
                     created_at=runs[0][0], updated_at=self.last, payload_json=json.dumps(payload))
        for start, end in runs:
            t3_store.add(self.t3_home, "orchestration_v2_projection_runs", thread_id=name, completed_at=end,
                         payload_json=json.dumps({"startedAt": start}))

    def test_an_agent_gets_the_real_hours_of_similar_finished_jobs_for_its_date(self) -> None:
        day = "2026-01-02T"
        # 10:00-11:30 without counting the overlap twice, then a wait until 13:30.
        self.finished("r1", "Report: tests (AGENT-20)", [(f"{day}10:00:00.000Z", f"{day}11:00:00.000Z"), (f"{day}10:30:00.000Z", f"{day}11:30:00.000Z"),
                                                       (f"{day}13:30:00.000Z", f"{day}14:00:00.000Z")])
        self.finished("r2", "Report: logs (AGENT-21)", [(f"{day}08:00:00.000Z", f"{day}10:00:00.000Z")])
        self.finished("r3", "Build it (AGENT-22)", [(f"{day}08:00:00.000Z", f"{day}09:00:00.000Z")])
        self.finished("r3more", "What was left (AGENT-22)", [(f"{day}10:00:00.000Z", f"{day}13:00:00.000Z")])
        # The picker's chat: its title names no item, its opening message gives one.
        self.finished("seat", "Seat: Lead", [(f"{day}08:00:00.000Z", f"{day}14:00:00.000Z")])
        self.message("seat", f"{day}08", "Seat: Lead\nBoard item: AGENT-25\nItem: AGENT-25: Report: slow disks")
        self.finished("open", "Report: still running (AGENT-23)", [(f"{day}08:00:00.000Z", f"{day}09:00:00.000Z")], closed=False)
        self.finished("help", "Report: helper (AGENT-24)", [(f"{day}08:00:00.000Z", f"{day}09:00:00.000Z")], parent="r1")
        listed = self.run_it("--hours", "--since", "2026-01-01")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual([line.split("\t") for line in listed.stdout.splitlines()[1:]], [
            ["2.0", "2.0", "AGENT-21", "1", "Report: logs (AGENT-21)"],
            ["2.0", "4.0", "AGENT-20", "1", "Report: tests (AGENT-20)"],
            ["4.0", "5.0", "AGENT-22", "2", "What was left (AGENT-22)"],
            ["6.0", "6.0", "AGENT-25", "1", "Seat: Lead: AGENT-25: Report: slow disks"],
        ])
        chosen = self.run_it("--hours", "--since", "2026-01-01", "--like", "Report:")
        self.assertEqual(chosen.stdout.splitlines()[-1], "3 earlier similar jobs: they took between 2 hours and 6 hours from start to finish, the middle one 4 hours.")
        none = self.run_it("--like", "Report:", "--since", "2026-01-01", "--until", "2026-01-01", "--hours")
        self.assertEqual(none.stdout.splitlines()[-1], "No similar finished job found from 2026-01-01 to 2026-01-01.")
        self.assertEqual(self.run_it("--hours", "--rows", "--since", "2026-01-01").returncode, 2)
        log = [json.loads(line) for line in (self.dir / ".local/state/agent-ops/task-cost.jsonl").read_text().splitlines()]
        self.assertEqual([(r["like"], r["jobs"], r["outcome"]) for r in log], [("", 4, "listed"), ("Report:", 3, "listed"), ("Report:", 0, "listed"), ("--hours --rows --since 2026-01-01", 0, "refused")])
        self.assertEqual(log[1]["shown"], "AGENT-21 2.0 2.0 1 Report: logs (AGENT-21); AGENT-20 2.0 4.0 1 Report: tests (AGENT-20); AGENT-25 6.0 6.0 1 Seat: Lead: AGENT-25: Report: slow disks")
        self.assertEqual(log[1]["answer"], chosen.stdout.splitlines()[-1])
        (self.t3_home / "userdata/statev2.sqlite").write_text("not a database")
        broken = self.run_it("--hours", "--since", "2026-01-01")
        self.assertEqual(broken.returncode, 1)
        last = json.loads((self.dir / ".local/state/agent-ops/task-cost.jsonl").read_text().splitlines()[-1])
        self.assertEqual((last["outcome"], last["answer"] != ""), ("failed", True))

    def test_launcher_refuses_missing_binary_and_errors_are_reported(self) -> None:
        empty_home = self.dir / "empty-home"
        empty_home.mkdir()
        missing = self.run_it("--since", "2026-01-02", home=empty_home)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("not installed or is stale", missing.stderr)

        done = self.run_it("--since", "2026-01-02", "--rows", github=False)
        self.assertEqual(done.returncode, 0)
        self.assertIn("GitHub could not read o/r", done.stderr)

        self.assertEqual(self.run_it("--since", "yesterday").returncode, 2)


if __name__ == "__main__":
    unittest.main()
