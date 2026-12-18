#!/usr/bin/env python3
"""Stage 1b pure and offline real-CLI loopback tests for batched agent-check, delegated-task skips, one-time usage, and atomic rollback."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/agent-check"))
sys.path.insert(0, str(REPO / "tests/support"))
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

import inproc  # noqa: E402
import test_golden_edits as golden  # noqa: E402
from agent_check.adapters.openrouter import ResponseValidationError  # noqa: E402
from agent_check.adapters.storage import load_routing_config  # noqa: E402
from agent_check.domain.models import (  # noqa: E402
    DEFAULT_MODEL,
    STOP_RULES,
    ManyVerdict,
)
from agent_check.domain.routing import (  # noqa: E402
    SERIAL_ROLLBACK_ROLES,
    default_routing_config,
    parse_routing_config,
    routing_config_to_dict,
    with_serial_rollback_limits,
)
from agent_check.usecases.churn import _decide as decide_churn  # noqa: E402
from agent_check.usecases.engine import (  # noqa: E402
    BatchUsage,
    _should_skip_workflow,
    _validated_many_scores,
    group_stop_slots,
)
from agent_check.usecases.quiet import _decide_quiet  # noqa: E402
from agent_check.usecases.triage import _decide_triage  # noqa: E402

CLI = REPO / "dot_local/bin/executable_agent-check"
SEED_ROUTING = REPO / "dot_config/private_agent-harness/create_system1-routing.json"


class Stage1bPureTests(unittest.TestCase):
    """Zero-mock, zero-I/O pure unit tests for Stage 1b domain and orchestration logic."""

    def test_with_serial_rollback_limits_changes_only_four_role_limits_and_preserves_edits(self):
        raw = routing_config_to_dict(default_routing_config())
        raw["roles"]["stop"]["model"] = "liquid/d1.3-20261210"
        raw["roles"]["stop"]["max_latency_ms"] = 9100
        raw["roles"]["stop"]["t_high"] = 0.72
        raw["roles"]["stop"]["questions"]["unlinked-report"]["criteria"]["true"] = "Custom true"
        raw["roles"]["intent"]["batch_limit"] = 12
        raw["roles"]["claim-check"]["batch_limit"] = 2

        edited = parse_routing_config(raw)
        rolled = with_serial_rollback_limits(edited)
        rolled_dict = routing_config_to_dict(rolled)
        self.assertEqual(parse_routing_config(rolled_dict), rolled)

        for role_name in SERIAL_ROLLBACK_ROLES:
            self.assertEqual(rolled.role(role_name).batch_limit, 1)
        self.assertEqual(rolled.role("intent").batch_limit, 12)
        self.assertEqual(rolled.role("claim-check").batch_limit, 2)
        self.assertEqual(rolled.role("stop").model, "liquid/d1.3-20261210")
        self.assertEqual(rolled.role("stop").max_latency_ms, 9100)
        self.assertEqual(rolled.role("stop").t_high, 0.72)
        self.assertEqual(rolled.role("stop").question("unlinked-report").criteria.true, "Custom true")

    def test_should_skip_workflow_matches_only_workflow_and_delegated_task_prefixes(self):
        unlinked = STOP_RULES["unlinked-report"]
        self.assertTrue(_should_skip_workflow(unlinked, "workflow:abc123"))
        self.assertTrue(_should_skip_workflow(unlinked, "thread:delegated-task:worker-1"))
        for ordinary in (None, "", "thread-main", "delegated-task:1", "xthread:delegated-task:1"):
            self.assertFalse(_should_skip_workflow(unlinked, ordinary), ordinary)
        for other_name in ("unverified-assertion", "quantitative-show-work", "unvouched-artifact"):
            spec = STOP_RULES[other_name]
            self.assertFalse(_should_skip_workflow(spec, "workflow:abc123"), other_name)
            self.assertFalse(_should_skip_workflow(spec, "thread:delegated-task:worker-1"), other_name)

    def test_group_stop_slots_honors_batch_limit_and_duplicates(self):
        self.assertEqual(group_stop_slots(["a", "b", "c", "d"], [0, 1, 2, 3], 4), [[0, 1, 2, 3]])
        self.assertEqual(group_stop_slots(["a", "b", "c", "d"], [0, 2, 3], 2), [[0, 2], [3]])
        self.assertEqual(group_stop_slots(["a", "a", "b", "c", "c"], [0, 1, 2, 3, 4], 2), [[0, 1, 2], [3, 4]])
        self.assertEqual(group_stop_slots(["a", "a", "b"], [0, 1, 2], 1), [[0], [1], [2]])

    def test_pure_decision_tables_for_churn_quiet_and_triage(self):
        self.assertEqual(decide_churn(True, True, True)[0], "churn")
        self.assertEqual(decide_churn(True, False, True)[0], "progress")
        self.assertEqual(decide_churn(True, False, False)[0], "churn")
        self.assertEqual(decide_churn(False, False, True)[0], "progress")
        self.assertEqual(decide_churn(False, False, False)[0], "uncertain")

        self.assertEqual(_decide_quiet(True, True, True), "done")
        self.assertEqual(_decide_quiet(False, False, True), "unclear")
        self.assertEqual(_decide_quiet(False, True, True), "handoff")
        self.assertEqual(_decide_quiet(False, True, False), "waiting")

        self.assertEqual(_decide_triage(False, False, True, True), ("info", "ack"))
        self.assertEqual(_decide_triage(False, True, True, True), ("warn", "upgrade-model"))
        self.assertEqual(_decide_triage(False, True, False, True), ("warn", "investigate"))
        self.assertEqual(_decide_triage(True, False, True, True), ("critical", "upgrade-model"))
        self.assertEqual(_decide_triage(True, False, False, True), ("critical", "disable-all"))
        self.assertEqual(_decide_triage(True, False, False, False), ("critical", "investigate"))

    def test_omitted_identity_clears_the_previous_groups_model(self):
        usage = BatchUsage(returned_model=DEFAULT_MODEL)
        error = ResponseValidationError("identity omitted", returned_model_omitted=True)
        usage.absorb(error, classifier=None)
        self.assertEqual(usage.identity_kwargs(), {"returned_model": None, "returned_model_omitted": True})

    def test_validated_many_scores_discards_invalid_or_incomplete_verdicts(self):
        ok = ManyVerdict((0.2, 0.8), DEFAULT_MODEL, answers=(("b", 0.8), ("a", 0.2)), returned_model=DEFAULT_MODEL)
        self.assertEqual(_validated_many_scores(ok, ["a", "b"], DEFAULT_MODEL), {"a": 0.2, "b": 0.8})

        bad_cases = [
            None,
            ManyVerdict((0.2, 0.8), DEFAULT_MODEL, answers=(("a", 0.2), ("b", 0.8)), returned_model="liquid/d1.3-20261210"),
            ManyVerdict((0.2,), DEFAULT_MODEL, answers=(("a", 0.2),)),
            ManyVerdict((0.2, 0.8, 0.1), DEFAULT_MODEL, answers=(("a", 0.2), ("b", 0.8), ("c", 0.1))),
            ManyVerdict((0.2, 0.8), DEFAULT_MODEL, answers=(("a", 0.2), ("a", 0.8))),
            ManyVerdict((0.2, True), DEFAULT_MODEL, answers=(("a", 0.2), ("b", True))),  # type: ignore[arg-type]
            ManyVerdict((0.2, float("nan")), DEFAULT_MODEL, answers=(("a", 0.2), ("b", float("nan")))),
            ManyVerdict((0.2, 1.01), DEFAULT_MODEL, answers=(("a", 0.2), ("b", 1.01))),
            ManyVerdict((-0.01, 0.8), DEFAULT_MODEL, answers=(("a", -0.01), ("b", 0.8))),
        ]
        for bad in bad_cases:
            with self.assertRaises(ValueError):
                _validated_many_scores(bad, ["a", "b"], DEFAULT_MODEL)


class _Stage1bStubHandler(BaseHTTPRequestHandler):
    requests_seen = []
    mode = "ok"
    fail_on_nth = None
    score_map = {}
    reverse_answers = False
    override_model = None
    override_answers = None
    raw_body = None

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).requests_seen.append(body)
        nth = len(type(self).requests_seen)
        mode = type(self).mode

        if mode == "timeout" and (type(self).fail_on_nth is None or nth == type(self).fail_on_nth):
            # Withhold the response until the client times out and closes the connection.
            self.connection.settimeout(5)
            self.rfile.read(1)
            return

        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "https://evil.example/api/v1/systemone")
            self.end_headers()
            return
        if mode == "http503" or (mode == "http503_once" and nth == 1):
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"unavailable")
            return
        if mode == "http500" or (
            mode == "http500_from_nth" and type(self).fail_on_nth is not None and nth >= type(self).fail_on_nth
        ):
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"internal error")
            return
        if mode == "raw_body":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(type(self).raw_body)
            return

        questions = body.get("questions", {})
        keys = list(questions.keys())
        if type(self).reverse_answers:
            keys = list(reversed(keys))

        if type(self).override_answers is not None:
            answers = type(self).override_answers
        else:
            answers = {
                k: {"type": "noul", "noul": type(self).score_map.get(k, 0.05)}
                for k in keys
            }

        payload = {
            "answers": answers,
            "usage": {"input_tokens": 120, "output_tokens": 5, "cost": 0.00012},
        }
        resp_model = body.get("model") if type(self).override_model is None else type(self).override_model
        if resp_model != "__OMIT__":
            payload["model"] = resp_model
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))
        except OSError:
            pass


class Stage1bCliLoopbackTests(unittest.TestCase):
    """Real CLI tests against a scripted local loopback System One endpoint."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Stage1bStubHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self._reset_stub()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.routing_file = self.root / "system1-routing.json"
        shutil.copy(SEED_ROUTING, self.routing_file)
        self.env = {
            **os.environ,
            "AGENT_OPS_STATE_DIR": str(self.root / "state"),
            "AGENT_OPS_LOG": str(self.root / "state/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.root / "state/guard.jsonl"),
            "AGENT_CHECK_ROUTING_FILE": str(self.routing_file),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{self.port}/api/v1/systemone",
            "OPENROUTER_API_KEY": "sk-or-v1-test-stage1b-0001",
            "T3CODE_THREAD_ID": "thread-normal-1b",
        }

    def _reset_stub(
        self,
        *,
        mode: str = "ok",
        fail_on_nth: int | None = None,
        score_map: dict[str, float] | None = None,
        reverse_answers: bool = False,
        override_model: str | None = None,
        override_answers: dict[str, object] | None = None,
        raw_body: bytes | None = None,
    ) -> None:
        _Stage1bStubHandler.requests_seen = []
        _Stage1bStubHandler.mode = mode
        _Stage1bStubHandler.fail_on_nth = fail_on_nth
        _Stage1bStubHandler.score_map = dict(score_map or {})
        _Stage1bStubHandler.reverse_answers = reverse_answers
        _Stage1bStubHandler.override_model = override_model
        _Stage1bStubHandler.override_answers = override_answers
        _Stage1bStubHandler.raw_body = raw_body

    def _run(self, *args, env=None, stdin_text=None):
        return inproc.run(CLI, *args, env=env or self.env, input=stdin_text, timeout=15, isolated=False)

    def _logs(self, action=None):
        p = self.root / "state/agent-check.jsonl"
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()] if p.exists() else []
        return [r for r in rows if action is None or r.get("action") == action]

    def _write_limits(self, **limits):
        cfg = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        for role_name, lim in limits.items():
            cfg["roles"][role_name]["batch_limit"] = lim
        self.routing_file.write_text(json.dumps(cfg), encoding="utf-8")

    def _churn_payload(self):
        return json.dumps({
            "kind": "review",
            "rounds": [
                {"round": 1, "findings": ["issue A"], "diff": "+a", "diffStat": "a.py | 1 +"},
                {"round": 2, "findings": ["issue B"], "diff": "+b", "diffStat": "b.py | 1 +"},
            ],
        })

    def _quiet_threads(self, count=2):
        return json.dumps({
            "threads": [
                {
                    "threadId": f"thread-q-{i}",
                    "messageId": f"msg-{i}",
                    "step": i,
                    "title": f"Quiet thread {i}",
                    "seat": "seat-lead",
                    "quietMinutes": 70,
                    "lastRun": "completed",
                    "openPrs": [],
                    "pendingAsk": False,
                    "scheduledTask": False,
                    "lastMessageFrom": "agent",
                    "agentText": f"UNIQUE_AGENT_TEXT_{i}",
                    "inboundFrom": "none",
                    "inboundText": "",
                }
                for i in range(1, count + 1)
            ]
        })

    def _triage_payload(self):
        return json.dumps({
            "agentCheckErrors": 2,
            "workflowFailures": 1,
            "crashedRuns": 0,
            "traceErrors": 0,
            "details": ["watchdog detail"],
        })

    def test_defaults_capture_4_3_3_4_questions_in_one_request_each_without_mixing_texts(self):
        seed = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))

        msg = self.root / "msg.txt"
        msg.write_text("STOP_REPLY_MARKER")
        r_stop = self._run("stop", "--message-file", str(msg))
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        stop_req = _Stage1bStubHandler.requests_seen[0]
        self.assertEqual(list(stop_req["questions"]), ["unverified-assertion", "quantitative-show-work", "unlinked-report", "unvouched-artifact"])
        for qid, qbody in stop_req["questions"].items():
            self.assertEqual(qbody["criteria"], seed["roles"]["stop"]["questions"][qid]["criteria"])
        stop_rows = self._logs("stop")
        self.assertEqual(len(stop_rows), 4)
        self.assertEqual(len({r["invocation_id"] for r in stop_rows}), 1)
        self.assertEqual([r["attempts"] for r in stop_rows], [1, 0, 0, 0])
        self.assertEqual([r["input_tokens"] for r in stop_rows], [120, 0, 0, 0])

        _Stage1bStubHandler.requests_seen = []
        r_churn = self._run("churn", stdin_text=self._churn_payload())
        self.assertEqual(r_churn.returncode, 0, r_churn.stderr)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertEqual(list(_Stage1bStubHandler.requests_seen[0]["questions"]), ["repeat", "oscillate", "fewer"])
        churn_row = self._logs("churn")[-1]
        self.assertEqual((churn_row["attempts"], churn_row["input_tokens"]), (1, 120))

        _Stage1bStubHandler.requests_seen = []
        r_quiet = self._run("quiet", stdin_text=self._quiet_threads(2))
        self.assertEqual(r_quiet.returncode, 0, r_quiet.stderr)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 2)
        for idx, req in enumerate(_Stage1bStubHandler.requests_seen, 1):
            self.assertEqual(list(req["questions"]), ["done", "wait", "handoff"])
            self.assertIn(f"UNIQUE_AGENT_TEXT_{idx}", req["state"]["text"])
            other = 2 if idx == 1 else 1
            self.assertNotIn(f"UNIQUE_AGENT_TEXT_{other}", req["state"]["text"])
        quiet_rows = self._logs("quiet")
        self.assertEqual(len({r["invocation_id"] for r in quiet_rows}), 1)
        self.assertEqual([r["attempts"] for r in quiet_rows], [1, 1])

        _Stage1bStubHandler.requests_seen = []
        r_triage = self._run("triage", stdin_text=self._triage_payload())
        self.assertEqual(r_triage.returncode, 0, r_triage.stderr)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertEqual(list(_Stage1bStubHandler.requests_seen[0]["questions"]), ["critical", "real", "model", "checks"])
        triage_row = self._logs("triage")[-1]
        self.assertEqual((triage_row["attempts"], triage_row["input_tokens"]), (1, 120))

    def test_zero_send_paths_never_call_endpoint(self):
        msg = self.root / "m.txt"
        msg.write_text("Needs check.")

        # All stop rules off -> 0 requests
        self.assertEqual(self._run("mode", "all", "off").returncode, 0)
        _Stage1bStubHandler.requests_seen = []
        self.assertEqual(self._run("stop", "--message-file", str(msg)).returncode, 0)
        self.assertEqual(_Stage1bStubHandler.requests_seen, [])
        rows = self._logs("stop")
        self.assertEqual([r["outcome"] for r in rows], ["skipped-off"] * 4)
        self.assertEqual([r["attempts"] for r in rows], [0, 0, 0, 0])
        self.assertEqual([r["duration_ms"] for r in rows], [0, 0, 0, 0])
        self.assertEqual(len({r["invocation_id"] for r in rows}), 1)

        # Single unlinked-report on delegated or workflow session -> 0 requests
        self.assertEqual(self._run("mode", "all", "default").returncode, 0)
        for sess in ("workflow:w1", "thread:delegated-task:d1"):
            _Stage1bStubHandler.requests_seen = []
            r = self._run("stop", "--message-file", str(msg), "--rule", "unlinked-report", env={**self.env, "T3CODE_THREAD_ID": sess})
            self.assertEqual(r.returncode, 0)
            self.assertEqual(_Stage1bStubHandler.requests_seen, [])
            self.assertEqual(self._logs("stop")[-1]["outcome"], "skipped-workflow")

        # Churn off / hash / no-op and Quiet empty -> 0 requests
        self.assertEqual(self._run("mode", "churn-judge", "off").returncode, 0)
        self.assertEqual(self._run("churn", stdin_text=self._churn_payload()).returncode, 0)
        self.assertEqual(self._run("mode", "churn-judge", "default").returncode, 0)
        self.assertEqual(self._run("churn", stdin_text=json.dumps({
            "kind": "review",
            "rounds": [{"round": 1, "findings": ["same"], "diff": "+x", "diffStat": "1"}, {"round": 2, "findings": ["same"], "diff": "+y", "diffStat": "1"}],
        })).returncode, 0)
        self.assertEqual(self._run("quiet", stdin_text=json.dumps({"threads": []})).returncode, 0)
        self.assertEqual(_Stage1bStubHandler.requests_seen, [])

    def test_delegated_session_matching_precedence_mixed_skips_and_rule_order(self):
        # Delegated session skips only unlinked-report; other 3 rules run in 1 request.
        _Stage1bStubHandler.score_map = {
            "unverified-assertion": 0.91,
            "quantitative-show-work": 0.1,
            "unlinked-report": 0.95,
            "unvouched-artifact": 0.1,
        }
        payload = json.dumps({"session_id": "ordinary-stdin", "last_assistant_message": "Delegated reply"})
        r_del = self._run("stop", env={**self.env, "T3CODE_THREAD_ID": "thread:delegated-task:abc"}, stdin_text=payload)
        self.assertEqual(r_del.returncode, 2)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertEqual(
            list(_Stage1bStubHandler.requests_seen[0]["questions"]),
            ["unverified-assertion", "quantitative-show-work", "unvouched-artifact"],
        )
        del_rows = [r for r in self._logs("stop") if r["session"] == "thread:delegated-task:abc"]
        self.assertEqual([r["rule"] for r in del_rows], ["unverified-assertion", "quantitative-show-work", "unlinked-report", "unvouched-artifact"])
        self.assertEqual([r["outcome"] for r in del_rows], ["refused", "pass", "skipped-workflow", "pass"])
        self.assertEqual([r["attempts"] for r in del_rows], [1, 0, 0, 0])
        self.assertEqual([r["input_tokens"] for r in del_rows], [120, 0, 0, 0])

        # Mixed off + skipped-workflow keeps exact rule order in log rows.
        self.assertEqual(self._run("mode", "quantitative-show-work", "off").returncode, 0)
        _Stage1bStubHandler.requests_seen = []
        r_mix = self._run("stop", env={**self.env, "T3CODE_THREAD_ID": "thread:delegated-task:mix"}, stdin_text=json.dumps({"last_assistant_message": "Mix"}))
        self.assertEqual(r_mix.returncode, 2)
        mix_rows = [r for r in self._logs("stop") if r["session"] == "thread:delegated-task:mix"]
        self.assertEqual([r["outcome"] for r in mix_rows], ["refused", "skipped-off", "skipped-workflow", "pass"])
        self.assertEqual([r["attempts"] for r in mix_rows], [1, 0, 0, 0])
        self.assertEqual(self._run("mode", "quantitative-show-work", "default").returncode, 0)

        # Outage in Group 1 with batch_limit=2 must not emit skipped or active slots after the failing slot.
        self._write_limits(stop=2)
        _Stage1bStubHandler.requests_seen = []
        _Stage1bStubHandler.mode = "http500"
        r_abort = self._run(
            "stop",
            "--rule", "unverified-assertion",
            "--rule", "unlinked-report",
            env={**self.env, "T3CODE_THREAD_ID": "thread:delegated-task:abort"},
            stdin_text=json.dumps({"last_assistant_message": "Aborted"}),
        )
        self.assertEqual(r_abort.returncode, 0)
        abort_rows = [r for r in self._logs("stop") if r["session"] == "thread:delegated-task:abort"]
        self.assertEqual([(r["rule"], r["outcome"]) for r in abort_rows], [("unverified-assertion", "error-let-through")])

        # Trailing skipped slot after active group preserves exact rule order and emits zero-usage skip row.
        self._write_limits(stop=4)
        _Stage1bStubHandler.mode = "ok"
        _Stage1bStubHandler.requests_seen = []
        r_trail = self._run(
            "stop",
            "--rule", "unverified-assertion",
            "--rule", "unlinked-report",
            env={**self.env, "T3CODE_THREAD_ID": "thread:delegated-task:trail"},
            stdin_text=json.dumps({"last_assistant_message": "Trailing skip"}),
        )
        self.assertEqual(r_trail.returncode, 2)
        trail_rows = [r for r in self._logs("stop") if r["session"] == "thread:delegated-task:trail"]
        self.assertEqual([(r["rule"], r["outcome"], r["attempts"]) for r in trail_rows], [
            ("unverified-assertion", "refused", 1),
            ("unlinked-report", "skipped-workflow", 0),
        ])

        # Reply body mentioning prefixes does NOT skip in an ordinary session; CODEX_THREAD_ID overrides stdin session_id.
        _Stage1bStubHandler.requests_seen = []
        env_codex = {k: v for k, v in self.env.items() if k != "T3CODE_THREAD_ID"}
        env_codex["CODEX_THREAD_ID"] = "thread-ordinary-codex"
        body_with_prefix = "Text mentioning thread:delegated-task:fake and workflow:fake"
        r_ord = self._run("stop", env=env_codex, stdin_text=json.dumps({"session_id": "thread:delegated-task:from-stdin", "last_assistant_message": body_with_prefix}))
        self.assertEqual(r_ord.returncode, 2)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertIn("unlinked-report", _Stage1bStubHandler.requests_seen[0]["questions"])
        ord_rows = [r for r in self._logs("stop") if r["session"] == "thread-ordinary-codex"]
        self.assertEqual(ord_rows[2]["outcome"], "refused")

    def test_duplicate_rule_selections_and_reordered_answer_ids(self):
        msg = self.root / "dup.txt"
        msg.write_text("Claim without source.")
        _Stage1bStubHandler.score_map = {"unverified-assertion": 0.91}
        r = self._run("stop", "--message-file", str(msg), "--rule", "unverified-assertion", "--rule", "unverified-assertion", "--turn-key", "dup-tk")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertEqual(list(_Stage1bStubHandler.requests_seen[0]["questions"]), ["unverified-assertion"])
        rows = self._logs("stop")
        self.assertEqual([x["outcome"] for x in rows], ["refused", "let-through"])
        self.assertEqual(len({x["invocation_id"] for x in rows}), 1)
        self.assertEqual([x["attempts"] for x in rows], [1, 0])
        self.assertEqual([x["input_tokens"] for x in rows], [120, 0])

        # Reordered answer IDs match strictly by ID and match serial decisions.
        _Stage1bStubHandler.reverse_answers = True
        _Stage1bStubHandler.score_map = {
            "unverified-assertion": 0.12,
            "quantitative-show-work": 0.88,
            "unlinked-report": 0.15,
            "unvouched-artifact": 0.05,
        }
        r_batch = self._run("stop", "--message-file", str(msg), "--turn-key", "reord-b")
        self.assertEqual(r_batch.returncode, 2)
        batch_rows = [x for x in self._logs("stop")[-4:]]
        self.assertEqual([(x["rule"], x["outcome"], x["confidence"]) for x in batch_rows], [
            ("unverified-assertion", "pass", 0.12),
            ("quantitative-show-work", "refused", 0.88),
            ("unlinked-report", "pass", 0.15),
            ("unvouched-artifact", "pass", 0.05),
        ])

        self._write_limits(stop=1)
        r_ser = self._run("stop", "--message-file", str(msg), "--turn-key", "reord-s")
        self.assertEqual(r_ser.returncode, 2)
        ser_rows = [x for x in self._logs("stop")[-4:]]
        self.assertEqual([(x["rule"], x["outcome"], x["confidence"]) for x in ser_rows], [
            (x["rule"], x["outcome"], x["confidence"]) for x in batch_rows
        ])

    def test_invalid_extra_score_and_malformed_replies_discard_whole_batch_never_split(self):
        msg = self.root / "bad-stop.txt"
        msg.write_text("Claim")

        # 1) Wrong model identity on multi-question Stop batch (missing, mismatched, unsafe with returned_model_omitted).
        high_scores = {
            "unverified-assertion": 0.95,
            "quantitative-show-work": 0.1,
            "unlinked-report": 0.1,
            "unvouched-artifact": 0.1,
        }
        self._reset_stub(mode="ok", score_map=high_scores, override_model="__OMIT__")
        r_missing_model = self._run("stop", "--message-file", str(msg), "--turn-key", "bad-missing-model")
        self.assertEqual(r_missing_model.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        row_missing_model = self._logs("stop")[-1]
        self.assertEqual(row_missing_model["outcome"], "error-let-through")
        self.assertEqual((row_missing_model["attempts"], row_missing_model["retries"]), (1, 0))
        self.assertNotIn("returned_model", row_missing_model)
        self.assertNotIn("returned_model_omitted", row_missing_model)

        self._reset_stub(mode="ok", score_map=high_scores, override_model="liquid/d1.3-20261210")
        r_mismatch_model = self._run("stop", "--message-file", str(msg), "--turn-key", "bad-mismatch-model")
        self.assertEqual(r_mismatch_model.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        row_mismatch = self._logs("stop")[-1]
        self.assertEqual(row_mismatch["outcome"], "error-let-through")
        self.assertEqual(row_mismatch["returned_model"], "liquid/d1.3-20261210")
        self.assertNotIn("returned_model_omitted", row_mismatch)
        self.assertEqual(row_mismatch["input_tokens"], 120)

        self._reset_stub(mode="ok", score_map=high_scores, override_model="https://evil.example/acct-1234567890")
        r_unsafe_model = self._run("stop", "--message-file", str(msg), "--turn-key", "bad-unsafe-model")
        self.assertEqual(r_unsafe_model.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        row_unsafe = self._logs("stop")[-1]
        self.assertEqual(row_unsafe["outcome"], "error-let-through")
        self.assertNotIn("returned_model", row_unsafe)
        self.assertIs(row_unsafe.get("returned_model_omitted"), True)
        self.assertNotIn("evil.example", json.dumps(row_unsafe))
        self.assertNotIn("acct-1234567890", json.dumps(row_unsafe))

        # 2) Redirect rejected without following or retrying on multi-question Stop batch.
        self._reset_stub(mode="redirect")
        r_redir = self._run("stop", "--message-file", str(msg), "--turn-key", "bad-redirect")
        self.assertEqual(r_redir.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        row_redir = self._logs("stop")[-1]
        self.assertEqual(row_redir["outcome"], "error-let-through")
        self.assertIn("redirect rejected", row_redir["error"])
        self.assertNotIn("evil.example", json.dumps(row_redir))
        self.assertEqual((row_redir["attempts"], row_redir["retries"]), (1, 0))

        # 3) Missing and extra answer keys via override_answers discard the whole batch (even with 0.95 on slot 0).
        self._reset_stub(
            mode="ok",
            override_answers={
                "unverified-assertion": {"type": "noul", "noul": 0.95},
                "quantitative-show-work": {"type": "noul", "noul": 0.1},
                "unlinked-report": {"type": "noul", "noul": 0.1},
            },
        )
        r_missing_key = self._run("stop", "--message-file", str(msg), "--turn-key", "bad-missing-key")
        self.assertEqual(r_missing_key.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertEqual(self._logs("stop")[-1]["outcome"], "error-let-through")

        self._reset_stub(
            mode="ok",
            override_answers={
                "unverified-assertion": {"type": "noul", "noul": 0.95},
                "quantitative-show-work": {"type": "noul", "noul": 0.1},
                "unlinked-report": {"type": "noul", "noul": 0.1},
                "unvouched-artifact": {"type": "noul", "noul": 0.1},
                "private-extra": {"type": "noul", "noul": 0.2},
            },
        )
        r_extra_key = self._run("stop", "--message-file", str(msg), "--turn-key", "bad-extra-key")
        self.assertEqual(r_extra_key.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        row_extra = self._logs("stop")[-1]
        self.assertEqual(row_extra["outcome"], "error-let-through")
        self.assertNotIn("private-extra", json.dumps(row_extra))

        # 4) Duplicate JSON keys and NaN/negative out-of-range scores on 4-question Stop batches discard whole batch.
        dup_raw = (
            '{"model":"' + DEFAULT_MODEL + '","answers":{'
            '"unverified-assertion":{"type":"noul","noul":0.95},'
            '"unverified-assertion":{"type":"noul","noul":0.10},'
            '"quantitative-show-work":{"type":"noul","noul":0.10},'
            '"unlinked-report":{"type":"noul","noul":0.10},'
            '"unvouched-artifact":{"type":"noul","noul":0.10}'
            '},"usage":{"input_tokens":90,"output_tokens":4}}'
        ).encode("utf-8")
        self._reset_stub(mode="raw_body", raw_body=dup_raw)
        r_dup_json = self._run("stop", "--message-file", str(msg), "--turn-key", "bad-dup-json")
        self.assertEqual(r_dup_json.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        row_dup = self._logs("stop")[-1]
        self.assertEqual(row_dup["outcome"], "error-let-through")
        self.assertNotIn('"answers"', json.dumps(row_dup))

        for label, bad_score in (("nan", float("nan")), ("oob-high", 1.2), ("oob-low", -0.01)):
            self._reset_stub(
                mode="raw_body",
                raw_body=json.dumps({
                    "model": DEFAULT_MODEL,
                    "answers": {
                        "unverified-assertion": {"type": "noul", "noul": 0.95},
                        "quantitative-show-work": {"type": "noul", "noul": 0.1},
                        "unlinked-report": {"type": "noul", "noul": 0.1},
                        "unvouched-artifact": {"type": "noul", "noul": bad_score},
                    },
                    "usage": {"input_tokens": 90, "output_tokens": 4},
                }).encode("utf-8"),
            )
            r_bad_score = self._run("stop", "--message-file", str(msg), "--turn-key", f"bad-stop-{label}")
            self.assertEqual(r_bad_score.returncode, 0, label)
            self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1, label)
            self.assertEqual(self._logs("stop")[-1]["outcome"], "error-let-through", label)

        # 5) Invalid extra score on Churn, bool score on Quiet, and string score on Triage.
        self._reset_stub(
            mode="raw_body",
            raw_body=json.dumps({
                "model": DEFAULT_MODEL,
                "answers": {
                    "repeat": {"type": "noul", "noul": 0.1},
                    "oscillate": {"type": "noul", "noul": 0.95},
                    "fewer": {"type": "noul", "noul": 1.2},
                },
                "usage": {"input_tokens": 90, "output_tokens": 4},
            }).encode("utf-8"),
        )
        r_churn = self._run("churn", stdin_text=self._churn_payload())
        self.assertEqual(r_churn.returncode, 0)
        self.assertEqual(json.loads(r_churn.stdout)["source"], "error")
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertEqual(self._logs("churn")[-1]["outcome"], "error")

        self._reset_stub(
            mode="raw_body",
            raw_body=json.dumps({
                "model": DEFAULT_MODEL,
                "answers": {
                    "done": {"type": "noul", "noul": 0.95},
                    "wait": {"type": "noul", "noul": 0.1},
                    "handoff": {"type": "noul", "noul": True},
                },
                "usage": {"input_tokens": 90, "output_tokens": 4},
            }).encode("utf-8"),
        )
        r_quiet = self._run("quiet", stdin_text=self._quiet_threads(3))
        self.assertEqual(r_quiet.returncode, 0)
        q_out = json.loads(r_quiet.stdout)
        # Stops after 2 consecutive thread errors -> 2 requests, 2 errors, 3rd thread untouched.
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 2)
        self.assertEqual(q_out["verdicts"], [])
        self.assertEqual([e["threadId"] for e in q_out["errors"]], ["thread-q-1", "thread-q-2"])

        self._reset_stub(
            mode="raw_body",
            raw_body=json.dumps({
                "model": DEFAULT_MODEL,
                "answers": {
                    "critical": {"type": "noul", "noul": 0.05},
                    "real": {"type": "noul", "noul": 0.05},
                    "model": {"type": "noul", "noul": 0.05},
                    "checks": {"type": "noul", "noul": "bad"},
                },
                "usage": {"input_tokens": 90, "output_tokens": 4},
            }).encode("utf-8"),
        )
        r_triage = self._run("triage", stdin_text=self._triage_payload())
        self.assertEqual(r_triage.returncode, 2)
        self.assertEqual(r_triage.stdout, "")
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        self.assertEqual(self._logs("triage")[-1]["outcome"], "error")
        self.assertFalse((self.root / "state/guard.jsonl").exists())

    def test_timeout_transient_retry_and_partial_group_failure_keeps_earlier_groups(self):
        msg = self.root / "retry.txt"
        msg.write_text("Clean reply.")

        # 1) Bounded transient retry (HTTP 503 once -> succeeds on attempt 2).
        self._reset_stub(mode="http503_once")
        r = self._run("stop", "--message-file", str(msg), "--deadline", "5", "--turn-key", "http503-once-ok")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 2)
        rows = self._logs("stop")[-4:]
        self.assertEqual([x["outcome"] for x in rows], ["pass"] * 4)
        self.assertEqual([x["retries"] for x in rows], [1, 0, 0, 0])
        self.assertEqual([x["attempts"] for x in rows], [2, 0, 0, 0])
        self.assertEqual([x["input_tokens"] for x in rows], [120, 0, 0, 0])
        self.assertEqual(len({x["invocation_id"] for x in rows}), 1)

        # 2) Second consecutive transient failure (HTTP 503 twice) fails open once.
        self._reset_stub(mode="http503")
        r_503_twice = self._run("stop", "--message-file", str(msg), "--deadline", "5", "--turn-key", "http503-twice-fail")
        self.assertEqual(r_503_twice.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 2)
        row_503_twice = self._logs("stop")[-1]
        self.assertEqual((row_503_twice["rule"], row_503_twice["outcome"], row_503_twice["attempts"], row_503_twice["retries"]), (
            "unverified-assertion", "error-let-through", 2, 1
        ))
        self.assertEqual(len([x for x in self._logs("stop") if x["invocation_id"] == row_503_twice["invocation_id"]]), 1)

        # 3) Timeout on attempt 1 retries and succeeds on attempt 2.
        self._reset_stub(mode="timeout", fail_on_nth=1)
        r_to_once = self._run("stop", "--message-file", str(msg), "--timeout", "0.15", "--deadline", "4", "--turn-key", "timeout-once-ok")
        self.assertEqual(r_to_once.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 2)
        rows_to_once = self._logs("stop")[-4:]
        self.assertEqual([x["outcome"] for x in rows_to_once], ["pass"] * 4)
        self.assertEqual([x["retries"] for x in rows_to_once], [1, 0, 0, 0])
        self.assertEqual([x["attempts"] for x in rows_to_once], [2, 0, 0, 0])
        self.assertEqual([x["input_tokens"] for x in rows_to_once], [120, 0, 0, 0])

        # 4) Timeout twice -> 2nd transient failure fails open once.
        self._reset_stub(mode="timeout")
        r_to_twice = self._run("stop", "--message-file", str(msg), "--timeout", "0.15", "--deadline", "4", "--turn-key", "timeout-twice-fail")
        self.assertEqual(r_to_twice.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 2)
        row_to_twice = self._logs("stop")[-1]
        self.assertIn("timed out", row_to_twice["error"])
        self.assertEqual((row_to_twice["rule"], row_to_twice["outcome"], row_to_twice["attempts"], row_to_twice["retries"]), (
            "unverified-assertion", "error-let-through", 2, 1
        ))
        self.assertEqual(len([x for x in self._logs("stop") if x["invocation_id"] == row_to_twice["invocation_id"]]), 1)

        # 5) Deadline exhausted after 1st timeout (remaining <= RETRY_MIN_REMAINING_S) does not retry and fails open once.
        self._reset_stub(mode="timeout")
        r_dl_retry = self._run("stop", "--message-file", str(msg), "--timeout", "0.25", "--deadline", "0.45", "--turn-key", "timeout-no-retry")
        self.assertEqual(r_dl_retry.returncode, 0)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 1)
        row_dl_retry = self._logs("stop")[-1]
        self.assertIn("timed out", row_dl_retry["error"])
        self.assertEqual((row_dl_retry["rule"], row_dl_retry["outcome"], row_dl_retry["attempts"], row_dl_retry["retries"]), (
            "unverified-assertion", "error-let-through", 1, 0
        ))

        # 6) Slow key lookup consumes Stop wall-clock deadline before dispatch (0 attempts, 0 requests).
        op_stub = self.root / "slow_op.sh"
        op_stub.write_text("#!/bin/sh\nsleep 0.45\necho sk-or-v1-test-slow-op\n", encoding="utf-8")
        op_stub.chmod(0o755)
        self._reset_stub(mode="ok")
        slow_env = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_OP_HELPER": str(op_stub)}
        r_slow_key = self._run("stop", "--message-file", str(msg), "--deadline", "0.3", "--turn-key", "slow-key-dl", env=slow_env)
        self.assertEqual(r_slow_key.returncode, 0)
        self.assertEqual(_Stage1bStubHandler.requests_seen, [])
        row_slow_key = self._logs("stop")[-1]
        self.assertEqual((row_slow_key["outcome"], row_slow_key["attempts"], row_slow_key["retries"]), ("error-let-through", 0, 0))
        self.assertIn("deadline exhausted", row_slow_key["error"])

        # 6b) Missing OPENROUTER_API_KEY fails before dispatch and logs attempts: 0 (0 HTTP requests).
        self._reset_stub(mode="ok")
        no_key_env = {**self.env, "OPENROUTER_API_KEY": "", "AGENT_CHECK_DISABLE_OP": "1"}
        r_no_key = self._run("stop", "--message-file", str(msg), "--turn-key", "missing-key-0-attempts", env=no_key_env)
        self.assertEqual(r_no_key.returncode, 0)
        self.assertEqual(_Stage1bStubHandler.requests_seen, [])
        row_no_key = self._logs("stop")[-1]
        self.assertEqual((row_no_key["outcome"], row_no_key["attempts"], row_no_key["retries"]), ("error-let-through", 0, 0))
        self.assertIn("missing OPENROUTER_API_KEY", row_no_key["error"])

        # 7) With batch_limit=2, Group 1 [0,1] succeeds (slot 0 refuses), Group 2 [2,3] fails HTTP 500 across retry (nth >= 2) ->
        # Group 1 outcomes and refusal state are kept; Group 2 logs ONE error-let-through on slot 2.
        self._write_limits(stop=2)
        self._reset_stub(
            mode="http500_from_nth",
            fail_on_nth=2,
            score_map={"unverified-assertion": 0.91, "quantitative-show-work": 0.1},
        )
        r2 = self._run("stop", "--message-file", str(msg), "--turn-key", "partial-g1")
        self.assertEqual(r2.returncode, 2)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 3)
        rows2 = self._logs("stop")[-3:]
        self.assertEqual([(x["rule"], x["outcome"], x["attempts"], x["retries"]) for x in rows2], [
            ("unverified-assertion", "refused", 1, 0),
            ("quantitative-show-work", "pass", 0, 0),
            ("unlinked-report", "error-let-through", 2, 1),
        ])
        self.assertEqual(len({x["invocation_id"] for x in rows2}), 1)

        # Follow-up with same turn-key remembers Group 1's refusal even though Group 2 failed earlier.
        self._reset_stub(
            mode="ok",
            score_map={"unverified-assertion": 0.91, "quantitative-show-work": 0.1, "unlinked-report": 0.1, "unvouched-artifact": 0.1},
        )
        r3 = self._run("stop", "--message-file", str(msg), "--turn-key", "partial-g1")
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(self._logs("stop")[-4]["outcome"], "let-through")

    def test_smaller_batch_limits_preserve_serial_decisions_and_short_circuits(self):
        # Churn: limit 2 short-circuits fewer when oscillate=True (1 request), and asks fewer when oscillate=False (2 requests).
        _Stage1bStubHandler.score_map = {"repeat": 0.1, "oscillate": 0.92, "fewer": 0.9}
        results = {}
        req_counts = {}
        for lim in (1, 2, 3):
            self._write_limits(churn=lim)
            _Stage1bStubHandler.requests_seen = []
            r = self._run("churn", stdin_text=self._churn_payload())
            self.assertEqual(r.returncode, 0)
            results[lim] = json.loads(r.stdout)["verdict"]
            req_counts[lim] = len(_Stage1bStubHandler.requests_seen)
        self.assertEqual(results, {1: "churn", 2: "churn", 3: "churn"})
        self.assertEqual(req_counts, {1: 2, 2: 1, 3: 1})

        _Stage1bStubHandler.score_map = {"repeat": 0.1, "oscillate": 0.1, "fewer": 0.92}
        self._write_limits(churn=2)
        _Stage1bStubHandler.requests_seen = []
        r_ch2 = self._run("churn", stdin_text=self._churn_payload())
        self.assertEqual(json.loads(r_ch2.stdout)["verdict"], "progress")
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 2)

        # Quiet: limit 2 short-circuits handoff when done=True or wait=False (1 request), and asks handoff when wait=True (2 requests).
        _Stage1bStubHandler.score_map = {"done": 0.92, "wait": 0.9, "handoff": 0.9}
        q_res, q_reqs = {}, {}
        for lim in (1, 2, 3):
            self._write_limits(quiet=lim)
            _Stage1bStubHandler.requests_seen = []
            r = self._run("quiet", stdin_text=self._quiet_threads(1))
            self.assertEqual(r.returncode, 0)
            q_res[lim] = json.loads(r.stdout)["verdicts"][0]["verdict"]
            q_reqs[lim] = len(_Stage1bStubHandler.requests_seen)
        self.assertEqual(q_res, {1: "done", 2: "done", 3: "done"})
        self.assertEqual(q_reqs, {1: 1, 2: 1, 3: 1})

        self._write_limits(quiet=2)
        for smap, want_verdict, want_reqs in (
            ({"done": 0.1, "wait": 0.1, "handoff": 0.9}, "unclear", 1),
            ({"done": 0.1, "wait": 0.9, "handoff": 0.9}, "handoff", 2),
        ):
            _Stage1bStubHandler.score_map = smap
            _Stage1bStubHandler.requests_seen = []
            r_q2 = self._run("quiet", stdin_text=self._quiet_threads(1))
            self.assertEqual(json.loads(r_q2.stdout)["verdicts"][0]["verdict"], want_verdict)
            self.assertEqual(len(_Stage1bStubHandler.requests_seen), want_reqs)

        # Triage: identical severity & action across limits 1..4 for info, warn, and critical cases.
        triage_cases = [
            ({"critical": 0.1, "real": 0.1, "model": 0.9, "checks": 0.9}, ("info", "ack"), {1: 2, 2: 1, 3: 1, 4: 1}),
            ({"critical": 0.1, "real": 0.9, "model": 0.1, "checks": 0.9}, ("warn", "investigate"), {1: 3, 2: 2, 3: 1, 4: 1}),
            ({"critical": 0.9, "real": 0.1, "model": 0.1, "checks": 0.9}, ("critical", "disable-all"), {1: 3, 2: 2, 3: 2, 4: 1}),
            ({"critical": 0.9, "real": 0.1, "model": 0.9, "checks": 0.9}, ("critical", "upgrade-model"), {1: 2, 2: 2, 3: 1, 4: 1}),
        ]
        for smap, expected_pair, expected_reqs in triage_cases:
            _Stage1bStubHandler.score_map = smap
            t_res, t_reqs = {}, {}
            for lim in (1, 2, 3, 4):
                self._write_limits(triage=lim)
                _Stage1bStubHandler.requests_seen = []
                r = self._run("triage", stdin_text=self._triage_payload())
                self.assertEqual(r.returncode, 0)
                out = json.loads(r.stdout)
                t_res[lim] = (out["severity"], out["recommended_action"])
                t_reqs[lim] = len(_Stage1bStubHandler.requests_seen)
            self.assertEqual(t_res, {lim: expected_pair for lim in (1, 2, 3, 4)})
            self.assertEqual(t_reqs, expected_reqs)

    def test_delivered_intent_logs_the_encoding_of_the_patch_sent(self):
        owner = self.root / "messages"
        owner.write_text("Update the two recorded digests.")
        diff = self.root / "delivered"
        framed = golden.framed_of(*golden.big_rows([(1, 0, golden.NEW_A), (2, 0, golden.NEW_A)]))
        diff.write_text(framed)
        result = self._run("intent", "--messages", str(owner), "--diff-stat", str(diff))
        self.assertEqual(result.returncode, 0, result.stderr)
        request, = _Stage1bStubHandler.requests_seen
        sent = request["state"]["text"].split("DELIVERED DIFF STAT:\n", 1)[1]
        row, = self._logs("intent")
        metrics = row["patch_encoding"]
        self.assertEqual(metrics["encoding"], "golden-edits-v1")
        self.assertEqual(metrics["raw_bytes"], len(framed.encode()))
        self.assertEqual(metrics["encoded_bytes"], len(sent.encode()))
        self.assertEqual(metrics["edit_count"], 2)
        self.assertEqual(len(golden.encoded_edit_lines(sent)), 2)

    def test_serial_rollback_keeps_a_leading_delegated_skip_before_two_requests(self):
        result = self._run("prepare-rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        prepared = Path(result.stdout.strip())
        self.assertEqual(load_routing_config(prepared), with_serial_rollback_limits(load_routing_config(self.routing_file)))
        prepared.replace(self.routing_file)
        result = self._run(
            "stop", "--rule", "unlinked-report", "--rule", "unverified-assertion", "--rule", "quantitative-show-work",
            env={**self.env, "T3CODE_THREAD_ID": "thread:delegated-task:serial"},
            stdin_text=json.dumps({"last_assistant_message": "Serial reply"}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([list(req["questions"]) for req in _Stage1bStubHandler.requests_seen],
                         [["unverified-assertion"], ["quantitative-show-work"]])
        self.assertEqual([(r["rule"], r["outcome"], r["attempts"]) for r in self._logs("stop")], [
            ("unlinked-report", "skipped-workflow", 0),
            ("unverified-assertion", "pass", 1),
            ("quantitative-show-work", "pass", 1),
        ])

    def test_prepare_rollback_default_custom_and_failure_safety(self):
        # 1) Default path exact rollback command preserves local edits and changes only the 4 limits.
        home = self.root / "home-default"
        cfg_dir = home / ".config/agent-harness"
        cfg_dir.mkdir(parents=True)
        live = cfg_dir / "system1-routing.json"
        edited = json.loads(SEED_ROUTING.read_text(encoding="utf-8"))
        edited["roles"]["stop"]["model"] = "liquid/d1.3-20261210"
        edited["roles"]["stop"]["max_latency_ms"] = 7777
        edited["roles"]["intent"]["batch_limit"] = 10
        edited["roles"]["claim-check"]["batch_limit"] = 3
        live.write_text(json.dumps(edited, indent=2) + "\n", encoding="utf-8")
        live.chmod(0o600)

        env_home = {
            k: v for k, v in self.env.items()
            if k not in ("AGENT_CHECK_ROUTING_FILE", "OPENROUTER_API_KEY")
        }
        env_home.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")})
        cmd = f"{CLI} prepare-rollback && mv -f ~/.config/agent-harness/system1-routing.json.rollback ~/.config/agent-harness/system1-routing.json"
        proc = subprocess.run(["sh", "-c", cmd], env=env_home, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((cfg_dir / "system1-routing.json.rollback").exists())

        rolled = json.loads(live.read_text(encoding="utf-8"))
        for role_name in SERIAL_ROLLBACK_ROLES:
            self.assertEqual(rolled["roles"][role_name]["batch_limit"], 1)
        self.assertEqual(rolled["roles"]["intent"]["batch_limit"], 10)
        self.assertEqual(rolled["roles"]["claim-check"]["batch_limit"], 3)
        self.assertEqual(rolled["roles"]["stop"]["model"], "liquid/d1.3-20261210")
        self.assertEqual(rolled["roles"]["stop"]["max_latency_ms"], 7777)
        self.assertEqual(self._logs("prepare-rollback")[-1]["outcome"], "prepared")

        # Verify rolled-back default file runs stop serially (4 requests for 4 clean rules).
        _Stage1bStubHandler.requests_seen = []
        msg = self.root / "serial.txt"
        msg.write_text("Clean.")
        r_ser = self._run("stop", "--message-file", str(msg), env={**env_home, "OPENROUTER_API_KEY": self.env["OPENROUTER_API_KEY"]})
        self.assertEqual(r_ser.returncode, 0, r_ser.stderr)
        self.assertEqual(len(_Stage1bStubHandler.requests_seen), 4)

        # 2) Fresh HOME with absent ~/.config/agent-harness writes default rollback without creating live file.
        fresh_home = self.root / "home-fresh"
        fresh_home.mkdir()
        env_fresh = {**env_home, "HOME": str(fresh_home), "XDG_CONFIG_HOME": str(fresh_home / ".config")}
        r_fresh = self._run("prepare-rollback", env=env_fresh)
        self.assertEqual(r_fresh.returncode, 0, r_fresh.stderr)
        rb_fresh = fresh_home / ".config/agent-harness/system1-routing.json.rollback"
        self.assertTrue(rb_fresh.is_file())
        self.assertFalse((fresh_home / ".config/agent-harness/system1-routing.json").exists())

        # 3) Custom path via --routing-file and AGENT_CHECK_ROUTING_FILE.
        custom = self.root / "custom/my-routing.json"
        custom.parent.mkdir()
        shutil.copy(SEED_ROUTING, custom)
        r_custom = self._run("prepare-rollback", "--routing-file", str(custom))
        self.assertEqual(r_custom.returncode, 0, r_custom.stderr)
        self.assertEqual(Path(r_custom.stdout.strip()), custom.with_name("my-routing.json.rollback"))
        custom.with_name("my-routing.json.rollback").unlink()

        r_custom_env = self._run("prepare-rollback", env={**env_home, "AGENT_CHECK_ROUTING_FILE": str(custom)})
        self.assertEqual(r_custom_env.returncode, 0, r_custom_env.stderr)
        self.assertEqual(Path(r_custom_env.stdout.strip()), custom.with_name("my-routing.json.rollback"))

        # 4) Failed preparation leaves live and pre-existing .rollback intact and leaves no .tmp or stray dirs.
        rb_custom = custom.with_name("my-routing.json.rollback")
        rb_before = rb_custom.read_bytes()
        custom.write_text("{corrupt", encoding="utf-8")
        r_bad = self._run("prepare-rollback", "--routing-file", str(custom))
        self.assertEqual(r_bad.returncode, 2)
        self.assertEqual(custom.read_text(encoding="utf-8"), "{corrupt")
        self.assertEqual(rb_custom.read_bytes(), rb_before)
        self.assertEqual(self._logs("prepare-rollback")[-1]["outcome"], "invalid-arg")

        missing_explicit = self.root / "missing-dir/routing.json"
        r_missing = self._run("prepare-rollback", "--routing-file", str(missing_explicit))
        self.assertEqual(r_missing.returncode, 2)
        self.assertFalse(missing_explicit.parent.exists())

        # Force replace failure using a directory at the rollback target path; live remains intact and no .tmp remains.
        shutil.copy(SEED_ROUTING, custom)
        rb_custom.unlink()
        rb_custom.mkdir()
        r_fail_replace = self._run("prepare-rollback", "--routing-file", str(custom))
        self.assertEqual(r_fail_replace.returncode, 2)
        self.assertTrue(rb_custom.is_dir())
        self.assertEqual([p.name for p in custom.parent.iterdir() if p.name.endswith(".tmp")], [])
        self.assertEqual(self._logs("prepare-rollback")[-1]["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
