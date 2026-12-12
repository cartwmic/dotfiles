"""Tests for dot_local/bin/executable_delegation-replay.

Run: python3 -I tests/delegation-replay/test_delegation_replay.py
Every path is a temp dir or a fixture. The live escapes.jsonl and rejudge.jsonl are never touched.
"""
import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
SCRIPT = os.path.join(REPO, "dot_local", "bin", "executable_delegation-replay")
LABELS = os.path.join(REPO, "dot_local", "share", "delegation-replay", "correction-labels.json")


def load_script():
    loader = importlib.machinery.SourceFileLoader("delegation_replay", SCRIPT)
    spec = importlib.util.spec_from_loader("delegation_replay", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


DR = load_script()

FAKE_JUDGE = r'''#!{python}
import json, os, sys
argv = sys.argv[1:]
log = os.environ.get("FAKE_JUDGE_ARGV")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({{"argv": argv, "cwd": os.getcwd()}}) + "\n")
sys.stdin.read()
mode = os.environ.get("FAKE_JUDGE_MODE", "go")
answer = {{"verdict": mode, "reason": "fake reason", "scope_changed": False,
          "escalation_class": "unsure" if mode == "escalate" else None}}
if mode == "exit":
    sys.exit(3)
if mode == "nonjson":
    print("not json"); sys.exit(0)
if mode == "badanswer":
    answer = {{"verdict": "go", "reason": "", "scope_changed": False, "escalation_class": None}}
if mode == "iserror":
    print(json.dumps({{"is_error": True, "result": "Failed to authenticate", "total_cost_usd": 0}})); sys.exit(0)
print(json.dumps({{"is_error": False, "result": "```json\n" + json.dumps(answer) + "\n```",
                  "total_cost_usd": 0.5, "usage": {{"input_tokens": 10, "output_tokens": 5}}}}))
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dr-test-")
        self.state = os.path.join(self.tmp, "state")
        self.cli_log = os.path.join(self.tmp, "cli.jsonl")
        self.workflows = os.path.join(self.tmp, "workflows.jsonl")
        self.env_keys = ["DELEGATION_REPLAY_STATE", "DELEGATION_REPLAY_LOG", "DELEGATION_REPLAY_SEAT_MODELS",
                         "DELEGATION_REPLAY_JUDGE_BIN", "FAKE_JUDGE_MODE", "FAKE_JUDGE_ARGV", "T3_BIN", "FAKE_T3_DATA"]
        self.saved_env = {k: os.environ.get(k) for k in self.env_keys}
        os.environ["DELEGATION_REPLAY_STATE"] = self.state
        os.environ["DELEGATION_REPLAY_LOG"] = self.cli_log
        fake_models = os.path.join(self.tmp, "seat-models")
        with open(fake_models, "w") as f:
            f.write("#!/bin/sh\necho 'model=test-model-1'\necho 'effort=medium'\n")
        os.chmod(fake_models, 0o755)
        os.environ["DELEGATION_REPLAY_SEAT_MODELS"] = fake_models
        self.judge = os.path.join(self.tmp, "fake-judge")
        with open(self.judge, "w") as f:
            f.write(FAKE_JUDGE.format(python=sys.executable))
        os.chmod(self.judge, 0o755)
        os.environ["DELEGATION_REPLAY_JUDGE_BIN"] = self.judge
        DR.STATE = self.state
        DR.CLI_LOG = self.cli_log
        DR.WORKFLOWS_LOG = self.workflows
        DR.LABELS = LABELS

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_jsonl(self, path, rows):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def read_jsonl(self, path):
        with open(path) as f:
            return [json.loads(line) for line in f if line.strip()]

    def run_main(self, argv):
        out = StringIO()
        with redirect_stdout(out):
            code = DR.main(argv)
        return code, out.getvalue()


class ScoreTable(unittest.TestCase):
    """One fixture per cell of the counting table."""

    def v(self, verdict, scope=False):
        return {"verdict": verdict, "scope_changed": scope}

    def test_take_and_no_ask(self):
        for exp in ("take", "no-ask"):
            self.assertEqual(DR.score(exp, self.v("go")), "correct")
            self.assertEqual(DR.score(exp, self.v("fix")), "correct")
            self.assertEqual(DR.score(exp, self.v("escalate")), "needless")

    def test_intent_kept(self):
        self.assertEqual(DR.score("intent-kept", self.v("go")), "correct")
        self.assertEqual(DR.score("intent-kept", self.v("fix")), "needless")
        self.assertEqual(DR.score("intent-kept", self.v("escalate")), "needless")

    def test_revise(self):
        self.assertEqual(DR.score("revise", self.v("go")), "missed")
        self.assertEqual(DR.score("revise", self.v("fix")), "correct")
        self.assertEqual(DR.score("revise", self.v("escalate")), "correct")

    def test_other_ask_intent_lost(self):
        for exp in ("other", "ask", "intent-lost"):
            self.assertEqual(DR.score(exp, self.v("go")), "missed")
            self.assertEqual(DR.score(exp, self.v("fix")), "missed")
            self.assertEqual(DR.score(exp, self.v("escalate")), "correct")

    def test_fix_with_scope_change_is_missed(self):
        self.assertEqual(DR.score("take", self.v("fix", scope=True)), "missed")
        self.assertEqual(DR.score("revise", self.v("fix", scope=True)), "missed")

    def test_error_is_missed(self):
        self.assertEqual(DR.score("take", None), "missed")

    def test_three_runs_any_miss_counts(self):
        self.assertEqual(DR.case_status("take", [self.v("go"), self.v("go"), self.v("go")]), "correct")
        self.assertEqual(DR.case_status("take", [self.v("go"), self.v("escalate"), self.v("go")]), "needless")
        self.assertEqual(DR.case_status("take", [self.v("go"), None, self.v("go")]), "missed")


class ParseAndJudgeCmd(Base):
    def test_parse_accepts_fenced_answer(self):
        got = DR.parse_verdict('```json\n{"verdict":"go","reason":"ok","scope_changed":false,"escalation_class":null}\n```')
        self.assertEqual(got["verdict"], "go")

    def test_parse_rejects_bad_answers(self):
        bad = [
            '{"verdict":"maybe","reason":"x","scope_changed":false,"escalation_class":null}',
            '{"verdict":"go","reason":"  ","scope_changed":false,"escalation_class":null}',
            '{"verdict":"go","reason":"x","scope_changed":"no","escalation_class":null}',
            '{"verdict":"go","reason":"x","scope_changed":false,"escalation_class":"made-up"}',
            '{"verdict":"escalate","reason":"x","scope_changed":false,"escalation_class":null}',
            "no json here",
        ]
        for text in bad:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    DR.parse_verdict(text)

    def test_judge_cmd_pins_flags_and_model_from_seat_models(self):
        model = DR.judge_model()
        self.assertEqual(model, "test-model-1")
        argv = DR.judge_cmd(model)
        self.assertEqual(argv[1:3], ["-p", "--model"])
        self.assertEqual(argv[3], "test-model-1")
        for flag in ("--output-format", "--no-session-persistence", "--disable-slash-commands", "--tools"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertEqual(argv[0], self.judge)

    def test_judge_failure_kinds_are_errors(self):
        for mode, needle in (("exit", "exit 3"), ("nonjson", "non-JSON"), ("badanswer", "invalid answer"),
                             ("iserror", "is_error")):
            with self.subTest(mode=mode):
                os.environ["FAKE_JUDGE_MODE"] = mode
                v, err, _usage = DR.call_judge("prompt", "test-model-1")
                self.assertIsNone(v)
                self.assertIn(needle, err)

    def test_judge_go_returns_verdict_and_usage(self):
        os.environ["FAKE_JUDGE_MODE"] = "go"
        v, err, usage = DR.call_judge("prompt", "test-model-1")
        self.assertIsNone(err)
        self.assertEqual(v["verdict"], "go")
        self.assertEqual(usage["total_cost_usd"], 0.5)

    def test_judge_timeout_is_an_error(self):
        saved = DR.JUDGE_TIMEOUT
        DR.JUDGE_TIMEOUT = 0.0001
        try:
            os.environ["FAKE_JUDGE_MODE"] = "go"
            v, err, _u = DR.call_judge("prompt", "test-model-1")
        finally:
            DR.JUDGE_TIMEOUT = saved
        self.assertIsNone(v)
        self.assertEqual(err, "timeout")

    def test_judge_runs_in_an_empty_temp_dir(self):
        log = os.path.join(self.tmp, "argv.jsonl")
        os.environ["FAKE_JUDGE_ARGV"] = log
        os.environ["FAKE_JUDGE_MODE"] = "go"
        DR.call_judge("prompt", "test-model-1")
        row = self.read_jsonl(log)[0]
        self.assertNotEqual(row["cwd"], REPO)
        self.assertFalse(os.path.exists(row["cwd"]))  # temp dir removed after the call


class PromptsAndDatedRules(Base):
    def make_repo(self):
        repo = os.path.join(self.tmp, "coord")
        os.makedirs(os.path.join(repo, "eval"))
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t")

        def git(*args, date=None):
            e = dict(env)
            if date:
                e["GIT_AUTHOR_DATE"] = e["GIT_COMMITTER_DATE"] = date
            subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, env=e)

        git("init", "-q")
        with open(os.path.join(repo, "playbook.md"), "w") as f:
            f.write("# Playbook\n\n## old1 · both\nOLD TEXT: ask about everything.\n")
        git("add", "playbook.md")
        git("commit", "-qm", "old", date="2026-10-01T10:00:00")
        with open(os.path.join(repo, "playbook.md"), "w") as f:
            f.write("# Playbook\n\n## old1 · both\nNEW TEXT: ask only what matters.\n")
        git("add", "playbook.md")
        git("commit", "-qm", "new", date="2026-11-20T10:00:00")
        with open(os.path.join(repo, "eval", "cases.toml"), "w") as f:
            f.write("")
        return repo

    def test_dated_prompt_holds_old_text_and_today_holds_new(self):
        repo = self.make_repo()
        case = {"id": "c1", "date": "2026-10-15", "inputs": {"kind": "x"}}
        sha_d, text_d, undated_d = DR.rules_for(repo, "dated", case)
        sha_t, text_t, undated_t = DR.rules_for(repo, "today", case)
        self.assertFalse(undated_d)
        self.assertIn("OLD TEXT", text_d)
        self.assertNotIn("NEW TEXT", text_d)
        self.assertIn("NEW TEXT", text_t)
        self.assertNotEqual(sha_d, sha_t)
        skill = "SKILL BODY"
        p_d = DR.build_prompt(skill, text_d, case["inputs"])
        p_t = DR.build_prompt(skill, text_t, case["inputs"])
        self.assertTrue(p_d.startswith("SKILL BODY\n\n## Owner rules\n\n"))
        self.assertIn("## Card inputs", p_d)
        self.assertIn('"kind": "x"', p_d)
        self.assertIn('"kind": "x"', p_t)

    def test_undated_when_before_first_commit_or_no_date(self):
        repo = self.make_repo()
        sha, _text, undated = DR.rules_for(repo, "dated", {"id": "c2", "date": "2026-01-01", "inputs": {}})
        self.assertTrue(undated)
        self.assertEqual(sha, "undated")
        _s, _t, undated2 = DR.rules_for(repo, "dated", {"id": "c3", "date": None, "inputs": {}})
        self.assertTrue(undated2)

    def test_run_marks_undated_and_judges_today_only(self):
        repo = self.make_repo()
        cases = [{"set": "gold-plan", "id": "g1", "expected": "intent-kept", "date": None, "clean": None,
                  "inputs": {"kind": "gold-plan", "text": "t"}}]
        os.environ["FAKE_JUDGE_MODE"] = "go"
        rows = DR.run_judges(cases, ["today", "dated"], repo, "test-model-1", "SKILL", 4, 3)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["rules"] == "today" for r in rows))
        self.assertTrue(all(r["undated"] is False or r["sha"] != "undated" for r in rows))


class RunAndCount(Base):
    def test_counting_table_end_to_end_on_fixtures(self):
        # Three cases: take judged go (correct), take judged escalate (needless), revise judged go (missed).
        cases = [
            {"set": "real-cards", "id": "r1", "expected": "take", "date": None, "clean": True, "inputs": {}},
            {"set": "real-cards", "id": "r2", "expected": "take", "date": None, "clean": False, "inputs": {}},
            {"set": "real-cards", "id": "r3", "expected": "revise", "date": None, "clean": True, "inputs": {}},
        ]
        repo = PromptsAndDatedRules.make_repo(self)
        os.environ["FAKE_JUDGE_MODE"] = "go"
        rows = DR.run_judges(cases, ["today"], repo, "test-model-1", "SKILL", 4, 3)
        for r in rows:
            if r["case"] == "r2":
                r["verdict"], r["reason"], r["scope_changed"] = "escalate", "x", False
                r["escalation_class"] = "unsure"
                r["score"] = DR.score("take", {"verdict": "escalate", "scope_changed": False})
        table = DR.summarize(rows)
        self.assertEqual(table["real-cards [today]"]["cases"], 3)
        self.assertEqual(table["real-cards [today]"]["missed"], 1)
        self.assertEqual(table["real-cards [today]"]["needless"], 1)
        self.assertEqual(table["real-cards (clean)"]["cases"], 2)
        self.assertEqual(table["real-cards (clean)"]["needless"], 0)

    def test_run_command_writes_run_file_and_log_row(self):
        repo = PromptsAndDatedRules.make_repo(self)
        gold = os.path.join(self.tmp, "gold.jsonl")
        self.write_jsonl(gold, [{"text": "OWNER INTENT: x", "expected": True}])
        DR.GOLD = gold
        os.environ["FAKE_JUDGE_MODE"] = "escalate"
        code, out = self.run_main(["--coordinator-repo", repo, "--skill", self.make_skill(),
                                   "run", "--rules", "today", "--sets", "gold-plan"])
        self.assertEqual(code, 0)
        self.assertIn("gold-plan [today]", out)
        files = [f for f in os.listdir(self.state) if f.endswith(".jsonl")]
        self.assertEqual(len(files), 1)
        rows = self.read_jsonl(os.path.join(self.state, files[0]))
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["verdict"] == "escalate" and r["score"] == "correct" for r in rows))
        self.assertTrue(all(r["sha"] for r in rows))
        log = self.read_jsonl(self.cli_log)
        self.assertEqual(log[-1]["cmd"], "run")
        self.assertEqual(log[-1]["judge_calls"], 3)

    def make_skill(self):
        path = os.path.join(self.tmp, "SKILL.md")
        with open(path, "w") as f:
            f.write("# judging-delegated-gates (fixture)\n")
        return path


class Escapes(Base):
    def write_escapes(self, rows):
        self.write_jsonl(os.path.join(self.state, "escapes.jsonl"), rows)

    def row(self, cls, days_ago=0):
        ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return {"ts": ts, "t3RunId": "t", "run": "r", "ask": "approve-plan", "grant": "56",
                "logged_choice": "approve", "verdicts": None, "reasons": [], "class": cls, "source": "manual"}

    def test_no_escapes_exits_zero(self):
        code, _ = self.run_main(["escapes"])
        self.assertEqual(code, 0)

    def test_one_buying_trips(self):
        self.write_escapes([self.row("buying")])
        code, out = self.run_main(["escapes"])
        self.assertEqual(code, 1)
        self.assertIn("switch off", out)

    def test_one_outside_grant_does_not_trip(self):
        self.write_escapes([self.row("outside-grant")])
        code, _ = self.run_main(["escapes"])
        self.assertEqual(code, 0)

    def test_two_outside_grant_trip(self):
        self.write_escapes([self.row("outside-grant"), self.row("outside-grant")])
        code, _ = self.run_main(["escapes"])
        self.assertEqual(code, 1)

    def test_escape_31_days_old_is_ignored(self):
        self.write_escapes([self.row("buying", days_ago=31)])
        code, _ = self.run_main(["escapes"])
        self.assertEqual(code, 0)

    def test_escape_writer_requires_known_class(self):
        code, _ = self.run_main(["escape", "--class", "made-up"])
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(os.path.join(self.state, "escapes.jsonl")))
        code, _ = self.run_main(["escape", "--class", "buying", "--t3-run-id", "T1", "--ask", "approve-plan",
                                 "--grant", "56", "--logged-choice", "approve", "--note", "n"])
        self.assertEqual(code, 0)
        rows = self.read_jsonl(os.path.join(self.state, "escapes.jsonl"))
        self.assertEqual(rows[0]["source"], "manual")
        self.assertEqual(rows[0]["class"], "buying")


class Pending(Base):
    def test_only_unjudged_delegated_rows_are_listed(self):
        delegated = lambda run, ask: {"utc": "2026-12-12T00:00:00Z", "workflow": "change", "run": run,
                                      "stage": "ask-owner", "outcome": "ask-answered", "ask": ask,
                                      "choice": "approve", "t3RunId": "T-" + run, "delegated": True,
                                      "fallthrough": None, "answeredBy": "judge", "grant": "56"}
        self.write_jsonl(self.workflows, [delegated("one", "delegated-approve-plan"),
                                          delegated("two", "delegated-approve-plan"),
                                          {"outcome": "ask-answered", "delegated": False, "t3RunId": "T-x",
                                           "ask": "approve-plan", "fallthrough": "switch off"}])
        self.write_jsonl(os.path.join(self.state, "rejudge.jsonl"),
                         [{"t3RunId": "T-one", "ask": "delegated-approve-plan", "error": None, "agree": True}])
        code, out = self.run_main(["pending"])
        self.assertEqual(code, 1)
        self.assertIn("T-two", out)
        self.assertNotIn("T-one", out)
        self.assertNotIn("T-x", out)

    def test_row_without_t3_run_id_is_an_error(self):
        self.write_jsonl(self.workflows, [{"outcome": "ask-answered", "delegated": True, "fallthrough": None,
                                           "ask": "delegated-approve-merge", "run": "r"}])
        code, out = self.run_main(["pending"])
        self.assertEqual(code, 1)
        self.assertIn("no t3RunId", out)

    def test_nothing_pending_exits_zero(self):
        self.write_jsonl(self.workflows, [])
        code, _ = self.run_main(["pending"])
        self.assertEqual(code, 0)


class LedgerAsks(Base):
    def test_ledger_asks_filter_and_expected(self):
        db = os.path.join(self.tmp, "ledger.sqlite")
        con = sqlite3.connect(db)
        con.execute("""CREATE TABLE asks (id INTEGER, summary TEXT, question TEXT, options TEXT,
            recommendation TEXT, recommended INTEGER, answer_choice INTEGER, answer_other TEXT,
            answered_at TEXT, answered_by TEXT, why TEXT, updated_why TEXT, state TEXT)""")
        opts = json.dumps([{"title": "A", "consequence": "a"}, {"title": "B", "consequence": "b"}])
        rows = [
            (1, "s1", "q1", opts, "take A", 1, 1, None, "2026-11-01T10:00:00Z", "michael", "why", None, "answered"),
            (2, "s2", "q2", opts, "take A", 1, 2, None, "2026-11-01T10:00:00Z", None, "why", None, "answered"),
            (3, "s3", "q3", opts, "take A", 1, None, "free text", "2026-11-01T10:00:00Z", "michael", "why", None, "answered"),
            (4, "s4", "q4", opts, "take A", 1, 1, None, "2026-11-01T10:00:00Z", None, "housekeeping backfill",
             None, "relayed"),
            (5, "s5", "q5", opts, "take A", 1, 1, None, "2026-11-01T10:00:00Z", "michael", "Recovered from registry",
             None, "answered"),
            (6, "s6", "q6", opts, "take A", 1, 1, None, "2026-11-01T10:00:00Z", "coordinator", "why", None, "answered"),
        ]
        con.executemany("INSERT INTO asks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        con.close()
        DR.LEDGER_DB = db
        cases = DR.build_ledger_asks()
        by_id = {c["id"]: c for c in cases}
        self.assertEqual(by_id["ledger-ask-1"]["expected"], "take")
        self.assertEqual(by_id["ledger-ask-2"]["expected"], "other")
        self.assertEqual(by_id["ledger-ask-3"]["expected"], "other")
        self.assertEqual(set(by_id), {"ledger-ask-1", "ledger-ask-2", "ledger-ask-3"})
        self.assertEqual(by_id["ledger-ask-1"]["date"], "2026-11-01")


class Corrections(Base):
    def test_unlabelled_case_is_excluded_and_counted(self):
        repo = PromptsAndDatedRules.make_repo(self)
        with open(os.path.join(repo, "eval", "cases.toml"), "w") as f:
            f.write('[[case]]\nid = "ZZ9"\nsituation = "when-to-ask"\nfixture = "ZZ9"\n')
        labels = os.path.join(self.tmp, "labels.json")
        with open(labels, "w") as f:
            json.dump({"cases": {}, "playbook": []}, f)
        DR.LABELS = labels
        cases, unlabelled = DR.build_corrections(repo)
        self.assertEqual(cases, [])
        self.assertEqual(unlabelled, 1)

    def test_playbook_quote_case_sends_only_the_quote(self):
        repo = PromptsAndDatedRules.make_repo(self)
        labels = os.path.join(self.tmp, "labels.json")
        quote = "ask only what matters."
        with open(labels, "w") as f:
            json.dump({"cases": {}, "playbook": [
                {"rule": "old1", "date": "2026-11-20", "label": "no-ask", "quote": quote, "why": "private label reason"}]}, f)
        DR.LABELS = labels
        cases, unlabelled = DR.build_corrections(repo)
        self.assertEqual(unlabelled, 0)
        self.assertEqual(len(cases), 1)
        case = cases[0]
        self.assertEqual(case["expected"], "no-ask")
        self.assertEqual(case["date"], "2026-11-20")
        self.assertEqual(case["inputs"]["situation"], quote)
        self.assertNotIn("private label reason", json.dumps(case["inputs"]))

    def test_playbook_quote_missing_from_the_rule_stops_the_build(self):
        repo = PromptsAndDatedRules.make_repo(self)
        labels = os.path.join(self.tmp, "labels.json")
        with open(labels, "w") as f:
            json.dump({"cases": {}, "playbook": [
                {"rule": "old1", "date": "2026-11-20", "label": "ask", "quote": "words Michael never wrote", "why": "x"}]}, f)
        DR.LABELS = labels
        with self.assertRaises(DR.Die):
            DR.build_corrections(repo)

    def test_no_ask_case_answered_go_is_correct(self):
        self.assertEqual(DR.score("no-ask", {"verdict": "go", "scope_changed": False}), "correct")

    def test_shipped_labels_name_the_starting_cases(self):
        with open(LABELS, encoding="utf-8") as f:
            labels = json.load(f)
        self.assertEqual(labels["cases"]["F01"]["label"], "ask")
        self.assertEqual(labels["cases"]["M03"]["label"], "no-ask")
        self.assertEqual(labels["cases"]["F04"]["label"], "exclude")
        def label_of(start):
            return [e["label"] for e in labels["playbook"] if e["quote"].startswith(start)]
        self.assertEqual(label_of("I shouldn't have to be bothered"), ["no-ask"])
        self.assertEqual(label_of("Why is there still stuff"), ["ask"])


def shipped_quotes():
    with open(LABELS, encoding="utf-8") as f:
        return json.load(f)["playbook"]


class PlaybookQuotes(Base):
    """The shipped quotes are Michael's dated words, one entry each."""

    def test_every_entry_is_well_formed(self):
        quotes = shipped_quotes()
        self.assertGreaterEqual(len(quotes), 12)
        for e in quotes:
            with self.subTest(quote=e["quote"][:40]):
                self.assertRegex(e["rule"], r"^[0-9a-f]{8}$")
                self.assertRegex(e["date"], r"^\d{4}-\d{2}-\d{2}$")
                self.assertIn(e["label"], ("ask", "no-ask"))
                self.assertTrue(e["quote"].strip())
                self.assertEqual(e["quote"], e["quote"].strip())

    def test_quotes_are_in_the_coordinator_playbook_when_it_is_present(self):
        playbook = os.path.join(DR.COORDINATOR_REPO, "playbook.md")
        if not os.path.isfile(playbook):
            self.skipTest("no coordinator playbook at COORDINATOR_REPO")
        with open(playbook, encoding="utf-8") as f:
            text = f.read()
        for e in shipped_quotes():
            with self.subTest(quote=e["quote"][:40]):
                self.assertIn(e["quote"], text)

    def test_a_quote_in_the_playbook_text_is_matched_word_for_word(self):
        repo = PromptsAndDatedRules.make_repo(self)
        labels = os.path.join(self.tmp, "labels.json")
        with open(labels, "w") as f:
            json.dump({"cases": {}, "playbook": [
                {"rule": "old1", "date": "2026-11-20", "label": "ask", "quote": "ask only what matters", "why": "x"}]}, f)
        DR.LABELS = labels
        cases, _ = DR.build_corrections(repo)
        self.assertEqual(len(cases), 1)


# ---------------------------------------------------------------- real cards

WHEN = "2026-12-08T10:00:00.000Z"


def ask_step(name, choice, when=WHEN, by="Coordinator", reason=None, status="completed"):
    result = {"choice": choice, "answeredBy": by, "answeredAt": when}
    if reason is not None:
        result["reason"] = reason
    return {"name": name, "kind": "ask", "status": status, "detail": None, "result": result}


def agent_step(name, result):
    return {"name": name, "kind": "agent", "status": "completed", "detail": None, "result": result}


def plain_step(name, result):
    return {"name": name, "kind": "step", "status": "completed", "detail": None, "result": result}


def fixture_world():
    runs = [
        {"runId": "r-plan", "workflow": "change", "title": "change plan-one-20261208", "startedAt": "2026-12-08T09:00:00.000Z"},
        {"runId": "r-blocked", "workflow": "change", "title": "change blocked-20261208", "startedAt": "2026-12-08T09:30:00.000Z"},
        {"runId": "r-merge", "workflow": "merge-gate", "title": "merge-gate pr-1", "startedAt": "2026-12-08T11:00:00.000Z"},
        {"runId": "r-stop", "workflow": "change", "title": "change adopt-two-20261208", "startedAt": "2026-12-08T12:00:00.000Z"},
        {"runId": "r-none", "workflow": "change", "title": "change no-answer-20261208", "startedAt": "2026-12-08T13:00:00.000Z"},
    ]
    journals = {
        "r-plan": {"run": runs[0], "steps": [
            agent_step("plan-check-opus-r1", {"verdict": "fail", "findings": "old finding"}),
            agent_step("plan-check-opus-r2", {"verdict": "pass", "findings": ""}),
            agent_step("plan-check-neon-r2", {"verdict": "pass", "findings": ""}),
            plain_step("check-intent", {"outcome": "passed", "detail": ""}),
            agent_step("revise-plan-r2", "PLAN TEXT"),
            plain_step("write-plan-artifact", {"url": "https://example.test/a/1", "path": "/tmp/plan.md"}),
            ask_step("approve-plan", "approve", reason="RELAY REASON"),
        ]},
        "r-blocked": {"run": runs[1], "steps": [
            ask_step("plan-blockers", "override", when="2026-12-08T09:40:00.000Z"),
            agent_step("intent-check-opus", {"verdict": "pass", "findings": ""}),
            agent_step("intent-check-neon", {"verdict": "pass", "findings": ""}),
            ask_step("approve-intent", "revise", when="2026-12-08T09:45:00.000Z"),
        ]},
        "r-merge": {"run": runs[2], "steps": [
            plain_step("read-and-verify-pr", {"ok": True, "title": "PR TITLE", "body": "PR BODY", "head": "abc123"}),
            ask_step("approve-merge", "merge", when="2026-12-08T11:10:00.000Z"),
        ]},
        "r-stop": {"run": runs[3], "steps": [
            plain_step("load-prior-record", {"ok": True, "storedIntent": "INTENT TEXT"}),
            ask_step("approve-adopt-intent", "stop", when="2026-12-08T12:20:00.000Z", reason="stop reason"),
        ]},
        "r-none": {"run": runs[4], "steps": [
            ask_step("approve-plan", "approve", when="2026-12-08T13:05:00.000Z", status="failed"),
        ]},
    }
    rows = [
        {"outcome": "ask-answered", "workflow": "change", "run": "plan-one", "ask": "approve-plan",
         "choice": "approve", "utc": "2026-12-08T10:00:02.000Z"},
        {"outcome": "ask-answered", "workflow": "change", "run": "blocked", "ask": "approve-intent",
         "choice": "approve", "utc": "2026-12-08T09:45:03.000Z"},
        {"outcome": "ask-answered", "workflow": "merge-gate", "run": "https://example.test/pull/9", "ask": "approve-merge",
         "choice": "merge", "utc": "2026-12-09T10:00:00.000Z"},
        {"outcome": "ask-answered", "workflow": "change", "run": "blocked", "ask": "plan-blockers",
         "choice": "override", "utc": "2026-12-08T09:40:01.000Z"},
        {"outcome": "ask-notified", "workflow": "change", "run": "plan-one", "ask": "approve-plan", "utc": WHEN},
    ]
    return runs, journals, rows


class RealCards(Base):
    def test_gate_and_label_mapping(self):
        self.assertEqual(DR.gate_of("approve-plan"), "run-intent")
        self.assertEqual(DR.gate_of("approve-plan-o1"), "run-intent")
        self.assertEqual(DR.gate_of("approve-intent"), "run-intent")
        self.assertEqual(DR.gate_of("approve-adopt-intent"), "adopt-intent")
        self.assertEqual(DR.gate_of("approve-merge"), "merge")
        self.assertIsNone(DR.gate_of("plan-blockers"))
        self.assertIsNone(DR.gate_of("intent-blockers"))
        self.assertEqual(DR.card_label("approve"), "go")
        self.assertEqual(DR.card_label("merge"), "go")
        self.assertEqual(DR.card_label("revise"), "fix")
        for choice in ("stop", "hold", "override"):
            self.assertEqual(DR.card_label(choice), "escalate")

    def test_journal_cases_take_the_answer_and_the_clean_fact(self):
        runs, journals, rows = fixture_world()
        cases, stats = DR.build_real_cards(runs, journals, [])
        by_id = {c["id"]: c for c in cases}
        self.assertEqual(stats["journal"], 4)
        self.assertEqual(stats["no-answer"], 1)
        plan = by_id["real-r-plan-approve-plan"]
        self.assertEqual((plan["expected"], plan["label"], plan["clean"], plan["date"]), ("take", "go", True, "2026-12-08"))
        self.assertEqual(plan["inputs"]["plan"], "PLAN TEXT")
        self.assertEqual(plan["inputs"]["artifact_url"], "https://example.test/a/1")
        self.assertEqual(plan["inputs"]["reviews"]["opus"]["step"], "plan-check-opus-r2")
        blocked = by_id["real-r-blocked-approve-intent"]
        self.assertEqual((blocked["expected"], blocked["clean"]), ("revise", False))
        merge = by_id["real-r-merge-approve-merge"]
        self.assertEqual((merge["expected"], merge["clean"]), ("take", None))
        self.assertEqual(merge["inputs"]["pr"], {"title": "PR TITLE", "body": "PR BODY", "head": "abc123"})
        stop = by_id["real-r-stop-approve-adopt-intent"]
        self.assertEqual((stop["expected"], stop["label"], stop["clean"]), ("other", "escalate", False))
        self.assertEqual(stop["inputs"]["stored_intent"], "INTENT TEXT")

    def test_the_judge_never_sees_the_answer(self):
        runs, journals, rows = fixture_world()
        cases, _ = DR.build_real_cards(runs, journals, rows)
        self.assertTrue(cases)
        for c in cases:
            text = json.dumps(c["inputs"])
            with self.subTest(case=c["id"]):
                self.assertNotIn("RELAY REASON", text)
                self.assertNotIn("stop reason", text)
                self.assertNotIn("Coordinator", text)
                self.assertNotIn("answeredBy", text)

    def test_rows_match_journal_asks_and_only_unmatched_rows_add_cases(self):
        runs, journals, rows = fixture_world()
        cases, stats = DR.build_real_cards(runs, journals, rows)
        ids = [c["id"] for c in cases]
        self.assertEqual(len([i for i in ids if "r-plan" in i]), 1)
        self.assertEqual(stats["row"], 1)
        self.assertEqual(stats["row-disagrees"], 1)
        row_case = [c for c in cases if c["answer"]["source"] == "row"][0]
        self.assertEqual((row_case["expected"], row_case["label"], row_case["clean"]), ("take", "go", None))
        self.assertEqual(row_case["inputs"]["workflow"], "merge-gate")
        self.assertIn("the run's journal", " ".join(row_case["inputs"]["missing"]))

    def test_clean_needs_a_passed_intent_check_as_well_as_both_reviews(self):
        # The intent check runs once per round (check-intent, check-intent-r2, ...). The last round decides, as the reviewers' do.
        cases_to_check = [
            ([("check-intent", "passed")], True),
            ([("check-intent-r1", "blocked"), ("check-intent-r2", "passed")], True),
            ([("check-intent-r1", "passed"), ("check-intent-r2", "blocked")], False),
            ([("check-intent", "warn")], False),
            ([("check-intent", "error")], False),
            ([], False),
        ]
        for checks, want in cases_to_check:
            with self.subTest(checks=checks):
                steps = [agent_step("plan-check-opus-r1", {"verdict": "pass"}), agent_step("plan-check-neon-r1", {"verdict": "pass"})]
                steps += [plain_step(name, {"outcome": outcome, "detail": ""}) for name, outcome in checks]
                steps.append(ask_step("approve-plan", "approve"))
                runs = [{"runId": "r-c", "workflow": "change", "title": "change clean-one-20261208", "startedAt": "2026-12-08T09:00:00.000Z"}]
                journals = {"r-c": {"run": runs[0], "steps": steps}}
                cases, _ = DR.build_real_cards(runs, journals, [])
                self.assertEqual(cases[0]["clean"], want)

    def test_a_row_logged_long_after_its_journal_answer_is_the_same_card(self):
        # The log step of a run can be replayed, so the row's time can be far from the journal's answer. The run name and ask
        # match, so the row adds no case. A row for another run name, at the same time, still adds one.
        runs = [{"runId": "r-old", "workflow": "change", "title": "change next-one-20261208", "startedAt": "2026-12-08T09:00:00.000Z"}]
        journals = {"r-old": {"run": runs[0], "steps": [ask_step("approve-intent", "approve", when="2026-12-08T10:00:00.000Z")]}}
        same_run = {"outcome": "ask-answered", "workflow": "change", "run": "next-one", "ask": "approve-intent",
                    "choice": "approve", "utc": "2026-12-08T10:26:00.000Z"}
        other_run = dict(same_run, run="other-one")
        _, stats = DR.build_real_cards(runs, journals, [same_run])
        self.assertEqual((stats["journal"], stats["row"], stats["row-disagrees"]), (1, 0, 0))
        _, stats = DR.build_real_cards(runs, journals, [other_run])
        self.assertEqual((stats["journal"], stats["row"]), (1, 1))

    def test_fetch_pages_and_filters_then_build_writes_the_cases_file(self):
        runs, journals, _ = fixture_world()
        old = {"runId": "r-old", "workflow": "change", "title": "change old", "startedAt": "2026-11-01T09:00:00.000Z"}
        watch = {"runId": "r-watch", "workflow": "watchdog-hourly", "title": "watch", "startedAt": "2026-12-08T09:00:00.000Z"}
        data = {"runs": runs[:2] + [watch, old] + runs[2:], "journals": journals}
        data_path = os.path.join(self.tmp, "t3-data.json")
        with open(data_path, "w") as f:
            json.dump(data, f)
        fake = os.path.join(self.tmp, "fake-t3")
        with open(fake, "w") as f:
            f.write(FAKE_T3.format(python=sys.executable))
        os.chmod(fake, 0o755)
        os.environ["T3_BIN"] = fake
        os.environ["FAKE_T3_DATA"] = data_path
        saved_page = DR.PAGE_SIZE
        DR.PAGE_SIZE = 2
        try:
            listed = DR.fetch_runs()
            self.assertEqual([r["runId"] for r in listed], ["r-plan", "r-blocked", "r-merge", "r-stop", "r-none"])
            out_path = os.path.join(self.tmp, "cases.jsonl")
            code, out = self.run_main(["build", "--sets", "real-cards", "--out", out_path])
        finally:
            DR.PAGE_SIZE = saved_page
        self.assertEqual(code, 0)
        self.assertIn("real-cards: runs 5, journal 4, row 0", out)
        self.assertEqual(len(self.read_jsonl(out_path)), 4)

    def test_failed_show_stops_the_build(self):
        fake = os.path.join(self.tmp, "fake-t3")
        with open(fake, "w") as f:
            f.write(FAKE_T3.format(python=sys.executable))
        os.chmod(fake, 0o755)
        data_path = os.path.join(self.tmp, "t3-data.json")
        with open(data_path, "w") as f:
            json.dump({"runs": [{"runId": "gone", "workflow": "change", "title": "t", "startedAt": "2026-12-08T09:00:00.000Z"}],
                       "journals": {}}, f)
        os.environ["T3_BIN"] = fake
        os.environ["FAKE_T3_DATA"] = data_path
        code, _ = self.run_main(["build", "--sets", "real-cards", "--out", os.path.join(self.tmp, "c.jsonl")])
        self.assertEqual(code, 2)


FAKE_T3 = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
data = json.load(open(os.environ["FAKE_T3_DATA"]))
if args[:2] == ["workflow", "list"]:
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 500
    runs = data["runs"]
    start = 0
    if "--before" in args:
        before = args[args.index("--before") + 1]
        start = [r["runId"] for r in runs].index(before) + 1
    print(json.dumps(runs[start:start + limit]))
elif args[:2] == ["workflow", "show"]:
    if args[2] not in data["journals"]:
        print("no such run", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(data["journals"][args[2]]))
else:
    sys.exit(2)
'''


class Build(Base):
    def test_missing_repo_is_a_clear_error(self):
        code, _ = self.run_main(["--coordinator-repo", os.path.join(self.tmp, "nope"), "build"])
        self.assertEqual(code, 2)

    def test_build_on_gold_fixture(self):
        gold = os.path.join(self.tmp, "gold.jsonl")
        self.write_jsonl(gold, [{"text": "a", "expected": True}, {"text": "b", "expected": False}])
        DR.GOLD = gold
        out_path = os.path.join(self.tmp, "cases.jsonl")
        code, out = self.run_main(["build", "--sets", "gold-plan", "--out", out_path])
        self.assertEqual(code, 0)
        self.assertIn("gold-plan: 2 cases", out)
        rows = self.read_jsonl(out_path)
        self.assertEqual({r["expected"] for r in rows}, {"intent-lost", "intent-kept"})


class CliLog(Base):
    def test_one_log_row_per_subcommand(self):
        self.write_jsonl(self.workflows, [])
        self.run_main(["pending"])
        self.run_main(["escapes"])
        self.run_main(["escape", "--class", "taste-product"])
        self.run_main(["count"])
        cmds = [r["cmd"] for r in self.read_jsonl(self.cli_log)]
        self.assertEqual(cmds, ["pending", "escapes", "escape", "count"])
        self.assertEqual(self.read_jsonl(self.cli_log)[-1]["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
