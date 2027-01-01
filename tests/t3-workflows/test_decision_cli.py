#!/usr/bin/env python3
"""The decision commands, black box, against a fake t3 (DECISION_T3_BIN): decision-answer, decision-open, decision-close and `change intent --ask`.

Every test writes its log and state to a temp folder, never to the real ~/.local/state.

    python3 tests/t3-workflows/test_decision_cli.py
"""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SUPPORT = REPO / "tests/support"
if str(SUPPORT) not in sys.path:
    sys.path.insert(0, str(SUPPORT))
import inproc  # noqa: E402
import t3_store  # noqa: E402
import urllib.parse

PLANE_ITEM = REPO / "dot_local/bin/executable_plane-item"
SEAT_MODELS = REPO / "dot_local/bin/executable_seat-models"
SEAT_FIXTURE = REPO / "tests/seat-models/fixtures/seat-models.json"
SEAT_POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"
PLANE_KEY = "plane_api_NOT_A_REAL_KEY"
PLANE_PROJ = "11111111-2222-3333-4444-555555555555"
PLANE_BASE = "/api/v1/workspaces/personal/projects/"

ANSWER = REPO / "dot_local/bin/executable_decision-answer"
OPEN = REPO / "dot_local/bin/executable_decision-open"
CHANGE = REPO / "dot_local/bin/executable_change"
_loader = importlib.machinery.SourceFileLoader("decision_open_under_test", str(OPEN))
OPEN_MODULE = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(OPEN_MODULE)

# What a fake t3 does: it logs its argv and stdin as one JSON line, then prints FAKE_REPLY (stdout), FAKE_ERR (stderr) and exits FAKE_EXIT.
FAKE_HEADER = """#!{python}
import json, os, sys
_stdin = sys.stdin.read()
with open(os.environ["FAKE_T3_LOG"], "a", encoding="utf-8") as _log:
    _log.write(json.dumps({{"argv": sys.argv[1:], "stdin": _stdin}}) + "\\n")
"""
FAKE_REPLY = """sys.stdout.write(os.environ.get("FAKE_REPLY", ""))
sys.stderr.write(os.environ.get("FAKE_ERR", ""))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""

CARD = {
    "runId": "run-1", "name": "decision",
    "request": {
        "title": "k1: Merge PR 12?",
        "data": {
            "key": "k1", "decision": "Merge PR 12?", "recommendation": "merge",
            "choices": [
                {"value": "pick", "description": "a fine one"},
                {"value": "merge", "description": "   ", "requireReason": True},
                "other",
                {"value": "bare"},
                {"value": "nodesc", "description": None},
                "plain",
                {"value": "reasoned", "description": "with words", "requireReason": True},
            ],
        },
        "links": [{"label": "PR", "url": "https://example.test/pr/12"}, {"url": "https://example.test/no-label"}],
    },
}
BACKGROUND = "2026-01-01 Order search took 3 minutes. The new index is untested."
STORY = {
    "what": "Order search indexes store receipts so queries finish in under a second.",
    "happened": "2026-01-01 Order search took 3 minutes during peak load.",
    "his_words": "he has not said anything on this, looked in Main chat and Plane",
    "today": "The new index is built on the branch and untested in production.",
}
DIGEST = {"context": "Search took three minutes and needs a faster index."}
OPTIONS = [{"value": "yes", "description": "Install the index"}, {"value": "no", "description": "Keep the slow search"}]
PAYLOAD = { "story": STORY, "key": "k1", "decision": "Merge PR 12?", "recommendation": "merge", "digest": DIGEST, "choices": OPTIONS, "replyThreadId": "reply-thread", "urgent": False}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="decision-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "decision-cli.jsonl"
        self.calls = self.tmp / "t3-calls.jsonl"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("DECISION_T3_BIN", "T3CODE_CLI_PATH", "AGENT_COORDINATOR_THREAD_ID", "DECISION_CLI_LOG", "XDG_STATE_HOME")}
        self.env.update(T3CODE_HOME=str(self.tmp / ".t3"), DECISION_CLI_LOG=str(self.log), XDG_STATE_HOME=str(self.tmp / "state"), FAKE_T3_LOG=str(self.calls))
        self.t3 = self.fake_t3(FAKE_REPLY)
        self.env["DECISION_T3_BIN"] = str(self.t3)
        # open-items --match stands in as "no open gate" (decision-open checks for a duplicate before it starts a card); nothing reaches host state.
        self.open_items = self.tmp / "open-items-stub"
        self.open_items.write_text(f"#!{sys.executable}\n" + 'import sys\nsys.stdout.write("{}\\n")\n', encoding="utf-8")
        self.open_items.chmod(0o755)
        self.env["OPEN_ITEMS_BIN"] = str(self.open_items)

        self.publisher()
        self.env["SEAT_MODELS_BIN"] = "/bin/false"

    def publisher(self):
        publish = self.tmp / "shartifact-publish"
        publish.write_text("#!/bin/sh\ncat > \"$XDG_STATE_HOME/published-record\"\necho https://shartifacts.example.org/view/record\n")
        publish.chmod(0o755)
        self.env["PATH"] = str(self.tmp) + os.pathsep + os.environ["PATH"]

    def fake_t3(self, body, name="t3", prefix=""):
        path = self.tmp / name
        path.write_text(FAKE_HEADER.format(python=sys.executable) + prefix + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_cmd(self, script, args=(), stdin="", env=None, real=False):
        e = dict(self.env)
        for key, value in (env or {}).items():
            if value is None:
                e.pop(key, None)
            else:
                e[key] = value
        if real:
            return subprocess.run([sys.executable, str(script), *args], input=stdin, capture_output=True, text=True, env=e, timeout=120)
        return inproc.run(script, *args, input=stdin, env=e, timeout=120, isolated=False, bytecode=False)

    def records(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def last(self):
        return self.records()[-1]

    def t3_calls(self):
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()] if self.calls.exists() else []

    def replies(self, stdout="", code=0, stderr=""):
        return {"FAKE_REPLY": stdout, "FAKE_EXIT": str(code), "FAKE_ERR": stderr}


class Answer(Base):
    def send(self, *extra, choice="pick", stdin="", env=None, real=False):
        return self.run_cmd(ANSWER, ["send", "--run", "run-1", "--wait", "decision", "--id", "ans-run-1-1", "--choice", choice, *extra],
                            stdin=stdin, env=env, real=real)

    def test_list_prints_each_card_with_its_choices_descriptions_reasons_other_and_links(self):
        r = self.run_cmd(ANSWER, ["list"], env=self.replies(json.dumps([CARD, {"runId": "r9", "name": "n9"}])))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("runId: r9   name: n9", r.stdout, "a card without a request shows (none), it does not crash")
        for line in ("1. k1: Merge PR 12?", "Recommendation: merge", "     - pick: a fine one", "     - merge (needs a reason)",
                     "     - other (say what you want, needs a reason)", "     - bare", "     - nodesc", "     - plain",
                     "     - reasoned: with words (needs a reason)", "     - PR: https://example.test/pr/12", "     - https://example.test/no-label",
                     "runId: run-1   name: decision"):
            self.assertIn(line, r.stdout)
        self.assertNotIn("None", r.stdout)
        self.assertNotIn(" - :", r.stdout)
        self.assertEqual(self.last()["outcome"], "ok")

    def test_list_says_nothing_is_open_for_an_empty_list(self):
        r = self.run_cmd(ANSWER, ["list"], env=self.replies("[]"))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Nothing is open."))
        self.assertEqual(self.last()["outcome"], "empty")

    def test_has_key_is_0_when_open_and_2_when_not(self):
        cards = self.replies(json.dumps([CARD]))
        hit = self.run_cmd(ANSWER, ["list", "--has-key", "k1"], env=cards)
        miss = self.run_cmd(ANSWER, ["list", "--has-key", "k9"], env=cards)
        empty = self.run_cmd(ANSWER, ["list", "--has-key", "k1"], env=self.replies("[]"))
        self.assertEqual((hit.returncode, miss.returncode, empty.returncode), (0, 2, 2))
        self.assertEqual([self.records()[i]["outcome"] for i in (0, 1, 2)], ["ok", "not-open", "not-open"])

    def test_a_t3_failure_or_bad_output_fails_closed_for_list_and_has_key(self):
        bad = [
            ("t3 exits 1", self.replies("[]", code=1, stderr="boom")),
            ("t3 prints no JSON", self.replies("not json")),
            ("t3 prints an object, not an array", self.replies("{}")),
            ("t3 prints nothing", self.replies("")),
            ("t3 cannot start", {"DECISION_T3_BIN": str(self.tmp / "missing-t3")}),
        ]
        for what, env in bad:
            for args in (["list"], ["list", "--has-key", "k1"]):
                with self.subTest(what=what, args=args):
                    r = self.run_cmd(ANSWER, args, env=env)
                    self.assertEqual(r.returncode, 1, "fail closed: never 0 (empty) and never 2 (not open)")
                    self.assertEqual(self.last()["outcome"], "cli-error")
                    self.assertIn("decision-answer:", r.stderr)

    def test_a_delivered_answer_exits_0_and_prints_the_word(self):
        for word in ("Delivered.", "Already delivered."):
            with self.subTest(word=word):
                r = self.send(env=self.replies(word + "\n"))
                self.assertEqual((r.returncode, r.stdout.strip()), (0, word))
                self.assertEqual(self.last()["outcome"], "ok")

    def test_a_kept_answer_exits_3_and_prints_the_kept_line(self):
        r = self.send(env=self.replies("Kept until a run waits for it.\n"))
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "Kept until a run waits for it."))
        self.assertEqual(self.last()["outcome"], "kept-not-delivered")

    def test_any_other_output_on_exit_0_is_a_cli_error(self):
        for text in ("Something else.\n", ""):
            with self.subTest(text=text):
                r = self.send(env=self.replies(text))
                self.assertEqual(r.returncode, 1)
                self.assertEqual(self.last()["outcome"], "cli-error")

    def test_refusals_are_input_refused_and_other_failures_are_cli_errors(self):
        for text in ("the choice does not fit what the run offers", "a reason is needed: needs a reason", "value is not valid JSON"):
            with self.subTest(refusal=text):
                r = self.send(env=self.replies(code=1, stderr=text))
                self.assertEqual(r.returncode, 1)
                self.assertEqual(self.last()["outcome"], "input-refused")
                self.assertIn(text, r.stderr)
        r = self.send(env=self.replies(code=1, stderr="Thread was not found."))
        self.assertEqual((r.returncode, self.last()["outcome"]), (1, "cli-error"))
        r = self.send(env={"DECISION_T3_BIN": str(self.tmp / "missing-t3")})
        self.assertEqual((r.returncode, self.last()["outcome"]), (1, "cli-error"))

    def test_the_reason_comes_from_stdin_only_and_reaches_t3_byte_for_byte(self):
        marker = self.tmp / "injected"
        note = "it's \"quoted\" $(touch %s) `touch %s`\\slash\nsecond line\n" % (marker, marker)
        r = self.send("--reason-stdin", stdin=note, env=self.replies("Delivered.\n"), real=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(marker.exists(), "the reason is data, never run")
        argv = self.t3_calls()[0]["argv"]
        self.assertEqual(argv[:8], ["workflow", "signal", "--run", "run-1", "--wait", "decision", "--id", "ans-run-1-1"])
        self.assertEqual(json.loads(argv[8]), {"choice": "pick", "reason": note[:-1]}, "one trailing newline is dropped, the rest kept")
        self.assertTrue(self.last()["has_reason"])
        self.assertNotIn("quoted", self.log.read_text(encoding="utf-8"), "the log never holds the reason")
        self.send("--reason-stdin", stdin="a\n\n", env=self.replies("Delivered.\n"), real=True)
        self.assertEqual(json.loads(self.t3_calls()[1]["argv"][8])["reason"], "a\n")

    def test_without_reason_stdin_no_reason_is_sent(self):
        self.send(env=self.replies("Delivered.\n"))
        self.assertEqual(json.loads(self.t3_calls()[0]["argv"][8]), {"choice": "pick"})
        self.assertFalse(self.last()["has_reason"])

    def owner_message(self, mid, by="user", thread="main", text="Yes"):
        self.env["HOME"] = str(self.tmp)
        workflows = self.tmp / ".t3/workflows"
        workflows.mkdir(parents=True, exist_ok=True)
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "main"')
        t3_store.add(self.tmp / ".t3", "orchestration_v2_projection_messages", message_id=mid, thread_id=thread,
                     role="user", created_at="2026-01-01T00:00:00Z",
                     payload_json=json.dumps({"createdBy": by, "creationSource": "web", "text": text}))

    def test_match_actual_numbered_post_before_signalling(self):
        import runpy
        fleet = ANSWER.with_name("executable_fleet-view")
        fv = runpy.run_path(str(fleet))
        self.owner_message("reply", text="205 no, 206 pick")
        state = self.tmp / "ops"
        self.env.update(T3CODE_THREAD_ID="main", FLEET_VIEW_STATE=str(state),
                        FLEET_VIEW_NOW="2025-12-30T00:00:00Z", FLEET_VIEW_OPEN_ITEMS=str(self.open_items),
                        FLEET_VIEW_UNREAD_RESULTS="unused", FAKE_REPLY="Delivered.")
        (state / "check-ins").mkdir(parents=True)
        (state / "main-thread-id").write_text("main")
        row = dict(runId="dec-run-1", name="decision", kind="card", replyThreadId="recipient",
                   askedAt="2025-12-29T00:00:00Z", question="Choose a home?", choices=[
                       dict(value="pick", description="Stay"), dict(value="move", description="Move"),
                       dict(value="both", description="Use both")])

        def batch(entry, paragraphs=None):
            need = dict(fv["need_of"](entry, paragraphs), n=206)
            shot = dict(utc=self.env["FLEET_VIEW_NOW"], id="s", needs=[need])
            (state / "check-ins/main.json").write_text(json.dumps(shot))
            result = self.run_cmd(fleet, ["--batch", "1"], real=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        def post(text, minute):
            t3_store.add(self.tmp / ".t3", "orchestration_v2_projection_messages",
                         message_id=f"post-{minute}", thread_id="main", role="assistant",
                         created_at=f"2025-12-31T12:{minute:02}:00Z", payload_json=json.dumps({"text": text}))

        def live(entry):
            self.open_items.write_text("#!/bin/sh\ncat <<'EOF'\n" + json.dumps([entry]) + "\nEOF\n")

        def send():
            return self.run_cmd(ANSWER, ["send", "--run", row["runId"], "--wait", "decision",
                                         "--choice", "pick", "--owner-message", "reply", "--number", "206"], real=True)

        body = batch(row)
        live(row)
        self.assertNotEqual(send().returncode, 0)
        self.assertNotEqual(self.send("--owner-message", "reply", real=True).returncode, 0)
        self.assertNotEqual(self.send("--owner-message", "reply", "--number", "207", real=True).returncode, 0)
        for minute, text in enumerate([body.rsplit("\n", 1)[0], body.replace("Choose", "Leave"),
                                       body + "\n- extra", body + "\n" + body]):
            post(text, minute)
            self.assertNotEqual(send().returncode, 0)
        self.assertEqual(self.last()["number"], 206)
        self.assertIn("Cannot match", self.last()["error"])
        alternative = "## 206.\n" + fv["guard"].owner_facing_card_text(body)
        self.assertTrue(fv["guard"]._matches_block(alternative, body, 206))
        for ending in ("---", "Deadline tomorrow", "**To answer:** give the numbers.",
                       'Reply "yes to all" for 205 and 206.'):
            self.assertTrue(fv["guard"]._matches_block(body + "\n" + ending, body, 206), ending)
        self.assertFalse(fv["guard"]._matches_block(body + "\n# More\n- extra", body, 206))
        self.assertNotEqual(self.run_cmd(ANSWER, ["send", "--run", row["runId"], "--wait", "decision",
                                                "--choice", "pick", "--id", "direct"], real=True).returncode, 0)
        paragraph = ("**Choose a home?**\n\nContext.\n\n- **Pick:** Stay\n- **Move:** Move\n"
                     "- **Both:** Use both\n- **Advice:** Stay\n\n[Full record](https://example.test)")
        paragraphs = state / "card-paragraphs.json"
        for minute, prepared in enumerate((paragraph.replace("- **Both:** Use both\n", ""), paragraph), 4):
            saved = {row["runId"]: prepared}
            post(batch(row, saved), minute)
            paragraphs.write_text(json.dumps(saved if minute == 4 else {row["runId"]: paragraph.replace("Context", "Correction")}))
            self.assertNotEqual(send().returncode, 0)
            self.assertIn("incomplete" if minute == 4 else "changed", self.last()["error"])
        paragraphs.unlink()
        post("**205. Question**\nMissing choices.\n\n" + body + "\n\n**To answer:** give the numbers.", 6)
        self.assertNotEqual(self.send("--owner-message", "reply", "--number", "205", real=True).returncode, 0)
        for change in (dict(runId="another"), dict(name="gate"), dict(replyThreadId="other"),
                       dict(question="Changed?"), dict(choices=row["choices"][:-1]),
                       dict(choices=[dict(row["choices"][0], requireReason=True), *row["choices"][1:]])):
            live(dict(row, **change))
            self.assertNotEqual(send().returncode, 0)
        self.assertFalse(self.calls.exists())
        batch(dict(row, name="approve-plan", kind="gate", question="Approve the plan?"))
        gate = self.run_cmd(ANSWER, ["send", "--run", row["runId"], "--wait", "approve-plan",
                                     "--choice", "pick", "--id", "old-command"], real=True)
        self.assertIn("numbered", gate.stderr)
        self.assertFalse(self.calls.exists())
        live(row)
        self.env["FLEET_VIEW_NOW"] = "2025-12-31T13:00:00Z"
        batch(dict(row, runId="unposted", replyThreadId="other"))
        lookup = self.run_cmd(fleet, ["--item", "206", "--owner-message", "reply"], real=True)
        self.assertIn("--run 'dec-run-1'", lookup.stdout, lookup.stderr)
        self.assertIn("--number 206", lookup.stdout)
        for _ in range(2):
            result = send()
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call["argv"][3] for call in self.t3_calls()], ["dec-run-1"])

        import test_decision
        test_decision.scenario("priority", "const numberedSignals=" + json.dumps(self.t3_calls()) + ";" + r"""
fresh();
const started = await sim.start('k1', base({replyThreadId:'recipient',decision:'Choose a home?',choices:['pick','move','both']}));
for (const {argv} of numberedSignals) {
  same(argv[3], started.runId, 'original run');
  await sim.signal(argv[3], argv[5], argv[7], argv[8]);
}
same(toThread('recipient').map(c => c.stdin), ['Decision k1: pick.' + BY], 'one answer to original recipient');
same(sim.questions('decision').length, 0, 'closed');
""")

    def test_prior_posts_decide_between_direct_and_numbered_routes(self):
        import runpy
        fleet = ANSWER.with_name("executable_fleet-view")
        fv = runpy.run_path(str(fleet))
        self.owner_message("before", text="Yes, use the keyboard.")
        state = self.tmp / "ops"
        self.env.update(T3CODE_THREAD_ID="main", FLEET_VIEW_STATE=str(state),
                        FLEET_VIEW_NOW="2025-12-30T00:00:00Z", FLEET_VIEW_OPEN_ITEMS=str(self.open_items),
                        FAKE_REPLY="Delivered.")
        (state / "check-ins").mkdir(parents=True)
        (state / "main-thread-id").write_text("main")
        (state / "card-numbers.json").write_text(json.dumps({"by_run": {"run-1": 206}}))
        for wait in ("decision", "approve-plan"):
            old = self.run_cmd(ANSWER, ["send", "--run", "run-1", "--wait", wait,
                                        "--choice", "pick", "--id", "old"], real=True)
            self.assertNotEqual(old.returncode, 0)
            self.assertEqual((self.last()["run_id"], self.last()["wait"], self.last()["numbers"]),
                             ("run-1", wait, [206]))
            self.assertIn("numbered", self.last()["error"])
        self.assertFalse(self.calls.exists())
        rows = [dict(runId=f"run-{i}", name="decision", kind="card", replyThreadId=f"desk-{i}",
                     askedAt="2025-12-29T00:00:00Z", question=q, card_key=f"land-intent-{i}",
                     choices=[dict(value="approve", description="Apply."), dict(value="reject", description="Leave.")])
                for i, q in enumerate(("Enable keyboard shortcuts?", "Make text readable?"), 1)]
        self.open_items.write_text("#!/bin/sh\ncat <<'EOF'\n" + json.dumps(rows) + "\nEOF\n")
        shot = dict(utc=self.env["FLEET_VIEW_NOW"], id="s", needs=[
            dict(fv["need_of"](row), n=n) for n, row in enumerate(rows, 206)])
        (state / "check-ins/main.json").write_text(json.dumps(shot))
        batch = self.run_cmd(fleet, ["--batch", "2"], real=True)
        self.assertEqual(batch.returncode, 0, batch.stderr)
        before = self.send("--owner-message", "before", choice="approve", real=True)
        self.assertEqual(before.returncode, 0, before.stderr)

        def post(text, minute):
            t3_store.add(self.tmp / ".t3", "orchestration_v2_projection_messages",
                         message_id=f"post-{minute}", thread_id="main", role="assistant",
                         created_at=f"2025-12-31T12:{minute:02}:00Z", payload_json=json.dumps({"text": text}))

        def attempt(mid, reply, n, ok):
            self.owner_message(mid, text=reply)
            lookup = self.run_cmd(fleet, ["--item", str(n), "--owner-message", mid], real=True)
            self.assertEqual(lookup.returncode == 0, ok, (mid, lookup.stderr))
            result = self.run_cmd(ANSWER, ["send", "--run", f"run-{n-205}", "--wait", "decision",
                                          "--number", str(n), "--owner-message", mid, "--choice", "approve"], real=True)
            self.assertEqual(result.returncode == 0, ok, (mid, result.stderr))

        post('"Yes to all" covers 206 and 207.\n' + batch.stdout +
             '\nReply "yes to all", or for example "yes to all, 40 no, 97 yes".\n'
             '# Unread results and answers\n1. Finished.\n- **Backups:** Done.\n207. Another result.', 1)
        attempt("denial", "I did not say yes to all.", 206, False)
        attempt("correction", "Don't approve all, I meant one.", 207, False)
        attempt("retracted", "Yes to all, no, I did not mean that.", 206, False)
        attempt("ambiguous", "Yes", 206, False)
        attempt("wrong", "keyboard, yes", 207, False)
        attempt("subject", "keyboard, yes", 206, True)
        attempt("subject2", "readable yes", 207, True)
        attempt("group", "Yes to all.", 207, True)
        attempt("followup", "Yes to all. Things not merging, why?", 207, True)
        attempt("except", "Yes to all except 206", 206, False)
        attempt("last", "207 yes", 207, True)
        self.assertNotEqual(self.send("--owner-message", "subject", choice="approve", real=True).returncode, 0)
        one = self.run_cmd(fleet, ["--clarify", "206"], real=True)
        post(one.stdout, 2)
        attempt("plain", "yes, let's go with your advice", 206, True)
        attempt("spoken", "yes", 206, True)
        self.assertEqual(len(self.t3_calls()), 8)

    def test_group_and_spoken_answers(self):
        import runpy
        guard = runpy.run_path(str(ANSWER.with_name("executable_fleet-view")))["guard"]
        for reply, n in [("Eleven, yes.", 11), ("number two, yes", 2), ("yes to 206", 206), ("approve 206", 206)]:
            self.assertTrue(guard.names_number(reply, n))
        self.owner_message("direct", text="yes, 2 weeks is fine")
        self.assertEqual(self.send("--owner-message", "direct", env=self.replies("Delivered."), real=True).returncode, 0)
        post = 'Reply "yes to all" for 69, 80 and 40.'
        need = dict(identity={"card_key": "normal"}, n=80, choices=[dict(value="approve")])
        self.assertEqual(guard.group_choice(post, need, "yes to all"), "approve")
        self.assertIsNone(guard.group_choice(post, dict(need, n=70), "yes to all"))
        ranged = '**"Yes to all"** takes my advice on 69, 78–82 and 90.\nReply "yes to all, 40 no".'
        self.assertEqual(guard.group_choice(ranged, need, "yes to all"), "approve")
        self.assertIsNone(guard.group_choice(ranged, dict(need, n=40), "yes to all"))
        self.assertTrue(guard.addressed_by_words("**206. Question**\nMerge?", "merge anyway", 206))
        self.assertFalse(guard.names_number("Two hundred and four, no", 2))
        self.assertIsNone(guard.group_choice(post, need, "approve all"))
        need["identity"]["card_key"] = "land-intent-example"
        self.assertEqual(guard.group_choice(post, need, "approve all"), "approve")
        need["choices"][0]["requireReason"] = True
        self.assertIsNone(guard.group_choice(post, need, "yes to all"))

    def test_approval_requires_its_message_before_sending(self):
        for choice in ("approve", "override"):
            r = self.send(choice=choice, env=self.replies("Delivered."), real=True)
            self.assertIn("--owner-message", r.stderr)
            self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.calls.exists())

    def test_bad_owner_message_never_signals_and_corrected_id_works(self):
        self.owner_message("m1")
        self.owner_message("m2", thread="elsewhere")
        for mid in ("m1 | 2026-12-26T03:07:53.707Z", "missing", "m2"):
            r = self.send("--owner-message", mid, choice="approve", env=self.replies("Delivered."), real=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("--owner-message", r.stderr)
            self.assertFalse(self.calls.exists())
            self.assertEqual(self.last()["outcome"], "input-refused")
            self.assertIn("--owner-message", self.last()["error"])
        self.assertEqual(self.send("--owner-message", "m1", choice="approve", env=self.replies("Delivered."), real=True).returncode, 0)
        self.assertEqual(len(self.t3_calls()), 1)
        signal = json.loads(self.t3_calls()[0]["argv"][-1])
        home = self.tmp / ".t3"
        question = dict(key="k", decision="Accept?", choices=["approve", "reject"])
        t3_store.add(home, "workflow_runs", run_id="run-1", workflow="decision", status="completed",
                     input_json=json.dumps(question), result_json=json.dumps(dict(key="k", choice="approve", outcome="answered")))
        t3_store.add(home, "workflow_steps", run_id="run-1", name="decision", status="completed",
                     result_json=json.dumps(dict(signal, answeredBy="Main", answeredAt="2026-01-02T00:00:00Z")))
        script = REPO / "dot_local/share/agent-harness/workflow_clients/land-evidence.py"
        result = subprocess.run([sys.executable, str(script), "card", "run-1"], env=self.env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout)["answeredBy"], "Main")

    def test_the_log_names_the_owners_assistant_and_t3_gets_the_full_message_id(self):
        spoken, typed = "message:mcp:client%3Amade-up-sign-in:thread-send:m1", "0f0f0f0f-0000-4000-8000-000000000001"
        self.owner_message(spoken, "agent")
        self.owner_message(typed)
        config = self.tmp / ".config/agent-harness"
        config.mkdir(parents=True)
        (config / "owner-sign-in").write_text("made-up-sign-in")
        for sent, logged in ((spoken, "message:mcp:client%3Aowner's assistant:thread-send:m1"), (typed, typed)):
            self.assertEqual(self.send("--owner-message", sent, env=self.replies("Delivered.")).returncode, 0)
            self.assertEqual(self.last()["owner_message"], logged)
            self.assertEqual(json.loads(self.t3_calls()[-1]["argv"][-1])["ownerMessage"], sent)
        self.assertNotIn("made-up-sign-in", self.log.read_text(encoding="utf-8"))

    def test_a_usage_error_exits_64_and_is_logged(self):
        r = self.run_cmd(ANSWER, ["send", "--run", "run-1"])
        self.assertEqual(r.returncode, 64)
        self.assertEqual(self.last()["outcome"], "usage-error")
        self.assertEqual(self.t3_calls(), [], "t3 is not called for a bad call")

    def test_t3_can_be_found_by_t3code_cli_path_or_on_path(self):
        env = {"DECISION_T3_BIN": None, "T3CODE_CLI_PATH": str(self.t3), "FAKE_REPLY": "[]"}
        self.assertEqual(self.run_cmd(ANSWER, ["list"], env=env, real=True).stdout.strip(), "Nothing is open.")
        env = {"DECISION_T3_BIN": None, "T3CODE_CLI_PATH": None, "PATH": str(self.tmp), "FAKE_REPLY": "[]"}
        self.assertEqual(self.run_cmd(ANSWER, ["list"], env=env, real=True).stdout.strip(), "Nothing is open.")

    def test_an_unwritable_log_warns_once_and_keeps_the_exit_code(self):
        r = self.run_cmd(ANSWER, ["list"], env={"DECISION_CLI_LOG": "/dev/null/decision-cli.jsonl", "FAKE_REPLY": "[]"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "Nothing is open.")
        self.assertEqual(r.stderr.count("could not write the call log"), 1)

    def test_help_exits_0_and_logs_nothing(self):
        r = self.run_cmd(ANSWER, ["--help"])
        self.assertEqual(r.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_with_no_log_path_set_the_log_goes_under_the_state_dir(self):
        r = self.run_cmd(ANSWER, ["list"], env={"DECISION_CLI_LOG": None, "FAKE_REPLY": "[]"})
        self.assertEqual(r.returncode, 0, r.stderr)
        default = Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "decision-cli.jsonl"
        self.assertEqual(len(default.read_text(encoding="utf-8").splitlines()), 1)


class Open(Base):
    def open(self, stdin=json.dumps(PAYLOAD), env=None, real=False):
        return self.run_cmd(OPEN, stdin=stdin, env=env, real=real)

    def test_new_question_needs_context_and_consequences(self):
        for broken in [dict(PAYLOAD, digest=None), dict(PAYLOAD, choices=["yes", "no"]),
                       dict(PAYLOAD, digest={"question":"Different?", **DIGEST})]:
            r = self.open(json.dumps(broken))
            self.assertEqual(r.returncode, 64, r.stderr)
        self.assertEqual(self.t3_calls(), [])

    def test_retry_reads_the_key_before_publishing(self):
        home = self.tmp / "t3-home"
        t3_store.add(home, "workflow_runs", run_id="existing", workflow="decision", status="waiting",
                     idempotency_key="k1", result_json=None)
        result = self.open(env={**self.replies("{}"), "T3CODE_HOME": str(home)}, real=True)
        self.assertFalse((self.tmp / "state/published-record").exists())
        self.assertEqual(result.stdout.strip(), "Card open: run existing.")
        self.assertEqual(self.t3_calls(), [])

    def test_custom_label_travels_with_the_answer_value(self):
        card = dict(PAYLOAD, digest=dict(DIGEST, labels={"fix-forward": "Repair now"}),
                    choices=[{"value": "fix-forward", "description": "Keep the release running"}])
        result = self.open(stdin=json.dumps(card), env=self.replies(json.dumps({"id": "run-1", "status": "waiting"})))
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = json.loads(self.t3_calls()[0]["argv"][7])
        self.assertIn("**Repair now:** Keep the release running", sent["readerText"])
        self.assertEqual(sent["choices"], [{"value": "fix-forward", "description": "Repair now — Keep the release running"}])

    def test_linked_question_is_the_result_and_never_opens_on_the_host(self):
        home = self.tmp / ".t3"
        t3_store.add(home, "workflow_runs", run_id="local-card", workflow="decision", status="waiting",
                     idempotency_key=PAYLOAD["key"], result_json=None)
        for thread in ("local", "job", "other"):
            source = {} if thread == "local" else {"delegatedFrom": {"environmentId": "desktop", "threadId": "parent"}}
            t3_store.add(home, "orchestration_v2_projection_threads", thread_id=thread, payload_json=json.dumps(source))
        (home / "userdata/environment-id").write_text("host")
        env = dict(STEWARD_HOSTNAME="agent-host", ASK_OWNER_T3_DB=str(home / "userdata/statev2.sqlite"))
        def ask(job):
            return self.run_cmd(OPEN, ["--separate"], stdin=json.dumps(dict(PAYLOAD, mainThreadId="wrong")),
                                env=dict(env, T3CODE_THREAD_ID=job), real=True)
        first = ask("job")
        self.assertEqual(first.returncode, 1)
        self.assertIn("End your turn", first.stderr)
        instruction, raw = first.stdout.splitlines()
        data = json.loads(raw)
        self.assertEqual(data, dict(PAYLOAD, replyThreadId="parent", key=data["key"]))
        self.assertEqual(self.last()["key"], data["key"])
        self.assertIn("decision-open --separate", instruction)
        self.assertIn("environmentId host, threadId job, clientRequestId " + data["key"], instruction)
        self.assertEqual(first.stdout, ask("job").stdout)
        self.assertNotEqual(data["key"], json.loads(ask("other").stdout.splitlines()[-1])["key"])
        self.assertFalse(self.t3_calls())
        self.assertEqual(self.open(raw, self.replies(json.dumps({"id":"card", "status":"running"}))).returncode, 0)
        sent = json.loads(self.t3_calls()[0]["argv"][-1])
        visible = sent.pop("readerText")
        self.assertIn(data["decision"], visible)
        self.assertIn(data["digest"]["context"], visible)
        self.assertIn("https://shartifacts.example.org/view/record", visible)
        self.assertEqual(sent, {k: v for k, v in data.items() if k != "digest"})
        local = self.open(env=dict(env, T3CODE_THREAD_ID="local"))
        self.assertEqual(local.stdout.strip(), "Card open: run local-card.")
        self.assertEqual(len(self.t3_calls()), 1)
        fresh = self.open(json.dumps(dict(PAYLOAD, key="fresh")),
                          env=dict(env, T3CODE_THREAD_ID="local", FAKE_REPLY='{"id":"local","status":"running"}'))
        self.assertEqual(fresh.returncode, 0, fresh.stderr)
        self.assertEqual(json.loads(self.t3_calls()[1]["argv"][-1])["key"], "fresh")

    def test_unverified_parent_logs_job_and_cause_without_opening_a_card(self):
        home = self.tmp / ".t3"
        env = dict(STEWARD_HOSTNAME="agent-host", ASK_OWNER_T3_DB=str(home / "userdata/statev2.sqlite"),
                   T3CODE_THREAD_ID="job")

        def refused(cause):
            result = self.open(env=env, real=True)
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            record = self.last()
            self.assertEqual((record["job"], record["failure"], record["outcome"]), ("job", cause, "parent-unverified"))
            self.assertFalse(self.t3_calls())

        refused("database-unavailable")
        t3_store.add(home, "orchestration_v2_projection_threads", thread_id="other", payload_json="{}")
        refused("job-missing")
        source = {"delegatedFrom": {"environmentId": "desktop", "threadId": "parent"}}
        t3_store.add(home, "orchestration_v2_projection_threads", thread_id="job", payload_json=json.dumps(source))
        refused("environment-unavailable")
        (home / "userdata/environment-id").write_text("bad route")
        refused("invalid-route")

    def test_missing_quote_does_not_prevent_opening_a_correction(self):
        card = dict(PAYLOAD, correction=True)
        result = self.open(stdin=json.dumps(card), env=self.replies(json.dumps({"id": "run-1", "status": "waiting"})))
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = json.loads(self.t3_calls()[0]["argv"][7])
        self.assertIn("**Merge PR 12?**", sent.pop("readerText"))
        self.assertEqual(sent, {k:v for k,v in card.items() if k != "digest"})

    def test_the_envelope_and_the_flat_run_both_open_and_the_start_is_the_documented_command(self):
        envelope = json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}, "steps": []})
        r = self.open(env=self.replies(envelope), real=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Card open: run run-1."))
        argv = self.t3_calls()[0]["argv"]
        self.assertEqual(argv[:6], ["workflow", "start", "decision", "--key", "k1", "--json"])
        sent = json.loads(argv[7])
        self.assertIn("**Merge PR 12?**", sent.pop("readerText"))
        self.assertEqual(sent, {k:v for k,v in PAYLOAD.items() if k != "digest"})
        r = self.open(env=self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})), real=True)
        self.assertEqual((r.returncode, self.last()["outcome"]), (0, "ok"))

    def test_with_no_log_path_set_the_log_goes_under_the_state_dir(self):
        envelope = json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}, "steps": []})
        r = self.open(env={**self.replies(envelope), "DECISION_CLI_LOG": None})
        self.assertEqual(r.returncode, 0, r.stderr)
        default = Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "decision-cli.jsonl"
        self.assertEqual(len(default.read_text(encoding="utf-8").splitlines()), 1)

    def refused_question(self, card, stdin=None):
        before = len(self.t3_calls())
        r = self.open(stdin=json.dumps(card) if stdin is None else stdin)
        self.assertEqual((r.returncode, len(self.t3_calls()) - before, self.last()["outcome"], self.last()["exit"]), (64, 0, "refused-question", 64), r.stderr)
        self.assertIn("decision-open --help", r.stderr)
        return r

    def test_missing_origin_preserves_the_draft_for_its_author(self):
        bad = dict(PAYLOAD, story=dict(STORY, his_words="No link here."), choices=[{"label": "yes"}, "no"])
        refused = self.refused_question(bad)
        self.assertIn("his_words", refused.stderr)
        saved = Path(refused.stderr.split("Draft saved at ")[1].splitlines()[0])
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(saved.read_text()), bad)
        # Generic filler from #3388 must be refused
        filler_3388 = "2026-12-30 The review of change 3388 in cartwmic/dotfiles left one issue unresolved. The lead needs your decision before the change can go ahead."
        ref_filler = self.refused_question(dict(PAYLOAD, story=dict(STORY, happened=filler_3388)))
        self.assertIn("generic filler", ref_filler.stderr)
        # Valid citation link or top-level story fields open and propagate story in the workflow payload
        cited = dict(STORY, his_words='He asked ["make it fast"](t3-citation://v1/env/t1/m1).')
        top_level = {k: v for k, v in PAYLOAD.items() if k != "story"}
        top_level.update(cited)
        result = self.open(json.dumps(top_level), env=self.replies(json.dumps({"id": "r-story-1", "status": "waiting"})))
        self.assertEqual(result.returncode, 0, result.stderr)
        sent_argv = json.loads(self.calls.read_text(encoding="utf-8").splitlines()[-1])["argv"]
        sent_payload = json.loads(sent_argv[sent_argv.index("--input") + 1])
        self.assertEqual(sent_payload["story"], cited)

    def test_requires_background(self):
        for field in ("what", "happened", "his_words", "today"):
            with self.subTest(missing=field):
                bad_story = {k: v for k, v in STORY.items() if k != field}
                err = self.refused_question(dict(PAYLOAD, story=bad_story)).stderr
                self.assertIn(field, err)
        # Import stories markdown into card-paragraphs.json + card-numbers.json
        md_file = self.tmp / "stories.md"
        md_file.write_text("### Pump check <!-- a1b2c3d4 -->\nWhat it is. Today it waits.\n\n**Yes** starts it. **No** skips it.\n", encoding="utf-8")
        fake_q = json.dumps([{"runId": "a1b2c3d4deadbeef", "name": "decision"}])
        r_imp = subprocess.run(
            [sys.executable, str(REPO / "dot_local/bin/executable_decision-open"), "--import-stories", str(md_file)],
            capture_output=True, text=True,
            env={**self.env, "DECISION_T3_BIN": str(self.fake_t3(DISPATCH)), "FAKE_QUESTIONS": fake_q},
        )
        self.assertEqual(r_imp.returncode, 0, r_imp.stderr)
        stored = json.loads((Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "card-paragraphs.json").read_text(encoding="utf-8"))
        self.assertIn("Pump check", stored["a1b2c3d4deadbeef"])
        nums = json.loads((Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "card-numbers.json").read_text(encoding="utf-8"))
        self.assertEqual(nums["by_run"]["a1b2c3d4deadbeef"], 201)

    def test_a_card_with_no_recommendation_or_only_the_generic_one_is_refused_and_nothing_opens(self):
        without = {k: v for k, v in PAYLOAD.items() if k != "recommendation"}
        for card in (without, {**PAYLOAD, "recommendation": None}, {**PAYLOAD, "recommendation": "   "},
                     {**PAYLOAD, "recommendation": "Check the numbered lines and exclusions against the original request."}):
            with self.subTest(recommendation=card.get("recommendation", "missing")):
                r = self.refused_question(card)
                self.assertIn("the card has no recommendation", r.stderr)

    def test_a_first_sentence_of_120_characters_opens_and_121_is_refused_and_the_length_is_said(self):
        opened = self.replies(json.dumps({"id": "run-1", "status": "waiting", "endedAt": None}))
        ok = "Merge " + "x" * 113 + "?"
        long = "Merge " + "x" * 114 + "?"
        self.assertEqual((len(ok), len(long)), (120, 121))
        r = self.open(json.dumps({**PAYLOAD, "decision": ok}), env=opened)
        self.assertEqual((r.returncode, self.last()["outcome"]), (0, "ok"), r.stderr)
        r = self.refused_question({**PAYLOAD, "decision": long})
        self.assertIn('the first sentence of "decision" is 121 characters; the limit is 120', r.stderr)

    def test_only_the_first_sentence_of_decision_is_measured(self):
        opened = self.replies(json.dumps({"id": "run-1", "status": "waiting", "endedAt": None}))
        second = "Background: " + "word " * 60 + "end."
        r = self.open(json.dumps({**PAYLOAD, "decision": "Merge PR 12? " + second}), env=opened)
        self.assertEqual((r.returncode, self.last()["outcome"]), (0, "ok"), r.stderr)

    def match_stub(self, body):
        stub = self.tmp / "open-items-match"
        stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        stub.chmod(0o755)
        return {"OPEN_ITEMS_BIN": str(stub)}

    def workflow_rows(self):
        path = Path(self.env["XDG_STATE_HOME"]) / "agent-ops" / "workflows.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_a_card_on_an_open_gate_is_refused_with_exit_3_and_starts_no_run(self):
        env = self.match_stub("echo '{\"gate\": \"run-g:approve-plan\", \"rule\": \"item\"}'")
        r = self.open(env=env)
        self.assertEqual((r.returncode, self.t3_calls()), (3, []), r.stderr)
        self.assertIn("already has its line in Main: run-g:approve-plan", r.stderr)
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("refused-duplicate", 3))
        rows = self.workflow_rows()
        dup = next(row for row in rows if row["outcome"] == "dup-refused")
        self.assertEqual({k: dup[k] for k in ("workflow", "run", "stage", "item", "gate", "rule")},
                         {"workflow": "decision-open", "run": "run-g", "stage": "decision-open", "item": None, "gate": "run-g:approve-plan", "rule": "item"})
        self.assertTrue(all(row["utc"] and row["workflow"] and row["stage"] for row in rows))

    def test_a_card_whose_link_is_an_open_gate_link_is_refused_and_open_items_gets_the_links(self):
        seen = self.tmp / "match-stdin.json"
        env = self.match_stub(f"cat > '{seen}'\necho '{{\"gate\": \"run-g:approve-plan\", \"rule\": \"link\"}}'")
        payload = dict(PAYLOAD, links=[{"label": "PR", "url": "https://example.test/pr/12"}])
        r = self.open(stdin=json.dumps(payload), env=env)
        self.assertEqual((r.returncode, self.t3_calls()), (3, []), r.stderr)
        self.assertEqual(json.loads(seen.read_text(encoding="utf-8"))["links"], payload["links"])
        dup = next(row for row in self.workflow_rows() if row["outcome"] == "dup-refused")
        self.assertEqual((dup["rule"], dup["gate"]), ("link", "run-g:approve-plan"))
        self.assertEqual((self.last()["outcome"], self.last()["exit"]), ("refused-duplicate", 3))

    def test_separate_opens_the_card_and_writes_a_dup_override_row(self):
        env = self.match_stub("echo '{\"gate\": \"run-g:approve-plan\", \"rule\": \"item\"}'")
        r = self.run_cmd(OPEN, ["--separate"], stdin=json.dumps(PAYLOAD), env=self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})) | env)
        self.assertEqual((r.returncode, len(self.t3_calls())), (0, 1), r.stderr)
        override = next(row for row in self.workflow_rows() if row["outcome"] == "dup-override")
        self.assertEqual((override["card"], override["run"], override["stage"]), ("run-2", "run-2", "decision-open"))

    def test_a_failing_match_opens_the_card_and_writes_dup_check_error(self):
        env = self.match_stub("echo 'open-items broke' >&2; exit 1")
        r = self.open(env={**self.replies(json.dumps({"id": "run-2", "status": "running", "endedAt": None})), **env})
        self.assertEqual((r.returncode, len(self.t3_calls())), (0, 1), r.stderr)
        failed = next(row for row in self.workflow_rows() if row["outcome"] == "dup-check-error")
        self.assertEqual((failed["run"], failed["stage"], failed["item"]), (None, "decision-open", None))
        self.assertIn("open-items broke", failed["detail"])
        # the watchdog counts any outcome ending in -failed as a workflow failure; this row must not be one of them
        self.assertFalse(failed["outcome"].endswith("-failed"))

    def test_off_exits_0_and_off_undelivered_exits_1(self):
        off = json.dumps({"run": {"status": "completed", "endedAt": "2026-12-09T00:00:00Z", "result": {"outcome": "off"}}})
        r = self.open(env=self.replies(off))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.last()["outcome"], "off")
        undelivered = json.dumps({"run": {"status": "completed", "endedAt": None, "result": {"outcome": "off-undelivered"}}})
        r = self.open(env=self.replies(undelivered))
        self.assertEqual((r.returncode, self.last()["outcome"]), (1, "cli-error"))

    def test_an_ended_run_exits_2_so_the_key_is_bumped(self):
        cases = [{"status": "waiting", "endedAt": "2026-12-09T00:00:00Z"}] + [
            {"status": s, "endedAt": None} for s in ("completed", "stopped", "skipped", "cancelled")]
        for run in cases:
            with self.subTest(run=run):
                r = self.open(env=self.replies(json.dumps({"run": run})))
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("bump n", r.stderr)
                self.assertEqual(self.last()["outcome"], "already-ended")

    def test_paused_or_unknown_status_fails_closed_with_1(self):
        for status in ("paused", "queued-somewhere"):
            with self.subTest(status=status):
                r = self.open(env=self.replies(json.dumps({"run": {"status": status, "endedAt": None}})))
                self.assertEqual(r.returncode, 1)
                self.assertEqual(self.last()["outcome"], "cli-error")

    def test_a_t3_failure_or_a_reply_that_is_not_an_object_fails_closed_with_1(self):
        for env in (self.replies("{}", code=1, stderr="boom"), self.replies("not json"), self.replies("[1]"), self.replies("")):
            r = self.open(env=env)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertEqual(self.last()["outcome"], "cli-error")

    def test_bad_stdin_is_a_usage_error_64_and_t3_is_not_called(self):
        for stdin in ("not json", "[1]", json.dumps({"decision": "no key"}), json.dumps({"key": ""}), json.dumps({"key": "  "})):
            with self.subTest(stdin=stdin):
                r = self.open(stdin=stdin)
                self.assertEqual(r.returncode, 64)
                self.assertEqual(self.last()["outcome"], "usage-error")
        self.assertEqual(self.t3_calls(), [])

    def test_fix_choices(self):
        for given, want in (
            ({"label": "approve", "description": "go"}, {"value": "approve", "description": "go"}),
            ({"value": "hold", "label": "Hold it"}, {"value": "hold", "label": "Hold it"}),
            ({"value": " ", "label": "ok"}, {"value": "ok"}),
            ("no", "no"),
        ):
            with self.subTest(given=given):
                payload = {"choices": [given]}
                self.assertIsNone(OPEN_MODULE.fix_choices(payload))
                self.assertEqual(payload["choices"], [want])
        for bad in ({"description": "go"}, {"value": " "}, {"label": "***"}, "***", 3, None):
            with self.subTest(bad=bad):
                self.assertIn("choice 2 has no value", OPEN_MODULE.fix_choices({"choices": ["yes", bad]}))
        for none in ({}, {"choices": None}, {"choices": []}):
            self.assertIsNone(OPEN_MODULE.fix_choices(none), "whether there are choices at all is checked elsewhere")

    def test_the_command_starts_the_card_with_fixed_choices_and_refuses_one_with_no_value(self):
        ok = self.replies(json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}}))
        r = self.open(stdin=json.dumps(dict(PAYLOAD, choices=[{"label": "approve", "description":"Install it"}, OPTIONS[1]])), env=ok)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.t3_calls()[0]["argv"][7])["choices"], [{"value": "approve", "description":"Install it"}, OPTIONS[1]])
        r = self.open(stdin=json.dumps(dict(PAYLOAD, choices=["yes", {"description": "go"}])), env=ok)
        self.assertEqual(r.returncode, 64)
        self.assertIn("choice 2 has no value", r.stderr)
        self.assertEqual(len(self.t3_calls()), 1, "a refused card never reaches t3")

    def test_a_reply_thread_that_is_not_a_thread_id_is_refused_because_the_answer_would_be_lost(self):
        for bad in ("bad id", "%", "thread:delegated-task:command%3", "x" * 201):
            with self.subTest(bad=bad[:40]):
                r = self.open(stdin=json.dumps(dict(PAYLOAD, replyThreadId=bad)))
                self.assertEqual((r.returncode, self.t3_calls()), (64, []))
                self.assertIn("the answer would be lost", r.stderr)

    def test_the_chat_of_a_delegated_task_can_get_the_answer(self):
        chat = "thread:delegated-task:command%3Amcp%3Aab-12%3Adelegate-task%3Acd-34"
        r = self.open(stdin=json.dumps(dict(PAYLOAD, replyThreadId=chat)), env=self.replies(json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}})))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.t3_calls()[0]["argv"][7])["replyThreadId"], chat)

    def test_the_log_line_has_the_key_and_status_but_no_card_text(self):
        self.open(env=self.replies(json.dumps({"run": {"id": "run-1", "status": "waiting", "endedAt": None}})))
        rec = self.last()
        self.assertEqual((rec["cmd"], rec["action"], rec["key"], rec["run_id"], rec["t3_reply"], rec["outcome"], rec["exit"]),
                         ("decision-open", "open", "k1", "run-1", "waiting", "ok", 0))
        self.assertNotIn("Merge PR 12", self.log.read_text(encoding="utf-8"))


def decision_open():
    """The command as a module, to test its rules on their own."""
    loader = importlib.machinery.SourceFileLoader("decision_open", str(OPEN))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("decision_open", loader))
    loader.exec_module(module)
    return module


class WordsCheckOnTheCard(Base):
    """`decision-open` (for Plane items with shartifacts links) and `change intent --ask` run the fresh reader (`words_check.py`) against the board item's T3 owner messages."""
    PLAN = {**PAYLOAD, "item": "SHOP-7", "decision": "Approve the plan?", "recommendation": "Yes: keeps it small.", "choices": OPTIONS}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.state = {
            "items": [
                {"id": "item-7", "sequence_id": 7, "name": "Shop plan", "state": "s-todo",
                 "description_html": "<p>Keep it small and add an off switch.</p><p>Said: t3:thread-1/msg-2</p>"},
                {"id": "item-8", "sequence_id": 8, "name": "External ask", "state": "s-todo",
                 "description_html": "<p>External request.</p><p>Said: off-t3: GitHub issue #4</p>"},
            ],
            "comments": {},
            "artifacts": {
                "plan-ok": {"title": "Plan", "kind": "markdown", "content": "# Plan\nKeep it small and add an off switch.\n"},
                "plan-gap": {"title": "Plan", "kind": "markdown", "content": "# Plan\nKeep it small.\n"},
                "mockup": {"title": "Mockup", "kind": "markdown", "content": "# Mockup\nShows the button.\n"},
            },
        }

        class Handler(http.server.BaseHTTPRequestHandler):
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
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path.startswith("/api/artifacts/"):
                    art_id = parsed.path[len("/api/artifacts/"):].strip("/")
                    art = cls.state["artifacts"].get(art_id)
                    return self.reply(200, {"id": art_id, "revisions": [art]}) if art else self.reply(404, {"error": "not found"})
                if self.headers.get("X-API-Key") != PLANE_KEY:
                    return self.reply(403, {"detail": "bad key"})
                if parsed.path == PLANE_BASE:
                    return self.reply(200, {"results": [{"id": PLANE_PROJ, "identifier": "SHOP", "name": "Shop"}]})
                if parsed.path == PLANE_BASE + PLANE_PROJ + "/states/":
                    return self.reply(200, {"results": [{"id": "s-todo", "name": "Todo", "group": "unstarted"}]})
                if parsed.path == PLANE_BASE + PLANE_PROJ + "/issues/":
                    return self.reply(200, {"results": cls.state["items"], "next_page_results": False})
                if parsed.path.startswith(PLANE_BASE + PLANE_PROJ + "/issues/") and parsed.path.endswith("/comments/"):
                    item_id = parsed.path[len(PLANE_BASE + PLANE_PROJ + "/issues/"):].split("/")[0]
                    return self.reply(200, {"results": cls.state["comments"].get(item_id, []), "next_page_results": False})
                return self.reply(404, {"error": "no route"})

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.api_base = f"http://127.0.0.1:{self.__class__.port}"
        t3_home = self.tmp / "t3-home"
        t3_store.add(t3_home, "workflow_runs", run_id="other", workflow="decision", status="waiting", idempotency_key="different-key", result_json=None)
        t3_store.add(t3_home, "orchestration_v2_projection_messages", message_id="msg-2", thread_id="thread-1", role="user",
                     created_at="2030-01-01T10:00:00.000Z", payload_json=json.dumps({"createdBy": "user", "text": "Keep it small and add an off switch."}))
        seat_file = self.tmp / "seat-models.json"
        shutil.copy(SEAT_FIXTURE, seat_file)
        runner = self.tmp / "fake-reader.py"
        runner.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "prompt = sys.stdin.read()\n"
            "if '<text>' not in prompt: sys.stdout.write(json.dumps({'hint': 'What is the effect?'})); sys.exit(0)\n"
            "text_part = prompt.split('<text>', 1)[1].split('</text>', 1)[0]\n"
            "ok = 'off switch' in text_part.lower()\n"
            "verdict = {'loss': False, 'words': '', 'how': ''} if ok else {'loss': True, 'words': 'add an off switch', 'how': 'Drops the off switch.'}\n"
            "print(json.dumps({'result': json.dumps(verdict), 'total_cost_usd': 0.08}))\n",
            encoding="utf-8",
        )
        runner.chmod(0o755)
        self.env.update({
            "T3CODE_HOME": str(t3_home),
            "PLANE_BASE_URL": self.api_base,
            "PLANE_API_KEY": PLANE_KEY,
            "PLANE_ITEM_BIN": str(PLANE_ITEM),
            "SEAT_MODELS_BIN": str(SEAT_MODELS),
            "SEAT_MODELS_PATH": str(seat_file),
            "SEATS_POLICY_PATH": str(SEAT_POLICY),
            "SHARTIFACT_API_URL": f"{self.api_base}/api/artifacts",
            "WORDS_CHECK_RUNNER": f"{sys.executable} {runner}",
        })

    def open(self, card, args=(), real=False, open_cards=(), **fields):
        dispatch = self.fake_t3(DISPATCH)
        env = {
            "DECISION_T3_BIN": str(dispatch),
            "FAKE_START": json.dumps({"id": "run-1", "status": "waiting", "endedAt": None}),
            "FAKE_QUESTIONS": json.dumps(list(open_cards)),
        }
        return self.run_cmd(OPEN, list(args), stdin=json.dumps({**card, **fields}), env=env, real=real)

    def sent(self):
        call, = (call for call in self.t3_calls() if call["argv"][1] != "questions")
        return json.loads(call["argv"][call["argv"].index("--input") + 1])

    def checks(self):
        path = Path(self.env["XDG_STATE_HOME"]) / "agent-ops/words-check.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_readable_question_keeps_the_record_and_one_nonblocking_hint(self):
        reader = self.tmp / "fake-reader.py"
        reader.write_text(reader.read_text().replace("ok = ", "assert 'Will this help?' in prompt\nok = ").replace("print(json.dumps", "verdict['hint'] = 'Which test?'\nprint(json.dumps"))
        r = self.open(self.PLAN, decision="Will this help?", digest={"context": "One test failed."},
                      choices=[{"value": "yes", "description": "Retry"}, {"value": "no", "description": "Wait"}],
                      links=[{"label": "Plan", "url": f"{self.api_base}/view/plan-ok"}])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Which test?", r.stderr)
        self.assertEqual(len(self.checks()), 1)
        raw = self.sent()
        self.assertIn("**Will this help?**\n\nOne test failed.\n\n- **Yes:** Retry", raw["readerText"])
        self.assertNotIn(raw["story"]["happened"], raw["readerText"])
        self.assertIn(raw["story"]["happened"], (Path(self.env["XDG_STATE_HOME"]) / "published-record").read_text())

    def test_new_question_keeps_the_same_words_in_card_catch_up_and_reply(self):
        import test_decision
        result = self.open(self.PLAN, real=True, links=[], decision="Pause the copy?",
                           digest=dict(context="The last copy stopped early."))
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = self.sent()
        capture = self.tmp / "visible.json"
        test_decision.scenario("priority", "const card=" + json.dumps(sent) + ";"+ r"""
fresh();
await sim.start(card.key,card);
const request=sim.questions('decision')[0].request;
fs.writeFileSync(""" + json.dumps(str(capture)) + """,JSON.stringify({...request,choices:request.choices.map(c=>c.value),choiceDetails:request.choices}));
""")
        request = json.loads(capture.read_text())
        link = request["links"][0]
        visible = f'**{request["title"]}**\n\n{request["data"]["body"]}\n\n[{link["label"]}]({link["url"]})'
        self.assertEqual(visible, sent["readerText"])
        entry = runpy.run_path(str(REPO / "dot_local/bin/executable_open-items"))["entry"]
        card = entry(dict(name="decision", kind="decision", runId="copy", askedAt="2027-01-01T12:00:00Z", request=request), None)
        fleet = REPO / "dot_local/bin/executable_fleet-view"
        db = self.tmp / "statev2.sqlite"
        fixture = runpy.run_path(str(REPO / "tests/fleet-view/sqlite_fixture.py"))
        fixture["make_db"](db).close()
        source = self.fake_t3("print(" + repr(json.dumps([card])) + ")", name="open-items")
        env = dict(FLEET_VIEW_OPEN_ITEMS=str(source), FLEET_VIEW_T3_DB=str(db), FLEET_VIEW_OWNER_CONTEXT="0",
                   T3CODE_THREAD_ID="check", FLEET_VIEW_STATE=str(self.tmp / "state"), FLEET_VIEW_NOW="2027-01-01T13:00:00Z")
        def view(*args):
            r = self.run_cmd(fleet, args, env=env, real=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.replace("  \n", "\n")
        self.assertIn(sent["readerText"], view("--questions-only"))
        rendered = json.loads(view("--cards-json"))["cards"]
        number, = rendered
        guard = runpy.run_path(str(REPO / "dot_local/share/agent-harness/workflow_clients/main_reply_guard.py"))
        for reply in (view("--batch", "1"), view("--clarify", number)):
            self.assertIn(sent["readerText"], reply)
            self.assertEqual(guard["find_missing_cards"](reply, {int(number): rendered[number]})[:2], ([int(number)], []))

    def test_custom_choices_keep_the_cost_deadline_and_source(self):
        context = "Decide by noon Pacific. A copy costs $5. You can delete it later."
        words = "Keep my files. t3-thread://example/message"
        choices = [dict(value="later", description="Wait another day.", requireReason=True),
                   dict(value="now", description="Copy today.")]
        r = self.open(self.PLAN, links=[], digest=dict(context=context), story=dict(STORY, his_words=words),
                      choices=choices)
        self.assertEqual(r.returncode, 0, r.stderr)
        sent = self.sent()
        record = (Path(self.env["XDG_STATE_HOME"]) / "published-record").read_text()
        for text in (context, sent["decision"], sent["recommendation"], "Wait another day. Give a reason.", "Copy today."):
            self.assertIn(text, sent["readerText"])
            self.assertIn(text, record)
        for part in sent["story"].values():
            self.assertIn(part, record)

    def test_full_record_keeps_correction_warning_and_separate_background(self):
        r = self.open(self.PLAN, links=[], correction=True, original="Earlier wording.", missing="Unpriced work.",
                      background="An extra fact.")
        self.assertEqual(r.returncode, 0, r.stderr)
        record = (Path(self.env["XDG_STATE_HOME"]) / "published-record").read_text()
        for part in ("Correction. Original: Earlier wording.", "Missing: Unpriced work.", "An extra fact.", self.sent()["story"]["happened"]):
            self.assertIn(part, record)

    def test_changing_only_urgency_reuses_the_open_routine_question(self):
        first, _, _ = self.request(urgent=False)
        self.assertEqual(first.returncode, 0, first.stderr)
        original = self.sent()
        self.assertFalse(original["urgent"])
        self.calls.unlink()
        card = {"runId": "routine", "request": {"data": original}}
        again, path, _ = self.request(urgent=True, cards=[card])
        self.assertEqual(again.returncode, 0, again.stderr)
        record = json.loads(path.read_text())
        self.assertEqual("land-intent-" + record["sha256"], original["key"])
        self.assertEqual(record["card"], "routine")
        self.assertEqual(self.starts(), [])

    def test_every_question_reaches_the_catch_up_with_its_priority(self):
        import test_decision
        import test_land_workflow

        openings = ("ordinary", "custom", "correction", "build", "purchase", "irreversible", "both",
                    "objection", "small objection", "cut", "declined", "follow-up", "repair")
        deadline = "Decide by noon Pacific on 2027-01-02."
        entry = runpy.run_path(str(REPO / "dot_local/bin/executable_open-items"))["entry"]
        fleet = runpy.run_path(str(REPO / "dot_local/bin/executable_fleet-view"))
        capture = self.tmp / "questions.json"
        for urgent in (True, False):
            cards = {}
            for name in openings[:4]:
                self.calls.unlink(missing_ok=True)
                if name == "build":
                    result, _, _ = self.request(urgent=urgent, digest=dict(question="Add the switch?", context=deadline))
                else:
                    fields = dict(key=name, urgent=urgent, links=[], decision="Install the search index?", digest=dict(context=deadline))
                    if name == "custom":
                        fields["choices"] = [dict(value="later", description="Wait a day."), dict(value="now", description="Install it now.")]
                    if name == "correction":
                        fields.update(correction=True, original="Index both files?")
                    result = self.open(self.PLAN, real=True, **fields)
                self.assertEqual(result.returncode, 0, result.stderr)
                cards[name] = self.sent()
            config = json.dumps(dict(urgent=urgent, deadline=deadline, capture=str(capture)))
            test_land_workflow.Land().cut_journey("const settings=" + config + ";\n" + r"""
const results={};
const save=name=>{results[name]=questionAsked();fs.unlinkSync(file('decision'));};
const use=(name,exceptions=[],small)=>{
 const intent={...record,urgent:settings.urgent,source:name,exceptions,small,card:small?'':name,
   story:{...record.story,what:'Replace the failing disk.'},
   lines:['1. Buy a disk.','2. Erase the old disk.'],digest:{question:'Replace the disk?',context:settings.deadline},approve:'Proceed with the quoted work.'};
 intent.sha256=hashIntent(intent);
 if(!small) decision(name,question(intent),'approve','approve');
 fs.writeFileSync(path.join(dir,'intents',intent.sha256+'.json'),JSON.stringify(intent));
 data[7]={...pin(head),body:pin(head).body.replace(record.sha256,intent.sha256)};
 flush();
};
for(const [name,exceptions] of [['purchase',['spend']],['irreversible',['one-way-door']],['both',['spend','one-way-door']]]){
 use(name,exceptions);
 await reject('',/Await owner decision/,[7]);
 save(name);
}
for(const name of ['objection','small objection','changed objection']){
 const small=name==='small objection';
 use(name,[],small?{reason:'It repairs one test.',repaired:'Repaired a disk test.'}:undefined);
 reviewed(7,small?doubted([first,'declined']):doubted([first,'declined'],[second,'declined']));
 const opts={change:null};
 if(name==='changed objection'){
  command(path.join(bin,'land'),'7',settings.urgent?'--objection-routine':'--objection-urgent');
  opts.objectionUrgent=JSON.parse(fs.readFileSync(file('launch'))).objectionUrgent;
 }
 await reject('',/Await owner decision/,[7],'',opts);
 save(name);
}
use('cut'); reviewed(7,withFinding({key:'line-1'})); cut(id,'proof','No saved receipt.'); save('cut');
for(const name of ['declined','follow-up','changed settlement']){
 use(name); reviewed(7,withFinding({serious:true}));
 const change=name==='changed settlement';
 cli('settle','7',id,change?'follow-up':name,'Fix it next week.','--owner','--question','Keep this behavior as it is?',
     '--approve','Merge with this behavior','--reject','Hold and fix','--happened','2026-01-02 Reviewer flagged this.',
     '--today','Awaits your decision.',...(change?[settings.urgent?'--routine':'--urgent']:[]));
 save(name);
}
use('repair'); await reject('race',/Fix-forward/);save('repair');
fs.writeFileSync(settings.capture,JSON.stringify(results));
""")
            cards.update(json.loads(capture.read_text()))
            changed = ("changed objection", "changed settlement")
            self.assertEqual(set(cards), set(openings + changed))
            test_decision.scenario("priority", "const cards=" + json.dumps(cards) + ";\n" + r"""
const questions={};
for(const [name,card] of Object.entries(cards)){
 fresh();
 await sim.start(card.key,card);
 const request=sim.questions('decision')[0].request;
 questions[name]={...request,choices:request.choices.map(c=>c.value),choiceDetails:request.choices};
}
fs.writeFileSync(""" + json.dumps(str(capture)) + """,JSON.stringify(questions));
""")
            def need(key, request, time):
                return fleet["need_of"](entry(dict(name="decision", kind="decision", runId=key, askedAt=time,
                                                   request=request), None))
            for name, request in json.loads(capture.read_text()).items():
                with self.subTest(name=name, urgent=urgent):
                    expected = not urgent if name in changed else urgent or name in ("correction", "repair")
                    older = need("older", dict(request, data=dict(request["data"], key="older", urgent=False)), "2027-01-01T12:00:00Z")
                    release = name in ("purchase", "irreversible", "both")
                    if release and not urgent:
                        self.assertNotIn("urgent", cards[name])
                    else:
                        self.assertIs(cards[name].get("urgent"), urgent if name == "correction" else expected)
                    current = need(name, request, "2027-01-01T13:00:00Z")
                    self.assertIs(current["urgent"], expected)
                    self.assertEqual(fleet["order_needs"]([older, current])[0]["runId"], name if expected else "older")
                    shown = "\n".join(fleet["need_lines"](dict(current, n=1), fleet["fs"].parse_time("2027-01-01T14:00:00Z")))
                    if release:
                        self.assertNotIn("readerText", cards[name])
                        self.assertIn(cards[name]["background"], shown)
                        self.assertNotIn("urgent", shown.splitlines()[0])
                        if urgent:
                            competing = dict(older, urgent=True, readerText=deadline)
                            self.assertEqual(fleet["order_needs"]([current, competing])[0]["runId"], "older")
                        for choice in cards[name]["choices"]:
                            self.assertIn(choice["value"] + ": " + choice["description"], shown)
                        now = fleet["fs"].parse_time("2027-01-01T14:00:00Z")
                        material = "\n".join(fleet["check_in_lines"]([dict(current, n=1)], 1, dict(since=None), [], now))
                        self.assertIn(shown, material)
                        self.assertEqual("This permission is urgent. Apply the same deadline order" in material.split(shown)[0], urgent)
                        continue
                    self.assertIn(cards[name]["readerText"], shown)
                    self.assertEqual("urgent" in shown.splitlines()[0], expected)
                    self.assertIn("Full record", current["readerText"])
                    self.assertIn("differs from the tested version" if name == "repair" else deadline, current["readerText"])

    def test_build_deadline_goes_ahead_of_routine_questions(self):
        path = self.tmp / "build.json"
        guide = subprocess.run(["node", str(CHANGE), "intent", str(path)], env=self.env,
                               capture_output=True, text=True, check=True)
        form = json.loads(path.read_text())
        self.assertIs(form["urgent"], False)
        self.assertIn("Pacific", guide.stdout)
        deadline = "Decide by 4 pm Pacific today to stop the loop."
        form["urgent"] = True
        form["digest"].update(question="Install a switch?", context=deadline)
        result, _, _ = self.request(urgent=form["urgent"], digest=form["digest"])
        self.assertEqual(result.returncode, 0, result.stderr)
        entry = runpy.run_path(str(REPO / "dot_local/bin/executable_open-items"))["entry"]
        fleet = runpy.run_path(str(REPO / "dot_local/bin/executable_fleet-view"))
        def need(key, data, time):
            row = entry(dict(name="decision", kind="decision", runId=key, askedAt=time, request=dict(data=data)), None)
            return fleet["need_of"](row)
        routine = need("routine", PAYLOAD, "2026-01-01T12:00:00Z")
        due = need("due", self.sent(), "2026-01-01T13:00:00Z")
        self.assertTrue(due["urgent"])
        self.assertIn(deadline, due["readerText"])
        self.assertEqual(fleet["order_needs"]([routine, due]), [due, routine])

    def test_intent_shows_digest_and_preserves_the_approved_terms(self):
        r, path, _ = self.request(urgent=True, digest={"question": "Install a switch?", "context": "Your loop needs a stop."},
                                  approve="Install the switch", reject="Keep the loop running")
        self.assertEqual(r.returncode, 0, r.stderr)
        raw = self.sent()
        self.assertTrue(raw["urgent"])
        self.assertIn("**Install a switch?**", raw["readerText"])
        self.assertIn("- **No:** Keep the loop running", raw["readerText"])
        self.assertNotIn("Repository:", raw["readerText"])
        self.assertIn("off switch", raw["decision"])
        record = (Path(self.env["XDG_STATE_HOME"]) / "published-record").read_text()
        self.assertIn(raw["decision"], record)
        self.assertEqual(record.count(raw["background"]), 1)
        self.assertEqual(len(self.checks()), 1)

    def test_shartifact_card_clean_opens_with_nothing_added(self):
        card = {**self.PLAN, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-ok"}]}
        r = self.open(card, real=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        sent = self.sent()
        self.assertIn("**Approve the plan?**", sent.pop("readerText"))
        self.assertEqual(sent, {k:v for k,v in card.items() if k != "digest"})
        self.assertNotIn("missing", sent)
        row, = self.checks()
        self.assertEqual((row["outcome"], row["caller"]), ("clean", "decision-open:" + self.last()["id"]))

    def test_shartifact_card_with_loss_refuses_first_then_allows_send_with_missing(self):
        card = {**self.PLAN, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-gap"}]}
        # First try refuses and prints what is missing; no card opens.
        r1 = self.open(card)
        self.assertEqual((r1.returncode, self.t3_calls()), (64, []), r1.stderr)
        self.assertIn("Drops the off switch.", r1.stderr)
        self.assertEqual(self.last()["outcome"], "refused-missing-words")
        # Re-run with --send-with-missing opens the card with one short Missing line, recommendation untouched.
        r2 = self.open(card, args=["--send-with-missing"])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        sent = self.sent()
        self.assertEqual(sent["recommendation"], self.PLAN["recommendation"])
        self.assertEqual(sent["missing"], "Drops the off switch.")

    def test_failed_clean_start_then_retry_of_original_gap(self):
        card = {**self.PLAN, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-gap"}]}
        self.assertEqual(self.open(card, real=True).returncode, 64)
        self.env["FAKE_START_EXIT"] = "1"
        repaired = {**card, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-ok"}]}
        self.assertNotEqual(self.open(repaired, real=True).returncode, 0)
        self.assertEqual(self.checks()[-1]["outcome"], "clean")
        self.calls.unlink()
        del self.env["FAKE_START_EXIT"]
        self.env["WORDS_CHECK_RUNNER"] = "/bin/false"
        retry = self.open(card, args=["--send-with-missing"], real=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.sent()["missing"], "The earlier check found a gap. We couldn’t check this retry.")

    def test_a_failed_card_start_does_not_resolve_the_gap(self):
        card = {**self.PLAN, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-gap"}]}
        self.assertEqual(self.open(card, real=True).returncode, 64)
        self.env["FAKE_START_EXIT"] = "1"
        failed = self.open(card, args=["--send-with-missing"], real=True)
        self.assertNotEqual(failed.returncode, 0, failed.stderr)
        self.assertEqual(self.checks()[-1]["outcome"], "sent_with_missing")
        self.calls.unlink()
        del self.env["FAKE_START_EXIT"]
        self.env["WORDS_CHECK_RUNNER"] = "/bin/false"
        retry = self.open(card, args=["--send-with-missing"], real=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.sent()["missing"], "The earlier check found a gap. We couldn’t check this retry.")

    def test_previously_refused_card_warns_if_the_reader_fails_on_retry(self):
        card = {**self.PLAN, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-gap"}]}
        refused = self.open(card, real=True)
        self.assertEqual((refused.returncode, self.t3_calls()), (64, []), refused.stderr)
        self.env["WORDS_CHECK_RUNNER"] = "/bin/false"
        retry = self.open(card, args=["--send-with-missing"], real=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.sent()["missing"], "The earlier check found a gap. We couldn’t check this retry.")
        self.assertEqual(self.sent()["recommendation"], self.PLAN["recommendation"])
        self.assertEqual(self.last()["words_check"], "reader_error")

    def test_warning_follows_the_card_key_when_pages_change_or_are_shared(self):
        links = [{"label": "Plan", "url": f"{self.api_base}/view/plan-gap"}]
        card = {**self.PLAN, "links": links}
        refused = self.open(card, real=True)
        self.assertEqual(refused.returncode, 64, refused.stderr)
        self.env["WORDS_CHECK_RUNNER"] = "/bin/false"
        other = self.open(card, key="other-question", real=True)
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertNotIn("missing", self.sent())
        self.calls.unlink()
        links.append({"label": "Mockup", "url": f"{self.api_base}/view/mockup"})
        retry = self.open(card, real=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.sent()["missing"], "The earlier check found a gap. We couldn’t check this retry.")

    def test_multi_shartifact_card_checks_pages_together_and_supports_send_with_missing(self):
        ok_card = {**self.PLAN, "links": [
            {"label": "Plan", "url": f"{self.api_base}/view/plan-ok"},
            {"label": "Mockup", "url": f"{self.api_base}/view/mockup"},
        ]}
        r_ok = self.open(ok_card)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(len(self.checks()), 1)
        self.assertNotIn("missing", self.sent())

        self.calls.unlink(missing_ok=True)
        gap_card = {**self.PLAN, "links": [
            {"label": "Plan", "url": f"{self.api_base}/view/plan-gap"},
            {"label": "Mockup", "url": f"{self.api_base}/view/mockup"},
        ]}
        r1 = self.open(gap_card)
        self.assertEqual((r1.returncode, self.t3_calls()), (64, []), r1.stderr)
        r2 = self.open(gap_card, args=["--send-with-missing"])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self.sent()["missing"], "Drops the off switch.")

    def test_blank_labelled_shartifact_link_is_not_credited_by_the_reader(self):
        card = {**self.PLAN, "links": [
            {"label": "Plan", "url": f"{self.api_base}/view/plan-gap"},
            {"label": "   ", "url": f"{self.api_base}/view/plan-ok"},
        ]}
        r = self.open(card)
        self.assertEqual((r.returncode, self.t3_calls()), (64, []), r.stderr)
        self.assertIn("Drops the off switch.", r.stderr)

    def test_decision_open_normalizes_plane_prefix_suffix_and_url_with_fragment(self):
        for ref in (
            "Plane: SHOP-7",
            "plane: shop-7",
            "SHOP-7-work-computer",
            "https://plane.example.test/personal/projects/SHOP-7",
            "https://plane.example.test/personal/browse/SHOP-7#comment-123",
            "https://plane.example.test/personal/browse/SHOP-7/?tab=activity",
        ):
            with self.subTest(item=ref):
                self.calls.unlink(missing_ok=True)
                card = {**self.PLAN, "item": ref, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-gap"}]}
                r = self.open(card)
                self.assertEqual((r.returncode, self.t3_calls()), (64, []), f"item {ref!r} must not bypass fresh reader")
                self.assertEqual(self.last()["outcome"], "refused-missing-words")

    def test_decision_open_opens_card_and_logs_when_reader_fails_without_leaking_stderr(self):
        secret_runner = self.tmp / "fail-reader.py"
        secret_runner.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('private-secret-stderr-detail\\n')\nsys.exit(1)\n", encoding="utf-8")
        secret_runner.chmod(0o755)
        old = self.env["WORDS_CHECK_RUNNER"]
        self.env["WORDS_CHECK_RUNNER"] = f"{sys.executable} {secret_runner}"
        try:
            card = {**self.PLAN, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-ok"}]}
            r = self.open(card)
        finally:
            self.env["WORDS_CHECK_RUNNER"] = old
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("missing", self.sent())
        self.assertEqual(self.last()["words_check"], "reader_error")
        self.assertIn("card still opens", r.stderr)
        self.assertEqual(self.checks()[-1]["outcome"], "reader-error")
        self.assertEqual(self.checks()[-1]["error"], "reader-failed")
        self.assertNotIn("private-secret-stderr-detail", self.log.read_text(encoding="utf-8"))
        self.assertNotIn("private-secret-stderr-detail", (Path(self.env["XDG_STATE_HOME"]) / "agent-ops/words-check.jsonl").read_text(encoding="utf-8"))

    def test_decision_answer_list_shows_missing_line_only_when_present(self):
        cards = [
            {"runId": "r-miss", "name": "decision", "request": {"data": {
                "key": "k-miss", "decision": "Approve plan?", "recommendation": "Yes: small.",
                "missing": "Drops the off switch.", "choices": [{"value": "yes"}],
            }}},
            {"runId": "r-clean", "name": "decision", "request": {"data": {
                "key": "k-clean", "decision": "Ship it?", "recommendation": "Yes: ready.",
                "choices": [{"value": "yes"}],
            }}},
        ]
        r = self.run_cmd(ANSWER, ["list"], env=self.replies(json.dumps(cards)))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("   Missing: Drops the off switch.", r.stdout)
        self.assertEqual(r.stdout.count("Missing:"), 1)

    def test_retired_plan_record_field_is_refused_and_plain_cards_get_only_a_hint(self):
        bad = self.open(self.PLAN, planRecord="record.json")
        self.assertEqual((bad.returncode, self.t3_calls()), (64, []))
        self.assertIn("planRecord is retired", bad.stderr)
        plain = {**PAYLOAD, "item": "SHOP-7", "decision": "Buy the disk?", "recommendation": "Yes: needed for storage.", "choices": OPTIONS,
                 "links": [{"label": "PR", "url": "https://github.com/octo/shop/pull/1"}]}
        ok = self.open(plain)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual([row["outcome"] for row in self.checks()], ["hint-check"])

    def test_a_checker_that_never_answers_opens_no_card(self):
        with tempfile.TemporaryDirectory() as folder:
            slow = Path(folder) / "slow"
            # real-clock: the checker must exceed the subprocess timeout and produce no answer
            slow.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
            slow.chmod(0o755)
            code, out, err = decision_open().run_bin([str(slow)], "", 0.2)
        self.assertEqual((code, out, err), (None, "", "no answer after 0.2 seconds"))

    def test_a_refused_duplicate_logs_the_recommendation_before_running_the_reader(self):
        gate = self.tmp / "gate"
        gate.write_text("#!/bin/sh\necho '{\"gate\":\"r1:gate\",\"rule\":\"item\"}'\n", encoding="utf-8")
        gate.chmod(0o755)
        self.env["OPEN_ITEMS_BIN"] = str(gate)
        card = {**self.PLAN, "links": [{"label": "Plan", "url": f"{self.api_base}/view/plan-gap"}]}
        r = self.open(card)
        self.assertEqual((r.returncode, self.t3_calls(), self.checks()), (3, [], []), r.stderr)

    def request(self, design="design: skipped A revert undoes it.", cards=(), ask=True, send_with_missing=False, filename="intent.json", **fields):
        """Run `change intent --ask` (or without --ask) on a request in its own folder, while `cards` are open."""
        self.fake_t3(DISPATCH)
        path = self.tmp / "request" / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({
            "repo": "octo/shop", "source": "message-1",
            "lines": ["1. Keep it small and add an off switch."], "exclusions": [],
            "plane": "Plane: SHOP-7", "design": design, "exceptions": [],
            "examples": ["You flip the off switch and the loop stops."],
            "digest": {"question": "Add the switch?", **DIGEST}, "approve": "Add a switch", "reject": "Keep it running",
            "recommendation": self.ADVICE, "story": STORY, **fields,
        }), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        env = {**self.env, "FAKE_START": json.dumps({"runId": "card-1"}), "FAKE_QUESTIONS": json.dumps(list(cards)), "PATH": f"{self.tmp}{os.pathsep}{os.environ['PATH']}"}
        extra = (["--ask"] if ask else []) + (["--send-with-missing"] if send_with_missing else [])
        return subprocess.run(["node", str(CHANGE), "intent", str(path), *extra], capture_output=True, text=True, env=env, timeout=120), path, before

    ADVICE = "Yes: one revert undoes it"
    OLD_ADVICE = "Check the numbered lines and exclusions against the original request."

    def starts(self):
        return [call["argv"] for call in self.t3_calls() if call["argv"][1] == "start"]

    def test_unknown_origin_requires_places_checked_and_keeps_the_request(self):
        for bad_story in (
            dict(STORY, his_words="No link at all"),
            dict(STORY, happened="The review left one issue unresolved."),
        ):
            r, path, before = self.request(story=bad_story)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(path.read_text(), before)
            self.assertFalse(self.starts())
        r, _, _ = self.request(story=STORY)
        self.assertEqual(r.returncode, 0, r.stderr)
        args = self.starts()[0]
        sent = json.loads(args[args.index("--input") + 1])
        self.assertIn("Order search indexes store receipts", sent["background"])
        self.assertEqual(sent["story"]["his_words"], "he has not said anything on this, looked in Main chat and Plane")

    def test_new_approval_needs_background(self):
        r, _, _ = self.request(story={"what": "", "happened": "", "his_words": "", "today": ""})
        for field in ("what", "happened", "his_words", "today"):
            self.assertIn(field, r.stderr)
        self.assertFalse(self.starts())

    def test_a_request_with_no_recommendation_opens_no_card_and_the_message_says_what_to_add(self):
        for given in (None, "", "  ", "Yes: it is small.\nOne revert undoes it.", 7):
            with self.subTest(given=given):
                r, path, before = self.request(recommendation=given)
                self.assertEqual((r.returncode, self.starts()), (1, []), r.stdout)
                self.assertIn('"recommendation": "Yes: the page gets shorter and one revert undoes it."', r.stderr)
                self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_a_first_sentence_of_line_1_of_120_characters_opens_and_121_is_refused(self):
        for length, code, started in ((120, 0, 1), (121, 1, 0)):
            with self.subTest(length=length):
                self.calls.unlink(missing_ok=True)
                sentence = "Keep " + "x" * (length - 6) + "."
                r, _, _ = self.request(digest={"question":sentence, **DIGEST}, lines=["1. " + sentence + " Keep the off switch.", "2. " + "y" * 300])
                self.assertEqual((r.returncode, len(self.starts())), (code, started), r.stderr)
        self.assertIn("The first sentence of digest.question is 121 characters and the limit is 120.", r.stderr)

    def test_answered_request_does_not_publish_or_read_again(self):
        r, path, _ = self.request(ask=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        key = "land-intent-" + json.loads(path.read_text())["sha256"]
        t3_store.add(self.tmp / "t3-home", "workflow_runs", run_id="earlier", workflow="decision",
                     status="completed", idempotency_key=key, result_json='{"outcome":"answered"}')
        r, path, _ = self.request()
        self.assertEqual((r.returncode, self.starts(), self.checks()), (0, [], []), r.stderr)
        self.assertEqual(json.loads(path.read_text())["card"], "earlier")

    def test_a_card_that_is_already_open_stays_usable_without_rerunning_reader(self):
        draft = {"lines": ["1. Keep it small."], "recommendation": None}
        r, path, _ = self.request(ask=False, **draft)
        self.assertEqual((r.returncode, self.t3_calls()), (0, []), r.stderr)
        key = "land-intent-" + json.loads(path.read_text(encoding="utf-8"))["sha256"]
        r, path, _ = self.request(cards=[{"runId": "card-7", "request": {"data": {"key": key, "recommendation": self.OLD_ADVICE}}}], **draft)
        self.assertEqual((r.returncode, self.starts(), self.checks()), (0, [], []), r.stderr)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["card"], "card-7")

    def test_change_intent_ask_checks_against_board_item_refuses_loss_and_supports_repair_or_override(self):
        # Clean request opens with nothing extra.
        r, path, _ = self.request()
        self.assertEqual(r.returncode, 0, r.stderr)
        sent = self.sent()
        self.assertEqual(sent["recommendation"], self.ADVICE)
        self.assertNotIn("missing", sent)

        # Loss refuses on first run, opens no card, prints finding, keeps owner words out of actions.jsonl.
        self.calls.unlink()
        loss_lines = ["1. Keep it small."]
        r1, refused_file, before = self.request(lines=loss_lines, examples=["You open the shop page."])
        self.assertEqual((r1.returncode, self.starts()), (1, []), r1.stdout)
        self.assertIn("Drops the off switch.", r1.stderr)
        retry_ref = json.loads(refused_file.read_text())["retryRef"]
        self.assertNotIn("add an off switch", (Path(self.env["XDG_STATE_HOME"]) / "coordinator/actions.jsonl").read_text(encoding="utf-8"))

        # Author repairs the refused file and re-runs without --send-with-missing -> opens 1 clean card with no missing field.
        self.calls.unlink()
        repaired, _, _ = self.request(lines=["1. Keep it small and add an off switch."], examples=["You flip the off switch."])
        self.assertEqual((repaired.returncode, len(self.starts())), (0, 1), repaired.stderr)
        sent_clean = self.sent()
        self.assertEqual(sent_clean["recommendation"], self.ADVICE)
        self.assertNotIn("missing", sent_clean)

        # Re-run with --send-with-missing after prior refusal opens card with one short Missing line.
        self.calls.unlink()
        r2, _, _ = self.request(lines=loss_lines, examples=["You open the shop page."], retryRef=retry_ref, send_with_missing=True)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        sent2 = self.sent()
        self.assertEqual(sent2["recommendation"], self.ADVICE)
        self.assertEqual(sent2["missing"], "Drops the off switch.")

    def test_same_item_separate_requests_keep_independent_retry_warnings(self):
        refused, path, _ = self.request(lines=["1. Keep it small."], examples=["You open the shop page."])
        retry_ref = json.loads(path.read_text())["retryRef"]
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.env["WORDS_CHECK_RUNNER"] = "/bin/false"
        other, _, _ = self.request(filename="other.json")
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertNotIn("missing", self.sent())
        self.calls.unlink()
        self.request(filename="intent.json", source="new-source")
        self.assertNotIn("missing", self.sent())
        self.calls.unlink()
        rewritten, _, _ = self.request(lines=["1. Restore the off switch."])
        self.assertEqual(rewritten.returncode, 0, rewritten.stderr)
        self.assertNotIn("missing", self.sent())
        self.calls.unlink()
        retry, _, _ = self.request(lines=["1. Restore the off switch."], retryRef=retry_ref)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.sent()["missing"], "The earlier check found a gap. We couldn’t check this retry.")

    def test_off_t3_still_checks_readability(self):
        r, _, _ = self.request(plane="Plane: SHOP-8", lines=["1. External fix."], examples=["External fix works."])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("missing", self.sent())
        self.assertEqual(self.checks()[-1]["outcome"], "off_t3")
        self.assertIn("What is the effect?", r.stderr)


class Logging(Base):
    def test_every_call_writes_one_line_with_an_id_and_the_fields(self):
        self.run_cmd(ANSWER, ["list"], env=self.replies("[]"))
        self.run_cmd(OPEN, stdin="not json")
        self.run_cmd(ANSWER, ["send", "--run", "run-1"])
        recs = self.records()
        self.assertEqual(len(recs), 3)
        self.assertEqual(len({r["id"] for r in recs}), 3, "one id per call")
        for rec in recs:
            self.assertTrue({"id", "ts", "cmd", "action", "key", "run_id", "wait", "signal_id", "choice", "has_reason", "t3_exit",
                             "t3_reply", "outcome", "exit", "duration_ms"} <= set(rec), rec)
        self.assertEqual([r["outcome"] for r in recs], ["empty", "usage-error", "usage-error"])


# gate-mover run B, step B5: decision-open leaves shared-item cards open and decision-close closes cards by item. A fake t3 that answers each subcommand
# from the environment, so one test can make the start, the list or a withdraw fail on its own.
DISPATCH = """argv = sys.argv[1:]
if argv[:2] == ["workflow", "start"]:
    sys.stdout.write(os.environ.get("FAKE_START", "{}"))
    sys.exit(int(os.environ.get("FAKE_START_EXIT", "0")))
if argv[:2] == ["workflow", "questions"]:
    sys.stdout.write(os.environ.get("FAKE_QUESTIONS", "[]"))
    sys.exit(int(os.environ.get("FAKE_QUESTIONS_EXIT", "0")))
if argv[:2] == ["workflow", "withdraw"]:
    sys.stderr.write(os.environ.get("FAKE_WITHDRAW_ERR", ""))
    sys.stdout.write("{}")
    sys.exit(int(os.environ.get("FAKE_WITHDRAW_EXIT", "0")))
sys.exit(9)
"""
CLOSE = REPO / "dot_local/bin/executable_decision-close"


def watchdog_failure(outcome):
    """The rule stewards.ts isWorkflowFailureOutcome applies to a workflows.jsonl outcome."""
    return outcome.endswith("-failed") or outcome.startswith("publish-failed") or outcome.startswith("refused-") or outcome == "threads-file-corrupt"


def open_card_payload(key, item=None):
    payload = {"story": STORY, "key": key, "decision": "Merge PR 12?", "recommendation": "merge", "digest": DIGEST, "choices": OPTIONS}
    if item is not None:
        payload["item"] = item
    return payload


def listed_card(run, item=None):
    data = {} if item is None else {"item": item}
    return {"runId": run, "name": "decision", "request": {"title": run, "data": data}}


class SupersedeBase(Base):
    def setUp(self):
        super().setUp()
        self.env["DECISION_T3_BIN"] = str(self.fake_t3(DISPATCH))
        self.env["FAKE_START"] = json.dumps({"id": "new-run", "status": "waiting"})
        self.cards = []

    def argv_calls(self):
        return [json.loads(line)["argv"] for line in self.calls.read_text(encoding="utf-8").splitlines()] if self.calls.exists() else []

    def workflow_rows(self):
        path = self.tmp / "state" / "agent-ops" / "workflows.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def subcommands(self):
        return [argv[:2] for argv in self.argv_calls()]

    def withdraws(self):
        return [argv for argv in self.argv_calls() if argv[:2] == ["workflow", "withdraw"]]

    def open_card(self, payload, extra=None, real=False):
        env = {"FAKE_QUESTIONS": json.dumps(self.cards), **(extra or {})}
        return self.run_cmd(OPEN, [], stdin=json.dumps(payload), env=env, real=real)


class Supersede(SupersedeBase):
    def test_a_card_with_no_item_or_a_blank_one_withdraws_nothing_and_lists_nothing(self):
        self.cards = [listed_card("a"), listed_card("b", item=""), listed_card("c", item="   ")]
        for payload in (open_card_payload("k9"), open_card_payload("k10", item="  ")):
            proc = self.open_card(payload)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.subcommands(), [["workflow", "start"], ["workflow", "start"]], "no list and no withdraw")
        self.assertEqual(self.workflow_rows(), [])

    def test_two_different_questions_on_one_item_both_stay_open(self):
        state = self.tmp / "open-cards.json"
        state.write_text("[]", encoding="utf-8")
        stateful = self.fake_t3(f"""
import pathlib
path = pathlib.Path({str(state)!r})
cards = json.loads(path.read_text(encoding="utf-8"))
argv = sys.argv[1:]
if argv[:2] == ["workflow", "start"]:
    payload = json.loads(argv[argv.index("--input") + 1])
    key = payload["key"]
    existing = next((c for c in cards if c["request"]["data"]["key"] == key), None)
    if existing:
        sys.stdout.write(json.dumps({{"id": existing["runId"], "status": "waiting"}}))
    else:
        run_id = f"run-{{len(cards) + 1}}"
        cards.append({{"runId": run_id, "name": "decision", "request": {{"title": key, "data": payload}}}})
        path.write_text(json.dumps(cards), encoding="utf-8")
        sys.stdout.write(json.dumps({{"id": run_id, "status": "waiting"}}))
    sys.exit(0)
if argv[:2] == ["workflow", "questions"]:
    sys.stdout.write(path.read_text(encoding="utf-8"))
    sys.exit(0)
if argv[:2] == ["workflow", "withdraw"]:
    run_id = argv[argv.index("--run") + 1]
    cards = [c for c in cards if c["runId"] != run_id]
    path.write_text(json.dumps(cards), encoding="utf-8")
    sys.stdout.write("{{}}")
    sys.exit(0)
sys.exit(9)
""")
        env = {"DECISION_T3_BIN": str(stateful)}
        p1 = self.open_card({**open_card_payload("q1-20261225-1", item="item-12"), "decision": "Keep the first rule?"}, env, real=True)
        p2 = self.open_card({**open_card_payload("q2-20261225-1", item="item-12"), "decision": "Drop the second check?"}, env, real=True)
        self.assertEqual((p1.returncode, p2.returncode), (0, 0), p1.stderr + p2.stderr)
        waiting = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual([(c["runId"], c["request"]["data"]["key"], c["request"]["data"]["item"]) for c in waiting],
                         [("run-1", "q1-20261225-1", "item-12"), ("run-2", "q2-20261225-1", "item-12")])
        self.assertEqual(self.withdraws(), [])
        self.assertEqual(self.workflow_rows(), [])

    def test_a_same_key_rerun_withdraws_nothing(self):
        self.cards = [listed_card("k2-run", item="pr-12")]
        proc = self.open_card(open_card_payload("k2", item="pr-12"), {"FAKE_START": json.dumps({"id": "k2-run", "status": "waiting"})})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.withdraws(), [])
        self.assertEqual(self.workflow_rows(), [])

    def test_a_failed_start_withdraws_nothing(self):
        self.cards = [listed_card("old-run", item="pr-12")]
        proc = self.open_card(open_card_payload("k2", item="pr-12"), {"FAKE_START_EXIT": "1", "FAKE_START": "boom"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.subcommands(), [["workflow", "start"]])

    def test_a_gate_refusal_withdraws_nothing(self):
        stub = self.tmp / "gate-stub"
        stub.write_text("#!/bin/sh\necho '{\"gate\":\"r1:gate\"}'\n", encoding="utf-8")
        stub.chmod(0o755)
        self.cards = [listed_card("old-run", item="pr-12")]
        proc = self.open_card(open_card_payload("k2", item="pr-12"), {"OPEN_ITEMS_BIN": str(stub)})
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(self.argv_calls(), [], "the refusal calls t3 not at all")


class Close(SupersedeBase):
    def close(self, args, extra=None, real=False):
        env = {"FAKE_QUESTIONS": json.dumps(self.cards), **(extra or {})}
        return self.run_cmd(CLOSE, args, env=env, real=real)

    def test_withdraw_intent_and_merge_risk_by_exact_run_without_answering(self):
        self.cards = [listed_card("intent-run"), listed_card("risk-run"), listed_card("other", item="intent-run")]
        for card, key in zip(self.cards, ("intent", "merge-risk")):
            card["request"]["data"]["key"] = key
            proc = self.close(["--run", card["runId"], "--reason", "asked in error"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.close(["--run", "risk", "--reason", "partial"]).returncode, 4)
        self.assertEqual(self.withdraws(), [
            ["workflow", "withdraw", "--run", run, "--wait", "decision", "--reason", "asked in error", "--json"]
            for run in ("intent-run", "risk-run")
        ])
        self.assertEqual(self.subcommands(), [["workflow", "questions"], ["workflow", "withdraw"]] * 2
                         + [["workflow", "questions"]])

        self.assertEqual([(r["outcome"], r["card"]) for r in self.workflow_rows()], [
            ("card-closed", "intent-run"), ("card-closed", "risk-run"), ("card-close-none", "risk")])

    def test_run_lookup_failure_and_already_answered_card_never_report_closed(self):
        self.cards = [listed_card("risk-run")]
        for failure in ({"FAKE_QUESTIONS_EXIT": "1"},
                        {"FAKE_WITHDRAW_ERR": 'Run risk-run has no open question "decision"; nothing to withdraw.'}):
            with self.subTest(failure=failure):
                proc = self.close(["--run", "risk-run", "--reason", "mistake"], failure)
                self.assertEqual(proc.returncode, 1)
                row = self.workflow_rows()[-1]
                self.assertEqual((row["outcome"], row["card"]), ("card-close-error", "risk-run"))

    def test_closes_each_open_card_with_the_item_after_trimming_and_writes_a_row_each(self):
        self.cards = [listed_card("a", item="pr-12"), listed_card("b", item=" pr-12 "), listed_card("c", item="pr-13"), listed_card("d")]
        proc = self.close(["pr-12", "--reason", "merged"], real=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.withdraws(), [
            ["workflow", "withdraw", "--run", "a", "--wait", "decision", "--reason", "merged", "--json"],
            ["workflow", "withdraw", "--run", "b", "--wait", "decision", "--reason", "merged", "--json"],
        ])
        rows = self.workflow_rows()
        self.assertEqual([(r["outcome"], r["card"]) for r in rows], [("card-closed", "a"), ("card-closed", "b")])
        for row in rows:
            self.assertTrue(row["id"] and isinstance(row["duration_ms"], int), row)

    def test_no_open_card_with_that_item_exits_4_and_withdraws_nothing(self):
        self.cards = [listed_card("c", item="pr-13"), listed_card("d")]
        proc = self.close(["pr-12", "--reason", "merged"])
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(self.withdraws(), [])
        self.assertEqual([r["outcome"] for r in self.workflow_rows()], ["card-close-none"])

    def test_cards_with_no_item_are_never_closed_by_a_blank_item_or_any_other_item(self):
        self.cards = [listed_card("a"), listed_card("b", item="")]
        self.assertEqual(self.close(["   ", "--reason", "x"]).returncode, 64)
        self.assertEqual(self.close(["pr-12", "--reason", "x"]).returncode, 4)
        self.assertEqual(self.withdraws(), [])

    def test_a_failed_withdraw_exits_1_and_the_row_names_the_card(self):
        self.cards = [listed_card("a", item="pr-12")]
        proc = self.close(["pr-12", "--reason", "merged"], {"FAKE_WITHDRAW_EXIT": "1", "FAKE_WITHDRAW_ERR": "no such run"})
        self.assertEqual(proc.returncode, 1)
        rows = self.workflow_rows()
        self.assertEqual([(r["outcome"], r["card"]) for r in rows], [("card-close-error", "a")])
        self.assertIn("no such run", rows[0]["detail"])

    def test_a_failed_list_exits_1_and_closes_nothing(self):
        self.cards = [listed_card("a", item="pr-12")]
        proc = self.close(["pr-12", "--reason", "merged"], {"FAKE_QUESTIONS_EXIT": "1", "FAKE_QUESTIONS": "boom"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.withdraws(), [])
        self.assertEqual([r["outcome"] for r in self.workflow_rows()], ["card-close-error"])

    def test_an_empty_item_or_a_missing_reason_is_a_usage_error_64_and_t3_is_not_called(self):
        self.cards = [listed_card("a", item="pr-12")]
        self.assertEqual(self.close(["  ", "--reason", "x"]).returncode, 64)
        self.assertEqual(self.close(["pr-12"]).returncode, 64)
        self.assertEqual(self.argv_calls(), [])
        self.assertEqual([r["outcome"] for r in self.workflow_rows()], ["card-close-usage", "card-close-usage"])

    def test_import_stories_preserves_existing_saved_stories_and_logs_counts_and_help_names_story_fields(self):
        help_r = self.run_cmd(OPEN, ["--help"])
        self.assertEqual(help_r.returncode, 0)
        for field in ('"what"', '"happened"', '"his_words"', '"today"'):
            self.assertIn(field, help_r.stdout)
        stories_file = self.tmp / "state" / "agent-ops" / "card-paragraphs.json"
        stories_file.parent.mkdir(parents=True, exist_ok=True)
        stories_file.write_text(json.dumps({"bbbbbbbb11111111": "Existing saved story stays intact."}), encoding="utf-8")
        md = self.tmp / "stories.md"
        md.write_text("### New card <!-- aaaaaaaa -->\n\nImported story body.\n", encoding="utf-8")
        qs = [
            {"runId": "aaaaaaaa11111111", "title": "A", "request": {"data": {"decision": "Old A"}}},
            {"runId": "bbbbbbbb11111111", "title": "B", "request": {"data": {"decision": "Old B"}}},
        ]
        r = self.run_cmd(OPEN, ["--import-stories", str(md)], env={"FAKE_QUESTIONS": json.dumps(qs)})
        self.assertEqual(r.returncode, 0, r.stderr)
        saved = json.loads(stories_file.read_text(encoding="utf-8"))
        self.assertIn("Imported story body.", saved["aaaaaaaa11111111"])
        self.assertEqual(saved["bbbbbbbb11111111"], "Existing saved story stays intact.")
        rec = self.records()[-1]
        self.assertEqual(rec["outcome"], "imported")
        self.assertEqual(rec["imported_count"], 1)
        self.assertEqual(rec["backfilled_count"], 0)

    def test_no_outcome_of_decision_close_is_one_the_watchdog_counts_as_a_failure(self):
        self.cards = [listed_card("a", item="pr-12")]
        self.close(["pr-12", "--reason", "merged"])
        self.close(["pr-12", "--reason", "merged"], {"FAKE_WITHDRAW_EXIT": "1"})
        self.close(["pr-12", "--reason", "merged"], {"FAKE_QUESTIONS_EXIT": "1"})
        self.close(["pr-13", "--reason", "merged"])
        self.close(["  ", "--reason", "merged"])
        outcomes = [r["outcome"] for r in self.workflow_rows()]
        self.assertGreaterEqual(len(outcomes), 5, outcomes)
        self.assertEqual([o for o in outcomes if watchdog_failure(o)], [], outcomes)


class DecisionCloseProfile(unittest.TestCase):
    def test_decision_close_is_personal_only_like_decision_open(self):
        sys.path.insert(0, str(REPO / "tests/profiles"))
        import test_coverage

        personal = test_coverage.managed("personal")
        work = test_coverage.managed("axon-work-computer")
        self.assertIn(".local/bin/decision-close", personal)
        self.assertNotIn(".local/bin/decision-close", work)


class WorkMacBoundary(unittest.TestCase):
    def test_the_two_commands_are_personal_only(self):
        sys.path.insert(0, str(REPO / "tests/profiles"))
        import test_coverage

        personal = test_coverage.managed("personal")
        work = test_coverage.managed("axon-work-computer")
        for path in (".local/bin/decision-answer", ".local/bin/decision-open"):
            self.assertIn(path, personal)
            self.assertNotIn(path, work)


if __name__ == "__main__":
    unittest.main()
