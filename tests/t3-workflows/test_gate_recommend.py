#!/usr/bin/env python3
"""gate-recommend (dot_local/bin/executable_gate-recommend) and the recommendation ranking in open-items.

Only `t3` is faked (DECISION_T3_BIN, a shell stub that answers `workflow questions --json` from a fixture file and prints no ended runs). open-items and
gate-recommend are the real files. A second stub stands in for open-items where gate-recommend's own failure is tested (OPEN_ITEMS_BIN).

    python3 tests/t3-workflows/test_gate_recommend.py -v
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GATE_RECOMMEND = REPO / "dot_local/bin/executable_gate-recommend"
OPEN_ITEMS = REPO / "dot_local/bin/executable_open-items"
MOVERS = str(REPO / "dot_local/share/agent-harness/workflow_clients/gate-movers.json")

FAKE_T3 = """#!/bin/sh
case "$*" in
  "workflow questions --json") cat "$FAKE_QUESTIONS" ;;
  "workflow list --status "*) echo "[]" ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
"""

FAKE_OPEN_ITEMS = """#!/bin/sh
cat "$FAKE_ENTRIES"
exit "${FAKE_EXIT:-0}"
"""

GATE_KEY = "run-1:approve-plan"


def question(run_id, name, recommendation="Card text from the run.", links=None, title="Approve the plan?"):
    asked = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return {
        "runId": run_id, "name": name, "askedAt": asked, "thread": "thread-1",
        "request": {
            "title": title,
            "data": {"recommendation": recommendation},
            "choices": [{"value": "yes", "label": "Yes"}],
            "links": links if links is not None else [{"label": "Plan", "url": "https://example.invalid/plan/1"}],
        },
    }


class GateRecommendTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="gate-recommend-test-"))
        self.state = self.dir / "state"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.state), DECISION_CLI_LOG=str(self.dir / "cli.jsonl"),
                        GATE_MOVERS_PATH=MOVERS, FAKE_QUESTIONS=str(self.dir / "questions.json"))
        self.t3 = self.dir / "t3"
        self.t3.write_text(FAKE_T3, encoding="utf-8")
        self.t3.chmod(0o755)
        self.env["DECISION_T3_BIN"] = str(self.t3)
        self.entries = self.dir / "entries.json"
        self.stub = self.dir / "open-items-stub"
        self.stub.write_text(FAKE_OPEN_ITEMS, encoding="utf-8")
        self.stub.chmod(0o755)
        self.env["FAKE_ENTRIES"] = str(self.entries)
        self.set_questions([question("run-1", "approve-plan"), question("run-2", "repair-stop-gaps-r1", title="Fix the gaps?", links=[])])

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def set_questions(self, rows):
        (self.dir / "questions.json").write_text(json.dumps(rows), encoding="utf-8")

    def rows(self):
        log = self.state / "agent-ops" / "workflows.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def recommend(self, gate, text="Approve: the intent matches.", by="thread-coord", env=None, extra=()):
        argv = [sys.executable, str(GATE_RECOMMEND), gate, "--text", text, "--by", by, *extra]
        return subprocess.run(argv, env=env or self.env, capture_output=True, text=True, check=False)

    def open_items_json(self):
        done = subprocess.run([sys.executable, str(OPEN_ITEMS), "--json"], env=self.env, capture_output=True, text=True, check=False)
        return done.returncode, json.loads(done.stdout)

    def entry(self, key):
        code, entries = self.open_items_json()
        return code, next(item for item in entries if item["key"] == key)

    def test_records_a_row_for_an_open_owner_gate(self):
        done = self.recommend(GATE_KEY)
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = [row for row in self.rows() if row["outcome"] == "gate-recommended"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["gate"], rows[0]["text"], rows[0]["by"], rows[0]["source"]), (GATE_KEY, "Approve: the intent matches.", "thread-coord", "gate-recommend"))

    def test_refuses_an_unknown_key_and_writes_a_refused_row(self):
        done = self.recommend("run-9:approve-plan")
        self.assertEqual(done.returncode, 2, done.stderr)
        refused = [row for row in self.rows() if row["outcome"] == "gate-recommend-refused"]
        self.assertEqual([row["gate"] for row in refused], ["run-9:approve-plan"])
        self.assertFalse([row for row in self.rows() if row["outcome"] == "gate-recommended"])

    def test_refuses_an_agent_gate(self):
        done = self.recommend("run-2:repair-stop-gaps-r1")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("mover agent", done.stderr)
        self.assertFalse([row for row in self.rows() if row["outcome"] == "gate-recommended"])

    def test_refuses_a_decision_card(self):
        self.set_questions([dict(question("run-3", "decision", title="Pick one"), kind="decision")])
        done = self.recommend("run-3:decision")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("decision card", done.stderr)

    def test_open_items_failure_records_no_recommendation_but_a_failed_row(self):
        env = dict(self.env, OPEN_ITEMS_BIN=str(self.stub), FAKE_EXIT="1")
        self.entries.write_text("", encoding="utf-8")
        done = self.recommend(GATE_KEY, env=env)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("nothing recorded", done.stderr)
        rows = self.rows()
        self.assertEqual([(row["outcome"], row["gate"]) for row in rows], [("gate-recommend-failed", GATE_KEY)])
        self.assertFalse([row for row in rows if row["outcome"] == "gate-recommended"])

    def test_empty_text_is_a_usage_error_and_writes_a_usage_row(self):
        done = self.recommend(GATE_KEY, text="   ")
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual([(row["outcome"], row["gate"]) for row in self.rows()], [("gate-recommend-usage", GATE_KEY)])

    def test_a_bad_argument_is_a_usage_error_and_writes_a_usage_row(self):
        done = self.recommend(GATE_KEY, text="x", extra=["--no-such-flag"])
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual([row["outcome"] for row in self.rows()], ["gate-recommend-usage"])

    def test_open_items_shows_the_gate_recommendation_over_the_run_card_text(self):
        self.assertEqual(self.recommend(GATE_KEY, text="Coordinator says approve.").returncode, 0)
        code, entry = self.entry(GATE_KEY)
        self.assertEqual(code, 0)
        self.assertEqual(entry["recommendation"], "Coordinator says approve.")
        self.assertEqual(entry["also_recommended"], [])
        self.assertEqual(entry["folded_cards"], [])

    def test_latest_gate_recommendation_wins(self):
        self.recommend(GATE_KEY, text="First.")
        self.recommend(GATE_KEY, text="Second.")
        _, entry = self.entry(GATE_KEY)
        self.assertEqual(entry["recommendation"], "Second.")

    def test_a_refused_card_recommendation_never_replaces_the_gate_recommendation(self):
        self.recommend(GATE_KEY, text="Coordinator says approve.")
        with open(self.state / "agent-ops" / "workflows.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"stage": "decision-open", "outcome": "gate-recommended", "gate": GATE_KEY, "text": "Card says reject.",
                                     "by": "thread-card", "source": "decision-refused"}) + "\n")
        _, entry = self.entry(GATE_KEY)
        self.assertEqual(entry["recommendation"], "Coordinator says approve.")
        self.assertEqual(entry["also_recommended"], [{"text": "Card says reject.", "by": "thread-card"}])

    def test_without_a_gate_recommendation_the_run_card_text_is_shown(self):
        _, entry = self.entry(GATE_KEY)
        self.assertEqual(entry["recommendation"], "Card text from the run.")

    def test_gate_recommend_is_listed_in_the_personal_profile_files(self):
        ignore = (REPO / ".chezmoiignore").read_text(encoding="utf-8")
        self.assertIn(".local/bin/gate-recommend", ignore)


if __name__ == "__main__":
    unittest.main()
