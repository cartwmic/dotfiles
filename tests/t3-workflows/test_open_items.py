#!/usr/bin/env python3
"""open-items (dot_local/bin/executable_open-items): the open decision cards and owner gates as data (--json, --match, --measures).

The printed list is gone: the owner's check-in is fleet-view's. Only `t3` is faked (DECISION_T3_BIN): a fixture file says what
`t3 workflow questions` returns, and what `t3 workflow signal` prints. Fault injection makes a call fail. The card and gate shapes follow the live `t3 workflow questions --json` output (2026-12-09).

    python3 tests/t3-workflows/test_open_items.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OPEN_ITEMS = REPO / "dot_local/bin/executable_open-items"
DECISION_ANSWER = REPO / "dot_local/bin/executable_decision-answer"
MOVERS = str(REPO / "dot_local/share/agent-harness/workflow_clients/gate-movers.json")

# Concurrent CLI calls need independent stdout and environments.
FAKE_T3 = r'''
import json, os, sys
args = sys.argv[1:]
fx = json.load(open(os.environ["FAKE_T3_FIXTURE"], encoding="utf-8"))
if os.environ.get("FAKE_T3_LOG"):
    with open(os.environ["FAKE_T3_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\n")
if args[:2] == ["workflow", "questions"]:
    fault = fx.get("faults", {}).get("all")
    if fault:
        sys.stderr.write(fault["stderr"])
        sys.exit(fault["exit"])
    payload = fx["all"]
    sys.stdout.write((payload if isinstance(payload, str) else json.dumps(payload)) + "\n")
    sys.exit(0)
if args[:2] == ["workflow", "list"]:
    # `workflow list --status <s>`: the runs T3 reports with that status (fixture "ended"; none by default). A fault "status:<s>" fails that read.
    status = args[args.index("--status") + 1] if "--status" in args else ""
    if status not in ("running", "waiting", "paused", "completed", "stopped", "skipped", "cancelled"):
        # The real T3 rejects any other value (live: "failed" is an invalid flag), so a status read with one fails here too.
        sys.stderr.write('Invalid value for flag --status: "%s"\n' % status)
        sys.exit(2)
    fault = fx.get("faults", {}).get("status:" + status)
    if fault:
        sys.stderr.write(fault["stderr"])
        sys.exit(fault["exit"])
    sys.stdout.write(json.dumps(fx.get("ended", {}).get(status, [])) + "\n")
    sys.exit(0)
sys.exit(2)
'''

FAKE_T3_SIGNAL = r'''
import json, os, sys
args = sys.argv[1:]
fx = json.load(open(os.environ["FAKE_T3_FIXTURE"], encoding="utf-8"))
if os.environ.get("FAKE_T3_LOG"):
    with open(os.environ["FAKE_T3_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\n")
if args == ["workflow", "questions", "--json"]:
    print(json.dumps(fx["all"]))
    sys.exit(0)
if args[:2] == ["workflow", "signal"]:
    sys.stdout.write(fx.get("signal_reply", "Delivered.") + "\n")
    sys.exit(0)
sys.exit(2)
'''


def card(key, decision, recommendation=None, choices=None, links=None, run_id="run-card-1", missing=None):
    """An open decision card, as `t3 workflow questions --kind decision --json` returns it."""
    choices = choices if choices is not None else [
        {"value": "yes", "description": "Go ahead."}, {"value": "no", "description": "Skip it."},
        {"value": "other", "requireReason": True}]
    data = {"key": key, "decision": decision, "choices": choices}
    if recommendation is not None:
        data["recommendation"] = recommendation
    if missing is not None:
        data["missing"] = missing
    title = "%s: %s" % (key, decision)
    if recommendation is not None:
        title += " Recommendation: %s" % recommendation
    if missing is not None:
        title += " Missing: %s" % missing
    request = {"title": title, "choices": [c["value"] for c in choices], "choiceDetails": choices, "kind": "decision", "data": data}
    if links:
        request["links"] = links
    return {"runId": run_id, "name": "decision", "request": request, "kind": "decision", "askedAt": "2026-12-09T18:00:00.000Z", "thread": None}


def gate(name, run_id, title, choices, recommendation=None, links=None):
    """An approve gate as the workflow opens it (approve-plan, approve-merge): no `other` choice; revise and hold need a reason."""
    request = {"title": title, "choices": [c["value"] for c in choices], "choiceDetails": choices}
    if recommendation is not None:
        request["data"] = {"recommendation": recommendation}
    if links:
        request["links"] = links
    return {"runId": run_id, "name": name, "request": request, "kind": "ask", "askedAt": "2026-12-09T18:00:00.000Z", "thread": None}


PLAN_CHOICES = [{"value": "approve", "description": "Intent looks good."},
                {"value": "revise", "description": "Needs changes.", "requireReason": True},
                {"value": "stop", "description": "Stop the run."}]
MERGE_CHOICES = [{"value": "merge", "description": "Checks passed; merge now."},
                 {"value": "hold", "description": "Hold merge for changes.", "requireReason": True}]


class OpenItems(unittest.TestCase):
    script = OPEN_ITEMS  # BrokenOnPurpose points this at a copy with one rule broken

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="open-items-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.t3 = self.tmp / "t3"
        self.t3.write_text(f"#!{sys.executable}\n" + FAKE_T3, encoding="utf-8")
        self.t3.chmod(0o755)
        self.fixture = self.tmp / "fixture.json"
        self.log = self.tmp / "decision-cli.jsonl"
        self.t3_log = self.tmp / "t3-calls.jsonl"

    def fixture_with(self, all_items=(), faults=None, signal_reply=None, ended=None):
        """all_items: the list, or raw text to print as it is. ended: {status: [runs]} for `workflow list --status`."""
        doc = {"all": all_items if isinstance(all_items, str) else list(all_items), "faults": faults or {}}
        if ended is not None:
            doc["ended"] = ended
        if signal_reply is not None:
            doc["signal_reply"] = signal_reply
        self.fixture.write_text(json.dumps(doc), encoding="utf-8")

    def run_open_items(self, env_extra=None, t3=None, args=(), stdin=None):
        env = dict(os.environ, DECISION_T3_BIN=str(t3 or self.t3), FAKE_T3_FIXTURE=str(self.fixture), FAKE_T3_LOG=str(self.t3_log),
                   DECISION_CLI_LOG=str(self.log), GATE_MOVERS_PATH=MOVERS)
        for key, value in (env_extra or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return subprocess.run([sys.executable, str(self.script), *args], input=stdin, capture_output=True, text=True, env=env, timeout=120)

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]


class Listing(OpenItems):
    def test_no_mode_is_a_usage_error_that_names_fleet_view_and_is_logged(self):
        self.fixture_with(all_items=[gate("approve-plan", "run-plan", "Plan?", PLAN_CHOICES)])
        r = self.run_open_items()
        self.assertEqual((r.returncode, r.stdout), (64, ""))
        self.assertIn("fleet-view for the owner's check-in, or --json", r.stderr)
        row = self.log_rows()[-1]
        self.assertEqual((row["outcome"], row["exit"], row["failed_step"]), ("usage-error", 64, "usage"))

    def test_key_survives_listing_exactly(self):
        self.fixture_with(all_items=[card("key ", "Keep it?")])
        self.assertEqual(json.loads(self.run_open_items(args=["--json"]).stdout)[0]["card_key"], "key ")

    def test_a_runid_and_name_from_json_answer_through_decision_answer_send(self):
        plan = gate("approve-plan-o1", "run-plan-7", "Plan round two?", PLAN_CHOICES)
        merge = gate("approve-merge", "run-merge-9", "Merge?", MERGE_CHOICES)
        self.fixture_with(all_items=[plan, merge])
        t3_signal = self.tmp / "t3-signal"
        t3_signal.write_text(f"#!{sys.executable}\n" + FAKE_T3_SIGNAL, encoding="utf-8")
        t3_signal.chmod(0o755)
        listed = json.loads(self.run_open_items(args=["--json"]).stdout)
        footers = [(e["runId"], e["name"]) for e in listed]
        self.assertEqual(footers, [("run-plan-7", "approve-plan-o1"), ("run-merge-9", "approve-merge")])
        cases = [(0, "approve", None), (0, "revise", "Tighten the plan."), (1, "merge", None), (1, "hold", "Wait for the tests.")]
        for index, choice, reason in cases:
            run_id, name = footers[index]
            with self.subTest(choice=choice):
                self.t3_log.unlink(missing_ok=True)
                cmd = [sys.executable, str(DECISION_ANSWER), "send", "--run", run_id, "--wait", name, "--question", listed[index]["question"], "--id", "ans-%s-1" % run_id, "--choice", choice]
                if reason is not None:
                    cmd.append("--reason-stdin")
                env = dict(os.environ, DECISION_T3_BIN=str(t3_signal), FAKE_T3_FIXTURE=str(self.fixture), FAKE_T3_LOG=str(self.t3_log),
                           DECISION_CLI_LOG=str(self.log))
                done = subprocess.run(cmd, input=(reason + "\n") if reason is not None else "", capture_output=True, text=True, env=env, timeout=120)
                self.assertEqual((done.returncode, done.stdout.strip()), (0, "Delivered."), done.stderr)
                args = json.loads(self.t3_log.read_text(encoding="utf-8").splitlines()[-1])
                expected = {"choice": choice} if reason is None else {"choice": choice, "reason": reason}
                self.assertEqual(args[:8], ["workflow", "signal", "--run", run_id, "--wait", name, "--id", "ans-%s-1" % run_id])
                self.assertEqual(json.loads(args[8]), expected)
                self.assertEqual(len(args), 9)


class Faults(OpenItems):

    def test_t3_that_fails_on_the_gate_call_is_logged_as_the_t3_step(self):
        self.fixture_with(faults={"all": {"exit": 2, "stderr": "t3 could not read the workflow store.\n"}})
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stdout, len(r.stderr.strip().splitlines())), (1, "", 1))
        row = self.log_rows()[-1]
        self.assertEqual((row["failed_step"], row["t3_exit"]), ("t3", 2))

    def test_t3_that_cannot_start_is_logged_with_no_exit_code(self):
        self.fixture_with()
        r = self.run_open_items(args=["--json"], t3=self.tmp / "no-such-t3")
        self.assertEqual((r.returncode, len(r.stderr.strip().splitlines())), (1, 1))
        row = self.log_rows()[-1]
        self.assertEqual((row["failed_step"], row["t3_exit"]), ("t3", None))
        self.assertTrue(row["error"])

    def test_t3_that_prints_no_json_array_is_the_t3_parse_step(self):
        for text in ("not json at all", '{"not": "a list"}'):
            with self.subTest(text=text):
                self.fixture_with(all_items=text)
                r = self.run_open_items(args=["--json"])
                self.assertEqual((r.returncode, r.stdout), (1, ""))
                self.assertEqual(r.stderr.strip(), "open-items: t3 did not print workflow questions as a JSON array.")
                row = self.log_rows()[-1]
                self.assertEqual((row["failed_step"], row["t3_exit"], row["error"]),
                                 ("t3-parse", 0, "t3 did not print workflow questions as a JSON array."))

    def test_an_argument_is_a_usage_error_and_is_logged(self):
        self.fixture_with()
        r = self.run_open_items(args=["extra"])
        self.assertEqual(r.returncode, 64)
        row = self.log_rows()[-1]
        self.assertEqual((row["outcome"], row["exit"], row["failed_step"]), ("usage-error", 64, "usage"))

    def test_the_log_holds_no_card_or_gate_text(self):
        secret = "SECRET-TITLE-XYZ"
        self.fixture_with(all_items=[card("k-s", secret, run_id="run-s"), gate("approve-plan", "run-p", secret, PLAN_CHOICES)])
        r = self.run_open_items(args=["--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(secret, r.stdout, "the secret is printed to the user")
        self.assertNotIn(secret, self.log.read_text(encoding="utf-8"))

    def test_without_decision_cli_log_the_row_lands_under_xdg_state_home(self):
        self.fixture_with()
        state = self.tmp / "state"
        done = self.run_open_items(args=["--json"], env_extra={"XDG_STATE_HOME": str(state), "DECISION_CLI_LOG": None})
        self.assertEqual((done.returncode, done.stdout), (0, "[]\n"), done.stderr)
        self.assertTrue((state / "agent-ops" / "decision-cli.jsonl").is_file())


class Reach(OpenItems):
    """The paths the other tests do not reach: junk in the gate list, gate choices as plain text, links with no label, an other choice on a gate,
    a log that cannot be written, and a decision-answer found on PATH when there is no sibling."""

    def test_junk_in_the_gate_list_is_skipped_and_the_real_gate_is_the_only_entry(self):
        junk = ["junk", 5, {"kind": "ask"}, {"name": 7, "kind": "ask"}, {"name": "plan-x", "request": "text"}]
        self.fixture_with(all_items=junk + [gate("approve-plan", "run-plan", "Plan?", PLAN_CHOICES)])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual([e["key"] for e in json.loads(r.stdout)], ["run-plan:approve-plan"])
        self.assertNotIn("plan-x", r.stdout)

    def test_a_log_that_cannot_be_written_is_said_on_stderr_and_the_exit_is_kept(self):
        blocker = self.tmp / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        self.fixture_with()
        r = self.run_open_items(args=["--json"], env_extra={"DECISION_CLI_LOG": str(blocker / "decision-cli.jsonl")})
        self.assertEqual((r.returncode, r.stdout), (0, "[]\n"))
        self.assertIn("could not write the call log", r.stderr)


class Movers(OpenItems):
    """The gate list reads gate-movers.json. Owner and no-row gates are listed in text; agent gates are in --json only. A missing or malformed table and a failing t3 fail closed in two different ways."""

    def test_every_owner_gate_is_listed_once_including_plan_blockers_and_repair_budget(self):
        blockers = gate("plan-blockers-o1", "run-b", "Blockers?", PLAN_CHOICES)
        budget = gate("repair-budget-tokens-abc", "run-r", "Budget?", PLAN_CHOICES)
        self.fixture_with(all_items=[blockers, budget])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        entries = json.loads(r.stdout)
        self.assertEqual([(e["key"], e["mover"]) for e in entries], [("run-b:plan-blockers-o1", "owner"), ("run-r:repair-budget-tokens-abc", "owner")])

    def test_a_gate_with_no_mover_row_is_listed_with_a_null_mover(self):
        odd = gate("unknown-ask", "run-u", "Unmapped?", PLAN_CHOICES)
        self.fixture_with(all_items=[odd])
        r = self.run_open_items(args=["--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([(e["key"], e["mover"]) for e in json.loads(r.stdout)], [("run-u:unknown-ask", None)])

    def test_a_malformed_table_is_the_same_as_a_missing_one(self):
        bad = self.tmp / "bad.json"
        bad.write_text('{"gates": {"approve-plan": {"suffix": "", "mover": "boss", "pageBacked": true}}}', encoding="utf-8")
        self.fixture_with(all_items=[gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES)])
        r = self.run_open_items(args=["--json"], env_extra={"GATE_MOVERS_PATH": str(bad)})
        self.assertEqual(r.returncode, 2)
        self.assertIn("Gate table missing", r.stderr)
        row = self.log_rows()[-1]
        self.assertEqual((row["outcome"], row["exit"]), ("table-missing", 2))

    def test_reader_text_survives_the_open_question_list(self):
        c = card("one", "The complete request", run_id="run-c")
        title = "**Install?**\n\nTests passed.\n\n- **Yes:** Install\n- **No:** Wait\n- **Advice:** Wait"
        c["request"]["title"] = "Install?"
        c["request"]["data"]["readerText"] = title
        self.fixture_with(all_items=[c])
        result = self.run_open_items(args=["--json"])
        self.assertEqual(json.loads(result.stdout)[0]["readerText"], title)

    def test_json_lists_every_open_question_once_with_its_item_mover_and_complete_flag(self):
        c = card("k-one", "A decision?", run_id="run-c")
        c["request"]["data"]["item"] = "run-p:approve-plan"
        plan = gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES)
        revised = gate("approve-plan-o1", "run-p2", "Round two?", PLAN_CHOICES, links=[{"label": "Plan", "url": "https://example.test/plan2"}])
        agent = gate("repair-stop-review-r2", "run-a", "Review?", PLAN_CHOICES)
        self.fixture_with(all_items=[c, plan, revised, agent])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        entries = {e["key"]: e for e in json.loads(r.stdout)}
        self.assertEqual(sorted(entries), ["run-a:repair-stop-review-r2", "run-p2:approve-plan-o1", "run-p:approve-plan"])
        self.assertEqual(entries["run-p:approve-plan"]["folded_cards"], [{"runId": "run-c", "rule": "item", "question": "k-one: A decision?", "card_key": "k-one", "item": "run-p:approve-plan"}])
        self.assertEqual((entries["run-p:approve-plan"]["mover"], entries["run-p:approve-plan"]["item"]), ("owner", "run-p:approve-plan"))
        self.assertFalse(entries["run-p:approve-plan"]["complete"], "a page-backed gate with no link is incomplete")
        self.assertTrue(entries["run-p2:approve-plan-o1"]["complete"])
        self.assertEqual(entries["run-a:repair-stop-review-r2"]["mover"], "agent")
        self.assertEqual(self.log_rows()[-1]["outcome"], "json")

    def test_json_lists_every_choice_of_a_real_card_shape_and_keeps_the_description_of_each_that_has_one(self):
        # T3 lists only the choices with a description in choiceDetails; --json must still list all three.
        plan = gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES)
        plan["request"]["choices"] = ["approve", "reject", "other"]
        plan["request"]["choiceDetails"] = [{"value": "other", "description": "Something else.", "requireReason": True}]
        self.fixture_with(all_items=[plan])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        entry = json.loads(r.stdout)[0]
        self.assertEqual(entry["choices"], [{"value": "approve"}, {"value": "reject"},
                                            {"value": "other", "description": "Something else.", "requireReason": True}])

    def test_json_with_a_missing_table_still_marks_page_backed_gates_by_name(self):
        plan = gate("approve-plan-o1", "run-p", "Plan?", PLAN_CHOICES, links=[])
        self.fixture_with(all_items=[plan])
        r = self.run_open_items(env_extra={"GATE_MOVERS_PATH": "/nonexistent/gate-movers.json"}, args=["--json"])
        self.assertEqual(r.returncode, 2, r.stderr)
        entry = json.loads(r.stdout)[0]
        self.assertEqual((entry["mover"], entry["pageBacked"], entry["complete"]), ("unknown", True, False))
        self.assertEqual((entry["also_recommended"], entry["folded_cards"]), ([], []))

    def test_json_when_t3_fails_prints_nothing_and_exits_1_unlike_a_missing_table(self):
        self.fixture_with(faults={"all": {"stderr": "t3 is down\n", "exit": 2}})
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("t3 is down", r.stderr)
        row = self.log_rows()[-1]
        self.assertEqual((row["outcome"], row["exit"]), ("cli-error", 1))

    def test_json_with_a_missing_table_is_a_list_of_unknown_movers_logged_table_missing_unlike_a_t3_failure(self):
        listed = gate("approve-plan", "run-json-miss", "Plan?", PLAN_CHOICES, links=[{"label": "Plan", "url": "https://example.test/jm"}])
        self.fixture_with(all_items=[listed, card("k-json", "Pick?", run_id="run-card-json")])
        r = self.run_open_items(args=["--json"], env_extra={"GATE_MOVERS_PATH": str(self.tmp / "no-table.json")})
        self.assertEqual(r.returncode, 2, r.stderr)
        entries = json.loads(r.stdout)
        self.assertEqual(sorted(e["mover"] for e in entries), ["card", "unknown"])
        self.assertTrue(all("item" in e for e in entries))
        row = self.log_rows()[-1]
        self.assertEqual((row["outcome"], row["exit"]), ("table-missing", 2))

    def test_match_finds_the_gate_by_item_or_link_and_never_by_run_alone(self):
        plan = gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES, links=[{"label": "Plan", "url": "https://example.test/plan"}])
        agent = gate("repair-stop-gaps-r1", "run-a", "Agent?", PLAN_CHOICES, links=[{"label": "A", "url": "https://example.test/agent"}])
        self.fixture_with(all_items=[plan, agent])

        def match(payload):
            r = self.run_open_items(args=["--match"], stdin=json.dumps(payload))
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)

        self.assertEqual(match({"item": "run-p:approve-plan"}), {"gate": "run-p:approve-plan", "rule": "item"})
        self.assertEqual(match({"item": "run-p:approve-plan", "includeTitle": True}),
                         {"gate": "run-p:approve-plan", "rule": "item", "title": "Plan?"})
        self.assertEqual(match({"item": "no-such", "links": [{"url": "https://example.test/plan"}]}), {"gate": "run-p:approve-plan", "rule": "link"})
        self.assertEqual(match({"runId": "run-p", "item": "run-p"}), {"gate": None, "rule": None}, "the run alone never matches")
        self.assertEqual(match({"item": "run-p:repair-stop-gaps-r1", "links": [{"url": "https://example.test/agent"}]}),
                         {"gate": None, "rule": None}, "an agent gate is never matched")
        question = {"runId": "run-c", "name": "decision", "request": {"data": {"item": "run-p:approve-plan"}, "links": []}}
        self.assertEqual(match(question), {"gate": "run-p:approve-plan", "rule": "item"}, "a question from t3 workflow questions matches too")

        question["request"]["data"]["readerText"] = "**Proceed?**"
        self.assertEqual(match(question), {"gate": None, "rule": None})
        self.assertEqual(match({"readerText": "**Proceed?**", "links": plan["request"]["links"]}), {"gate": None, "rule": None})

    def test_match_with_no_card_on_stdin_is_a_match_error(self):
        self.fixture_with()
        r = self.run_open_items(args=["--match"], stdin="not json")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.log_rows()[-1]["outcome"], "match-error")


class EndedRuns(OpenItems):
    """Ended-status reads: a gate on a run T3 positively reports as ended is dropped; when a status read fails the gate stays, flagged."""

    def gates_for(self, *runs):
        return [gate("approve-plan", run, "Plan for %s" % run, PLAN_CHOICES, links=[{"label": "Plan", "url": "https://example.test/%s" % run}]) for run in runs]

    def test_a_gate_on_a_cancelled_run_is_dropped_and_a_live_run_is_listed(self):
        self.fixture_with(all_items=self.gates_for("run-gone", "run-live"), ended={"cancelled": [{"runId": "run-gone", "status": "cancelled"}]})
        r = self.run_open_items(args=["--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("run-gone", r.stdout)
        self.assertEqual([e["runId"] for e in json.loads(r.stdout)], ["run-live"])
        self.assertEqual(self.log_rows()[-1]["gates"], 1)

    def test_a_failed_status_read_keeps_the_gate_and_flags_it(self):
        self.fixture_with(all_items=self.gates_for("run-a"), faults={"status:cancelled": {"exit": 2, "stderr": "boom\n"}})
        r = self.run_open_items(args=["--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([(e["runId"], e.get("status_unknown")) for e in json.loads(r.stdout)], [("run-a", True)])

    def test_a_waiting_run_past_the_500_start_cut_is_listed(self):
        # The status reads name only other runs; the question list still names this one, so nothing ended drops it.
        self.fixture_with(all_items=self.gates_for("run-old"), ended={"completed": [{"runId": "run-other", "status": "completed"}]})
        r = self.run_open_items(args=["--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e["runId"] for e in json.loads(r.stdout)], ["run-old"])
        self.assertNotIn("status_unknown", r.stdout)


def ago(hours):
    """An ISO UTC time this many hours before now, in the form T3 and the ask rows use."""
    import datetime
    stamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Gaps(OpenItems):
    """The gaps left after the first review: the gate handle names its run, a card on a listed gate is a duplicate line, an overridden card never matches, and the
    unmapped count reads the log. The primary fixtures the review asked for (a carded gate, a completed run, a missing table) are in Measures."""
    link = [{"label": "Plan", "url": "https://example.test/plan"}]

    def aged(self, question, hours):
        question["askedAt"] = ago(hours)
        return question

    def workflows(self, rows):
        state = self.tmp / "state"
        (state / "agent-ops").mkdir(parents=True, exist_ok=True)
        (state / "agent-ops" / "workflows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return {"XDG_STATE_HOME": str(state)}

    def measures(self, *questions, ended=None, env_extra=None):
        self.fixture_with(all_items=list(questions), ended=ended)
        r = self.run_open_items(args=["--measures", "--json"], env_extra=env_extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_a_card_on_a_listed_gate_is_a_duplicate_line_and_an_overridden_card_is_not(self):
        plan = self.aged(gate("approve-plan", "run-plan", "Plan?", PLAN_CHOICES, links=self.link), 1)
        same = card("k-same", "Plan again?", links=self.link, run_id="run-card-same")
        same["request"]["data"]["item"] = "run-plan:approve-plan"
        self.assertEqual(self.measures(plan, same)["duplicates"], 0, "a card folded onto its gate is one line, so it is not a duplicate")
        env = self.workflows([{"utc": ago(1), "workflow": "decision", "stage": "decision-open", "outcome": "dup-override", "card": "run-card-same",
                               "item": "run-plan:approve-plan"}])
        self.assertEqual(self.measures(plan, same, env_extra=env)["duplicates"], 0, "a separate, overridden card is never folded")
        question = {"runId": "run-card-same", "name": "decision", "request": {"data": {"item": "run-plan:approve-plan"}, "links": []}}
        r = self.run_open_items(args=["--match"], stdin=json.dumps(question), env_extra=env)
        self.assertEqual(json.loads(r.stdout), {"gate": None, "rule": None}, "--match skips an overridden card")

    def test_a_carded_gate_is_listed_once_and_is_not_missed(self):
        plan = self.aged(gate("approve-plan", "run-plan", "Plan?", PLAN_CHOICES, links=self.link), 6)
        same = card("k-same", "Plan again?", links=self.link, run_id="run-card-same")
        same["request"]["data"]["item"] = "run-plan:approve-plan"
        self.assertEqual(self.measures(plan, same)["primary"]["missed_count"], 0)

    def test_a_completed_run_is_not_missed(self):
        done = self.aged(gate("approve-plan", "run-done", "Plan?", PLAN_CHOICES), 5)
        self.assertEqual(self.measures(done, ended={"completed": [{"runId": "run-done", "status": "completed"}]})["primary"]["missed_count"], 0)

    def test_a_missing_table_still_counts_a_page_backed_gate_with_no_link(self):
        bare = self.aged(gate("approve-plan", "run-bare", "Plan?", PLAN_CHOICES), 5)
        p = self.measures(bare, env_extra={"GATE_MOVERS_PATH": str(self.tmp / "no-table.json")})["primary"]
        self.assertEqual((p["missed_count"], p["table_missing"]), (1, True))

    def test_the_unmapped_count_reads_ask_notified_null_movers_and_movers_missing_rows(self):
        env = self.workflows([
            {"utc": ago(2), "workflow": "change", "stage": "ask-owner", "outcome": "ask-notified", "run": "r1", "ask": "mystery", "mover": None},
            {"utc": ago(2), "workflow": "change", "stage": "ask-owner", "outcome": "gate-movers-missing", "ask": "approve-plan", "path": "p", "reason": "missing"},
            {"utc": ago(2), "workflow": "change", "stage": "ask-owner", "outcome": "ask-notified", "run": "r2", "ask": "approve-plan", "mover": "owner"},
        ])
        m = self.measures(env_extra=env)
        self.assertEqual(m["unmapped"]["log_rows"], 2)


class Measures(unittest.TestCase):
    """open-items --measures: the live primary, and --baseline from workflows.jsonl. Shares the fake t3 and helpers of OpenItems."""
    setUp = OpenItems.setUp
    fixture_with = OpenItems.fixture_with
    run_open_items = OpenItems.run_open_items
    script = OpenItems.script
    log_rows = OpenItems.log_rows

    def aged(self, question, hours):
        question["askedAt"] = ago(hours)
        return question

    def primary(self, *questions, ended=None, faults=None, env_extra=None):
        self.fixture_with(all_items=list(questions), ended=ended, faults=faults)
        r = self.run_open_items(args=["--measures", "--json"], env_extra=env_extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["primary"]

    def test_fresh_complete_and_agent_and_ended_gates_are_not_missed(self):
        fresh = self.aged(gate("approve-plan", "run-fresh", "Plan?", PLAN_CHOICES, links=[{"label": "Plan", "url": "https://example.test/f"}]), 1)
        agent = self.aged(gate("repair-stop-gaps-r1", "run-agent", "Stop?", PLAN_CHOICES), 5)
        gone = self.aged(gate("approve-plan", "run-gone", "Plan?", PLAN_CHOICES), 5)
        p = self.primary(fresh, agent, gone, ended={"cancelled": [{"runId": "run-gone", "status": "cancelled"}]})
        self.assertEqual((p["missed_count"], p["table_missing"], p["no_row"]), (0, False, 0))

    def test_an_uncarded_listed_gate_with_its_link_is_not_missed(self):
        listed = self.aged(gate("approve-merge", "run-m", "Merge?", MERGE_CHOICES, links=[{"label": "PR", "url": "https://example.test/pr"}]), 6)
        self.assertEqual(self.primary(listed)["missed_count"], 0)

    def test_a_page_backed_gate_with_no_link_older_than_4h_is_missed_and_13h_is_flagged(self):
        bare = self.aged(gate("approve-plan", "run-bare", "Plan?", PLAN_CHOICES), 13)
        p = self.primary(bare)
        self.assertEqual([(m["key"], m["reason"], m["flag_12h"]) for m in p["missed"]], [("run-bare:approve-plan", "page-backed gate with no link", True)])
        self.assertEqual(p["max_age_h"], 13.0)

    def test_a_malformed_owner_question_is_counted_not_dropped(self):
        p = self.primary({"runId": "run-junk", "name": "approve-plan", "askedAt": ago(5)})
        self.assertEqual([(m["key"], m["reason"]) for m in p["missed"]], [(None, "malformed question (omitted from Main's list)")])

    def test_a_malformed_question_under_4h_is_not_missed(self):
        fresh_junk = {"runId": "run-junk-new", "name": "approve-plan", "askedAt": ago(1)}
        self.assertEqual(self.primary(fresh_junk)["missed_count"], 0)

    def test_a_page_backed_gate_whose_only_link_has_an_empty_url_is_missed(self):
        blank = self.aged(gate("approve-plan", "run-blank-url", "Plan?", PLAN_CHOICES, links=[{"label": "Plan", "url": ""}]), 5)
        self.assertEqual([(m["key"], m["reason"]) for m in self.primary(blank)["missed"]], [("run-blank-url:approve-plan", "page-backed gate with no link")])

    def test_a_card_mover_question_is_never_counted_even_when_old(self):
        self.assertEqual(self.primary(self.aged(card("k-old", "Pick one.", run_id="run-card-old"), 30))["missed_count"], 0)

    def test_a_gate_with_a_matching_card_counts_once_and_is_not_missed(self):
        # Step 2 keeps a card on its own line, so the gate is listed once and is not missed. The card never counts.
        listed = self.aged(gate("approve-merge", "run-m-card", "Merge?", MERGE_CHOICES, links=[{"label": "PR", "url": "https://example.test/pr-c"}]), 6)
        matching = card("k-m", "Merge it?", run_id="run-card-m", links=[{"label": "PR", "url": "https://example.test/pr-c"}])
        matching["askedAt"] = ago(6)
        self.assertEqual(self.primary(listed, matching)["missed_count"], 0)

    def test_a_card_is_never_counted_and_a_missing_table_exits_zero_and_says_so(self):
        card_q = card("k-1", "Pick one.", run_id="run-card")
        card_q["askedAt"] = ago(20)
        self.fixture_with(all_items=[card_q])
        r = self.run_open_items(args=["--measures"], env_extra={"GATE_MOVERS_PATH": str(self.tmp / "no-table.json")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Table missing: yes", r.stdout)
        self.assertEqual(self.log_rows()[-1]["outcome"], "measures")

    def test_every_ended_status_read_uses_a_value_t3_accepts(self):
        # Live, "failed" was rejected by T3, so every status read failed and every gate was flagged unknown. With no faults, no gate may be flagged.
        listed = self.aged(gate("approve-merge", "run-m", "Merge?", MERGE_CHOICES, links=[{"label": "PR", "url": "https://example.test/pr"}]), 1)
        self.assertEqual(self.primary(listed)["status_unknown"], 0)

    def test_a_failed_status_read_is_counted_and_flagged_unknown(self):
        listed = self.aged(gate("approve-merge", "run-m", "Merge?", MERGE_CHOICES, links=[{"label": "PR", "url": "https://example.test/pr"}]), 1)
        p = self.primary(listed, faults={"status:cancelled": {"exit": 2, "stderr": "boom\n"}})
        self.assertEqual(p["status_unknown"], 1)

    def workflows(self, rows):
        state = self.tmp / "state"
        (state / "agent-ops").mkdir(parents=True, exist_ok=True)
        (state / "agent-ops" / "workflows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return {"XDG_STATE_HOME": str(state)}

    def test_baseline_leaves_open_change_and_merge_gate_asks_open_and_closes_answered_and_cancelled(self):
        def row(utc_hours, **fields):
            return dict({"utc": ago(utc_hours), "workflow": "change", "stage": "ask-owner"}, **fields)
        # Rows in the order they were written (oldest first, as workflows.jsonl is appended).
        rows = [
            row(5, run="change-open", outcome="ask-notified", ask="approve-plan", mover="owner"),
            dict(row(5, run="https://example.test/pr/1", outcome="ask-notified", ask="approve-merge", mover="owner"), workflow="merge-gate"),
            row(5, run="change-o", outcome="ask-notified", ask="plan-blockers-o1", mover="owner"),
            row(5, run="change-cancelled", outcome="ask-notified", ask="approve-plan", mover="owner"),
            row(5, run="change-answered", outcome="ask-notified", ask="approve-plan", mover="owner"),
            row(4.5, run="change-answered", outcome="ask-answered", ask="approve-plan", choice="approve"),
            row(5, run="change-unanswered", outcome="ask-notified", ask="approve-plan", mover="owner"),
            row(1, run="change-unanswered", outcome="ask-timeout", ask="approve-plan"),
            row(5, run="change-ended", outcome="ask-notified", ask="repair-stop-gaps-r1", mover="agent"),
            row(4, run="change-ended", outcome="run-end-notified", runOutcome="completed"),
        ]
        env = self.workflows(rows)
        self.fixture_with(all_items=[], ended={"cancelled": [{"runId": "x1", "status": "cancelled", "title": "change change-cancelled", "startedAt": ago(6)}]})
        r = self.run_open_items(args=["--measures", "--baseline", "--days", "8", "--json"], env_extra=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        b = json.loads(r.stdout)["baseline"]
        self.assertEqual(b["answered"], 1)
        self.assertEqual(b["ended_without_answer"], 3, "change-cancelled (T3 says cancelled), change-unanswered (its ask-timeout row) and change-ended's agent ask (its run-end row) are kept apart")
        self.assertEqual(b["owner_open_over_4h"], 3, "change-open and the merge-gate PR ask stay open, not read as ended; so does change-o")
        self.assertEqual(b["omitted_by_old_list"], 1, "only plan-blockers-o1 is not an old-list name")

    def test_baseline_ends_a_run_at_its_queued_notice_and_not_when_the_watchdog_settles_it(self):
        # Run A ends and its notice is queued. Run B has the same name and asks. Then the relay's answer about A arrives.
        def row(utc_hours, **fields):
            return dict({"utc": ago(utc_hours), "workflow": "steward-x", "run": "steward-x", "stage": "ask-owner"}, **fields)
        env = self.workflows([
            row(6, outcome="ask-notified", ask="of-run-a", mover="owner"),
            row(5.5, outcome="relay-queued-timeout", runOutcome="completed", nonce="n1"),
            row(5, outcome="ask-notified", ask="of-run-b", mover="owner"),
            row(4.9, outcome="run-end-notified", runOutcome="completed", nonce="n1", loggedBy="watchdog"),
        ])
        self.fixture_with(all_items=[])
        r = self.run_open_items(args=["--measures", "--baseline", "--json"], env_extra=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        b = json.loads(r.stdout)["baseline"]
        self.assertEqual((b["ended_without_answer"], b["owner_open_over_4h"]), (1, 1), "A's question ended with A; B's stays open")

    def test_argument_combinations_that_do_not_make_sense_are_usage_errors(self):
        for args in (["--days", "3"], ["--baseline"], ["--match", "--json"], ["--measures", "--baseline", "--days", "0"]):
            r = self.run_open_items(args=args)
            self.assertEqual(r.returncode, 64, (args, r.stderr))
        self.assertEqual(self.log_rows()[-1]["outcome"], "usage-error")


class BrokenOnPurpose(unittest.TestCase):
    def test_each_broken_rule_of_a_queued_notice_fails_the_test_that_guards_it(self):
        """The broken copy is a file of its own. A's question must end at its queued notice, and B's must not end at the watchdog's row."""
        for rule, text, wrong in (
            ("a queued notice ends no run", '"notify-skipped", "relay-queued-timeout")', '"notify-skipped")'),
            ("a row of the watchdog ends a run", ' and row.get("loggedBy") != "watchdog"', ""),
        ):
            with self.subTest(rule), tempfile.TemporaryDirectory() as d:
                source = OPEN_ITEMS.read_text()
                self.assertEqual(source.count(text), 1, "the text of this rule moved: update this test")
                copy = Path(d) / "open-items"
                copy.write_text(source.replace(text, wrong))
                test = Measures("test_baseline_ends_a_run_at_its_queued_notice_and_not_when_the_watchdog_settles_it")
                test.script = copy
                self.addCleanup(test.doCleanups)  # debug() stops at the failure and leaves them
                with self.assertRaises(AssertionError) as failed:
                    test.debug()
                self.assertIn("A's question ended with A; B's stays open", str(failed.exception))


class Fold(OpenItems):
    """Step 3: a card about an owner gate folds onto the gate (folded_cards in --json, and the duplicate measure)."""

    def test_a_refused_card_is_an_also_row_in_json_and_an_identical_one_is_dropped(self):
        plan = gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES, recommendation="Approve: the intent matches.")
        self.fixture_with(all_items=[plan])
        other = self.run_open_items(args=["--json"], env_extra=self.workflows([self.refused_row("Revise the second step.")]))
        self.assertEqual((other.returncode, other.stderr), (0, ""), other.stderr)
        entries = {e["key"]: e for e in json.loads(other.stdout)}
        self.assertEqual(entries["run-p:approve-plan"]["also_recommended"], [{"text": "Revise the second step.", "by": "t1"}])
        same = self.run_open_items(args=["--json"], env_extra=self.workflows([self.refused_row("Approve: the intent matches.")]))
        entries = {e["key"]: e for e in json.loads(same.stdout)}
        self.assertEqual(entries["run-p:approve-plan"]["also_recommended"], [], "identical text is one entry, so no also row")

    def test_separate_question_keeps_its_answer_target(self):
        c = card("k", "Old?", run_id="run-c")
        c["request"]["data"].update(urgent=True, readerText="**Plan?**", item="run-p:approve-plan")
        c["request"]["title"] = "**Plan?**"
        self.fixture_with(all_items=[c, gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES)])
        rows = {r["runId"]: r for r in json.loads(self.run_open_items(args=["--json"]).stdout)}
        self.assertEqual(set(rows), {"run-c", "run-p"})
        self.assertTrue(rows["run-c"]["urgent"])
        self.assertEqual(rows["run-c"]["readerText"], "**Plan?**")
        self.assertEqual(rows["run-p"]["folded_cards"], [])
        self.assertEqual(rows["run-p"]["choices"], PLAN_CHOICES)

    def test_imported_decision_sharing_a_plan_link_stays_separate(self):
        links = [{"label": "Plan", "url": "https://example.test/plan"}]
        c = card("k", "Earlier?", run_id="run-c", links=links)
        self.fixture_with(all_items=[c, gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES, links=links)])
        state = self.tmp / "agent-ops"
        state.mkdir()
        body = "**Release?**\n- **Advice:** Wait\n[Full record](https://example.test)"
        (state / "card-paragraphs.json").write_text(json.dumps({"run-c": body}))
        result = self.run_open_items(args=["--json"], env_extra={"XDG_STATE_HOME": str(self.tmp)})
        self.assertEqual({r["runId"] for r in json.loads(result.stdout)}, {"run-c", "run-p"})

    def test_an_old_card_with_a_free_text_item_folds_by_its_link(self):
        url = "https://example.test/plan"
        c = card("k-old", "A decision?", run_id="run-c", links=[{"label": "Plan", "url": url}])
        c["request"]["data"]["item"] = "a free-text item that names no gate"
        plan = gate("approve-plan", "run-p", "Plan?", PLAN_CHOICES, links=[{"label": "Plan", "url": url}])
        self.fixture_with(all_items=[c, plan])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        entries = {e["key"]: e for e in json.loads(r.stdout)}
        self.assertEqual(entries["run-p:approve-plan"]["folded_cards"], [{"runId": "run-c", "rule": "link", "question": "k-old: A decision?", "card_key": "k-old", "item": "a free-text item that names no gate"}])
        self.assertEqual([e for e in json.loads(r.stdout) if e.get("runId") == "run-c"], [], "the folded card has no entry of its own")

    def test_missing_field_carries_through_json_for_standalone_and_folded_cards(self):
        page = [{"label": "Plan", "url": "https://shartifacts.example.test/view/p-1"}]
        c_plain = card("k-clean", "Ship it?", recommendation="Yes: ready.", run_id="run-clean")
        c_standalone = card("k-miss", "Approve design?", recommendation="Yes: small.", run_id="run-miss", missing="Drops the off switch.")
        c_folded = card("k-fold", "Approve plan?", recommendation="Yes: ready.", links=page, run_id="run-fold", missing="Drops the cost log.")
        g = gate("approve-plan", "run-g", "Approve plan?", PLAN_CHOICES, recommendation="Yes: ready.", links=page)
        self.fixture_with([c_plain, c_standalone, c_folded, g])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        entries = {e["key"]: e for e in json.loads(r.stdout)}
        self.assertNotIn("missing", entries["run-clean:decision"])
        self.assertEqual(entries["run-miss:decision"]["missing"], "Drops the off switch.")
        self.assertEqual(entries["run-g:approve-plan"]["folded_cards"][0]["missing"], "Drops the cost log.")

    def test_card_key_and_structured_intent_carry_through_json(self):
        intent_obj = {"repo": "example/repo", "lines": ["1. Clean up titles."], "exclusions": ["No new checks."]}
        c = card("land-intent-" + "a" * 64, "1. Clean up titles.", recommendation="Yes: cleaner.", run_id="run-int")
        c["request"]["title"] = "1. Clean up titles. Recommendation: Yes: cleaner."
        c["request"]["data"]["intent"] = intent_obj
        self.fixture_with([c])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        entry = json.loads(r.stdout)[0]
        self.assertEqual(entry["card_key"], "land-intent-" + "a" * 64)
        self.assertEqual(entry["intent"], intent_obj)

    def test_folded_card_keeps_card_key_for_unprefixed_colon_label(self):
        c = card("rollback-20261225-1", "dotfiles: roll back now?", recommendation="Yes: broken.", run_id="run-rb")
        c["request"]["title"] = "dotfiles: roll back now? Recommendation: Yes: broken."
        c["request"]["data"]["item"] = "run-g:approve-plan"
        g = gate("approve-plan", "run-g", "approve-plan: #42", PLAN_CHOICES)
        self.fixture_with([c, g])
        r = self.run_open_items(args=["--json"])
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        entries = {e["key"]: e for e in json.loads(r.stdout)}
        self.assertEqual(entries["run-g:approve-plan"]["folded_cards"], [{
            "runId": "run-rb",
            "rule": "item",
            "question": "dotfiles: roll back now? Recommendation: Yes: broken.",
            "card_key": "rollback-20261225-1",
            "item": "run-g:approve-plan",
        }])

    def refused_row(self, text, by="t1"):
        """A gate-park row a refused card wrote for the gate run-p:approve-plan (decision-open's gate-recommended row)."""
        return {"utc": ago(1), "workflow": "gate-park", "run": "run-p", "stage": "gate-park", "outcome": "gate-recommended",
                "gate": "run-p:approve-plan", "text": text, "by": by, "source": "decision-refused"}

    def workflows(self, rows):
        state = self.tmp / "state"
        (state / "agent-ops").mkdir(parents=True, exist_ok=True)
        (state / "agent-ops" / "workflows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return {"XDG_STATE_HOME": str(state)}


def load_open_items():
    """The open-items module, loaded from its source file, for the pure fold and duplicate rules."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("open_items_under_test", str(OPEN_ITEMS))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FoldRules(unittest.TestCase):
    def setUp(self):
        self.oi = load_open_items()
        gate_item = {"key": "run-p:approve-plan", "kind": "gate", "mover": "owner", "item": "run-p:approve-plan", "links": [], "runId": "run-p", "askedAt": "2026-12-09T18:00:00.000Z"}
        self.gate_item = gate_item

    def card_item(self, run_id="run-c", asked="2026-12-09T19:00:00.000Z", item="run-p:approve-plan", links=()):
        return {"key": "%s:decision" % run_id, "kind": "card", "mover": "card", "item": item, "links": list(links), "runId": run_id, "askedAt": asked}

    def test_a_matching_card_folds_and_an_overridden_one_does_not(self):
        entries = [self.gate_item, self.card_item()]
        self.assertEqual(self.oi.fold(entries, set(), None), {"run-c": ("run-p:approve-plan", "item")})
        self.assertEqual(self.oi.fold(entries, {"run-c"}, None), {})
        self.assertEqual(self.oi.duplicate_lines(entries, set(), None), 0, "a folded card is one line")
        self.assertEqual(self.oi.duplicate_lines(entries, {"run-c"}, None), 0, "an overridden card is never a duplicate")

    def test_a_card_that_names_only_its_run_is_not_folded(self):
        entries = [self.gate_item, self.card_item(item="run-p")]
        self.assertEqual(self.oi.fold(entries, set(), None), {})

    def test_a_cutoff_leaves_an_older_or_undated_card_on_its_own_line_and_counts_it(self):
        cutoff = "2026-12-10T00:00:00Z"
        old = [self.gate_item, self.card_item(asked="2026-12-09T19:00:00.000Z")]
        self.assertEqual(self.oi.fold(old, set(), cutoff), {}, "asked before the cutoff: not folded")
        self.assertEqual(self.oi.duplicate_lines(old, set(), cutoff), 1, "cutoff-skipped cards count as duplicates until they close")
        undated = [self.gate_item, self.card_item(asked=None)]
        self.assertEqual(self.oi.fold(undated, set(), cutoff), {}, "no askedAt with a cutoff: not folded")
        new = [self.gate_item, self.card_item(asked="2026-12-11T09:00:00.000Z")]
        self.assertEqual(self.oi.fold(new, set(), cutoff), {"run-c": ("run-p:approve-plan", "item")})
        self.assertEqual(self.oi.duplicate_lines(new, set(), cutoff), 0)

    def test_two_cards_fold_onto_one_gate(self):
        entries = [self.gate_item, self.card_item("run-c1"), self.card_item("run-c2")]
        folded = self.oi.fold(entries, set(), None)
        self.assertEqual(sorted(folded), ["run-c1", "run-c2"])
        self.assertEqual(self.oi.duplicate_lines(entries, set(), None), 0)


if __name__ == "__main__":
    unittest.main()
