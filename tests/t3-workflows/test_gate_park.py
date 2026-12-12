#!/usr/bin/env python3
"""gate-park (dot_local/bin/executable_gate-park), the gate-recommend shim (dot_local/bin/executable_gate-recommend) and the recommendation
ranking in open-items. Renamed from test_gate_recommend.py in gate-mover run B step B2; its cases moved here with the new outcome names.

Only `t3` is faked (DECISION_T3_BIN, a shell stub that answers `workflow questions --json` from a fixture file, `thread show` for three fixed
threads, and prints no ended runs). open-items, gate-park and gate-recommend are the real files. A second stub stands in for open-items where
gate-park's own failure is tested (OPEN_ITEMS_BIN).

    python3 tests/t3-workflows/test_gate_park.py -v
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
GATE_PARK = REPO / "dot_local/bin/executable_gate-park"
GATE_RECOMMEND = REPO / "dot_local/bin/executable_gate-recommend"
OPEN_ITEMS = REPO / "dot_local/bin/executable_open-items"
MOVERS = str(REPO / "dot_local/share/agent-harness/workflow_clients/gate-movers.json")

FAKE_T3 = """#!/bin/sh
case "$*" in
  "workflow questions --json") cat "$FAKE_QUESTIONS" ;;
  "workflow list --status "*) echo "[]" ;;
  "thread show thread-live "*) echo '{"id": "thread-live", "title": "Lead"}' ;;
  "thread show thread-archived "*) echo '{"id": "thread-archived", "archivedAt": "2026-12-01T00:00:00.000Z"}' ;;
  "thread show thread-broken "*) echo "t3: thread not reachable" >&2; exit 1 ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
"""

FAKE_OPEN_ITEMS = """#!/bin/sh
cat "$FAKE_ENTRIES"
exit "${FAKE_EXIT:-0}"
"""

GATE_KEY = "run-1:approve-plan"
COORDINATOR = "thread-coord"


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


class GatePark(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="gate-park-test-"))
        self.state = self.dir / "state"
        self.env = {key: value for key, value in os.environ.items() if key != "AGENT_COORDINATOR_THREAD_ID"}
        self.env.update(XDG_STATE_HOME=str(self.state), GATE_MOVERS_PATH=MOVERS, FAKE_QUESTIONS=str(self.dir / "questions.json"))
        self.t3 = self.dir / "t3"
        self.t3.write_text(FAKE_T3, encoding="utf-8")
        self.t3.chmod(0o755)
        self.env["DECISION_T3_BIN"] = str(self.t3)
        self.entries = self.dir / "entries.json"
        self.stub = self.dir / "open-items-stub"
        self.stub.write_text(FAKE_OPEN_ITEMS, encoding="utf-8")
        self.stub.chmod(0o755)
        self.env["FAKE_ENTRIES"] = str(self.entries)
        (self.state / "agent-ops").mkdir(parents=True)
        (self.state / "agent-ops" / "coordinator-thread-id").write_text(COORDINATOR + "\n", encoding="utf-8")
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

    def park(self, gate, text="Approve: the intent matches.", by=COORDINATOR, env=None, extra=()):
        argv = [sys.executable, str(GATE_PARK), gate, "--recommend", text, "--by", by, *extra]
        return subprocess.run(argv, env=env or self.env, capture_output=True, text=True, check=False)

    def shim(self, gate, text="Approve: the intent matches.", extra=(), env=None):
        argv = [sys.executable, str(GATE_RECOMMEND), gate, "--text", text, *extra]
        return subprocess.run(argv, env=env or self.env, capture_output=True, text=True, check=False)

    def open_items_json(self):
        done = subprocess.run([sys.executable, str(OPEN_ITEMS), "--json"], env=self.env, capture_output=True, text=True, check=False)
        return done.returncode, json.loads(done.stdout)

    def entry(self, key):
        code, entries = self.open_items_json()
        return code, next(item for item in entries if item["key"] == key)

    def outcomes(self):
        return [(row["outcome"], row.get("gate")) for row in self.rows()]

    def assert_row_shape(self, row):
        self.assertEqual(row["stage"], "open-items")
        self.assertEqual(row["action"], row["outcome"])
        self.assertEqual(row["key"], row["gate"])
        self.assertTrue(row["id"])
        self.assertIsInstance(row["duration_ms"], int)
        self.assertTrue(row["utc"])

    def test_records_a_row_for_an_open_owner_gate(self):
        done = self.park(GATE_KEY)
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = [row for row in self.rows() if row["outcome"] == "gate-recommended"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["gate"], rows[0]["text"], rows[0]["by"], rows[0]["source"]),
                         (GATE_KEY, "Approve: the intent matches.", COORDINATOR, "gate-park"))
        self.assert_row_shape(rows[0])

    def test_refuses_an_unknown_key_and_writes_a_refused_row(self):
        done = self.park("run-9:approve-plan")
        self.assertEqual(done.returncode, 2, done.stderr)
        refused = [row for row in self.rows() if row["outcome"] == "gate-park-refused"]
        self.assertEqual([(row["gate"], row["reason"]) for row in refused], [("run-9:approve-plan", "not an open gate")])
        self.assert_row_shape(refused[0])
        self.assertFalse([row for row in self.rows() if row["outcome"] == "gate-recommended"])

    def test_an_agent_gate_takes_a_recommendation(self):
        done = self.park("run-2:repair-stop-gaps-r1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-recommended", "run-2:repair-stop-gaps-r1")])

    def test_refuses_a_decision_card(self):
        self.set_questions([dict(question("run-3", "decision", title="Pick one"), kind="decision")])
        done = self.park("run-3:decision")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("a decision card", done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-refused", "run-3:decision")])

    def test_open_items_failure_records_no_recommendation_but_an_error_row(self):
        env = dict(self.env, OPEN_ITEMS_BIN=str(self.stub), FAKE_EXIT="1")
        self.entries.write_text("", encoding="utf-8")
        done = self.park(GATE_KEY, env=env)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("nothing recorded", done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-error", GATE_KEY)])
        self.assertFalse([row for row in self.rows() if row["outcome"] == "gate-recommended"])

    def test_empty_text_is_a_usage_error_and_writes_a_usage_row(self):
        done = self.park(GATE_KEY, text="   ")
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-usage", GATE_KEY)])

    def test_a_bad_argument_is_a_usage_error_and_writes_a_usage_row(self):
        done = self.park(GATE_KEY, extra=["--no-such-flag"])
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual([row["outcome"] for row in self.rows()], ["gate-park-usage"])

    def test_an_empty_by_is_a_usage_error(self):
        done = self.park(GATE_KEY, by="  ")
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-usage", GATE_KEY)])

    def test_a_parking_flag_is_an_unknown_argument_until_step_b3(self):
        # The parking flags do not exist yet, so argparse refuses them; the gate is not parsed, so the usage row has no gate.
        done = self.park(GATE_KEY, extra=["--until", "2026-12-12T00:00:00Z"])
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-usage", None)])

    def test_a_live_thread_other_than_the_coordinator_may_recommend(self):
        done = self.park(GATE_KEY, by="thread-live")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([row["by"] for row in self.rows()], ["thread-live"])

    def test_an_archived_thread_is_refused(self):
        done = self.park(GATE_KEY, by="thread-archived")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("archived", done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-refused", GATE_KEY)])
        self.assertEqual(self.rows()[0]["reason"], "thread thread-archived is archived")

    def test_a_thread_that_cannot_be_checked_is_an_error_not_a_refusal(self):
        done = self.park(GATE_KEY, by="thread-broken")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-error", GATE_KEY)])
        self.assertFalse([row for row in self.rows() if row["outcome"] == "gate-recommended"])

    def test_a_bare_gate_name_resolves_to_the_one_open_gate(self):
        done = self.park("approve-plan")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-recommended", GATE_KEY)])

    def test_a_bare_name_on_two_open_gates_is_ambiguous_and_lists_the_keys(self):
        self.set_questions([question("run-1", "approve-plan"), question("run-4", "approve-plan", title="Approve another plan?")])
        done = self.park("approve-plan")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("ambiguous", done.stderr)
        self.assertIn("run-1:approve-plan", done.stderr)
        self.assertIn("run-4:approve-plan", done.stderr)
        self.assertEqual(self.rows()[0]["candidates"], ["run-1:approve-plan", "run-4:approve-plan"])

    def test_list_prints_the_open_gates_and_writes_no_row(self):
        done = subprocess.run([sys.executable, str(GATE_PARK), "--list"], env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("run-1:approve-plan", done.stdout)
        self.assertIn("mover owner", done.stdout)
        self.assertIn("run-2:repair-stop-gaps-r1", done.stdout)
        self.assertNotIn("run-3", done.stdout)
        self.assertEqual(self.rows(), [])

    def test_open_items_shows_the_gate_park_recommendation(self):
        self.assertEqual(self.park(GATE_KEY, text="Coordinator says approve.").returncode, 0)
        code, entry = self.entry(GATE_KEY)
        self.assertEqual(code, 0)
        self.assertEqual(entry["recommendation"], "Coordinator says approve.")
        self.assertEqual(entry["also_recommended"], [])
        self.assertEqual(entry["folded_cards"], [])

    def test_latest_recommendation_wins_across_gate_park_and_its_old_name(self):
        self.park(GATE_KEY, text="First.")
        self.shim(GATE_KEY, text="Second.")
        _, entry = self.entry(GATE_KEY)
        self.assertEqual(entry["recommendation"], "Second.")

    def test_a_refused_card_recommendation_never_replaces_the_gate_recommendation(self):
        self.park(GATE_KEY, text="Coordinator says approve.")
        with open(self.state / "agent-ops" / "workflows.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"stage": "decision-open", "outcome": "gate-recommended", "gate": GATE_KEY, "text": "Card says reject.",
                                     "by": "thread-card", "source": "decision-refused"}) + "\n")
        _, entry = self.entry(GATE_KEY)
        self.assertEqual(entry["recommendation"], "Coordinator says approve.")
        self.assertEqual(entry["also_recommended"], [{"text": "Card says reject.", "by": "thread-card"}])

    def test_without_a_gate_recommendation_the_run_card_text_is_shown(self):
        _, entry = self.entry(GATE_KEY)
        self.assertEqual(entry["recommendation"], "Card text from the run.")

    def test_the_shim_records_through_gate_park(self):
        done = self.shim(GATE_KEY, text="Coordinator says approve.", extra=["--by", "thread-live"])
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = [row for row in self.rows() if row["outcome"] == "gate-recommended"]
        self.assertEqual([(row["by"], row["source"], row["text"]) for row in rows], [("thread-live", "gate-park", "Coordinator says approve.")])

    def test_the_shim_defaults_by_to_the_coordinator_thread(self):
        done = self.shim(GATE_KEY)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([row["by"] for row in self.rows()], [COORDINATOR])

    def test_the_shim_without_a_coordinator_id_or_by_is_a_usage_error_and_a_row(self):
        (self.state / "agent-ops" / "coordinator-thread-id").unlink()
        done = self.shim(GATE_KEY)
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-usage", GATE_KEY)])

    def test_the_shim_refuses_a_bad_argument_with_gate_parks_usage_row(self):
        done = self.shim(GATE_KEY, extra=["--no-such-flag"])
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertEqual(self.outcomes(), [("gate-park-usage", None)])

    def test_gate_park_and_gate_recommend_are_listed_in_the_personal_profile_files(self):
        ignore = (REPO / ".chezmoiignore").read_text(encoding="utf-8")
        self.assertIn(".local/bin/gate-recommend", ignore)
        self.assertIn(".local/bin/gate-park", ignore)
        profiles = (REPO / "docs/profiles.md").read_text(encoding="utf-8")
        self.assertIn(".local/bin/gate-park", profiles)


if __name__ == "__main__":
    unittest.main()
