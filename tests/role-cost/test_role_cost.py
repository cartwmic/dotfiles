"""Black-box tests for dot_local/bin/executable_role-cost: a made-up T3 database and a stand-in `t3` on PATH, through the real command line.

    python3 tests/role-cost/test_role_cost.py -v
"""
import datetime
import hashlib
import json
import os
import re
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


def bucket(provider, model, fresh, cached, written, output, day=DAY, totals=None):
    """One T3 cost row, from the dollars of its four kinds of token."""
    row = {"day": day, "provider": provider, "model": model, "costUsd": fresh + cached + written + output,
           "categoryCostUsd": {"input": fresh, "cacheRead": cached, "cacheWrite": written, "output": output}}
    if totals is not None:
        row["totals"] = dict(zip(("uncachedInputTokens", "cachedInputTokens", "cacheCreationTokens", "outputTokens"), totals))
    return row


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
        self.turn("Seat: Old", "claudeAgent", "seat-old", usage(9, 9, 9, 9, "claude-a"), at="2026-01-01T12:00:00.000Z")

    def sql(self, script):
        db = sqlite3.connect(self.store)
        db.executescript(script)
        db.close()

    def turn(self, first_line, driver, instance, record, at=DAY + "T12:00:00.000Z", role="user", field="text"):
        """A thread whose first user message is `first_line` (None: no message), with one turn. A later message names another role and must not count."""
        self.count += 1
        n, home = str(self.count), self.userdata.parent
        t3_store.add(home, TABLES + "provider_threads", provider_thread_id="p" + n, thread_id="t" + n, driver=driver, provider_instance_id=instance, updated_at=at,
                     payload_json=json.dumps({"nativeThreadRef": {"nativeId": "native-" + n}}))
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
        if "ROLE_COST_WAIT_SECONDS" in os.environ:
            env["ROLE_COST_WAIT_SECONDS"] = os.environ["ROLE_COST_WAIT_SECONDS"]
        return subprocess.run([sys.executable, str(COMMAND), *(args or ("--since", DAY, "--until", DAY))], env=env, capture_output=True, text=True, timeout=30)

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
        self.turn("Seat: Lead", "claudeAgent", "seat-lead", record or usage(1, 1, 1, 1, "claude-a"), **changes)
        self.cost(bucket("claude", "claude-a", 1, 1, 1, 1))

    # What it shares out.

    def test_each_kind_of_token_is_shared_by_its_own_tokens(self):
        self.turn("Seat: Lead", "claudeAgent", "seat-lead", usage(1, 90, 0, 50, "claude-a"))
        self.turn("Seat: Builder", "claudeAgent", "seat-builder", usage(3, 10, 5, 50, "claude-a"))
        self.cost(bucket("claude", "claude-a", 4, 100, 7, 20))
        self.assertEqual(self.table(), {"lead": 1 + 90 + 0 + 10, "builder": 3 + 10 + 7 + 10})
        self.assertIn("estimate", self.text)

    def test_codex_is_included_and_never_mixed_with_another_provider(self):
        self.turn("Seat: Lead", "claudeAgent", "seat-lead", usage(5, 0, 0, 0, "claude-a"))
        self.turn("Seat: Reviewer", "codex", "codex", usage(500, 0, 0, 0, "gpt-a"))
        self.cost(bucket("claude", "claude-a", 30, 0, 0, 0), bucket("codex", "gpt-a", 12, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 30, "reviewer": 12})

    def test_an_effort_suffix_finds_the_model_and_an_exact_name_wins(self):
        self.turn("Seat: Lead", "antigravity", "antigravity", usage(5, 0, 0, 0, "gemini-a-medium"))
        self.turn("Seat: Planner", "antigravity", "antigravity", usage(5, 0, 0, 0, "gemini-a-high"))
        self.turn("Seat: Scout", "antigravity", "antigravity", usage(5, 0, 0, 0, "gemini-b-high"))
        self.cost(bucket("antigravity", "gemini-a", 8, 0, 0, 0), bucket("antigravity", "gemini-b", 3, 0, 0, 0), bucket("antigravity", "gemini-b-high", 2, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 4, "planner": 4, "scout": 2, "not placed": 3})

    def test_a_model_with_another_name_in_the_cost_is_found(self):
        self.turn("Seat: Lead", "antigravity", "antigravity", usage(5, 0, 0, 0, "gemini-helium-high"))
        self.cost(bucket("antigravity", "gemini-4-helium", 8, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 8})

    def test_two_cost_rows_for_one_model_are_one_model(self):
        self.turn("Seat: Lead", "antigravity", "antigravity", usage(5, 0, 0, 0, "gemini-a-low"))
        self.cost(bucket("antigravity", "gemini-a", 8, 0, 0, 0), bucket("antigravity", "gemini-a", 1, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 9})

    def test_a_turn_that_names_no_model_counts_for_every_model_of_its_provider(self):
        self.turn("Seat: Lead", "pi", "pi", usage(10, 0, 0, 0))
        self.turn("Seat: Builder", "pi", "pi", usage(30, 0, 0, 0))
        self.cost(bucket("pi", "x/one", 4, 0, 0, 0), bucket("pi", "y/two", 8, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 3, "builder": 9})

    def test_cost_with_no_matching_turn_is_not_placed(self):
        self.turn("Seat: Lead", "claudeAgent", "seat-lead", usage(5, 5, 0, 5, "claude-a"))
        self.cost(bucket("claude", "claude-a", 1, 1, 6, 1), bucket("claude", "claude-b", 2, 0, 0, 0), bucket("codex", "gpt-a", 4, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 3, "not placed": 12})

    def test_each_day_is_shared_by_its_own_turns_and_both_days_count(self):
        self.turn("Seat: Lead", "claudeAgent", "seat-lead", usage(5, 0, 0, 0, "claude-a"), at="2026-12-21T00:00:00.000Z")
        self.turn("Seat: Builder", "claudeAgent", "seat-builder", usage(5, 0, 0, 0, "claude-a"), at="2026-12-22T23:59:59.999Z")
        self.turn("Seat: Scout", "claudeAgent", "seat-scout", usage(500, 0, 0, 0, "claude-a"), at="2026-12-23T00:00:00.000Z")
        self.turn("Seat: Scout", "claudeAgent", "seat-scout", None, at="2026-12-23T00:00:00.000Z")
        self.turn("Seat: Scout", "claudeAgent", "seat-scout", usage(500, 0, 0, 0, "claude-a"), at="2026-12-20T23:59:59.999Z")
        self.cost(bucket("claude", "claude-a", 1, 0, 0, 0, day="2026-12-21"), bucket("claude", "claude-a", 9, 0, 0, 0))
        self.assertEqual(self.table("--since", "2026-12-21", "--until", DAY), {"lead": 1, "builder": 9})
        self.assertEqual((self.bin / "asked").read_text(), "usage cost --since 2026-12-21 --until %s\n" % DAY)
        self.assertNotIn("no token count", self.text)

    def test_rows_add_up_when_plain_rounding_would_not(self):
        for role in ("Lead", "Builder", "Scout"):
            self.turn("Seat: " + role, "claudeAgent", "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        self.cost(bucket("claude", "claude-a", 100, 0, 0, 0))
        self.assertEqual(sorted(self.table().values()), [33.33, 33.33, 33.34])

    # Whose turn it is.

    def test_ways_to_write_one_role_are_one_role(self):
        for line in ("Seat: Builder", "Seat: builder. Model: claude-a", "Seat: Builder (claude-a)", "Seat: BUILDER, claude-a", "Do this task.\n\nSeat: Builder - x"):
            self.turn(line, "claudeAgent", "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        for line in ("Seat: Reviewer gpt-a", "Seat: Reviewers"):
            self.turn(line, "claudeAgent", "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        self.turn("Seat: Fast-Ship Lead (claude-a)", "claudeAgent", "claudeAgent", usage(1, 0, 0, 0, "claude-a"))
        self.cost(bucket("claude", "claude-a", 8, 0, 0, 0))
        self.assertEqual(self.table(), {"builder": 5, "reviewer": 2, "lead": 1})

    def test_without_a_seat_line_the_instance_names_the_role(self):
        quoted = "hello\n" + "line\n" * 20 + "Seat: Quoted"
        for line, instance in (("hello", "seat-lead"), ("hello", "coordinator"), ("hello", "claudeAgent"), (quoted, "claudeAgent"), (None, "claudeAgent")):
            self.turn(line, "claudeAgent", instance, usage(1, 0, 0, 0, "claude-a"))
        self.cost(bucket("claude", "claude-a", 5, 0, 0, 0))
        self.assertEqual(self.table(), {"lead": 1, "coordinator": 1, "no role named": 3})
        self.assertNotIn("hello", self.text)

    # What it says beside the table.

    def test_it_says_how_many_turns_had_no_tokens_and_what_had_no_price(self):
        self.turn("Seat: Scout", "claudeAgent", "seat-scout", {"usageStatus": "unavailable", "models": ["claude-a"]})
        self.turn("Seat: Scout", "codex", "codex", None)
        self.turn("Seat: Lead", "claudeAgent", "seat-lead", usage(5, 0, 0, 0, "claude-a", status="partial"))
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
        for field in row:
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
        self.turn("Seat: Lead", "claudeAgent", "seat-lead", None)
        self.cost(bucket("claude", "claude-a", 1, 1, 1, 1))
        self.stops("no turn", DAY)

    def test_one_thread_costs_what_its_own_turns_since_a_time_cost(self):
        self.turn("Seat: Lead", "claudeAgent", "claudeAgent", dict(usage(1, 1, 1, 1, "claude-a"), otherUsage={"inputTokens": 40, "outputTokens": 2}))   # t2, 12:00
        self.turn("Seat: Lead", "claudeAgent", "claudeAgent", usage(3, 3, 3, 3, "claude-a"))
        self.cost(bucket("claude", "claude-a", 4, 8, 12, 16, totals=(4, 4, 4, 4)))
        for more, dollars, turns, helpers in (((), 10.0, 1, 42), (("--after", DAY + "T12:00:00Z"), 10.0, 1, 42), (("--after", DAY + "T12:00:01Z"), 0, 0, 0)):
            result = self.run_it("--thread", "t2", "--since", DAY, *more)
            self.assertEqual((result.returncode, json.loads(result.stdout)), (0, {"dollars": None if helpers else 0, "dollarsWithoutHelpers": dollars, "helpers": None if helpers else 0, "helperTokens": helpers, "helperDollars": None if helpers else 0, "unpriced": [], "turns": turns, "turnsWithoutTokens": 0}), result.stderr)
        self.assertEqual(self.run_it("--after", DAY + "T12:00:00Z").returncode, 2)

    def one(self, *more):
        result = self.run_it("--thread", "t2", "--since", DAY, "--until", DAY, *more)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_the_helpers_of_claude_code_are_in_the_cost_at_the_price_t3_charged_for_their_model(self):
        self.turn("Seat: Lead", "claudeAgent", "claudeAgent", dict(usage(1, 1, 1, 1, "claude-a"), otherUsage={"inputTokens": 40}))
        self.cost(bucket("claude", "claude-a", 1, 1, 1, 1, totals=(1, 1, 1, 1)), dict(bucket("claude", "claude-small", 10, 20, 30, 40), totals={"uncachedInputTokens": 100, "cachedInputTokens": 200, "cacheCreationTokens": 300, "outputTokens": 100}))
        line = lambda i, out: json.dumps({"message": {"id": i, "model": "claude-small", "usage": {"input_tokens": 10, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 30, "output_tokens": out}}})
        folder = self.userdata.parent / ".claude/projects/-a-project/native-2/subagents"
        folder.mkdir(parents=True)
        (folder / "agent-1.jsonl").write_text("\n".join([json.dumps({"type": "user"}), line("m1", 5), line("m1", 10), line("m2", 10)]) + "\n")
        (folder / "agent-2.jsonl").write_text(line("m3", 10) + "\n")
        # three calls of 10, 20, 30 and 10 tokens; a token costs 0.1, 0.1, 0.1 and 0.4 dollars
        self.assertEqual(self.one(), {"dollars": 34.0, "dollarsWithoutHelpers": 4.0, "helpers": 2, "helperTokens": 210, "unpriced": [], "helperDollars": 30.0, "turns": 1, "turnsWithoutTokens": 0})

    def antigravity_file(self, name, root, *calls):
        """A conversation file as Antigravity writes it: protobuf in SQLite. `calls` are (model, new input, cached, output)."""
        def number(n):
            return bytes([n & 127 | 128]) + number(n >> 7) if n > 127 else bytes([n])

        def field(key, value):
            return number(key << 3) + number(value) if isinstance(value, int) else number(key << 3 | 2) + number(len(value)) + value
        folder = self.userdata / "providers/antigravity/x/antigravity-acp/conversations"
        folder.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(folder / (name + ".db"))
        db.executescript("create table trajectory_metadata_blob (id, data); create table gen_metadata (idx, data)")
        db.execute("insert into trajectory_metadata_blob values ('main', ?)", (field(1, b"folder") + field(5, b"some-helper") + field(6, root.encode()),))
        for n, (model, fresh, cached, output) in enumerate(calls):
            call = field(4, field(2, fresh) + field(5, cached) + field(3, output)) + (field(19, model.encode()) if model else b"")
            db.execute("insert into gen_metadata values (?, ?)", (n, field(1, call)))
        db.commit()
        db.close()

    def test_the_helpers_of_antigravity_are_in_the_cost_also_when_t3_has_no_price_for_them(self):
        self.turn("Seat: Lead", "antigravity", "antigravity", usage(1, 1, 0, 1, "gemini-a-high"))
        self.cost(bucket("antigravity", "gemini-a", 1, 1, 0, 1, totals=(1, 1, 0, 1)), {"day": DAY, "provider": "antigravity", "model": "gemini-4-hydrogen-tiered-high", "costUsd": 0})
        self.antigravity_file("native-2", "native-2", ("gemini-a", 9, 9, 9))   # the thread's own file: T3 has its cost
        self.antigravity_file("helper", "native-2", ("gemini-4-hydrogen-tiered-high", 1000000, 10000000, 100000), ("", 1000000, 0, 0))
        self.antigravity_file("another", "native-1", ("gemini-4-hydrogen-tiered-high", 5000000, 0, 0))
        self.assertEqual(self.one(), {"dollars": 7.5, "dollarsWithoutHelpers": 3.0, "helpers": 1, "helperTokens": 12100000, "unpriced": [], "helperDollars": 4.5, "turns": 1, "turnsWithoutTokens": 0})
        self.antigravity_file("unknown", "native-2", ("gemini-new", 1, 1, 1))
        self.assertEqual({key: self.one()[key] for key in ("dollars", "helperDollars", "unpriced")}, {"dollars": None, "helperDollars": None, "unpriced": ["gemini-new"]}, "no figure that leaves a helper out")

    def test_thread_cost_is_not_inflated_by_other_helpers_or_running_turns_on_the_same_model(self):
        # T3's day bucket includes 9x more tokens from other agents' helpers or running turns on the same model.
        self.turn("Seat: Lead", "antigravity", "antigravity", usage(10, 20, 0, 5, "gemini-a-high"))
        self.cost(bucket("antigravity", "gemini-a", 100, 400, 0, 500, totals=(100, 200, 0, 50)))
        # Per-token rates are $1 input, $2 cacheRead, $10 output -> t2's own (10, 20, 0, 5) costs $10 + $40 + $50 = $100, not $1,000.
        self.assertEqual(self.one(), {"dollars": 100.0, "dollarsWithoutHelpers": 100.0, "helpers": 0, "helperTokens": 0, "unpriced": [], "helperDollars": 0, "turns": 1, "turnsWithoutTokens": 0})

    def test_unpriced_token_kind_and_unfinished_or_unavailable_turns_give_no_sum(self):
        self.turn("Seat: Lead", "claudeAgent", "claudeAgent", usage(1, 1, 0, 1, "claude-a"))
        # Helper writes cache tokens on a model whose T3 bucket saw 0 cacheWrite tokens -> unpriced, not $0.
        self.cost(bucket("claude", "claude-a", 1, 1, 0, 1, totals=(1, 1, 0, 1)), bucket("claude", "claude-small", 10, 20, 0, 40, totals=(100, 200, 0, 100)))
        folder = self.userdata.parent / ".claude/projects/-a-project/native-2/subagents"
        folder.mkdir(parents=True)
        (folder / "agent-1.jsonl").write_text(json.dumps({"message": {"id": "m1", "model": "claude-small", "usage": {"input_tokens": 10, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 5, "output_tokens": 10}}}) + "\n")
        self.assertEqual({k: self.one()[k] for k in ("dollars", "helperDollars", "unpriced")}, {"dollars": None, "helperDollars": None, "unpriced": ["claude-small"]})
        # Running turn (completed_at is null) gives no sum when still open.
        t3_store.add(self.userdata.parent, TABLES + "provider_turns", provider_turn_id="u-open", thread_id="t2", provider_thread_id="p2", completed_at=None, payload_json="{}")
        before = os.environ.get("ROLE_COST_WAIT_SECONDS")
        os.environ["ROLE_COST_WAIT_SECONDS"] = "0"
        self.addCleanup(lambda: os.environ.pop("ROLE_COST_WAIT_SECONDS", None) if before is None else os.environ.update(ROLE_COST_WAIT_SECONDS=before))
        self.assertEqual({k: self.one()[k] for k in ("dollars", "dollarsWithoutHelpers")}, {"dollars": None, "dollarsWithoutHelpers": None})

    def test_default_until_extends_when_waiting_crosses_utc_midnight(self):
        import contextlib, importlib.machinery, importlib.util, io
        next_day = "2026-12-23"
        self.turn("Seat: Lead", "claudeAgent", "claudeAgent", usage(1, 0, 0, 0, "claude-a"), at=DAY + "T23:55:00.000Z")
        t3_store.add(self.userdata.parent, TABLES + "provider_turns", provider_turn_id="u-after-midnight", thread_id="t2", provider_thread_id="p2", completed_at=None, payload_json="{}")
        self.cost(bucket("claude", "claude-a", 1, 0, 0, 0, day=DAY, totals=(1, 0, 0, 0)),
                  bucket("claude", "claude-a", 4, 0, 0, 0, day=next_day, totals=(2, 0, 0, 0)))
        spec = importlib.util.spec_from_loader("role_cost_mod", importlib.machinery.SourceFileLoader("role_cost_mod", str(COMMAND)))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        days = iter([datetime.date.fromisoformat(DAY), datetime.date.fromisoformat(next_day)])
        mod.today = lambda: next(days)
        def finish_turn(thread):
            self.assertEqual(thread, "t2")
            self.sql("update %sprovider_turns set completed_at='%sT00:00:02.000Z', payload_json='%s' where provider_turn_id='u-after-midnight'"
                     % (TABLES, next_day, json.dumps({"turnTokenUsage": usage(2, 0, 0, 0, "claude-a")})))
            return 0
        mod.wait_for_turns = finish_turn
        buf = io.StringIO()
        old_env, old_argv = os.environ.copy(), sys.argv[:]
        try:
            os.environ.update(PATH=str(self.bin), HOME=str(self.userdata.parent), T3CODE_HOME=str(self.userdata.parent))
            sys.argv = ["role-cost", "--thread", "t2", "--after", DAY + "T23:54:00Z"]
            with contextlib.redirect_stdout(buf):
                code = mod.main()
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            sys.argv[:] = old_argv
        self.assertEqual(code, 0)
        self.assertEqual((self.bin / "asked").read_text(), "usage cost --since %s --until %s\n" % (DAY, next_day))
        self.assertEqual(json.loads(buf.getvalue()), {"dollars": 5.0, "dollarsWithoutHelpers": 5.0, "helpers": 0, "helperTokens": 0, "unpriced": [], "helperDollars": 0, "turns": 2, "turnsWithoutTokens": 0})

    def test_refuses_days_it_cannot_read(self):
        for args in (("--since", "yesterday"), ("--since", "2026-12-22", "--until", "2026-12-21")):
            with self.subTest(args):
                result = self.run_it(*args)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertFalse((self.bin / "asked").exists())


if __name__ == "__main__":
    unittest.main()
