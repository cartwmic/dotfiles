#!/usr/bin/env python3
"""blood/task-cost: end-to-end tests of the installed launcher, compiled binary, SQLite queries and board reader.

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
        # Even though turns exceed priced tokens, the $2 outside T3 must stay on "outside T3".
        self.costs = [
            bucket("2026-01-01", "claude", OPUS, 10.0, 100, t3_dollars=8.0),
            bucket("2026-01-02", "claude", OPUS, 10.0, 100, t3_dollars=10.0),
            bucket("2026-01-02", "antigravity", NEON, 3.0, 30, t3_dollars=3.0),
        ]
        self.comments = [{"created_at": "2026-01-01T14:00:00.123456Z", "text": "The date is lifted. Given to: late. No new sources"}]

        self.chat("lead", "Lead (AGENT-99)")
        self.message("lead", "2026-01-01T10", "Seat: Lead\nBoard item: AGENT-1 (see AGENT-1)", starts="2026-01-01T10")
        self.turn("lead", "2026-01-01T10", 100)  # 100/200 of $8 = $4, written
        self.chat("helper", "Read files", parent="lead", created_at="2026-01-01T10:30:00.000Z")
        self.message("lead", "2026-01-01T13", "Job: AGENT-3\nAGENT-1 is done, now the next.", starts="2026-01-01T13")
        self.turn("helper", "2026-01-01T15", 50)  # $2 -> AGENT-1: its parent was on that when it was made
        self.chat("main", "Main")
        self.message("main", "2026-01-01T12", "Job: AGENT-3\nA card is answered.", starts="2026-01-01T12")
        self.turn("main", "2026-01-01T12", 25)  # $1 -> all tasks, whatever the message says
        self.chat("late", "Late chat")
        self.message("late", "2026-01-01T09", "Start on AGENT-486", starts="2026-01-01T11")
        self.turn("late", "2026-01-01T11", 25)  # $1 -> no record: the board comment came after it

        self.turn("late", "2026-01-02T10", 20)  # $2 -> AGENT-485, inherited from the board comment
        self.chat("review", "Review o/r#7 neon", workflow=True)
        self.message("review", "2026-01-02T12", "Seat: Reviewer\nJob: as lead at 2026-01-01T12:00:00Z\nRead it", starts="2026-01-02T12")
        self.turn("review", "2026-01-02T12", 30, "antigravity", NEON + "-medium")  # $3 -> AGENT-1
        self.chat("vouch", "Vouch AGENT-1", workflow=True)
        self.turn("vouch", "2026-01-02T09", 10)  # $1 -> checks
        # Asked for by a chat that had no turn on these days and was last changed before them: it must be read all the same.
        self.chat("old_asker", "Old lead", updated_at="2025-12-30T10:00:00.000Z", created_at="2025-12-30T09:00:00.000Z")
        self.message("old_asker", "2025-12-30T10", "Job: AGENT-9.", starts="2025-12-30T10")
        self.chat("wake", "Woken chat")
        self.message("wake", "2026-01-02T10", "[run-and-wake k:1] job finished: exit 0\nJob: as old_asker at 2025-12-30T11:00:00Z\nSeat: as wake", starts="2026-01-02T10")
        self.turn("wake", "2026-01-02T10", 20)  # $2 -> AGENT-9
        self.chat("typed", "AGENT-77 by hand")
        self.message("typed", "2026-01-02T12", "AGENT-77: look at this. Is this brief right?\n1\n2\n3\n4\n5\n6\n7\nItem: AGENT-78", starts="2026-01-02T12")
        self.turn("typed", "2026-01-02T12", 50)  # $5 -> no record

    def chat(
        self,
        name: str,
        title: str,
        parent: str | None = None,
        workflow: bool = False,
        updated_at: str | None = None,
        created_at: str = "2026-01-01T10:30:00.000Z",
    ) -> None:
        payload = {"lineage": {"parentThreadId": parent, "workflowStep": workflow}}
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
        t3_store.add(self.t3_home, "orchestration_v2_projection_run_attempts", attempt_id=ref, run_id=f"{chat}-{hour}")
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_provider_threads",
            provider_thread_id=ref,
            thread_id=chat,
            driver=driver,
            provider_instance_id=driver,
            updated_at=self.last,
            payload_json="{}",
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_provider_turns",
            provider_turn_id=ref,
            provider_thread_id=ref,
            thread_id=chat,
            run_attempt_id=ref,
            started_at=f"{hour}:10:00.000Z",
            completed_at=f"{hour}:20:00.000Z",
            payload_json=json.dumps(usage),
        )

    def message(self, chat: str, hour: str, text: str, *, starts: str | None = None, **more: object) -> None:
        """A message that came at `hour` and started the run that began at `starts`, or came into a running turn."""
        message = f"{chat}-{hour}-message"
        if starts:
            t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id=f"{chat}-{starts}",
                         payload_json=json.dumps({"userMessageId": message, "startedAt": f"{starts}:10:00.000Z"}))
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            thread_id=chat,
            created_at=f"{hour}:00:00.000Z",
            message_id=message,
            run_id=f"{chat}-{starts}" if starts else None,
            role="user",
            payload_json=json.dumps({"text": text, **more}),
        )

    def run_it(self, *args: str, home: Path | None = None,
               command: Path = LAUNCHER, stdin=None) -> subprocess.CompletedProcess:
        bin_dir = self.dir / "bin"
        bin_dir.mkdir(exist_ok=True)
        (self.dir / "costs.json").write_text(json.dumps(self.costs), encoding="utf-8")
        (self.dir / "board.json").write_text(json.dumps([{"key": "AGENT-485", "text": "Given to: typed", "comments": self.comments}]), encoding="utf-8")
        self.plane_args_file = self.dir / "plane-args.json"
        programs = {
            "t3": (
                "import json, sys\n"
                "a = sys.argv\n"
                "s, u = a[a.index('--since') + 1], a[a.index('--until') + 1]\n"
                f"b = [x for x in json.load(open({str(self.dir / 'costs.json')!r})) if s <= x['day'] <= u]\n"
                "print(json.dumps({'contractVersion': 6, 'timeZone': 'UTC', 'costUsd': sum(x['costUsd'] for x in b), 'unpricedRecords': 0, 'buckets': b}))"
            ),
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
        return subprocess.run([str(command), *args], input=stdin, env=env, capture_output=True, text=True, timeout=60)

    def rows(self, *args: str) -> list[list[str]]:
        done = self.run_it(*args, "--rows")
        self.assertEqual(done.returncode, 0, done.stderr)
        return sorted(line.split("\t") for line in done.stdout.splitlines())

    def placed(self, chat: str, *days: str) -> list[tuple[str, str]]:
        """Job and link of the chat's turns, in order of time."""
        done = self.run_it("--since", days[0], "--until", days[-1], "--turns")
        self.assertEqual(done.returncode, 0, done.stderr)
        turns = sorted(line.split("\t") for line in done.stdout.splitlines())   # a turn's id has its chat and hour
        return [(job, how) for turn, job, how in turns if turn.startswith(f"{chat}-")]

    def test_period_report_shows_what_placed_the_cost_and_reserves_outside_cost(self) -> None:
        done = self.run_it("--since", "2026-01-01", "--until", "2026-01-02")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = " ".join(done.stdout.split())
        for part in (
            "T3's total $23.00",
            "Sum of the lines $23.00",
            "Written for the turn $9.00 39.1%",  # lead $4, review $3, wake $2
            "Inherited from the chat's last job $2.00 8.7%",  # late
            "From the parent chat $2.00 8.7%",  # helper
            "Shared $2.00 8.7%",
            "all tasks $1.00",
            "checks $1.00",
            "No record $6.00 26.1%",  # late's first turn $1, typed $5
            "Used outside T3 $2.00 8.7%",
            "No turn $0.00 0.0%",
            "Tasks with cost: 3",
        ):
            self.assertIn(part, text)
        self.assertRegex(text, rf"AGENT-1 \$9\.00 (claude/{OPUS}, antigravity/{NEON}|antigravity/{NEON}, claude/{OPUS})")
        self.assertIn(f"AGENT-485 $2.00 claude/{OPUS}", text)
        self.assertIn(f"AGENT-9 $2.00 claude/{OPUS}", text)
        for guess in ("AGENT-77", "AGENT-78", "AGENT-99", "AGENT-486"):
            self.assertNotIn(guess, text)
        self.assertEqual(json.loads(self.plane_args_file.read_text(encoding="utf-8")), ["list", "AGENT", "--comments-since", "2020-01-01"])

    def test_a_message_that_waited_counts_from_its_own_run(self) -> None:
        self.chat("queue", "Queue")
        self.message("queue", "2026-01-02T01", "Job: AGENT-1", starts="2026-01-02T01")
        self.message("queue", "2026-01-02T02", "Job: AGENT-2\nNext.", starts="2026-01-02T05")
        self.message("queue", "2026-01-02T03", "Any news?", starts="2026-01-02T04")
        for hour in ("01", "04", "05"):
            self.turn("queue", f"2026-01-02T{hour}", 1)
        self.assertEqual(self.placed("queue", "2026-01-02"), [("AGENT-1", "written"), ("AGENT-1", "inherited"), ("AGENT-2", "written")])

    def test_a_held_bundle_for_two_jobs_is_not_given_to_one_and_a_message_into_a_running_turn_counts_after_it(self) -> None:
        self.chat("held", "Held")
        self.message("held", "2026-01-02T01", "Pace check: this chat was held; room is open now.\nMessages received while held (in arrival order):\n\n[1] From agent at 2026-01-02T00:10:00Z:\nJob: AGENT-1\ngreen\n\n[2] From agent at 2026-01-02T00:20:00Z:\nSeat: Lead\nJob: AGENT-2\nread\n",
                     starts="2026-01-02T01")
        self.message("held", "2026-01-02T02", "Job: AGENT-3\nStop, take this.")
        for hour in ("01", "03"):
            self.turn("held", f"2026-01-02T{hour}", 1)
        self.assertEqual(self.placed("held", "2026-01-02"), [("several jobs", "several jobs"), ("AGENT-3", "inherited")])

    def test_only_what_the_owner_types_without_a_line_stays_apart_in_a_chat_of_two_jobs(self) -> None:
        self.chat("two", "Two")
        self.message("two", "2026-01-02T01", "Seat: Lead\nJob: AGENT-1", starts="2026-01-02T01")
        self.message("two", "2026-01-02T02", "How far?", starts="2026-01-02T02", createdBy="user")
        self.message("two", "2026-01-02T03", "Job: AGENT-2\nNext.", starts="2026-01-02T03", createdBy="agent")
        self.message("two", "2026-01-02T04", "How far?", starts="2026-01-02T04", createdBy="user")
        self.message("two", "2026-01-02T05", "Checks are green", starts="2026-01-02T05", createdBy="agent")
        for hour in range(1, 6):
            self.turn("two", f"2026-01-02T0{hour}", 1)
        self.assertEqual(self.placed("two", "2026-01-02"), [("AGENT-1", "written"), ("AGENT-1", "inherited"), ("AGENT-2", "written"),
                                                            ("several jobs", "several jobs"), ("AGENT-2", "inherited")])

    def test_a_wake_copied_into_a_question_keeps_the_question_on_the_new_job(self) -> None:
        self.chat("woken", "Woken")
        self.message("woken", "2026-01-02T01", "Seat: Lead\nJob: AGENT-1", starts="2026-01-02T01", senderThreadId="lead")
        self.message("woken", "2026-01-02T02", "Job: AGENT-2\nNext.", starts="2026-01-02T02", senderThreadId="lead")
        wake = "The job finished.\nJob: as woken at 2026-01-02T01:15:00Z\nSeat: as woken"
        self.message("woken", "2026-01-02T03", wake, starts="2026-01-02T03", createdBy="agent")
        self.message("woken", "2026-01-02T04", "Job: AGENT-2\nGo on.", starts="2026-01-02T04", senderThreadId="lead")
        self.message("woken", "2026-01-02T05", "Why did this come?\n" + wake, starts="2026-01-02T05", createdBy="agent", senderThreadId="lead")
        self.message("woken", "2026-01-02T06", "Why did this come?\n" + wake, starts="2026-01-02T06", createdBy="user")
        for hour in range(1, 7):
            self.turn("woken", f"2026-01-02T0{hour}", 1)
        self.assertEqual(self.placed("woken", "2026-01-02"), [("AGENT-1", "written"), ("AGENT-2", "written"), ("AGENT-1", "written"), ("AGENT-2", "written"),
                                                              ("AGENT-2", "inherited"), ("several jobs", "several jobs")])

    def test_what_waited_in_a_held_chat_is_read_by_who_sent_it(self) -> None:
        self.chat("paused", "Paused")
        self.message("paused", "2026-01-02T01", "Seat: Lead\nJob: AGENT-1", starts="2026-01-02T01", senderThreadId="lead")
        self.message("paused", "2026-01-02T02", "Job: AGENT-2\nNext.", starts="2026-01-02T02", senderThreadId="lead")
        wake = "The job finished.\nJob: as paused at 2026-01-02T01:15:00Z\nSeat: as paused"
        for hour, sender, text in (("03", "lead", "Why did this come?\n" + wake), ("05", "user", "How far?"), ("07", "agent", wake), ("09", "system", wake)):
            self.message("paused", f"2026-01-02T{hour}", "[pace-check-release:1-1]\nPace check: this chat was held since 2026-01-02T02:30:00Z; room is open now.\n"
                         "Job: as paused at 2026-01-02T02:30:00Z\nSeat: as paused\nMessages received while held (in arrival order):\n\n"
                         f"[1] From {sender} at 2026-01-02T02:40:00Z:\n{text}\n", starts=f"2026-01-02T{hour}", createdBy="agent")
        self.message("paused", "2026-01-02T04", "Go on.", starts="2026-01-02T04", senderThreadId="lead")
        self.message("paused", "2026-01-02T06", "Go on.", starts="2026-01-02T06", senderThreadId="lead")
        self.message("paused", "2026-01-02T08", "Job: AGENT-2\nGo on.", starts="2026-01-02T08", senderThreadId="lead")
        for hour in range(1, 10):
            self.turn("paused", f"2026-01-02T0{hour}", 1)
        self.assertEqual(self.placed("paused", "2026-01-02"), [("AGENT-1", "written"), ("AGENT-2", "written"), ("AGENT-2", "written"), ("AGENT-2", "inherited"),
                                                              ("several jobs", "several jobs"), ("AGENT-2", "inherited"), ("several jobs", "several jobs"),
                                                              ("AGENT-2", "written"), ("several jobs", "several jobs")])

    def test_a_helpers_report_that_quotes_a_job_line_gives_no_job(self) -> None:
        self.message("lead", "2026-01-02T01", "Delegated task [completed]:\nThe brief is\nJob: AGENT-7", starts="2026-01-02T01", delegatedCompletion={"taskId": "x"})
        self.turn("lead", "2026-01-02T01", 1)
        self.assertEqual(self.placed("lead", "2026-01-02")[-1], ("AGENT-3", "inherited"))

    def test_breakdown_joins_both_days_across_a_dated_handoff(self) -> None:
        self.chat("switch", "Task")
        self.message("switch", "2026-01-01T12", "Job: AGENT-1", starts="2026-01-01T12")
        self.turn("switch", "2026-01-01T12", 2)
        self.comments.append({"created_at": "2026-01-02T02:00:00Z", "text": "Given to: switch"})
        self.turn("switch", "2026-01-02T03", 3)
        self.turn("switch", "2026-01-02T04", 5)
        result = self.run_it("--breakdown", "--since", "2026-01-01", "--until", "2026-01-02",
                             "--thread", "switch", "--through", "2026-01-02T03:20:00Z",
                             command=REPO / "dot_local/bin/executable_role-cost")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([(r["day"], r["job"], r["tokens"]) for r in report["rows"]],
                         [("2026-01-01", "AGENT-1", 2), ("2026-01-02", "AGENT-485", 3)])
        self.assertEqual({day: list(how) for day, how in report["placedUSD"].items()}, {"2026-01-01": ["written"], "2026-01-02": ["inherited"]})

    def test_board_turns_link_helpers_without_fetching_the_board_again(self):
        result = self.run_it("--since", "2026-01-01", "--until", "2026-01-02", "--board-turns",
                             "--turn-id", "helper-2026-01-01T15-50", stdin=json.dumps([{"key": "AGENT-485", "comments": self.comments}]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.plane_args_file.exists())
        self.assertIn("helper-2026-01-01T15-50\tAGENT-1\tfrom parent", result.stdout)
        days = self.run_it("--since", "2026-01-01", "--until", "2026-01-02", "--turns")
        self.assertEqual(days.returncode, 0, days.stderr)
        expected = [line for line in days.stdout.splitlines() if line.startswith("helper-2026-01-01T15-50\t")]
        self.assertEqual(result.stdout.splitlines(), expected)
        ids = [arg for line in days.stdout.splitlines() for arg in ("--turn-id", line.split("\t")[0])]
        all_turns = self.run_it("--since", "2026-01-01", "--until", "2026-01-02", "--board-turns", *ids,
                                stdin=json.dumps([{"key": "AGENT-485", "comments": self.comments}]))
        self.assertEqual(all_turns.returncode, 0, all_turns.stderr)
        self.assertCountEqual(all_turns.stdout.splitlines(), days.stdout.splitlines())

    def test_a_held_helper_without_a_turn_today_inherits_its_original_job(self):
        result = self.run_it("--since", "2026-01-02", "--board-turns", "--held-thread", "helper",
                             stdin=json.dumps([{"key": "AGENT-485", "comments": self.comments}]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.plane_args_file.exists())
        self.assertEqual(["held:helper\tAGENT-1\tfrom parent"], result.stdout.splitlines())

    def test_turn_export_has_one_line_per_turn_and_asks_no_prices(self) -> None:
        t3_store.update(self.t3_home, "orchestration_v2_projection_provider_turns", "provider_turn_id",
                        "wake-2026-01-02T10-20", completed_at=None, payload_json=json.dumps({"turnTokenUsage": {
                            "models": [OPUS, "other"], "outputTokens": 3, "usageStatus": "complete"}}))
        self.costs = [{"unavailable": True}]
        result = self.run_it("--since", "2026-01-02", "--turns")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith(("wake-", "vouch-"))], [
            "vouch-2026-01-02T09-10\tchecks\tshared",
            "wake-2026-01-02T10-20\tAGENT-9\twritten"])
        self.assertEqual(self.run_it("--since", "2026-01-02", "--turns", "--rows").returncode, 2)

    def test_single_day_matches_period_including_old_chats_and_board_comments(self) -> None:
        alone = self.rows("--since", "2026-01-02")
        within = [r for r in self.rows("--since", "2026-01-01", "--until", "2026-01-02") if r[0] == "2026-01-02"]
        self.assertEqual(alone, within)
        self.assertEqual(sorted((r[1], r[2], r[4], r[5]) for r in alone), [
            ("AGENT-1", "written", "3000000", "review"),
            ("AGENT-485", "inherited", "2000000", "late"),
            ("AGENT-9", "written", "2000000", "wake"),
            ("checks", "shared", "1000000", "vouch"),
            ("no record", "no record", "5000000", "typed"),
        ])

    def test_launcher_refuses_missing_binary_and_errors_are_reported(self) -> None:
        empty_home = self.dir / "empty-home"
        empty_home.mkdir()
        missing = self.run_it("--since", "2026-01-02", home=empty_home)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("not installed or is stale", missing.stderr)

        self.assertEqual(self.run_it("--since", "yesterday").returncode, 2)


if __name__ == "__main__":
    unittest.main()
