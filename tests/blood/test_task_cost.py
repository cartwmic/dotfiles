#!/usr/bin/env python3
"""blood/task-cost: end-to-end tests of the installed launcher, compiled binary, SQLite queries, board reader and GitHub wiring.

    python3 tests/blood/test_task_cost.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

_spec = importlib.util.spec_from_file_location("blood_cli", REPO / "scripts/blood.py")
BLOOD_CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CLI)

OPUS, NEON = "claude-opus-5-6", "gemini-4-neon"
LAUNCHER = REPO / "dot_local/bin/executable_task-cost"
BLOOD_EXEC = REPO / "dot_local/bin/executable_blood-exec"


def find_blood() -> str | None:
    for candidate in (os.environ.get("BLOOD_BIN"), str(Path.home() / ".local/bin/blood")):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("blood")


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


# The real board and usage history stay local. Set TASK_COST_REPLAY to the
# absolute path of the built command to check the two recorded days.
if os.environ.get("TASK_COST_REPLAY"):
    class RecordedDays(unittest.TestCase):
        def test_two_days_of_recorded_spending(self) -> None:
            result = subprocess.run(
                [os.environ["TASK_COST_REPLAY"], "--since", "2026-12-27", "--until", "2026-12-28", "--rows"],
                check=True, stdout=subprocess.PIPE, text=True,
            )
            buckets = ("no turn (T3 unavailable)", "outside T3", "several tasks", "no link")
            for day, total, unknown, parts in [
                ("2026-12-27", 260863, 24206, (12904, 6298, 4650, 354)),
                ("2026-12-28", 205232, 31560, (17126, 13855, 395, 184)),
            ]:
                amounts = dict.fromkeys(buckets, 0)
                billed = 0
                for line in result.stdout.splitlines():
                    date, task, reason, _, micros, _ = line.split("\t")
                    if date == day:
                        if task == "several tasks":
                            expected = "one message for several:" if day == "2026-12-27" else "before the first known time:"
                            self.assertIn(expected, reason)
                        billed += int(micros)
                        if task in amounts:
                            amounts[task] += int(micros)
                self.assertEqual(round(billed / 10_000), total, day)
                self.assertEqual(round(sum(amounts.values()) / 10_000), unknown, day)
                self.assertEqual(tuple(round(n / 10_000) for n in amounts.values()), parts, day)


class TaskCostCli(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory | None = None
    _binary: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        blood = find_blood()
        cc_ok, _, detail = BLOOD_CLI.check_clang()
        if not blood or not cc_ok:
            if os.environ.get("BLOOD_BIN"):
                raise RuntimeError(f"BLOOD_BIN is set but blood or clang 16+ is unusable ({blood=}, {detail})")
            raise unittest.SkipTest(f"blood toolchain or clang 16+ unavailable ({blood=}, {detail})")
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
        # Even though turns exceed priced tokens, the $2 outside T3 must stay outside.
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

        t3_store.add(self.t3_home, "workflow_runs", run_id="cases", workflow="agent-cases")
        t3_store.add(self.t3_home, "workflow_steps", run_id="cases", thread_id="check")
        self.chat("lead", "Build it (AGENT-1)")
        self.turn("lead", "2026-01-01T10", 100)  # 100/200 of $8 = $4
        self.chat("helper", "Read files", parent="lead")
        self.turn("helper", "2026-01-01T11", 50)  # 50/200 of $8 = $2
        (self.t3_home / "workflows").mkdir()
        (self.t3_home / "workflows/decision.ts").write_text('const MAIN_THREAD_ID = "main";\n')
        self.chat("main", "Original mobile chat")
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
        t3_store.add(
            self.t3_home, "orchestration_events", application_event_version=2, aggregate_kind="thread",
            event_type="thread.created", stream_id=name, payload_json=json.dumps({"title": title}),
        )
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
        usage = {"turnTokenUsage": {"usageStatus": "complete", "models": [model], "inputTokens": 0, "outputTokens": tokens}}
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_provider_threads",
            provider_thread_id=ref,
            driver=driver,
            updated_at=self.last,
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_provider_turns",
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
            role="user",
            payload_json=json.dumps({"text": text, "createdBy": "user"}),
        )

    def run_it(self, *args: str, github: bool = True, home: Path | None = None) -> subprocess.CompletedProcess:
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
        return subprocess.run([str(LAUNCHER), *args], env=env, capture_output=True, text=True, timeout=60)

    def rows(self, *args: str) -> list[list[str]]:
        done = self.run_it(*args, "--rows")
        self.assertEqual(done.returncode, 0, done.stderr)
        return sorted(line.split("\t") for line in done.stdout.splitlines())

    def test_period_report_via_launcher_shows_tasks_models_and_reserves_outside_cost(self) -> None:
        done = self.run_it("--since", "2026-01-01", "--until", "2026-01-02")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = " ".join(done.stdout.split())
        # Total: $23.00. On one task: AGENT-1 ($9) + AGENT-2 ($2) + AGENT-485 ($2) + AGENT-9 ($1) = $14.
        # Shared: main ($1) + landing ($1) = $2. Cannot be told: several tasks ($5) + outside T3 ($2) = $7.
        for part in (
            "T3's total $23.00",
            "Sum of the lines $23.00",
            "On one task $14.00",
            "Shared $2.00",
            "Cannot be told $7.00",
            "all tasks $1.00",
            "checks $1.00",
            "several tasks $5.00",
            "outside T3 $2.00",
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
        self.assertEqual(late_day2[0][2], "by time, given to (since 2026-01-01T14:00:00.000Z)")

    def test_renaming_a_chat_never_reassigns_old_work(self) -> None:
        before = self.rows("--since", "2026-01-01", "--until", "2026-01-02")
        self.assertIn(("lead", "AGENT-1"), [(r[5], r[1]) for r in before])
        for chat, title in [("lead", "Later work (AGENT-2)"), ("helper", "Main"),
                            ("review", "No longer a review"), ("landing", "Done")]:
            t3_store.update(self.t3_home, "orchestration_v2_projection_threads", "thread_id", chat, title=title)
        self.assertEqual(self.rows("--since", "2026-01-01", "--until", "2026-01-02"), before)

    def test_two_jobs_in_original_title_need_a_dated_handoff(self) -> None:
        self.chat("split", "Work on AGENT-7/8")
        self.message("split", "2026-01-01T11", "Item: AGENT-7")
        self.turn("split", "2026-01-01T12", 5)
        self.board_items[0]["comments"].append(
            {"created_at": "2026-01-01T13:00:00Z", "text": "Given to: split"}
        )
        self.turn("split", "2026-01-01T14", 5)
        rows = self.rows("--since", "2026-01-01", "--until", "2026-01-01")
        self.assertEqual(sorted(r[1] for r in rows if r[5] == "split"), ["AGENT-485", "several tasks"])

    def test_absent_creation_record_does_not_use_a_later_title(self) -> None:
        t3_store.update(self.t3_home, "orchestration_events", "stream_id", "lead", event_type="thread.updated")
        rows = self.rows("--since", "2026-01-01")
        self.assertEqual({r[5]: r[1] for r in rows if r[5] in ("lead", "helper")},
                         {"lead": "no link", "helper": "no link"})

    def test_turn_starts_and_player_assignment_define_the_split(self) -> None:
        self.costs.append(bucket("2026-01-02", "codex", "m", 10.0, 10, t3_dollars=8.0))
        self.chat("player", "Try it (AGENT-1)")
        self.board_items[0]["comments"].append(
            {"created_at": "2026-01-02T10:15:00+00:00", "text": "Player. Given to: player"}
        )
        self.turn("player", "2026-01-02T10", 2, "codex", "m")
        self.message("player", "2026-01-02T11", "Do not widen AGENT-9")
        self.turn("player", "2026-01-02T12", 3, "codex", "m")
        self.chat("check", "Work 18-2", workflow=True)
        self.turn("check", "2026-01-02T13", 1, "codex", "m")
        rows = self.rows("--since", "2026-01-02")
        self.assertEqual(sorted((r[1], int(r[4]), r[5]) for r in rows if r[3] == "codex/m"), [
            ("AGENT-1", 2000000, "player"),
            ("AGENT-485", 3000000, "player"),
            ("checks", 1000000, "check"),
            ("no turn (T3 unavailable)", 2000000, ""),
            ("outside T3", 2000000, ""),
        ])

    def test_assignment_boundaries_and_passing_mentions(self) -> None:
        self.costs.append(bucket("2026-01-02", "codex", "m", 6, 6, t3_dollars=6))
        for chat in ("sentence", "status", "manual", "mixed"):
            self.chat(chat, "Neutral")
        for chat in ("sentence", "status", "mixed"):
            self.board_items[0]["comments"].append(
                {"created_at": "2026-01-02T01:00:00Z", "text": "Given to: " + chat + ("." if chat == "sentence" else "")}
            )
        self.message("status", "2026-01-02T02", "Waiting on AGENT-7/8: no action needed")
        self.message("manual", "2026-01-02T02", "Do not widen AGENT-7")
        self.message("mixed", "2026-01-02T02", "Item: AGENT-7/8")
        self.message("mixed", "2026-01-02T03", "AGENT-7: update")
        for chat in ("sentence", "status", "manual", "mixed"):
            self.turn(chat, "2026-01-02T04", 1, "codex", "m")
        t3_store.add(self.t3_home, "workflow_runs", run_id="clear", workflow="coordinator-clear")
        t3_store.add(self.t3_home, "workflow_steps", run_id="clear", thread_id="clear")
        self.chat("clear", "Untitled", workflow=True)
        self.turn("clear", "2026-01-02T04", 2, "codex", "m")
        rows = self.rows("--since", "2026-01-02")
        self.assertEqual({r[5]: r[1] for r in rows if r[3] == "codex/m"}, {
            "sentence": "AGENT-485", "status": "AGENT-485", "manual": "no link",
            "mixed": "several tasks", "clear": "checks",
        })

    def test_status_list_is_not_an_assignment(self) -> None:
        self.message("late", "2026-01-01T16", "Closed: AGENT-7/8, AGENT-9")
        self.message("late", "2026-01-01T17", "AGENT-7: update")
        self.turn("late", "2026-01-02T18", 1)
        rows = self.rows("--since", "2026-01-02")
        self.assertEqual({r[1] for r in rows if r[5] == "late"}, {"AGENT-485"})

    def test_inactive_sender_still_assigns_work(self) -> None:
        self.chat("sender", "Coordinator", updated_at="2026-01-01T19:00:00.000Z")
        self.chat("ongoing", "Work")
        self.message("ongoing", "2026-01-01T11", "Ready")
        t3_store.add(
            self.t3_home, "orchestration_v2_projection_messages", thread_id="ongoing",
            created_at="2026-01-01T18:00:00.000Z", role="user",
            payload_json=json.dumps({"text": "Item: AGENT-42", "senderThreadId": "sender", "createdBy": "agent"}),
        )
        self.turn("ongoing", "2026-01-02T18", 1)
        for since in ("2026-01-01", "2026-01-02"):
            with self.subTest(since=since):
                rows = self.rows("--since", since, "--until", "2026-01-02")
                self.assertEqual({r[1] for r in rows if r[5] == "ongoing"}, {"AGENT-42"})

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
