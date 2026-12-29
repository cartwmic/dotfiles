#!/usr/bin/env python3
"""words_check.py: fresh reader comparing approval requests and shartifacts pages against a board item's T3 owner messages.

Pure base (zero I/O) + real-caller journeys against local Plane and shartifacts HTTP stand-ins, scratch T3 SQLite store,
scratch seat-models.json, and a scripted reader runner. All texts and ids are synthetic.

    python3 tests/words-check/test_words_check.py
"""
import datetime
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "dot_local/share/agent-harness/workflow_clients/words_check.py"
PLANE_ITEM = REPO / "dot_local/bin/executable_plane-item"
SEAT_MODELS = REPO / "dot_local/bin/executable_seat-models"
SEAT_FIXTURE = REPO / "tests/seat-models/fixtures/seat-models.json"
SEAT_POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"

sys.path.insert(0, str(SCRIPT.parent))
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402
import words_check  # noqa: E402

KEY = "plane_api_NOT_A_REAL_KEY"
PROJECT = "11111111-2222-3333-4444-555555555555"
BASE = "/api/v1/workspaces/personal/projects/"
STATES = [{"id": "s-todo", "name": "Todo", "group": "unstarted"}, {"id": "s-prog", "name": "In Progress", "group": "started"}]


class PureWordsCheckTests(unittest.TestCase):
    def test_extract_shartifact_id_matches_known_hosts_only(self):
        self.assertEqual(words_check.extract_shartifact_id("https://shartifacts.internal.cartwmic.com/view/abc_123-XYZ"), "abc_123-XYZ")
        self.assertEqual(words_check.extract_shartifact_id("https://shartifacts.example.test/a/art-1/"), "art-1")
        self.assertEqual(words_check.extract_shartifact_id("http://127.0.0.1:9999/view/art-2", api_url="http://127.0.0.1:9999/api/artifacts"), "art-2")
        for nope in ("", None, "https://github.com/org/repo/pull/12", "https://example.com/view/art-1", "https://shartifacts.example.test/other/art-1", "ftp://shartifacts.example.test/a/art-1"):
            with self.subTest(url=nope):
                self.assertIsNone(words_check.extract_shartifact_id(nope))

    def test_readable_quotes_expands_t3_citation_comments(self):
        q = urllib.parse.urlencode({"text": "Drop the timer?", "comment": "no keep the one-command switch"})
        raw = f"[Assistant quote](t3-citation://v1/env/t1/m1?{q}) and log cost"
        self.assertEqual(words_check.readable_quotes(raw), " [on: Drop the timer?] no keep the one-command switch  and log cost")

    def test_visible_text_strips_html_tags_and_keeps_markdown_verbatim(self):
        html_doc = "<html><head><style>.x{}</style><title>Hidden</title></head><body><!-- secret --><h1>Plan</h1><p>Keep latency < 20 ms and <b>off</b> switch.</p><script>bad()</script></body></html>"
        self.assertEqual(words_check.visible_text(html_doc, "html"), "Plan Keep latency < 20 ms and off switch.")
        self.assertEqual(words_check.visible_text("# Plan\nUse `<title>Weekly</title>` and keep off switch.", "markdown"), "# Plan\nUse `<title>Weekly</title>` and keep off switch.")

    def test_format_owner_messages_includes_deduped_context(self):
        t0 = datetime.datetime(2030, 1, 1, 9, 59, tzinfo=datetime.timezone.utc)
        t1 = datetime.datetime(2030, 1, 1, 10, 0, tzinfo=datetime.timezone.utc)
        ctx = {"at": t0, "role": "assistant", "who": "agent", "text": "Shall we add a kill switch?"}
        msgs = [
            {"thread_id": "t1", "message_id": "m1", "at": t1, "who": "owner", "text": "yes lock it in", "context": ctx},
            {"thread_id": "t1", "message_id": "m2", "at": t1, "who": "owner", "text": "and log cost", "context": ctx},
        ]
        out = words_check.format_owner_messages(msgs)
        self.assertEqual(out.count("Shall we add a kill switch?"), 1)
        self.assertIn("[2030-01-01T10:00 OWNER]\nyes lock it in", out)
        self.assertIn("[2030-01-01T10:00 OWNER]\nand log cost", out)

    def test_parse_runner_output_accepts_claude_envelope_and_rejects_bad_payloads(self):
        envelope = json.dumps({"result": '```json\n{"loss": true, "words": "keep switch", "how": "Drops the off switch."}\n```', "total_cost_usd": 0.0791})
        self.assertEqual(words_check.parse_runner_output(envelope), (True, "keep switch", "Drops the off switch.", 0.0791))
        direct = json.dumps({"loss": False, "words": "", "how": ""})
        self.assertEqual(words_check.parse_runner_output(direct), (False, "", "", None))
        for bad in ("", "not json", "[]", "{}", json.dumps({"result": "no braces"}), json.dumps({"loss": "yes", "words": "", "how": "x"}),
                    json.dumps({"loss": True, "words": "x", "how": "  "}), json.dumps({"loss": False, "words": 3, "how": ""})):
            with self.subTest(bad=bad):
                with self.assertRaises(words_check.ReaderError):
                    words_check.parse_runner_output(bad)

    def test_format_missing_line_caps_at_120_chars_on_one_line(self):
        self.assertEqual(words_check.format_missing_line('  "Drops\n  the off switch."  '), "Drops the off switch.")
        long_text = " ".join(["missing"] * 40)
        formatted = words_check.format_missing_line(long_text)
        self.assertLessEqual(len(formatted), 120)
        self.assertTrue(formatted.endswith("..."))
        self.assertNotIn("\n", formatted)

    def test_retry_warning_tracks_the_question_and_restored_draft(self):
        gap = dict(item="WORK-1", caller="change-intent:a", request_sha256="q", text_sha256="original", outcome="refused")
        current = dict(gap, caller="change-intent:b")
        clean = dict(gap, text_sha256="repair", outcome="clean")
        warning = "The earlier check found a gap. We couldn’t check this retry."
        check = words_check.retry_warning
        self.assertEqual(check([gap, clean], current), warning)
        self.assertEqual(check([gap, clean], clean), "")
        self.assertEqual(check([gap, clean], dict(current, text_sha256="third")), "")
        self.assertEqual(check([gap, clean, dict(gap, outcome="sent_with_missing")], current), warning)
        self.assertEqual(check([gap, dict(gap, outcome="clean")], current), "")
        self.assertEqual(check([gap], dict(current, request_sha256="other")), "")
        self.assertEqual(check([gap], dict(current, request_sha256=None)), "")

    def test_has_prior_refusal_requires_real_loss_refusal_for_same_item_digest_and_pointers(self):
        rows = [
            {"outcome": "refused-unseen", "loss": None, "item": "WORK-1", "text_sha256": "aaa", "pointers_sha256": "p1"},
            {"outcome": "clean", "loss": False, "item": "WORK-1", "text_sha256": "aaa", "pointers_sha256": "p1"},
            {"outcome": "refused", "loss": True, "item": "WORK-2", "text_sha256": "aaa", "pointers_sha256": "p1"},
            {"outcome": "refused", "loss": True, "item": "WORK-1", "text_sha256": "bbb", "pointers_sha256": "p1"},
            {"outcome": "refused", "loss": True, "item": "WORK-1", "text_sha256": "aaa", "pointers_sha256": "p2"},
        ]
        self.assertFalse(words_check.has_prior_refusal(rows, "WORK-1", "aaa", "p1"))
        rows.append({"outcome": "refused", "loss": True, "item": "work-1", "text_sha256": "aaa", "pointers_sha256": "p1"})
        self.assertTrue(words_check.has_prior_refusal(rows, "WORK-1", "aaa", "p1"))
        rows[-1]["request_sha256"] = "q1"
        self.assertFalse(words_check.has_prior_refusal(rows, "WORK-1", "aaa", "p1", "q2"))
        self.assertTrue(words_check.has_prior_refusal(rows, "WORK-1", "aaa", "p1", "q1"))


class FakeBackend(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        st = self.server.state
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/artifacts/"):
            art_id = parsed.path[len("/api/artifacts/"):].strip("/")
            art = st["artifacts"].get(art_id)
            if not art:
                return self.reply(404, {"error": "not found"})
            return self.reply(200, {"id": art_id, "revisions": [art]})
        if self.headers.get("X-API-Key") != KEY:
            return self.reply(403, {"detail": "bad key"})
        if parsed.path == BASE:
            return self.reply(200, {"results": [{"id": PROJECT, "identifier": "WORK", "name": "Work"}]})
        if parsed.path == BASE + PROJECT + "/states/":
            return self.reply(200, {"results": STATES})
        if parsed.path == BASE + PROJECT + "/issues/":
            return self.reply(200, {"results": st["items"], "next_page_results": False})
        if parsed.path.startswith(BASE + PROJECT + "/issues/") and parsed.path.endswith("/comments/"):
            item_id = parsed.path[len(BASE + PROJECT + "/issues/"):].split("/")[0]
            return self.reply(200, {"results": st["comments"].get(item_id, []), "next_page_results": False})
        return self.reply(404, {"error": "no route"})


def make_t3_db(home, rows):
    """Create scratch T3 store with (message_id, thread_id, role, created_at, payload_dict) rows."""
    for mid, tid, role, ts, payload in rows:
        t3_store.add(home, "orchestration_v2_projection_messages", message_id=mid, thread_id=tid, role=role, created_at=ts, payload_json=json.dumps(payload))
    return home


class WordsCheckJourneyTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)
        self.server.state = {
            "items": [
                {"id": "item-1", "sequence_id": 1, "name": "Export switch", "state": "s-todo",
                 "description_html": "<p>Keep a one-command off switch.</p><p>Said: t3:thread-1/msg-2</p>"},
                {"id": "item-2", "sequence_id": 2, "name": "Off T3 ask", "state": "s-todo",
                 "description_html": "<p>Fix issue.</p><p>Said: off-t3: GitHub issue #5</p>"},
                {"id": "item-3", "sequence_id": 3, "name": "Legacy item", "state": "s-todo",
                 "description_html": "<p>Old task.</p><p>Said: yesterday in chat</p>"},
            ],
            "comments": {
                "item-1": [{"id": "c-1", "created_at": "2030-01-01T10:05:00Z", "comment_html": "<p>Said: t3:thread-1/msg-3</p>"}],
            },
            "artifacts": {
                "plan-good": {"title": "Plan", "kind": "markdown", "content": "# Plan\nKeep the one-command off switch and log cost.\n"},
                "plan-bad": {"title": "Plan", "kind": "html", "content": "<h1>Plan</h1><p>Log cost only.</p>"},
                "mockup": {"title": "Mockup", "kind": "markdown", "content": "# Mockup\nButton layout.\n"},
                "script-only": {"title": "Empty HTML", "kind": "html", "content": "<script>render()</script>"},
            },
        }
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

        self.tmp = tempfile.TemporaryDirectory(prefix="words-check-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.t3_home = make_t3_db(self.root / "t3", [
            ("msg-1", "thread-1", "assistant", "2030-01-01T09:59:00.000Z", {"text": "Should one command disable it?"}),
            ("msg-2", "thread-1", "user", "2030-01-01T10:00:00.000Z", {"createdBy": "user", "text": "Yes keep the one-command off switch."}),
            ("msg-3", "thread-1", "user", "2030-01-01T10:02:00.000Z", {"createdBy": "user", "text": "Also log cost per run."}),
        ])
        self.seat_file = self.root / "seat-models.json"
        shutil.copy(SEAT_FIXTURE, self.seat_file)
        self.log = self.root / "state/agent-ops/words-check.jsonl"
        self.runner_calls = self.root / "runner-calls.jsonl"
        self.runner = self.root / "fake-runner.py"
        self.runner.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "prompt = sys.stdin.read()\n"
            "with open(os.environ['RUNNER_CALLS'], 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'model': os.environ.get('WORDS_CHECK_MODEL'), 'effort': os.environ.get('WORDS_CHECK_EFFORT'), 'prompt': prompt}) + '\\n')\n"
            "if os.environ.get('RUNNER_FAIL'):\n"
            "    sys.stderr.write('runner exploded\\n')\n"
            "    sys.exit(1)\n"
            "text_part = prompt.split('<text>', 1)[1].split('</text>', 1)[0]\n"
            "has_switch = 'off switch' in text_part.lower()\n"
            "verdict = {'loss': False, 'words': '', 'how': ''} if has_switch else {'loss': True, 'words': 'keep the one-command off switch', 'how': 'Drops the one-command off switch.'}\n"
            "print(json.dumps({'result': json.dumps(verdict), 'total_cost_usd': 0.0812}))\n",
            encoding="utf-8",
        )
        self.runner.chmod(0o755)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def env(self, **extra):
        env = {
            **os.environ,
            "XDG_STATE_HOME": str(self.root / "state"),
            "T3CODE_HOME": str(self.t3_home),
            "PLANE_BASE_URL": self.base_url,
            "PLANE_API_KEY": KEY,
            "PLANE_ITEM_BIN": str(PLANE_ITEM),
            "SEAT_MODELS_BIN": str(SEAT_MODELS),
            "SEAT_MODELS_PATH": str(self.seat_file),
            "SEATS_POLICY_PATH": str(SEAT_POLICY),
            "SHARTIFACT_API_URL": f"{self.base_url}/api/artifacts",
            "WORDS_CHECK_RUNNER": f"{sys.executable} {self.runner}",
            "WORDS_CHECK_LOG": str(self.log),
            "RUNNER_CALLS": str(self.runner_calls),
        }
        env.update(extra)
        return env

    def run_check(self, *args, stdin_text=None, **extra_env):
        return subprocess.run(
            [sys.executable, "-IB", str(SCRIPT), *args],
            input=stdin_text, capture_output=True, text=True, timeout=60, env=self.env(**extra_env),
        )

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def calls(self):
        if not self.runner_calls.exists():
            return []
        return [json.loads(line) for line in self.runner_calls.read_text(encoding="utf-8").splitlines()]

    def test_clean_request_passes_uses_lead_seat_model_and_logs_cost_without_owner_text(self):
        r = self.run_check("--item", "WORK-1", "--caller", "test-clean", "--text-stdin", stdin_text="Keep the one-command off switch and log cost.")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["status"], out["missing"], out["cost_usd"], out["model"], out["effort"]), ("clean", "", 0.0812, "claude-sonnet-5-5", "high"))
        call, = self.calls()
        self.assertEqual((call["model"], call["effort"]), ("claude-sonnet-5-5", "high"))
        self.assertIn("Should one command disable it?", call["prompt"])
        self.assertIn("Yes keep the one-command off switch.", call["prompt"])
        self.assertIn("Also log cost per run.", call["prompt"])
        row, = self.log_rows()
        self.assertEqual((row["outcome"], row["loss"], row["pointers"], row["cost_usd"], row["model"], row["effort"]), ("clean", False, 2, 0.0812, "claude-sonnet-5-5", "high"))
        self.assertNotIn("one-command off switch", self.log.read_text(encoding="utf-8"))

    def test_loss_refuses_author_first_blocks_blind_override_allows_repair_or_override_after_refusal(self):
        bad_text = "1. Log cost per run."
        # Blind --send-with-missing twice must still refuse without calling the reader or unlocking override.
        for _ in range(2):
            blind = self.run_check("--item", "WORK-1", "--caller", "test-blind", "--send-with-missing", "--text-stdin", stdin_text=bad_text)
            self.assertEqual(blind.returncode, 1, blind.stdout + blind.stderr)
            self.assertIn("without --send-with-missing", blind.stderr)
        self.assertEqual(self.calls(), [], "blind override does not invoke reader")
        self.assertEqual([r["outcome"] for r in self.log_rows()], ["refused-unseen", "refused-unseen"])

        # First real check sees the loss and refuses so author can repair.
        first = self.run_check("--item", "WORK-1", "--caller", "test-first", "--text-stdin", stdin_text=bad_text)
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        self.assertIn("Owner words: keep the one-command off switch", first.stderr)
        self.assertIn("Missing: Drops the one-command off switch.", first.stderr)
        self.assertEqual(self.log_rows()[-1]["outcome"], "refused")
        self.assertNotIn("one-command off switch", self.log.read_text(encoding="utf-8"))

        # Author repairs and re-runs without flag -> clean.
        repaired = self.run_check("--item", "WORK-1", "--caller", "test-repaired", "--text-stdin", stdin_text="1. Keep the one-command off switch and log cost.")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(json.loads(repaired.stdout)["status"], "clean")

        # Or author proceeds on the un-repaired text with --send-with-missing -> re-runs reader and returns one short Missing line.
        override = self.run_check("--item", "WORK-1", "--caller", "test-override", "--send-with-missing", "--text-stdin", stdin_text=bad_text)
        self.assertEqual(override.returncode, 0, override.stderr)
        out = json.loads(override.stdout)
        self.assertEqual((out["status"], out["missing"]), ("sent_with_missing", "Drops the one-command off switch."))
        self.assertEqual(self.log_rows()[-1]["outcome"], "sent_with_missing")
        self.assertEqual(len(self.calls()), 3)

    def test_shartifact_url_checks_markdown_and_html_pages(self):
        good = self.run_check("--item", "WORK-1", "--caller", "test-shart", "--shartifact-url", f"{self.base_url}/view/plan-good")
        self.assertEqual((good.returncode, json.loads(good.stdout)["status"]), (0, "clean"), good.stderr)
        bad = self.run_check("--item", "WORK-1", "--caller", "test-shart", "--shartifact-url", f"{self.base_url}/view/plan-bad")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("Drops the one-command off switch.", bad.stderr)

    def test_legacy_refusal_cannot_be_attributed_to_a_different_request(self):
        args = ("--item", "WORK-1", "--caller", "change-intent:old", "--text-stdin")
        text = "1. Log cost per run."
        self.assertEqual(self.run_check(*args, stdin_text=text).returncode, 1)
        def failed(candidate):
            return json.loads(self.run_check(*args, stdin_text=candidate, WORDS_CHECK_REQUEST="new",
                                             WORDS_CHECK_RUNNER="/bin/false").stdout)["missing"]
        self.assertEqual(failed("Another question."), "")
        self.assertEqual(failed(text), "")

    def test_interleaved_questions_keep_separate_retry_warnings(self):
        def page(name, runner=None):
            env = {"WORDS_CHECK_RUNNER": runner} if runner else {}
            return self.run_check("--item", "WORK-1", "--caller", "decision-open:" + name,
                                  "--shartifact-url", f"{self.base_url}/view/{name}", WORDS_CHECK_REQUEST=name, **env)

        self.assertEqual(page("plan-bad").returncode, 1)
        self.assertEqual(json.loads(page("plan-good", "/bin/false").stdout)["missing"], "")
        self.assertEqual(json.loads(page("plan-good").stdout)["status"], "clean")
        self.assertEqual(json.loads(page("plan-bad", "/bin/false").stdout)["missing"],
                         "The earlier check found a gap. We couldn’t check this retry.")

    def test_off_t3_item_skips_reader_and_legacy_item_fails_closed_with_attach_command(self):
        off = self.run_check("--item", "WORK-2", "--caller", "test-off", "--text-stdin", stdin_text="Fix issue.")
        self.assertEqual((off.returncode, json.loads(off.stdout)), (0, {"status": "off_t3", "missing": ""}), off.stderr)
        self.assertEqual(self.calls(), [])
        legacy = self.run_check("--item", "WORK-3", "--caller", "test-legacy", "--text-stdin", stdin_text="Old task.")
        self.assertEqual(legacy.returncode, 2)
        self.assertIn('plane-item add WORK-3 --said t3:<thread_id>/<message_id>', legacy.stderr)

    def test_reader_error_or_timeout_opens_cleanly_and_logs(self):
        # Reader error logs outcome=reader-error with fixed code (no stderr leak) and exits 0 with empty missing so the card opens cleanly.
        boom = self.run_check("--item", "WORK-1", "--caller", "test-boom", "--text-stdin", stdin_text="Keep off switch.", RUNNER_FAIL="1")
        self.assertEqual((boom.returncode, json.loads(boom.stdout)), (0, {"status": "reader_error", "missing": ""}))
        self.assertEqual((self.log_rows()[-1]["outcome"], self.log_rows()[-1]["error"]), ("reader-error", "reader-failed"))
        self.assertNotIn("runner exploded", self.log.read_text(encoding="utf-8"))
        self.assertIn("runner exploded", boom.stderr)

        # Reader timeout (>timeout) logs outcome=reader-error with code=reader-timeout and exits 0 with empty missing.
        slow = self.root / "slow-runner.py"
        slow.write_text("#!/usr/bin/env python3\nimport threading\nthreading.Event().wait()\n", encoding="utf-8")
        slow.chmod(0o755)
        timed = self.run_check("--item", "WORK-1", "--caller", "test-timeout", "--text-stdin", stdin_text="Keep off switch.",
                               WORDS_CHECK_RUNNER=f"{sys.executable} {slow}", WORDS_CHECK_TIMEOUT="0.2")
        self.assertEqual((timed.returncode, json.loads(timed.stdout)), (0, {"status": "reader_error", "missing": ""}))
        self.assertEqual((self.log_rows()[-1]["outcome"], self.log_rows()[-1]["error"]), ("reader-error", "reader-timeout"))

        text = "1. Log cost per run."
        args = ("--item", "WORK-1", "--caller", "test-retry", "--text-stdin")
        refused = self.run_check(*args, WORDS_CHECK_REQUEST="retry", stdin_text=text)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        retry = self.run_check(*args, "--send-with-missing", WORDS_CHECK_REQUEST="retry", stdin_text=text,
                               WORDS_CHECK_RUNNER=f"{sys.executable} {slow}", WORDS_CHECK_TIMEOUT="0.2")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout), {
            "status": "reader_error",
            "missing": "The earlier check found a gap. We couldn’t check this retry.",
        })
        self.assertEqual(self.log_rows()[-1]["error"], "reader-timeout")

        for candidate in (text, "1. Restore the one-command off switch."):
            plain = self.run_check(*args, WORDS_CHECK_REQUEST="retry", stdin_text=candidate, WORDS_CHECK_RUNNER="/bin/false")
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertEqual(json.loads(plain.stdout), json.loads(retry.stdout))
        repaired = self.run_check(*args, WORDS_CHECK_REQUEST="retry", stdin_text="1. Keep the one-command off switch and log cost.")
        self.assertEqual(json.loads(repaired.stdout)["status"], "clean")
        later = self.run_check(*args, WORDS_CHECK_REQUEST="retry", stdin_text="Another request", WORDS_CHECK_RUNNER="/bin/false")
        self.assertEqual(json.loads(later.stdout)["missing"], "")

        # off-t3 board item skips shartifact fetch too (even when a linked page is script-only or absent).
        off_shart = self.run_check("--item", "WORK-2", "--caller", "test-off-shart", "--shartifact-url", f"{self.base_url}/view/script-only")
        self.assertEqual((off_shart.returncode, json.loads(off_shart.stdout)), (0, {"status": "off_t3", "missing": ""}), off_shart.stderr)

    def test_trusted_voice_sign_in_message_is_accepted_and_untrusted_agent_message_fails_without_leaking_id(self):
        secret = "voice-secret-token-99"
        voice_mid = f"message:mcp:client%3A{secret}:m-voice"
        untrusted_mid = f"message:mcp:client%3Aother-client:m-agent"
        sign_in_file = self.root / "owner-sign-in"
        sign_in_file.write_text(secret + "\n", encoding="utf-8")
        make_t3_db(self.t3_home, [
            (voice_mid, "thread-1", "user", "2030-01-01T10:10:00.000Z", {"createdBy": "agent", "text": "Keep the one-command off switch."}),
            (untrusted_mid, "thread-1", "user", "2030-01-01T10:11:00.000Z", {"createdBy": "agent", "text": "Agent summary."}),
        ])
        self.server.state["items"].append({
            "id": "item-4", "sequence_id": 4, "name": "Spoken ask", "state": "s-todo",
            "description_html": f"<p>Voice request.</p><p>Said: t3:thread-1/{voice_mid}</p>",
        })
        self.server.state["items"].append({
            "id": "item-5", "sequence_id": 5, "name": "Agent ask", "state": "s-todo",
            "description_html": f"<p>Untrusted.</p><p>Said: t3:thread-1/{untrusted_mid}</p>",
        })
        ok = self.run_check("--item", "WORK-4", "--caller", "test-voice", "--text-stdin", stdin_text="Keep the one-command off switch.",
                            OWNER_SIGN_IN_FILE=str(sign_in_file))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["status"], "clean")

        # Without the sign-in file, the voice message is rejected as agent-authored and its sign-in is masked on stderr and absent from the log.
        blocked = self.run_check("--item", "WORK-4", "--caller", "test-voice-untrusted", "--text-stdin", stdin_text="Keep the one-command off switch.",
                                 OWNER_SIGN_IN_FILE=str(self.root / "missing-sign-in"))
        self.assertEqual(blocked.returncode, 2)
        self.assertNotIn(secret, blocked.stderr)
        self.assertIn("owner's assistant", blocked.stderr)
        self.assertEqual(self.log_rows()[-1]["error"], "agent-authored-message")
        self.assertNotIn(secret, self.log.read_text(encoding="utf-8"))
        self.assertNotIn("m-voice", self.log.read_text(encoding="utf-8"))

        # Untrusted agent message fails even with the owner's sign-in file present.
        bad = self.run_check("--item", "WORK-5", "--caller", "test-agent-rejected", "--text-stdin", stdin_text="Keep the one-command off switch.",
                             OWNER_SIGN_IN_FILE=str(sign_in_file))
        self.assertEqual(bad.returncode, 2)
        self.assertNotIn("other-client", bad.stderr)
        self.assertNotIn("other-client", self.log.read_text(encoding="utf-8"))

    def test_new_owner_message_invalidates_prior_refusal_for_send_with_missing(self):
        bad_text = "1. Log cost per run."
        first = self.run_check("--item", "WORK-1", "--caller", "test-p1", "--text-stdin", stdin_text=bad_text, WORDS_CHECK_REQUEST="q")
        self.assertEqual(first.returncode, 1)
        # Attach a follow-up owner message on Plane: prior refusal no longer covers the new message set.
        make_t3_db(self.t3_home, [("msg-4", "thread-1", "user", "2030-01-01T10:15:00.000Z", {"createdBy": "user", "text": "Also add a timer."})])
        self.server.state["comments"]["item-1"].append({"id": "c-2", "created_at": "2030-01-01T10:16:00Z", "comment_html": "<p>Said: t3:thread-1/msg-4</p>"})
        stale = self.run_check("--item", "WORK-1", "--caller", "test-p2", "--send-with-missing", "--text-stdin", stdin_text=bad_text)
        self.assertEqual(stale.returncode, 1)
        self.assertEqual(self.log_rows()[-1]["outcome"], "refused-unseen")
        retry = self.run_check("--item", "WORK-1", "--caller", "test-p1", "--text-stdin", stdin_text="Edited",
                               WORDS_CHECK_REQUEST="q", WORDS_CHECK_RUNNER="/bin/false")
        self.assertEqual(json.loads(retry.stdout)["missing"], "The earlier check found a gap. We couldn’t check this retry.")
        self.assertTrue(self.log_rows()[-1]["warning_shown"])
        # Viewing the new refusal unlocks --send-with-missing for the updated message set.
        second = self.run_check("--item", "WORK-1", "--caller", "test-p3", "--text-stdin", stdin_text=bad_text)
        self.assertEqual(second.returncode, 1)
        override = self.run_check("--item", "WORK-1", "--caller", "test-p4", "--send-with-missing", "--text-stdin", stdin_text=bad_text)
        self.assertEqual(override.returncode, 0, override.stderr)
        self.assertEqual(json.loads(override.stdout)["status"], "sent_with_missing")

    def test_multiple_shartifact_urls_are_checked_together_in_one_reader_call(self):
        good = self.run_check(
            "--item", "WORK-1", "--caller", "test-multi-ok",
            "--shartifact-url", f"{self.base_url}/view/plan-good",
            "--shartifact-url", f"{self.base_url}/view/mockup",
        )
        self.assertEqual((good.returncode, json.loads(good.stdout)["status"]), (0, "clean"), good.stderr)
        self.assertEqual(len(self.calls()), 1, "both linked pages judged together in one call")
        self.assertIn("Button layout.", self.calls()[0]["prompt"])

        r1 = self.run_check(
            "--item", "WORK-1", "--caller", "test-multi-gap",
            "--shartifact-url", f"{self.base_url}/view/plan-bad",
            "--shartifact-url", f"{self.base_url}/view/mockup",
        )
        self.assertEqual(r1.returncode, 1)
        r2 = self.run_check(
            "--item", "WORK-1", "--caller", "test-multi-gap-override", "--send-with-missing",
            "--shartifact-url", f"{self.base_url}/view/plan-bad",
            "--shartifact-url", f"{self.base_url}/view/mockup",
        )
        self.assertEqual((r2.returncode, json.loads(r2.stdout)["status"]), (0, "sent_with_missing"), r2.stderr)

        # Script-only HTML page with empty text fails closed even when paired with a second link.
        empty_pair = self.run_check(
            "--item", "WORK-1", "--caller", "test-empty-html-pair",
            "--shartifact-url", f"{self.base_url}/view/script-only",
            "--shartifact-url", f"{self.base_url}/view/mockup",
        )
        self.assertEqual(empty_pair.returncode, 2)
        self.assertEqual(self.log_rows()[-1]["error"], "empty-shartifact")

    def test_changing_lead_seat_in_seat_models_passes_new_model_and_effort_to_claude_cli(self):
        set_r = subprocess.run(
            [sys.executable, "-B", str(SEAT_MODELS), "set", "lead", "--instance", "claudeAgent",
             "--model", "claude-opus-5-6", "--effort", "low", "--label", "Opus low"],
            capture_output=True, text=True, env=self.env(),
        )
        self.assertEqual(set_r.returncode, 0, set_r.stderr)
        fake_bin = self.root / "fake-claude-bin"
        fake_bin.mkdir()
        argv_log = self.root / "claude-argv.json"
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "sys.stdin.read()\n"
            "with open(os.environ['CLAUDE_ARGV_LOG'], 'w', encoding='utf-8') as f:\n"
            "    json.dump(sys.argv[1:], f)\n"
            "print(json.dumps({'result': json.dumps({'loss': False, 'words': '', 'how': ''}), 'total_cost_usd': 0.04}))\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o755)
        env = self.env(PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}", CLAUDE_ARGV_LOG=str(argv_log))
        env.pop("WORDS_CHECK_RUNNER", None)
        r = subprocess.run(
            [sys.executable, "-IB", str(SCRIPT), "--item", "WORK-1", "--caller", "test-claude-argv", "--text-stdin"],
            input="Keep the one-command off switch.", capture_output=True, text=True, timeout=60, env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = json.loads(argv_log.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-6")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertEqual(argv[argv.index("--settings") + 1], '{"disableAllHooks":true}')
        self.assertEqual(argv[argv.index("--tools") + 1], "")

    def test_read_t3_messages_validates_store_thread_role_and_author_directly(self):
        secret = "voice-id-42"
        voice_prev = f"message:mcp:client%3A{secret}:prev"
        voice_cur = f"message:mcp:client%3A{secret}:cur"
        db_home = make_t3_db(self.root / "t3-direct", [
            ("m-prev", "t-1", "assistant", "2030-01-01T09:59:00.000Z", {"text": "Ready?"}),
            ("m-owner", "t-1", "user", "2030-01-01T10:00:00.000Z", {"createdBy": "user", "text": "Yes ship it."}),
            ("m-unmarked", "t-1", "user", "2030-01-01T10:01:00.000Z", {"text": "Older message."}),
            ("m-agent", "t-1", "user", "2030-01-01T10:02:00.000Z", {"createdBy": "agent", "text": "Agent summary."}),
            ("m-system", "t-1", "user", "2030-01-01T10:02:30.000Z", {"createdBy": "system", "text": "Automatic handoff."}),
            (voice_prev, "t-2", "user", "2030-01-01T10:03:00.000Z", {"createdBy": "agent", "text": "First spoken ask."}),
            (voice_cur, "t-2", "user", "2030-01-01T10:04:00.000Z", {"createdBy": "agent", "text": "Second spoken ask."}),
        ])
        msgs, _ = words_check.read_t3_messages([("t-1", "m-owner"), ("t-1", "m-unmarked"), ("t-2", voice_cur)], home=str(db_home), sign_in=secret)
        self.assertEqual([(m["message_id"], m["who"], m["text"]) for m in msgs], [
            ("m-owner", "owner", "Yes ship it."),
            ("m-unmarked", "cannot_tell", "Older message."),
            (voice_cur, "owner", "Second spoken ask."),
        ])
        formatted = words_check.format_owner_messages(msgs)
        self.assertIn("user (unverified)]\nOlder message.", formatted)
        self.assertEqual(msgs[0]["context"]["text"], "Ready?")
        self.assertEqual(msgs[2]["context"]["who"], "owner")

        for label, ptrs, code in (
            ("empty pointers", [], "missing-pointers"),
            ("missing message", [("t-1", "no-such")], "message-not-found"),
            ("wrong thread", [("t-other", "m-owner")], "message-wrong-thread"),
            ("assistant role", [("t-1", "m-prev")], "message-wrong-role"),
            ("untrusted agent", [("t-1", "m-agent")], "agent-authored-message"),
            ("system message", [("t-1", "m-system")], "system-authored-message"),
        ):
            with self.subTest(label=label):
                with self.assertRaises(words_check.CheckError) as ctx:
                    words_check.read_t3_messages(ptrs, home=str(db_home), sign_in=secret)
                self.assertEqual(ctx.exception.code, code)

        with self.assertRaises(words_check.CheckError) as missing_store:
            words_check.read_t3_messages([("t-1", "m-owner")], home=str(self.root / "no-t3"), sign_in=secret)
        self.assertEqual(missing_store.exception.code, "t3-store-missing")

    def test_log_replays_actions_faults_and_usage_without_owner_text(self):
        self.run_check("--item", "WORK-1", "--caller", "replay-1", "--text-stdin", stdin_text="Keep the one-command off switch.")
        self.run_check("--item", "WORK-1", "--caller", "replay-2", "--text-stdin", stdin_text="Keep the one-command off switch.", RUNNER_FAIL="1")
        rows = self.log_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(1 for r in rows if r["outcome"] == "reader-error"), 1)
        self.assertEqual(sum(r["cost_usd"] or 0.0 for r in rows), 0.0812)
        self.assertTrue(all(isinstance(r["seconds"], (int, float)) and r["ts"].endswith("Z") for r in rows))
        self.assertNotIn("one-command off switch", self.log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
