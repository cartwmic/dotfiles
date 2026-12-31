"""Black-box tests for dot_local/bin/executable_role-cost: a made-up T3 database and a stand-in `t3` on PATH, through the real command line.

    python3 tests/role-cost/test_role_cost.py -v
"""
import collections
import datetime
import hashlib
import json
import os
import re
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import t3_store  # noqa: E402

COMMAND = ROOT / "dot_local/bin/executable_role-cost"
DAY = "2026-12-22"
TABLES = "orchestration_v2_projection_"
# The stand-in answers like `t3 usage cost`: the prepared file, with the two days it was asked for. It keeps what it was asked.
FAKE_T3 = """#!%s
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
open(here + "/asked", "a").write(" ".join(args) + "\\n")
answer = json.load(open(here + "/answer.json"))
if "fail" in answer:
    sys.exit(answer["fail"])
if "text" in answer:
    print(answer["text"])
    sys.exit()
print(json.dumps(answer))
""" % sys.executable


def usage(fresh, cached, written, output, *models, status="complete"):
    """One turn's token record. T3's `inputTokens` holds all three kinds of input."""
    record = {"usageStatus": status, "inputTokens": fresh + cached + written, "cachedInputTokens": cached, "cacheCreationTokens": written, "outputTokens": output}
    return dict(record, models=list(models)) if models else record


def bucket(provider, model, fresh, cached, written, output, day=DAY):
    """One T3 cost row, from the dollars of its four kinds of token."""
    return {"day": day, "provider": provider, "model": model, "costUsd": fresh + cached + written + output,
            "t3CostUsd": fresh + cached + written + output,
            "categoryCostUsd": {"input": fresh, "cacheRead": cached, "cacheWrite": written, "output": output}}


class RoleCost(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="role-cost-")
        self.addCleanup(scratch.cleanup)
        self.bin = Path(scratch.name) / "bin"
        self.userdata = Path(scratch.name) / "t3" / "userdata"
        self.bin.mkdir()
        self.store = self.userdata / "statev2.sqlite"
        (self.bin / "t3").write_text(FAKE_T3)
        (self.bin / "t3").chmod(0o755)
        self.count = 0
        with sqlite3.connect(self.make_store()) as db:
            db.executescript("""
                create table %(t)sprovider_threads (provider_thread_id, thread_id, driver, provider_instance_id, updated_at, payload_json);
                create table %(t)sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json);
                create table %(t)smessages (message_id, thread_id, role, created_at, payload_json);
            """ % dict(t=TABLES))
        self.turn("Seat: Old", "claudeAgent", usage(9, 9, 9, 9, "claude-a"), at="2026-01-01T12:00:00.000Z")

    def make_store(self):
        self.userdata.mkdir(parents=True)
        return self.store

    def sql(self, script):
        db = sqlite3.connect(self.store)
        db.executescript(script)
        db.close()

    def turn(self, first_line, driver, record, at=DAY + "T12:00:00.000Z", role="user", field="text", instance=None):
        """A thread whose first user message is `first_line` (None: no message), with one turn. A later message names another role and must not count."""
        self.count += 1
        n, home = str(self.count), self.userdata.parent
        t3_store.add(home, TABLES + "provider_threads", provider_thread_id="p" + n, thread_id="t" + n, driver=driver, provider_instance_id=instance or driver, updated_at=at)
        t3_store.add(home, TABLES + "provider_turns", provider_turn_id="u" + n, thread_id="t" + n, provider_thread_id="p" + n, completed_at=at,
                     payload_json=json.dumps({"turnTokenUsage": record} if record else {}))
        for order, text in (("2", "Seat: Later"), ("1", first_line)) if first_line is not None else ():
            t3_store.add(home, TABLES + "messages", message_id="m" + n + order, thread_id="t" + n, role=role, created_at="2026-12-01T00:00:0%sZ" % order,
                         payload_json=json.dumps({field: text}))

    def cost(self, *buckets, **changes):
        answer = {"contractVersion": 6, "timeZone": "UTC", "costUsd": sum(b.get("costUsd", 0) for b in buckets), "unpricedRecords": 0, "buckets": list(buckets)}
        answer.update(changes)
        self.answer({k: v for k, v in answer.items() if v is not None})

    def answer(self, answer):
        (self.bin / "answer.json").write_text(json.dumps(answer))

    def run_it(self, *args):
        env = {"PATH": str(self.bin), "HOME": str(self.userdata.parent), "T3CODE_HOME": str(self.userdata.parent)}
        return subprocess.run([sys.executable, str(COMMAND), *(args or ("--since", DAY, "--until", DAY))], env=env, capture_output=True, text=True, timeout=30)

    def tasks(self, *rows, since=DAY, until=DAY):
        program = self.bin / "task-cost"
        lines = ["\t".join((turn, job, how[0] if how else "written")) for turn, job, *how in rows]
        program.write_text(f"""#!{sys.executable}
import sys
assert sys.argv[1:] == ["--since", {since!r}, "--until", {until!r}, "--turns"], sys.argv
for line in {lines!r}:
    print(line)
""")
        program.chmod(0o755)

    def test_allowance_snapshot_uses_individual_turns(self):
        first, second = "2026-12-26", "2026-12-27"
        self.tasks(("u2", "JOB-12"), ("u13", "JOB-12"), ("u14", "JOB-13"), since=first, until=second)
        self.turn("Seat: Lead", "codex", usage(0, 248_972_805, 0, 0, "a"), at=first + "T23:53:58Z")
        for n, time, count in [(13, "02:36:02", 37_676_807), (14, "02:44:21", 7_753_465)]:
            t3_store.add(self.userdata.parent, TABLES + "provider_turns", provider_turn_id=f"u{n}", thread_id="t2",
                         provider_thread_id="p2", completed_at=second + "T" + time + "Z",
                         payload_json=json.dumps({"turnTokenUsage": usage(0, count, 0, 0, "a")}))
        self.turn("Seat: Builder", "codex", usage(0, 2, 0, 0, "b"), at=first + "T13:00:00Z")
        self.cost(dict(bucket("codex", "a", 0, 100, 0, 0, first), pricedCachedInputTokens=250_000_000),
                  bucket("codex", "b", 0, 10, 0, 0, first),
                  dict(bucket("codex", "a", 0, 20, 0, 0, second), pricedCachedInputTokens=50_000_000))
        result = self.run_it("--since", first, "--until", second, "--breakdown", "--thread", "t2", "--through", second + "T02:36:02Z")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["rows"], [
            dict(day=first, job="JOB-12", role="lead", kind="cacheRead", tokens=248_972_805, cents=9959),
            dict(day=second, job="JOB-12", role="lead", kind="cacheRead", tokens=37_676_807, cents=1507)])
        self.assertEqual((report["totalTokens"], report["totalCents"], report["turns"]), (286_649_612, 11466, 2))

    def test_two_priced_models_count_the_turn_once(self):
        self.tasks(("u2", "JOB-1"))
        self.turn("Seat: Lead", "codex", usage(0, 15, 0, 0, "a", "b"))
        self.cost(bucket("codex", "a", 0, 1, 0, 0), bucket("codex", "b", 0, 2, 0, 0))
        result = self.run_it("--since", DAY, "--until", DAY, "--breakdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["rows"], [
            dict(day=DAY, job="JOB-1", role="lead", kind="cacheRead", tokens=15, cents=300)])

    def test_rules_without_commands(self):
        rules = runpy.run_path(str(COMMAND))
        labels = rules["parse_jobs"]("u1\tJOB-1\twritten\nu2\tno record\tno record\n")
        self.assertEqual(labels, {"u1": ("JOB-1", "written"), "u2": ("unassigned", "no record")})
        for bad in ("u1\tJOB-1\twritten\n" * 2, "u1", "u1\tJOB-1", "\tJOB-1\twritten"):
            with self.assertRaises(rules["Stop"]):
                rules["parse_jobs"](bad)
        payer = rules["Payer"](DAY, "JOB-2", "lead", "written")
        key = (DAY, "codex", "a")
        amounts, _ = rules["share"]({key: {"input": 10}}, {key[:2]: {"a": {(payer, False): {"input": 10}}}}, {key: {"input": 8, "cap": 8}}, True)
        self.assertEqual(amounts[payer, "input"], 8)
        self.assertEqual(amounts[(DAY, "unassigned", "outside T3", "outside T3"), "input"], 2)
        self.assertEqual(rules["breakdown_cents"]({(DAY, "JOB-2", "lead", "input"): .016}, False), {(DAY, "JOB-2", "lead", "input"): 2})

    def test_what_placed_the_cost_agrees_with_the_rows_to_the_cent(self):
        self.tasks(("u2", "checks", "shared"), ("u3", "JOB-1", "inherited"), ("u4", "JOB-1", "written"))
        for _ in range(3):
            self.turn("Seat: Lead", "codex", usage(1, 1, 1, 1, "a"))
        self.cost(bucket("codex", "a", .11, .22, .05, .13))
        report = json.loads(self.run_it("--since", DAY, "--until", DAY, "--breakdown").stdout)
        checks = sum(r["cents"] for r in report["rows"] if r["job"] == "checks")
        self.assertEqual(round(report["placedUSD"][DAY]["shared"] * 100), checks)
        self.assertEqual((sum(r["cents"] for r in report["rows"]), round(sum(report["placedUSD"][DAY].values()) * 100)), (51, 51))

    def test_rounding_reconciles_each_day_only_for_complete_reports(self):
        cents = runpy.run_path(str(COMMAND))["breakdown_cents"]
        days = ("2026-12-26", "2026-12-27")
        shares = {(day, "JOB-1", "lead", kind): .006 for day in days for kind in ("input", "output")}
        for partial, expected in [(False, [1, 1]), (True, [2, 2])]:
            rows = cents(shares, partial)
            self.assertEqual([sum(n for key, n in rows.items() if key[0] == day) for day in days], expected)

    def test_assignment_diagnostics_reach_terminal_and_history(self):
        self.tasks()
        self.cost()
        args = ("--breakdown", "--since", DAY, "--until", DAY)
        program = self.bin / "task-cost"
        history = self.userdata.parent / ".local/state/agent-ops/role-cost.jsonl"
        for code, message in [(0, "repository unavailable"), (17, "board unavailable")]:
            program.write_text(f"#!{sys.executable}\nimport sys\nprint({message!r}, file=sys.stderr)\nsys.exit({code})\n")
            result = self.run_it(*args)
            self.assertEqual(result.returncode, int(bool(code)))
            self.assertIn(message, result.stderr)
            event = json.loads(history.read_text().splitlines()[-1])
            self.assertEqual(event["assignmentStderr"], message + "\n")
            if code:
                self.assertIn("exit status 17", event["error"])
            else:
                self.assertEqual(event["report"], json.loads(result.stdout))

    def test_outside_spending_and_action_history(self):
        self.tasks(("u2", "JOB-1"))
        self.turn("Seat: Lead", "codex", usage(10, 0, 0, 0, "a"))
        self.cost(dict(bucket("codex", "a", 10, 0, 0, 0), t3CostUsd=8, totals={"uncachedInputTokens": 8}))
        args = ("--since", DAY, "--until", DAY, "--breakdown")
        rows = json.loads(self.run_it(*args).stdout)["rows"]
        self.assertEqual([(r["job"], r["role"], r["cents"]) for r in rows], [("JOB-1", "lead", 800), ("unassigned", "outside T3", 200)])
        self.assertEqual(self.table(), {"lead": 8, "outside T3": 2})
        self.assertEqual(json.loads(self.run_it("--since", DAY, "--until", DAY, "--thread", "t2").stdout)["dollarsWithoutHelpers"], 8)
        self.assertEqual(json.loads(self.run_it(*args, "--thread", "t2").stdout)["totalCents"], 800)
        self.assertEqual(self.run_it("--through", "bad", *args, "--thread=t4").returncode, 2)
        self.answer({"fail": 17})
        self.assertEqual(self.run_it(*args, "--thread", "t3").returncode, 1)
        history = self.userdata.parent / ".local/state/agent-ops/role-cost.jsonl"
        events = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual([e["exit"] for e in events], [0, 0, 2, 1])
        self.assertEqual([events[i]["thread"] for i in (1, 3)], ["t2", "t3"])
        self.assertIn("--through", events[2]["error"])
        self.assertEqual((events[2]["since"], events[2]["until"], events[2]["thread"]), (DAY, DAY, "t4"))
        self.assertIn("exit 17", events[3]["error"])
        self.assertEqual(events[0]["report"]["rows"], rows)

    def test_old_reports_accept_shortened_options(self):
        self.turn("Seat: Lead", "codex", usage(10, 0, 0, 0, "a"))
        self.cost(bucket("codex", "a", 5, 0, 0, 0))
        after = DAY + "T00:00:00Z"
        for short, full in [
            (["--si", DAY, "--un", DAY], ["--since", DAY, "--until", DAY]),
            (["--thre", "t2", "--af", after], ["--thread", "t2", "--after", after]),
            (["--t=t2", "--a=" + after], ["--thread", "t2", "--after", after]),
        ]:
            with self.subTest(short=short):
                expected = self.run_it(*full)
                self.assertEqual(expected.returncode, 0, expected.stderr)
                actual = self.run_it(*short)
                self.assertEqual(actual.returncode, 0, actual.stderr)
                self.assertEqual(actual.stdout, expected.stdout)
        self.assertFalse((self.userdata.parent / ".local/state/agent-ops/role-cost.jsonl").exists())

    def test_shortened_options_are_refused_and_logged_once(self):
        self.tasks()
        self.cost()
        for flag, args in [
            ("--break", ["--break", "--since", DAY, "--until", DAY]),
            ("--si", ["--breakdown", "--si", DAY, "--until", DAY]),
            ("--thr", ["--breakdown", "--thr", "bad"]),
        ]:
            result = self.run_it(*args)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertIn("unrecognized arguments: " + flag, result.stderr)
        history = self.userdata.parent / ".local/state/agent-ops/role-cost.jsonl"
        events = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual([(e["action"], e["step"], e["exit"]) for e in events],
                         [("breakdown", "arguments", 2)] * 3)
        for event, flag in zip(events, ("--break", "--si", "--thr")):
            self.assertIn("unrecognized arguments: " + flag, event["error"])

    def test_missing_t3_amount_stays_outside_even_with_same_model(self):
        self.tasks(("u2", "JOB-1"))
        self.turn("Seat: Lead", "codex", usage(10, 0, 0, 0, "a"))
        outside = bucket("codex", "a", 0, 4, 0, 0)
        del outside["t3CostUsd"]
        self.cost(bucket("codex", "a", 5, 0, 0, 0), outside)
        result = self.run_it("--since", DAY, "--until", DAY, "--breakdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)["rows"]
        self.assertEqual([(r["job"], r["kind"], r["cents"]) for r in rows],
                         [("JOB-1", "input", 500), ("unassigned", "cacheRead", 400)])

    def test_outside_only_day_needs_no_turn(self):
        self.tasks()
        self.cost(dict(bucket("codex", "a", 1, 0, 0, 0), t3CostUsd=0))
        result = self.run_it("--since", DAY, "--until", DAY, "--breakdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["rows"], [
            dict(day=DAY, job="unassigned", role="outside T3", kind="input", tokens=0, cents=100)])
        self.assertEqual(self.table(), {"outside T3": 1})

    def test_breakdown(self):
        self.tasks(("u2", "JOB-12"), ("u3", "no record", "no record"), ("u4", "no record", "no record"), ("u5", "JOB-12", "inherited"))
        root = self.userdata.parent / ".local/state/agent-ops"
        root.mkdir(parents=True)
        (root / "agent-check-utility.jsonl").write_text(json.dumps(
            dict(ts=DAY + "T15:00:00+00:00", action="utility-sample", cost_usd=.005)) + "\n")
        (root / "agent-check.jsonl").write_text("".join(
            json.dumps(dict(utc=DAY + "T12:00:00Z", action=name, cost_usd=cost)) + "\n"
            for name, cost in [("bench", .02), ("stop", .01), ("churn", .03), ("triage", .01), ("quiet", .01), ("vouch", .02)]))
        self.turn("Seat: Lead\nBoard item: AGENT-12 (private text)", "codex", dict(usage(3, 1, 0, 0, "a"), otherUsage={"inputTokens": 40, "outputTokens": 2}))
        self.turn("Seat: Lead\nYour job is board item AGENT-13", "codex", usage(1, 3, 0, 0, "a"))
        self.turn("Seat: Reviewer\nRead-only independent review of owner/repo#31 at abc", "codex", usage(0, 0, 1, 0, "a"))
        self.turn("Seat: Lead\nSee also AGENT-12", "codex", usage(0, 0, 0, 2, "a"))
        self.turn("Seat: Lead", "codex", None)
        self.cost(bucket("codex", "a", 8, 4, 3, 1), bucket("codex", "missing", 1, 0, 0, 0))
        result = self.run_it("--since", DAY, "--until", DAY, "--breakdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("private", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["loggedCheckUSD"], {DAY: {"live": .08, "tests": .025}})
        rows = {(r["job"], r["role"], r["kind"]): (r["tokens"], r["cents"]) for r in report["rows"]}
        self.assertEqual(len(rows), len(report["rows"]))
        self.assertEqual(rows["JOB-12", "lead", "cacheRead"], (1, 100))
        self.assertEqual(rows["unassigned", "lead", "cacheRead"], (3, 300))
        self.assertEqual(rows["unassigned", "not placed", "input"], (0, 100))
        self.assertEqual(rows["JOB-12", "lead", "input"], (3, 600))
        self.assertEqual(rows["unassigned", "lead", "input"], (1, 200))
        self.assertEqual(rows["unassigned", "reviewer", "cacheWrite"], (1, 300))
        self.assertEqual(rows["JOB-12", "lead", "output"], (2, 100))
        self.assertEqual(report["placedUSD"], {DAY: {"written": 7, "inherited": 1, "no record": 8, "no turn": 1}})
        self.assertEqual(report["unpricedHelpers"], [dict(day=DAY, job="JOB-12", role="lead", inputTokens=40, outputTokens=2)])
        self.assertEqual(report["totalTokens"], 11)
        self.assertEqual(report["totalCents"], 1700)
        self.assertEqual(report["turnsWithoutTokens"], 1)
        self.assertEqual(sum(v for _, v in rows.values()), 1700)
        self.assertEqual(sum(n for n, _ in rows.values()), 11)

    def test_unpriced_turn_does_not_erase_adjacent_assignments(self):
        self.tasks(("u2", "JOB-1"), ("u4", "JOB-2"))
        self.turn("Seat: Lead", "codex", usage(2, 0, 0, 0, "a"))
        for n, model in [(3, "unpriced"), (4, "a")]:
            t3_store.add(self.userdata.parent, TABLES + "provider_turns", provider_turn_id=f"u{n}", thread_id="t2",
                         provider_thread_id="p2", completed_at=DAY + f"T1{n}:00:00Z",
                         payload_json=json.dumps({"turnTokenUsage": usage(1, 0, 0, 0, model)}))
        self.cost(bucket("codex", "a", 3, 0, 0, 0))
        for extra in ((), ("--through", DAY + "T12:30:00Z")):
            result = self.run_it("--since", DAY, "--until", DAY, "--breakdown", *extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = {r["job"]: (r["tokens"], r["cents"]) for r in json.loads(result.stdout)["rows"]}
            self.assertEqual(rows, {"JOB-1": (2, 200)} if extra else
                             {"JOB-1": (2, 200), "unassigned": (1, 0), "JOB-2": (1, 100)})

    def test_breakdown_mixed_thread_keeps_its_share_and_does_not_guess(self):
        self.tasks(("u2", "no record", "no record"), ("u3", "JOB-2"))
        for count in (3, 7):
            self.turn("Seat: Lead", "codex", usage(0, count, 0, 0, "a"))
        self.cost(bucket("codex", "a", 0, 1, 0, 0))
        args = ("--since", DAY, "--until", DAY, "--breakdown", "--thread", "t2")
        result = self.run_it(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["rows"], [dict(day=DAY, job="unassigned", role="lead", kind="cacheRead", tokens=3, cents=30)])
        self.assertEqual(report["loggedCheckUSD"][DAY], {"tests": None, "live": None})
        # The full report reconciles to the bill even if turn counts exceed
        # billed counts. A snapshot uses the known rate of the named model.
        self.cost(dict(bucket("codex", "a", 0, 1, 0, 0), pricedCachedInputTokens=5))
        self.assertEqual(json.loads(self.run_it(*args).stdout)["totalCents"], 60)
        self.assertEqual(json.loads(self.run_it(*args[:-2]).stdout)["totalCents"], 100)
        log = self.userdata.parent / ".local/state/agent-ops/agent-check.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("broken")
        result = self.run_it(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("check log", result.stderr)
        self.assertEqual(json.loads(result.stdout)["totalTokens"], 3)

    def test_breakdown_rounds_each_utc_day_separately(self):
        tomorrow = "2026-12-23"
        self.tasks(until=tomorrow)
        for day in (DAY, tomorrow):
            self.turn("Seat: Lead", "codex", usage(1, 0, 0, 0, "a"), at=day + "T12:00:00Z")
        self.cost(*(bucket("codex", "a", .016, 0, 0, 0, day) for day in (DAY, tomorrow)))
        result = self.run_it("--since", DAY, "--until", tomorrow, "--breakdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row["cents"] for row in json.loads(result.stdout)["rows"]], [2, 2])

    def table(self, *args):
        """{role: dollars} of a run that worked, after checking that the rows add up to the printed total and to T3's own."""
        result = self.run_it(*args)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.text = result.stdout
        rows = {m[1]: round(float(m[2].replace(",", "")) * 100) for m in re.finditer(r"^(\S.*?) +([\d,]+\.\d\d) +[\d.]+%$", result.stdout, re.M)}
        total = rows.pop("total")
        own = json.loads((self.bin / "answer.json").read_text())["costUsd"]
        self.assertEqual(sum(rows.values()), total)
        self.assertEqual(total, round(own * 100))
        self.assertIn("T3's own total: $%s" % format(own, ",.2f"), result.stdout)
        return {role: cents / 100 for role, cents in rows.items()}

    def stops(self, *names):
        """The run ends non-zero with one sentence that holds each of `names`, and prints no table."""
        result = self.run_it()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        for name in names:
            self.assertIn(name, result.stderr)

    def one_lead(self, record=None, **changes):
        self.turn("Seat: Lead", "claudeAgent", record or usage(1, 1, 1, 1, "claude-a"), **changes)
        self.cost(bucket("claude", "claude-a", 1, 1, 1, 1))

    # What it shares out.

    def test_each_kind_of_token_is_shared_by_its_own_tokens(self):
        self.turn("Seat: Lead", "claudeAgent", usage(1, 90, 0, 50, "claude-a"))
        self.turn("Seat: Builder", "claudeAgent", usage(3, 10, 5, 50, "claude-a"))
        self.cost(bucket("claude", "claude-a", 4, 100, 7, 20))
        self.assertEqual(self.table(), {"lead": 1 + 90 + 0 + 10, "builder": 3 + 10 + 7 + 10})
        self.assertIn("estimate", self.text)

    def test_codex_is_included_and_never_mixed_with_another_provider(self):
        self.turn("Seat: Lead", "claudeAgent", usage(5, 0, 0, 0, "claude-a"))
        self.turn("Seat: Reviewer", "codex", usage(500, 0, 0, 0, "gpt-a"))
        self.cost(bucket("claude", "claude-a", 30, 0, 0, 0), bucket("codex", "gpt-a", 12, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 30, "reviewer": 12})

    def test_an_effort_suffix_finds_the_model_and_an_exact_name_wins(self):
        self.turn("Seat: Lead", "antigravity", usage(5, 0, 0, 0, "gemini-a-medium"))
        self.turn("Seat: Planner", "antigravity", usage(5, 0, 0, 0, "gemini-a-high"))
        self.turn("Seat: Scout", "antigravity", usage(5, 0, 0, 0, "gemini-b-high"))
        self.cost(bucket("antigravity", "gemini-a", 8, 0, 0, 0), bucket("antigravity", "gemini-b", 3, 0, 0, 0), bucket("antigravity", "gemini-b-high", 2, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 4, "planner": 4, "scout": 2, "not placed": 3})

    def test_a_model_with_another_name_in_the_cost_is_found(self):
        self.turn("Seat: Lead", "antigravity", usage(5, 0, 0, 0, "gemini-helium-high"))
        self.cost(bucket("antigravity", "gemini-4-helium", 8, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 8})

    def test_two_cost_rows_for_one_model_are_one_model(self):
        self.turn("Seat: Lead", "antigravity", usage(5, 0, 0, 0, "gemini-a-low"))
        self.cost(bucket("antigravity", "gemini-a", 8, 0, 0, 0), bucket("antigravity", "gemini-a", 1, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 9})

    def test_a_turn_that_names_no_model_counts_for_every_model_of_its_provider(self):
        self.turn("Seat: Lead", "pi", usage(10, 0, 0, 0))
        self.turn("Seat: Builder", "pi", usage(30, 0, 0, 0))
        self.cost(bucket("pi", "x/one", 4, 0, 0, 0), bucket("pi", "y/two", 8, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 3, "builder": 9})

    def test_cost_with_no_matching_turn_is_not_placed(self):
        self.turn("Seat: Lead", "claudeAgent", usage(5, 5, 0, 5, "claude-a"))
        self.cost(bucket("claude", "claude-a", 1, 1, 6, 1), bucket("claude", "claude-b", 2, 0, 0, 0), bucket("codex", "gpt-a", 4, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 3, "not placed": 12})

    def test_each_day_is_shared_by_its_own_turns_and_both_days_count(self):
        self.turn("Seat: Lead", "claudeAgent", usage(5, 0, 0, 0, "claude-a"), at="2026-12-21T00:00:00.000Z")
        self.turn("Seat: Builder", "claudeAgent", usage(5, 0, 0, 0, "claude-a"), at="2026-12-22T23:59:59.999Z")
        self.turn("Seat: Scout", "claudeAgent", usage(500, 0, 0, 0, "claude-a"), at="2026-12-23T00:00:00.000Z")
        self.turn("Seat: Scout", "claudeAgent", None, at="2026-12-23T00:00:00.000Z")
        self.turn("Seat: Scout", "claudeAgent", usage(500, 0, 0, 0, "claude-a"), at="2026-12-20T23:59:59.999Z")
        self.cost(bucket("claude", "claude-a", 1, 0, 0, 0, day="2026-12-21"), bucket("claude", "claude-a", 9, 0, 0, 0))
        self.assertEqual(self.table("--since", "2026-12-21", "--until", DAY), {"lead": 1, "builder": 9})
        self.assertEqual((self.bin / "asked").read_text(), "usage cost --since 2026-12-21 --until %s\n" % DAY)
        self.assertNotIn("no token count", self.text)

    def test_rows_add_up_when_plain_rounding_would_not(self):
        for role in ("Lead", "Builder", "Scout"):
            self.turn("Seat: " + role, "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        self.cost(bucket("claude", "claude-a", 100, 0, 0, 0))
        self.assertEqual(sorted(self.table().values()), [33.33, 33.33, 33.34])

    # Whose turn it is.

    def test_ways_to_write_one_role_are_one_role(self):
        for line in ("Seat: Builder", "Seat: builder. Model: claude-a", "Seat: Builder (claude-a)", "Seat: BUILDER, claude-a", "Do this task.\n\nSeat: Builder - x"):
            self.turn(line, "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        for line in ("Seat: Reviewer gpt-a", "Seat: Reviewers"):
            self.turn(line, "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        self.turn("Seat: Fast-Ship Lead (claude-a)", "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        self.cost(bucket("claude", "claude-a", 8, 0, 0, 0))
        self.assertEqual(self.table(), {"builder": 5, "reviewer": 2, "lead": 1})

    def test_without_a_seat_line_the_instance_names_the_role(self):
        quoted = "hello\n" + "line\n" * 20 + "Seat: Quoted"
        self.turn("Seat: Lead", "claudeAgent", usage(1, 0, 0, 0, "claude-a"), instance="seat-scout")
        for line, instance in (("hello", "seat-lead"), ("hello", "coordinator"), ("hello", None), (quoted, None), (None, None)):
            self.turn(line, "claudeAgent", usage(1, 0, 0, 0, "claude-a"), instance=instance)
        self.cost(bucket("claude", "claude-a", 7, 0, 0, 0))
        # The chat of seat-lead ran on the plain program later: that turn has no role from the earlier instance.
        t3_store.add(self.userdata.parent, TABLES + "provider_threads", provider_thread_id="later", thread_id="t3", driver="claudeAgent", provider_instance_id="claudeAgent", updated_at=DAY + "T13:00:00Z")
        t3_store.add(self.userdata.parent, TABLES + "provider_turns", provider_turn_id="later", thread_id="t3", provider_thread_id="later", completed_at=DAY + "T13:00:00Z",
                     payload_json=json.dumps({"turnTokenUsage": usage(1, 0, 0, 0, "claude-a")}))
        self.assertEqual(self.table(), {"lead": 2, "coordinator": 1, "no role named": 4})
        self.assertNotIn("hello", self.text)

    # What it says beside the table.

    def test_it_says_how_many_turns_had_no_tokens_and_what_had_no_price(self):
        self.turn("Seat: Scout", "claudeAgent", {"usageStatus": "unavailable", "models": ["claude-a"]})
        self.turn("Seat: Scout", "codex", None)
        self.turn("Seat: Lead", "claudeAgent", usage(5, 0, 0, 0, "claude-a", status="partial"))
        no_price = {"day": DAY, "provider": "antigravity", "model": "gemini-new", "costUsd": 0}
        self.cost(bucket("claude", "claude-a", 4, 0, 0, 0), no_price, unpricedRecords=278)
        self.assertEqual(self.table(), {"lead": 4})
        self.assertIn("2 of 3 turns", self.text)
        self.assertIn("278", self.text)

    def test_a_day_without_cost_is_said_and_is_no_error(self):
        self.cost()
        result = self.run_it()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, "T3 has no cost for %s.\n" % DAY)

    def test_a_day_without_cost_inside_a_range_is_named(self):
        self.one_lead()
        self.table("--since", "2026-12-21", "--until", DAY)
        self.assertIn("T3 has no cost for 2026-12-21.", self.text)

    # What it asks and what it leaves alone.

    def test_without_days_it_asks_for_today_in_utc(self):
        self.cost()
        for zone in ("EAST-14", "WEST+12"):   # at any hour, the local day of one of them is not the UTC day
            with self.subTest(zone):
                (self.bin / "asked").unlink(missing_ok=True)
                before = datetime.datetime.now(datetime.timezone.utc).date()
                result = subprocess.run([sys.executable, str(COMMAND)], env={"PATH": str(self.bin), "T3CODE_HOME": str(self.userdata.parent), "TZ": zone},
                                        capture_output=True, text=True, timeout=30)
                after = datetime.datetime.now(datetime.timezone.utc).date()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn((self.bin / "asked").read_text(), ["usage cost --since %s --until %s\n" % (day, day) for day in (before, after)])

    def test_the_database_is_unchanged(self):
        self.one_lead()
        before = hashlib.sha256(self.store.read_bytes()).hexdigest(), self.store.stat().st_mtime_ns, os.listdir(self.userdata)
        self.table()
        self.assertEqual((hashlib.sha256(self.store.read_bytes()).hexdigest(), self.store.stat().st_mtime_ns, os.listdir(self.userdata)), before)

    # When it stops.

    def test_stops_without_t3(self):
        self.one_lead()
        (self.bin / "t3").unlink()
        self.stops("t3", "not found")

    def test_stops_when_t3_fails_or_prints_something_else(self):
        self.one_lead()
        self.answer({"fail": "first line\nno such command: usage"})
        self.stops("t3 usage cost", "no such command: usage")
        self.answer({"text": "hello"})
        self.stops("t3 usage cost", "JSON")

    def test_stops_on_another_contract_time_zone_or_sum(self):
        self.one_lead()
        for changes, names in (({"contractVersion": 7}, ("contractVersion", "7")), ({"timeZone": "Europe/Paris"}, ("timeZone", "Europe/Paris")),
                               ({"costUsd": 5}, ("$4.00", "$5.00"))):
            with self.subTest(changes):
                self.cost(bucket("claude", "claude-a", 1, 1, 1, 1), **changes)
                self.stops(*names)

    def test_stops_when_a_field_of_the_cost_is_gone(self):
        self.one_lead()
        row = bucket("claude", "claude-a", 1, 1, 1, 1)
        for field in ("contractVersion", "timeZone", "costUsd", "unpricedRecords", "buckets"):
            with self.subTest(field):
                self.cost(row, **{field: None})
                self.stops(field)
        for field in row.keys() - {"t3CostUsd"}:  # Only present for spending inside T3.
            with self.subTest(field):
                self.cost({k: v for k, v in row.items() if k != field}, costUsd=4)
                self.stops(field)
        for field in row["categoryCostUsd"]:
            with self.subTest(field):
                self.cost(dict(row, categoryCostUsd={k: v for k, v in row["categoryCostUsd"].items() if k != field}))
                self.stops(field)

    def test_stops_when_the_database_a_table_or_a_column_is_gone(self):
        self.one_lead()
        whole = self.store.read_bytes()
        for change, name in (("alter table %sprovider_turns rename to x" % TABLES, TABLES + "provider_turns"),
                             ("alter table %sprovider_threads rename to x" % TABLES, TABLES + "provider_threads"),
                             ("alter table %smessages rename to x" % TABLES, TABLES + "messages"),
                             ("alter table %sprovider_turns rename completed_at to x" % TABLES, "completed_at"),
                             ("alter table %sprovider_threads rename driver to x" % TABLES, "driver"),
                             ("alter table %sprovider_threads rename updated_at to x" % TABLES, "updated_at"),
                             ("alter table %smessages rename created_at to x" % TABLES, "created_at")):
            with self.subTest(change):
                self.sql(change)
                self.stops(name)
                self.store.write_bytes(whole)
        self.store.unlink()
        self.stops("statev2.sqlite")
        self.assertEqual(os.listdir(self.userdata), [])

    def test_stops_when_a_field_of_a_turn_is_gone(self):
        whole = usage(1, 1, 1, 1, "claude-a")
        before = self.store.read_bytes()
        for field in whole:
            with self.subTest(field):
                self.store.write_bytes(before)
                self.one_lead({k: v for k, v in whole.items() if k != field})
                self.stops(field)

    def test_stops_when_the_messages_changed(self):
        before = self.store.read_bytes()
        for changes, name in (({"field": "body"}, "text"), ({"role": "person"}, "user message")):
            with self.subTest(changes):
                self.store.write_bytes(before)
                self.one_lead(**changes)
                self.stops(name)

    def test_stops_when_there_is_cost_but_no_turn_with_tokens(self):
        self.turn("Seat: Lead", "claudeAgent", None)
        self.cost(bucket("claude", "claude-a", 1, 1, 1, 1))
        self.stops("no turn", DAY)
        self.tasks()
        result = self.run_it("--since", DAY, "--until", DAY, "--breakdown")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("no turn", result.stderr)

    def test_one_thread_costs_what_its_own_turns_since_a_time_cost(self):
        self.turn("Seat: Lead", "claudeAgent", dict(usage(1, 1, 1, 1, "claude-a"), otherUsage={"inputTokens": 40, "outputTokens": 2}))   # t2, 12:00
        self.turn("Seat: Lead", "claudeAgent", usage(3, 3, 3, 3, "claude-a"))
        self.cost(bucket("claude", "claude-a", 4, 8, 12, 16))
        for more, dollars, turns, helpers in (((), 10.0, 1, 42), (("--after", DAY + "T12:00:00Z"), 10.0, 1, 42), (("--after", DAY + "T12:00:01Z"), 0, 0, 0)):
            result = self.run_it("--thread", "t2", "--since", DAY, *more)
            self.assertEqual((result.returncode, json.loads(result.stdout)), (0, {"dollarsWithoutHelpers": dollars, "turns": turns, "helperTokens": helpers, "turnsWithoutTokens": 0}), result.stderr)
        self.assertEqual(self.run_it("--after", DAY + "T12:00:00Z").returncode, 2)

    def cached_codex_turn(self, start, end, *calls):
        """A lead's Codex turn u2 in thread t2 whose calls are in the local cache, each of 100 cached tokens."""
        self.turn("Seat: Lead", "codex", usage(0, 100 * len(calls), 0, 0, "a"), at=end)
        for table, key, fields in (("provider_threads", "provider_thread_id", {"payload_json": json.dumps({"nativeThreadRef": {"nativeId": "s"}})}),
                                   ("provider_turns", "provider_turn_id", {"started_at": start})):
            t3_store.update(self.userdata.parent, TABLES + table, key, "p2" if table == "provider_threads" else "u2", **fields)
        rows = [[round(datetime.datetime.fromisoformat(at).timestamp() * 1000), 0, 0, 0, 100, 0, 0, 0, at, None, 0, None] for at in calls]
        (self.userdata / "usage-scan-cache-v23.json.changes").write_text(json.dumps({"models": ["a"], "sessions": ["s"], "files": {"/tmp/s.jsonl": {"p": "codex", "r": rows}}}))

    def test_a_time_with_milliseconds_leaves_out_what_ran_earlier_in_that_second(self):
        self.cached_codex_turn(DAY + "T12:00:00.000Z", DAY + "T12:01:00.000Z", DAY + "T12:00:05.200Z", DAY + "T12:00:05.700Z")
        self.cost(bucket("codex", "a", 0, 4, 0, 0))
        for after, dollars, turns in ((".200", 4, 1), (".201", 2, 1), (".700", 2, 1), (".701", 0, 0)):
            with self.subTest(after):
                result = json.loads(self.run_it("--thread", "t2", "--after", DAY + "T12:00:05" + after + "Z", "--until", DAY).stdout)
                self.assertEqual((result["dollarsWithoutHelpers"], result["turns"]), (dollars, turns))

    def test_a_turn_counts_on_the_days_of_its_calls_in_every_view(self):
        after = "2026-12-23"
        self.cached_codex_turn(DAY + "T23:50:00.000Z", after + "T00:01:00.000Z", DAY + "T23:55:00.000Z")   # finished the next day, all its calls were before midnight
        self.turn("Seat: Scout", "codex", usage(0, 100, 0, 0, "a"), at=after + "T10:00:00.000Z")
        self.cost(bucket("codex", "a", 0, 5, 0, 0, day=after))
        thread = json.loads(self.run_it("--thread", "t2", "--since", after, "--until", after).stdout)
        self.assertEqual((thread["dollarsWithoutHelpers"], thread["turns"]), (0, 0))
        self.assertEqual(self.table("--since", after, "--until", after), {"scout": 5})
        self.tasks(("u2", "JOB-1"), ("u3", "JOB-2"), since=after, until=after)
        for extra, turns, cents in (((), 1, 500), (("--thread", "t2"), 0, 0), (("--through", after + "T09:00:00Z"), 0, 0), (("--through", after + "T11:00:00Z"), 1, 500)):
            with self.subTest(extra):
                report = json.loads(self.run_it("--breakdown", "--since", after, "--until", after, *extra).stdout)
                self.assertEqual((report["turns"], report["totalCents"]), (turns, cents))

    def test_refuses_days_it_cannot_read(self):
        for args in (("--since", "yesterday"), ("--since", "2026-12-22", "--until", "2026-12-21")):
            with self.subTest(args):
                result = self.run_it(*args)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertFalse((self.bin / "asked").exists())

    def test_recovers_usage_from_local_caches_with_call_day_bucketing_and_nearest_reply(self):
        # Day 1 and Day 2: a cross-midnight Codex turn, an unavailable Antigravity turn, a nearest-reply Antigravity call,
        # an unmapped T3-owned Antigravity conversation, and a Claude subagent helper from scan cache.
        d1, d2 = "2026-12-27", "2026-12-28"
        # Set up threads & turns in SQLite directly so we have nativeThreadRef / nativeTurnRef and started_at/completed_at.
        with sqlite3.connect(self.store) as db:
            # Lead thread on Antigravity (turn 1 unavailable in SQLite)
            db.execute("insert into %sprovider_threads (provider_thread_id, driver, updated_at, payload_json) values (?,?,?,?)" % TABLES,
                       ("pt-ag", "antigravity", d2 + "T12:00:00Z",
                        json.dumps({"nativeThreadRef": {"nativeId": "conv-ag"}})))
            db.execute("insert into %sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json) values (?,?,?,?,?,?)" % TABLES,
                       ("turn-ag-1", "th-ag", "pt-ag", d1 + "T10:00:00Z", d1 + "T10:01:00Z",
                        json.dumps({"nativeTurnRef": {"nativeId": "conv-ag:turn:1"},
                                    "turnTokenUsage": {"usageStatus": "unavailable", "models": ["gemini-4-neon-medium"]}})))
            db.execute("insert into %smessages (message_id, thread_id, role, created_at, payload_json) values (?,?,?,?,?)" % TABLES,
                       ("m-ag", "th-ag", "user", d1 + "T09:59:00Z", json.dumps({"text": "Seat: Lead\nwork"})))
            # Reviewer thread on Codex (cross-midnight turn: started d1 23:59, completed d2 00:02)
            db.execute("insert into %sprovider_threads (provider_thread_id, driver, updated_at, payload_json) values (?,?,?,?)" % TABLES,
                       ("pt-cx", "codex", d2 + "T12:00:00Z",
                        json.dumps({"nativeThreadRef": {"nativeId": "sess-cx"}})))
            db.execute("insert into %sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json) values (?,?,?,?,?,?)" % TABLES,
                       ("turn-cx-1", "th-cx", "pt-cx", d1 + "T23:59:00Z", d2 + "T00:02:00Z",
                        json.dumps({"turnTokenUsage": {"usageStatus": "unavailable", "models": ["gpt-6.3-astra"]}})))
            db.execute("insert into %smessages (message_id, thread_id, role, created_at, payload_json) values (?,?,?,?,?)" % TABLES,
                       ("m-cx", "th-cx", "user", d1 + "T23:58:00Z", json.dumps({"text": "Seat: Reviewer\nreview"})))
            # Scout thread on Claude (helper subagent in scan cache)
            db.execute("insert into %sprovider_threads (provider_thread_id, driver, updated_at, payload_json) values (?,?,?,?)" % TABLES,
                       ("pt-cl", "claudeAgent", d2 + "T12:00:00Z",
                        json.dumps({"nativeThreadRef": {"nativeId": "sess-cl"}})))
            db.execute("insert into %sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json) values (?,?,?,?,?,?)" % TABLES,
                       ("turn-cl-1", "th-cl", "pt-cl", d1 + "T11:00:00Z", d1 + "T11:05:00Z",
                        json.dumps({"turnTokenUsage": {"usageStatus": "complete", "inputTokens": 100, "cachedInputTokens": 0,
                                                       "cacheCreationTokens": 0, "outputTokens": 10, "models": ["claude-opus-5-6"]}})))
            db.execute("insert into %smessages (message_id, thread_id, role, created_at, payload_json) values (?,?,?,?,?)" % TABLES,
                       ("m-cl", "th-cl", "user", d1 + "T10:59:00Z", json.dumps({"text": "Seat: Scout\nread"})))

        def ms(iso):
            return int(datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)

        # Antigravity cache: rid-1 has a named copy on Dec 26 and an unnamed duplicate copy on d1 (max(ts) keeps d1, matching t3 usage cost!),
        # rid-2 is nearest reply before start on d1, rid-3 is unmapped conv on d1.
        ag_cache = {
            "strings": ["", "gemini-4-neon"],
            "databases": {
                "/tmp/t3/userdata/providers/antigravity/p/conversations/conv-ag.db": {
                    "m": [[0, 1]],
                    "c": [
                        [ms("2026-12-26T23:59:50Z"), 1, 0, 0, 100, 0, 0, 0, 0, 0, 4, 1, [7, "rid-1"]],
                        [ms(d1 + "T10:00:30Z"), 0, 0, 0, 100, 0, 0, 0, 0, 0, 0, 2, [7, "rid-1"]],
                        [ms(d1 + "T09:59:50Z"), 1, 0, 0, 50, 0, 0, 0, 0, 0, 4, 1, [7, "rid-2"]],
                    ],
                },
                "/tmp/t3/userdata/providers/antigravity/p/conversations/conv-unmapped.db": {
                    "m": [[0, 1]],
                    "c": [[ms(d1 + "T10:00:30Z"), 1, 0, 0, 50, 0, 0, 0, 0, 0, 4, 1, [7, "rid-3"]]],
                },
            },
        }
        (self.userdata / "usage-antigravity-cache-v1.json").write_text(json.dumps(ag_cache))

        # Scan cache (.changes): Codex cross-midnight (call on d1 and call on d2) + Claude subagent helper ONLY (parent stays in SQLite!).
        scan_cache = {
            "models": ["gpt-6.3-astra", "claude-haiku-5-5"],
            "sessions": ["sess-cx", "sess-cl"],
            "files": {
                "/tmp/codex/rollout.jsonl": {
                    "p": "codex",
                    "r": [
                        [ms(d1 + "T23:59:30Z"), 0, 0, 0, 100, 0, 0, 0, "cx-1", None, 0, None],
                        [ms(d2 + "T00:01:00Z"), 0, 0, 0, 100, 0, 0, 0, "cx-2", None, 0, None],
                    ],
                },
                "/tmp/claude/sess-cl/subagents/agent-1.jsonl": {
                    "p": "claude",
                    "r": [
                        [ms(d1 + "T11:02:00Z"), 1, 1, 0, 100, 0, 0, 0, "cl-h1", None, 0, None],
                    ],
                },
            },
        }
        (self.userdata / "usage-scan-cache-v23.json.changes").write_text(json.dumps(scan_cache))

        self.cost(
            dict(bucket("antigravity", "gemini-4-neon", 0, 10, 0, 0, day=d1), totals={"uncachedInputTokens": 0, "cachedInputTokens": 200, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=10),
            dict(bucket("codex", "gpt-6.3-astra", 0, 4, 0, 0, day=d1), totals={"uncachedInputTokens": 0, "cachedInputTokens": 100, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=4),
            dict(bucket("codex", "gpt-6.3-astra", 0, 6, 0, 0, day=d2), totals={"uncachedInputTokens": 0, "cachedInputTokens": 100, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=6),
            dict(bucket("claude", "claude-opus-5-6", 3, 0, 0, 0, day=d1), totals={"uncachedInputTokens": 100, "cachedInputTokens": 0, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=3),
            dict(bucket("claude", "claude-haiku-5-5", 0, 2, 0, 0, day=d1), totals={"uncachedInputTokens": 0, "cachedInputTokens": 100, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=2),
        )
        self.tasks(("turn-ag-1", "AGENT-1"), ("turn-cx-1", "AGENT-2"), ("turn-cl-1", "AGENT-3"), since=d1, until=d2)

        # Default role summary: Antigravity $10 split 150/200 ($7.50) lead (of which $2.50 nearest) + 50/200 ($2.50) not placed;
        # Codex $4 (d1) + $6 (d2) = $10 reviewer; Claude parent ($3 from SQLite!) + helper ($2 from scan cache) = $5 scout. Total = $25.00 exact.
        res = self.run_it("--since", d1, "--until", d2)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Placed on the nearest reply: $2.50.", res.stdout)
        self.assertIn("lead                     7.50", res.stdout)
        self.assertIn("reviewer                10.00", res.stdout)
        self.assertIn("scout                    5.00", res.stdout)
        self.assertIn("not placed               2.50", res.stdout)
        self.assertIn("total                   25.00", res.stdout)

        # Breakdown JSON: exact daily totals ($19 on d1, $6 on d2), nearestReplyCents = 250, and each job placed accurately.
        bd = self.run_it("--since", d1, "--until", d2, "--breakdown")
        self.assertEqual(bd.returncode, 0, bd.stderr)
        rep = json.loads(bd.stdout)
        self.assertEqual(rep["totalCents"], 2500)
        self.assertEqual(rep["nearestReplyCents"], 250)
        by_job = collections.Counter()
        for r in rep["rows"]:
            by_job[(r["day"], r["job"])] += r["cents"]
        self.assertEqual(by_job[(d1, "AGENT-1")], 750)
        self.assertEqual(by_job[(d1, "unassigned")], 250)
        self.assertEqual(by_job[(d1, "AGENT-2")], 400)
        self.assertEqual(by_job[(d2, "AGENT-2")], 600)
        self.assertEqual(by_job[(d1, "AGENT-3")], 500)

        # --breakdown --thread th-ag must exclude unmapped Antigravity calls!
        bd_th = self.run_it("--since", d1, "--until", d2, "--breakdown", "--thread", "th-ag")
        self.assertEqual(bd_th.returncode, 0, bd_th.stderr)
        rep_th = json.loads(bd_th.stdout)
        self.assertEqual(rep_th["totalCents"], 750)
        self.assertTrue(all(r["job"] == "AGENT-1" for r in rep_th["rows"]))

        # --thread th-cl dollarsWithoutHelpers must include parent ($3) and EXCLUDE subagent helper ($2)!
        th_cl = self.run_it("--since", d1, "--until", d1, "--thread", "th-cl")
        self.assertEqual(th_cl.returncode, 0, th_cl.stderr)
        self.assertEqual(json.loads(th_cl.stdout)["dollarsWithoutHelpers"], 3.0)

        # --thread th-cx: day 1 ($4, 1 turn) + day 2 ($6, 1 turn) == combined ($10, 1 turn), matching every other view!
        th_cx_both = json.loads(self.run_it("--since", d1, "--until", d2, "--thread", "th-cx").stdout)
        self.assertEqual((th_cx_both["dollarsWithoutHelpers"], th_cx_both["turns"]), (10.0, 1))
        self.cost(dict(bucket("codex", "gpt-6.3-astra", 0, 4, 0, 0, day=d1), totals={"uncachedInputTokens": 0, "cachedInputTokens": 100, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=4))
        for extra in ((), ("--after", d1 + "T23:00:00Z")):
            th_cx_d1 = self.run_it("--since", d1, "--until", d1, "--thread", "th-cx", *extra)
            self.assertEqual(th_cx_d1.returncode, 0, th_cx_d1.stderr)
            self.assertEqual(json.loads(th_cx_d1.stdout), {"dollarsWithoutHelpers": 4.0, "turns": 1, "helperTokens": 0, "turnsWithoutTokens": 0})
        # --breakdown --thread th-cx on d1 alone charges day-1 calls ($4) AND counts turns == 1 (never dollars beside 0 turns).
        self.tasks(("turn-cx-1", "AGENT-2"), since=d1, until=d1)
        bd_cx_d1 = self.run_it("--since", d1, "--until", d1, "--breakdown", "--thread", "th-cx")
        self.assertEqual(bd_cx_d1.returncode, 0, bd_cx_d1.stderr)
        rep_cx_d1 = json.loads(bd_cx_d1.stdout)
        self.assertEqual((rep_cx_d1["totalCents"], rep_cx_d1["turns"]), (400, 1))
        self.cost(dict(bucket("codex", "gpt-6.3-astra", 0, 6, 0, 0, day=d2), totals={"uncachedInputTokens": 0, "cachedInputTokens": 100, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=6))
        th_cx_d2 = json.loads(self.run_it("--since", d2, "--until", d2, "--thread", "th-cx").stdout)
        self.assertEqual((th_cx_d2["dollarsWithoutHelpers"], th_cx_d2["turns"]), (6.0, 1))
        self.assertEqual(4.0 + th_cx_d2["dollarsWithoutHelpers"], th_cx_both["dollarsWithoutHelpers"])

        # Cross-midnight turn whose ONLY call ran on d1 (complete in SQLite on d2): running d2 alone must NOT double-count via SQLite!
        with sqlite3.connect(self.store) as db:
            db.execute("insert into %sprovider_threads (provider_thread_id, driver, updated_at, payload_json) values (?,?,?,?)" % TABLES,
                       ("pt-xm", "codex", d2 + "T12:00:00Z",
                        json.dumps({"nativeThreadRef": {"nativeId": "sess-xm"}})))
            db.execute("insert into %sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json) values (?,?,?,?,?,?)" % TABLES,
                       ("turn-xm-1", "th-xm", "pt-xm", d1 + "T23:59:00Z", d2 + "T00:01:00Z",
                        json.dumps({"turnTokenUsage": {"usageStatus": "complete", "inputTokens": 500, "cachedInputTokens": 500,
                                                       "cacheCreationTokens": 0, "outputTokens": 0, "models": ["gpt-6.3-astra"]}})))
            db.execute("insert into %smessages (message_id, thread_id, role, created_at, payload_json) values (?,?,?,?,?)" % TABLES,
                       ("m-xm", "th-xm", "user", d1 + "T23:58:00Z", json.dumps({"text": "Seat: Builder\nwork"})))
        scan_cache["sessions"].append("sess-xm")
        scan_cache["files"]["/tmp/codex/xm.jsonl"] = {
            "p": "codex",
            "r": [[ms(d1 + "T23:59:30Z"), 0, 2, 0, 500, 0, 0, 0, "xm-1", None, 0, None]],
        }
        (self.userdata / "usage-scan-cache-v23.json.changes").write_text(json.dumps(scan_cache))
        self.cost(dict(bucket("codex", "gpt-6.3-astra", 0, 6, 0, 0, day=d2), totals={"uncachedInputTokens": 0, "cachedInputTokens": 100, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=6))
        d2_only = self.run_it("--since", d2, "--until", d2)
        self.assertEqual(d2_only.returncode, 0, d2_only.stderr)
        self.assertIn("reviewer                 6.00", d2_only.stdout)
        self.assertNotIn("builder", d2_only.stdout)

        # Open/in-progress turn + unmapped Antigravity call must be excluded by --through and --thread --after,
        # and a helper-only cache must NOT clear parent turnsWithoutTokens or suppress unpriced otherUsage.
        with sqlite3.connect(self.store) as db:
            db.execute("insert into %sprovider_threads (provider_thread_id, driver, updated_at, payload_json) values (?,?,?,?)" % TABLES,
                       ("pt-open", "codex", d2 + "T12:00:00Z",
                        json.dumps({"nativeThreadRef": {"nativeId": "sess-open"}})))
            db.execute("insert into %sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json) values (?,?,?,?,?,?)" % TABLES,
                       ("turn-open-1", "th-open", "pt-open", d2 + "T10:00:00Z", None,
                        json.dumps({"turnTokenUsage": {"usageStatus": "unavailable"}})))
            db.execute("insert into %smessages (message_id, thread_id, role, created_at, payload_json) values (?,?,?,?,?)" % TABLES,
                       ("m-open", "th-open", "user", d2 + "T09:59:00Z", json.dumps({"text": "Seat: Lead\nopen"})))
            # Claude turn with unavailable parent, unpriced helper in cache, and otherUsage in SQLite
            db.execute("insert into %sprovider_threads (provider_thread_id, driver, updated_at, payload_json) values (?,?,?,?)" % TABLES,
                       ("pt-cl2", "claudeAgent", d2 + "T12:00:00Z",
                        json.dumps({"nativeThreadRef": {"nativeId": "sess-cl2"}})))
            db.execute("insert into %sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json) values (?,?,?,?,?,?)" % TABLES,
                       ("turn-cl2-1", "th-cl2", "pt-cl2", d2 + "T11:00:00Z", d2 + "T11:05:00Z",
                        json.dumps({"turnTokenUsage": {"usageStatus": "unavailable", "otherUsage": {"inputTokens": 40, "outputTokens": 5}}})))
            db.execute("insert into %smessages (message_id, thread_id, role, created_at, payload_json) values (?,?,?,?,?)" % TABLES,
                       ("m-cl2", "th-cl2", "user", d2 + "T10:59:00Z", json.dumps({"text": "Seat: Scout\nhelper-only"})))
        scan_cache["models"].append("claude-unpriced")
        scan_cache["sessions"].extend(["sess-open", "sess-cl2"])
        scan_cache["files"]["/tmp/codex/open.jsonl"] = {
            "p": "codex",
            "r": [[ms(d2 + "T10:01:00Z"), 0, 3, 0, 100, 0, 0, 0, "open-1", None, 0, None]],
        }
        scan_cache["files"]["/tmp/claude/sess-cl2/subagents/agent-2.jsonl"] = {
            "p": "claude",
            "r": [[ms(d2 + "T11:02:00Z"), 2, 4, 0, 40, 0, 5, 0, "cl2-h1", None, 0, None]],
        }
        (self.userdata / "usage-scan-cache-v23.json.changes").write_text(json.dumps(scan_cache))
        self.cost(
            dict(bucket("codex", "gpt-6.3-astra", 0, 6, 0, 0, day=d2), totals={"uncachedInputTokens": 0, "cachedInputTokens": 200, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=6),
        )
        self.tasks(("turn-cx-1", "AGENT-2"), ("turn-cl2-1", "AGENT-4"), since=d2, until=d2)
        # --thread th-open --after before the call counts the finished call ($3, 1 turn); --after after the call returns $0, 0 turns.
        th_open = self.run_it("--since", d2, "--until", d2, "--thread", "th-open", "--after", d2 + "T09:00:00Z")
        self.assertEqual(th_open.returncode, 0, th_open.stderr)
        self.assertEqual(json.loads(th_open.stdout), {"dollarsWithoutHelpers": 3.0, "turns": 1, "helperTokens": 0, "turnsWithoutTokens": 0})
        th_open_late = self.run_it("--since", d2, "--until", d2, "--thread", "th-open", "--after", d2 + "T10:05:00Z")
        self.assertEqual(th_open_late.returncode, 0, th_open_late.stderr)
        self.assertEqual(json.loads(th_open_late.stdout), {"dollarsWithoutHelpers": 0.0, "turns": 0, "helperTokens": 0, "turnsWithoutTokens": 0})
        # --breakdown --through must exclude the open turn AND preserve turnsWithoutTokens=1 and unpricedHelpers for th-cl2!
        bd_thru = self.run_it("--since", d2, "--until", d2, "--breakdown", "--through", d2 + "T11:30:00Z")
        self.assertEqual(bd_thru.returncode, 0, bd_thru.stderr)
        rep_thru = json.loads(bd_thru.stdout)
        self.assertTrue(all(r["job"] != "unassigned" for r in rep_thru["rows"]))
        self.assertEqual(rep_thru["turnsWithoutTokens"], 1)
        self.assertEqual(rep_thru["unpricedHelpers"], [{"day": d2, "job": "AGENT-4", "role": "scout", "inputTokens": 40, "outputTokens": 5}])
        # --thread th-cl2 must still report turnsWithoutTokens == 1 (helper alone did not recover parent).
        th_cl2 = self.run_it("--since", d2, "--until", d2, "--thread", "th-cl2")
        self.assertEqual(th_cl2.returncode, 0, th_cl2.stderr)
        self.assertEqual(json.loads(th_cl2.stdout)["turnsWithoutTokens"], 1)

        # Real Dec 28 pattern: running chat after midnight where only a priced helper has called (00:00:13) before any parent call must report turns == 1 alongside helper dollars (never >$0 beside 0 turns).
        with sqlite3.connect(self.store) as db:
            db.execute("insert into %sprovider_threads (provider_thread_id, driver, updated_at, payload_json) values (?,?,?,?)" % TABLES,
                       ("pt-midh", "claudeAgent", d2 + "T00:05:00Z",
                        json.dumps({"nativeThreadRef": {"nativeId": "sess-midh"}})))
            db.execute("insert into %sprovider_turns (provider_turn_id, thread_id, provider_thread_id, started_at, completed_at, payload_json) values (?,?,?,?,?,?)" % TABLES,
                       ("turn-midh-1", "th-midh", "pt-midh", d2 + "T00:00:00Z", None,
                        json.dumps({"turnTokenUsage": {"usageStatus": "unavailable"}})))
            db.execute("insert into %smessages (message_id, thread_id, role, created_at, payload_json) values (?,?,?,?,?)" % TABLES,
                       ("m-midh", "th-midh", "user", d1 + "T23:59:55Z", json.dumps({"text": "Seat: Lead\nmidnight helper"})))
        scan_cache["sessions"].append("sess-midh")
        scan_cache["files"]["/tmp/claude/sess-midh/subagents/agent-mid.jsonl"] = {
            "p": "claude",
            "r": [[ms(d2 + "T00:00:13Z"), 1, len(scan_cache["sessions"]) - 1, 0, 100, 0, 0, 0, "midh-1", None, 0, None]],
        }
        (self.userdata / "usage-scan-cache-v23.json.changes").write_text(json.dumps(scan_cache))
        self.cost(dict(bucket("claude", "claude-haiku-5-5", 0, 2, 0, 0, day=d2), totals={"uncachedInputTokens": 0, "cachedInputTokens": 100, "cacheCreationTokens": 0, "outputTokens": 0}, t3CostUsd=2))
        self.tasks(("turn-midh-1", "AGENT-5"), since=d2, until=d2)
        bd_midh = self.run_it("--since", d2, "--until", d2, "--breakdown", "--thread", "th-midh")
        self.assertEqual(bd_midh.returncode, 0, bd_midh.stderr)
        rep_midh = json.loads(bd_midh.stdout)
        self.assertEqual((rep_midh["totalCents"], rep_midh["turns"]), (200, 1))

        # Codex-only scan cache must NOT suppress the missing-models refusal for a Claude SQLite turn!
        (self.userdata / "usage-scan-cache-v23.json.changes").write_text(json.dumps({
            "models": ["gpt-6.3-astra"], "sessions": ["sess-cx"],
            "files": {"/tmp/codex/rollout.jsonl": {"p": "codex", "r": [[ms(d2 + "T00:01:00Z"), 0, 0, 0, 100, 0, 0, 0, "cx-2", None, 0, None]]}},
        }))
        with sqlite3.connect(self.store) as db:
            db.execute("update %sprovider_turns set payload_json = ? where provider_turn_id = 'turn-cl2-1'" % TABLES,
                       (json.dumps({"turnTokenUsage": {"usageStatus": "complete", "inputTokens": 50, "cachedInputTokens": 0, "cacheCreationTokens": 0, "outputTokens": 10}}),))
        bad_models = self.run_it("--since", d2, "--until", d2)
        self.assertEqual(bad_models.returncode, 1)
        self.assertIn("models", bad_models.stderr)

    def test_today_summary_footer_describes_running_replies_accurately(self):
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        self.turn("Seat: Lead", "claudeAgent", usage(10, 0, 0, 5, "claude-a"), at=today + "T12:00:00.000Z")
        self.cost(bucket("claude", "claude-a", 1, 0, 0, 1, day=today))
        res = self.run_it("--since", today, "--until", today)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Replies still running are counted only up to their last finished call.", res.stdout)
        self.assertNotIn("Turns that are still running are not counted yet", res.stdout)


if __name__ == "__main__":
    unittest.main()
