"""standing.py: the window, the ledger of open findings, what is new, and closing a finding. A made-up T3 store, the real adapt_inputs.py and merge_obligations.py. Which messages it reads is in test_standing_threads.py.

Run: python3 tests/auditing-obligations/test_standing.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(support.SCRIPTS))
import obligations  # noqa: E402
import standing  # noqa: E402
import t3_store  # noqa: E402

SCRIPT = support.SCRIPTS / "standing.py"
TABLES = "orchestration_v2_projection_"
STATE = Path(support.STATE) / "auditing-obligations"
N0 = datetime.datetime(2030, 1, 3, 0, 0, 0, tzinfo=datetime.timezone.utc)
DAY = datetime.timedelta(days=1)
os.environ["TZ"] = "UTC"   # the day changes at midnight on the clock of the computer
PROBE = ("a live read", "2030-01-04T00:00:00Z")


def isolated(script, *args, **options):
    cmd = [sys.executable, "-I"]
    prefix = sys.pycache_prefix
    if prefix and Path(prefix).parent == Path(tempfile.gettempdir()) and Path(prefix).name.startswith("ci-linux-stdlib-pycache."):
        cmd.extend(["-B", "-X", f"pycache_prefix={prefix}"])
    return subprocess.run([*cmd, str(script), *map(str, args)], capture_output=True, **options)


class Interpreter(unittest.TestCase):
    def test_fresh_starts_use_the_job_cache_and_read_changed_source(self):
        self.addCleanup(setattr, sys, "pycache_prefix", sys.pycache_prefix)
        with tempfile.TemporaryDirectory(prefix="ci-linux-stdlib-pycache.") as cache:
            for prefix, expected in [(None, None), (support.SCRATCH, None), (cache, cache)]:
                with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as source:
                    sys.pycache_prefix = prefix
                    invocation = stand("--help")
                    invocation.check_returncode()
                    flags = ["-B", "-X", f"pycache_prefix={cache}"] if expected else []
                    self.assertEqual(invocation.args, [sys.executable, "-I", *flags, str(SCRIPT), "--help"])
                    probe = Path(source) / "probe.py"
                    probe.write_text(
                        "import sys\n"
                        "sys.path.insert(0, sys.argv[1])\n"
                        "import fixture\n"
                        "print(sys.flags.isolated, sys.pycache_prefix, fixture.value)\n"
                    )
                    for value in ("first", "other" if expected else "changed"):
                        (Path(source) / "fixture.py").write_text(f"value = {value!r}\n")
                        result = isolated(probe, source, text=True, check=True)
                        self.assertEqual(result.stdout.strip(), f"1 {expected} {value}")


def iso(dt, ms="000"):
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms}Z"


def stand(*args, env=None):
    e = {**os.environ, **(env or {})}
    return isolated(SCRIPT, *args, text=True, env=e, stdin=subprocess.DEVNULL)


def tsv_rows(path):
    lines = [l for l in Path(path).read_text().splitlines() if l.strip()]
    cols = lines[0].split("\t")
    return [dict(zip(cols, l.split("\t"))) for l in lines[1:]]


def log_rows(action):
    return [r for r in support.log_lines() if r["script"] == "standing.py" and r["action"] == action]


class World:
    """A T3 store with threads, a state folder and a clock. `day(k)` is the `--now` of the k-th run."""

    def __init__(self):
        shutil.rmtree(STATE / "standing", ignore_errors=True)
        self.t3 = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        self.n = 0
        self.thread("t-lead", "A lead thread")
        self.msg("2029-01-01T00:00:00.000Z", by="agent")   # long before every window: a store always has messages
        self.log = Path(support.STATE) / "agent-ops" / "workflows.jsonl"
        if self.log.exists():
            self.log.unlink()

    def thread(self, tid, title, payload="{}", archived_at=None):
        t3_store.add(self.t3, TABLES + "threads", thread_id=tid, title=title, archived_at=archived_at, deleted_at=None, payload_json=payload)

    def msg(self, at, thread="t-lead", text="please move the export first", by="user", role="user", payload=None, run=None, sender=""):
        """A message, by default the owner's. As in T3, every message has a run: `run`, or one of its own. `sender` is what T3 puts before the id of a message sent from outside."""
        self.n += 1
        p = {"createdBy": by, "text": text, **(payload or {})}
        t3_store.add(self.t3, TABLES + "messages", message_id=f"{sender}m{self.n}", thread_id=thread, run_id=run or f"r{self.n}", role=role, created_at=at, streaming=0, payload_json=json.dumps(p))

    def day(self, k):
        return iso(N0 + k * DAY, "000").replace(".000Z", "Z")

    def window(self, k):
        """The window of run k when the runs are consecutive from run 0: [N0-24h+k d, N0+k d)."""
        return N0 - DAY + k * DAY, N0 + k * DAY

    def chat(self, k, thread="t-lead"):
        """One real message inside the window of run k."""
        self.msg(iso(self.window(k)[0] + datetime.timedelta(hours=1), "250"), thread)

    seq = [0]

    def inputs(self, k, *extra, env=None):
        World.seq[0] += 1   # the log is shared by every test: a run id must be new each time
        run_id = str(int((N0 + k * DAY).timestamp() * 1000) + World.seq[0])
        r = stand("inputs", "--now", self.day(k), "--run-id", run_id, "--t3-home", self.t3, *extra, env=env)
        self.assertion_ok(r)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def assertion_ok(self, r):
        if r.returncode != 0:
            raise AssertionError(f"exit {r.returncode}: {r.stderr}")

    def cycle(self, k, new=(), verdicts=None, now=None, settle_args=(), merge_carry=True, chat=True, ack=True, ack_now=None):
        """One whole run: inputs, carry, a register of the carried rows plus `new` (target, source[, words[, time]]) rows, a verdict by time, words or target, settle. Returns (out, settle result, NEW rows)."""
        if chat:
            self.chat(k)
        info = self.inputs(k)
        assert info["wake"], info
        out = info["out"]
        r = stand("carry", "--out", out)
        self.assertion_ok(r)
        extract = Path(out) / "extract.tsv"
        rows = [["", src or f"{out}/threads/t-lead.json", "L1", said[1] if said[1:] else "2030-01-01T05:00:00Z", "ask", "explicit", said[0] if said else f"Do: {t}", t, "read the live state"] for t, src, *said in new]
        extract.write_text("\t".join(obligations.COLUMNS) + "\n" + "".join("\t".join(r_) + "\n" for r_ in rows))
        files = ([str(Path(out) / "carry.tsv")] if merge_carry else []) + [str(extract)]
        m = isolated(support.SCRIPTS / "merge_obligations.py", *files, "--out", str(Path(out) / "OBLIGATIONS.tsv"), text=True)
        if m.returncode != 0:
            return out, m, []
        self.verdicts(out, verdicts or {})
        settle_now = self.day(k) if now is None else now
        s = stand("settle", "--out", out, "--now", settle_now, *settle_args)
        new_rows = tsv_rows(Path(out) / "NEW.tsv") if (Path(out) / "NEW.tsv").exists() and s.returncode == 0 else []
        if ack and s.returncode == 0 and new_rows:
            self.assertion_ok(stand("ack", "--run-id", json.loads((Path(out) / "standing-window.json").read_text())["run_id"], "--now", settle_now if ack_now is None else ack_now))
        return out, s, new_rows

    def verdicts(self, out, by_target, default="DROPPED"):
        reg = tsv_rows(Path(out) / "OBLIGATIONS.tsv")
        lines = ["\t".join(obligations.VERDICT_COLUMNS)]
        for r in reg:
            v = by_target.get(r["time"], by_target.get(r["words"], by_target.get(r["target"], default)))
            lines.append("\t".join([r["id"], v, PROBE[0] if v in obligations.NEEDS_PROBE else "", PROBE[1] if v in obligations.NEEDS_PROBE else "", f"saw {v}"]))
        (Path(out) / "VERDICTS.tsv").write_text("\n".join(lines) + "\n")

    def ledger(self):
        lines = (STATE / "standing" / "open.tsv").read_text().splitlines()
        cols = lines[1].split("\t")
        return [dict(zip(cols, l.split("\t"))) for l in lines[2:]]

    def watchdog_row(self, utc, thread, action="watchdog-lead", outcome="told-coordinator"):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log, "a") as f:
            f.write(json.dumps({"utc": utc, "workflow": "watchdog-hourly", "action": action, "outcome": outcome, "threadId": thread, "minutes": 95}) + "\n")


class T(unittest.TestCase):
    def setUp(self):
        self.w = World()

    # ---- the planted-ask replay ----
    def test_a_planted_ask_is_new_once_and_a_second_run_over_the_same_ledger_sends_nothing(self):
        w = self.w
        settled0, repeat0 = len(log_rows("standing-settle")), len(log_rows("standing-settle-repeat"))
        out, s, new = w.cycle(0, new=[("the nightly export job", None)])
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual([(r["reason"], r["target"], r["verdict"], r["thread"]) for r in new], [("new", "the nightly export job", "DROPPED", "t-lead")])
        led = (STATE / "standing" / "open.tsv").read_bytes()
        again = stand("settle", "--out", out, "--now", w.day(0))
        self.assertEqual((again.returncode, again.stdout.strip()), (0, "already settled"))
        self.assertEqual((STATE / "standing" / "open.tsv").read_bytes(), led)
        self.assertEqual(stand("settle", "--out", out, "--now", w.day(0)).stdout.strip(), "already settled")
        self.assertEqual([len(log_rows("standing-settle")) - settled0, len(log_rows("standing-settle-repeat")) - repeat0], [1, 2])
        run_id = json.loads((Path(out) / "standing-window.json").read_text())["run_id"]
        self.assertEqual([log_rows("standing-settle")[-1]["run_id"], log_rows("standing-settle-repeat")[-1]["run_id"]], [run_id, run_id])
        w.msg(iso(N0 + datetime.timedelta(minutes=30)))
        out2, s2, new2 = w.cycle(1 / 24, new=[("an answered question", None)], verdicts={"an answered question": "DONE"}, chat=False)
        self.assertEqual((s2.returncode, new2), (0, []))
        self.assertEqual((Path(out2) / "NEW.tsv").read_text().strip(), "\t".join(standing.NEW_COLUMNS))
        self.assertEqual([r["id"] for r in w.ledger()], ["F20300103-1"])

    def test_the_window_moves_only_when_settle_succeeds(self):
        w = self.w
        w.chat(0)
        info = w.inputs(0)
        win = json.loads((Path(info["out"]) / "standing-window.json").read_text())
        self.assertEqual((win["start"], win["end"]), (iso(w.window(0)[0]), iso(w.window(0)[1])))
        stand("carry", "--out", info["out"])
        Path(info["out"], "extract.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(["", "s", "L1", "no time", "ask", "explicit", "w", "t", "c"]) + "\n")
        isolated(support.SCRIPTS / "merge_obligations.py", str(Path(info["out"]) / "extract.tsv"), "--out", str(Path(info["out"]) / "OBLIGATIONS.tsv"), check=True)
        (Path(info["out"]) / "VERDICTS.tsv").write_text("\t".join(obligations.VERDICT_COLUMNS) + "\n")   # no verdict for O1
        bad = stand("settle", "--out", info["out"], "--now", w.day(0))
        self.assertEqual(bad.returncode, 1)
        self.assertIn("no verdict", bad.stderr)
        self.assertFalse((STATE / "standing" / "open.tsv").exists())
        again = w.inputs(0)
        self.assertEqual(json.loads((Path(again["out"]) / "standing-window.json").read_text())["start"], win["start"])
        out, s, new = w.cycle(0, new=[("t", None)], chat=False)
        self.assertEqual(s.returncode, 0, s.stderr)
        w.chat(1)
        win1 = json.loads((Path(w.inputs(1)["out"]) / "standing-window.json").read_text())
        self.assertEqual(win1["start"], win["end"])

    def test_every_window_time_is_milliseconds_and_a_message_is_read_exactly_once_across_two_runs(self):
        w = self.w
        s0, e0 = w.window(0)
        stamps = [iso(s0 - datetime.timedelta(milliseconds=1), "999"), iso(s0), iso(e0), iso(e0, "500"), iso(e0, "999")]
        for n, at in enumerate(stamps):
            w.msg(at, text=f"note {n}")
        first = w.inputs(0)
        self.assertEqual(tsv_rows(Path(first["out"]) / "THREADS.tsv")[0]["messages"], "1")
        self.assertIn("note 1", Path(first["out"], "threads", "t-lead.json").read_text())
        self.assertNotIn("note 0", Path(first["out"], "threads", "t-lead.json").read_text())
        w.cycle(0, chat=False)
        second = w.inputs(1)
        self.assertEqual(tsv_rows(Path(second["out"]) / "THREADS.tsv")[0]["messages"], "3")
        body = Path(second["out"], "threads", "t-lead.json").read_text()
        for n in (2, 3, 4):
            self.assertIn(f"note {n}", body)
        self.assertNotIn("note 1", body)
        for line in (Path(first["out"]) / "standing-window.json", Path(second["out"]) / "standing-window.json"):
            win = json.loads(line.read_text())
            self.assertTrue(win["start"].endswith(".000Z") and win["end"].endswith(".000Z"))
        with self.assertRaises(standing.Refused):
            standing.check_fmt("2030-01-01T00:00:00Z")

    def test_a_quiet_day_prints_wake_false_and_makes_no_folder(self):
        w = self.w
        info = w.inputs(0)
        self.assertEqual(info["wake"], False)
        self.assertIn("text", info)
        self.assertFalse((STATE / "standing" / "runs").exists())

    # ---- the ledger ----
    def test_a_damaged_ledger_is_refused_with_the_reason_and_left_as_it_is(self):
        header = {"window_end": "2030-01-02T00:00:00.000Z", "run_id": "7", "settled_at": "2030-01-03T00:00:00.000Z"}
        row = {c: f"a {c}" for c in standing.LEDGER_COLUMNS}
        self.assertEqual(standing.read_ledger(), ({}, []), "no ledger is an empty one")
        standing.write_ledger(header, [row])
        self.assertEqual(standing.read_ledger(), (header, [row]))
        path = STATE / "standing" / "open.tsv"
        good = path.read_text()
        head, columns, line = good.splitlines(True)
        for what, damaged, why in (
                ("empty", "", "is not a ledger"),
                ("no first line", columns + line, "is not a ledger"),
                ("first line alone", head, "is not a ledger"),
                ("no line of column names", head + line, "is not a ledger"),
                ("a column renamed", good.replace("\tlast_sent\t", "\tlast_senX\t"), "is not a ledger"),
                ("a column left out", good.replace("\tpending\t", "\t"), "is not a ledger"),
                ("a window time that is not one", good.replace(header["window_end"], "x"), "a window time must read"),
                ("a row with a cell too few", good.replace("\ta evidence\t", "\t"), "line 3: 18 columns, want 19"),
                ("a row with a cell too many", good.replace("\ta evidence\t", "\ta evidence\tmore\t"), "line 3: 20 columns, want 19")):
            with self.subTest(what):
                self.assertNotEqual(damaged, good)
                path.write_text(damaged)
                with self.assertRaisesRegex(standing.Refused, why):
                    standing.read_ledger()
                self.assertEqual(path.read_text(), damaged)

    def test_a_request_made_at_noon_that_nobody_answers_is_found_the_same_day(self):
        w, evening = self.w, 20 / 24
        w.msg("2030-01-03T12:00:00.250Z", text="send me the list")
        out, s, new = w.cycle(evening, new=[("the list", None)], chat=False)
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertIn("send me the list", Path(out, "threads", "t-lead.json").read_text())
        self.assertEqual([(r["reason"], r["target"], r["verdict"]) for r in new], [("new", "the list", "DROPPED")])

    def test_every_request_is_judged_on_its_own_also_when_it_repeats_an_earlier_one(self):
        w, thing = self.w, "the summary"
        w.cycle(0, new=[(thing, None, "show it on one screen")])
        out, s, new = w.cycle(1, new=[(thing, None, "say what each line means"), (thing, None, "show it on one screen", "2030-01-02T05:00:00Z"), (thing, None, "and send it at nine")], verdicts={"and send it at nine": "DONE"})
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual([r["words"] for r in tsv_rows(Path(out) / "OBLIGATIONS.tsv")], ["show it on one screen", "say what each line means", "show it on one screen", "and send it at nine"])
        self.assertEqual([(r["reason"], r["words"]) for r in new], [("standing", "show it on one screen"), ("new", "say what each line means"), ("new", "show it on one screen")])
        self.assertEqual([r["words"] for r in w.ledger()], ["show it on one screen", "say what each line means", "show it on one screen"])
        self.assertEqual([r["reason"] for r in w.cycle(2)[2]], ["standing"] * 3, "each stays one line")

    def test_a_request_made_again_is_judged_on_its_own_when_the_first_was_met(self):
        w, ask, later = self.w, "catch me up", "2030-01-02T17:00:00Z"
        w.cycle(0, new=[("the news", None, ask, "2030-01-02T11:59:00Z")], verdicts={ask: "GATED"})
        _, s, new = w.cycle(1, new=[("the news", None, ask, later)], verdicts={"2030-01-02T11:59:00Z": "DONE"})
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual([(r["reason"], r["words"]) for r in new], [("new", ask)])
        self.assertEqual([(r["time"], r["state"]) for r in w.ledger()], [(later, "open")])

    def test_close_false_keeps_the_same_message_out_and_a_later_request_in_the_same_words_is_judged_anew(self):
        w = self.w
        w.cycle(0, new=[("the nightly export job", None)])
        self.assertEqual(stand("close", "F20300103-1", "--why", "never real", "--false").returncode, 0)
        self.assertEqual(w.ledger()[0]["state"], "false")
        row = log_rows("standing-close")[-1]
        self.assertEqual((row["id"], row["state"], row["false"], row["miss"], row["why"]), ("F20300103-1", "false", True, False, "never real"))
        out, s, new = w.cycle(1, new=[("the nightly export job", None)])
        self.assertEqual((s.returncode, new), (0, []))
        self.assertEqual(tsv_rows(Path(out) / "carry.tsv"), [])
        again = ("the nightly export job", None, "Do: the nightly export job", "2030-01-04T05:00:00Z")
        self.assertEqual([r["reason"] for r in w.cycle(2, new=[again])[2]], ["new"])
        self.assertEqual(stand("close", "NOPE", "--why", "x").returncode, 2)
        self.assertEqual((log_rows("standing-close")[-1]["id"], log_rows("standing-close")[-1]["reason"]), ("NOPE", "unknown id"))
        self.assertEqual(stand("close", "NOPE2", "--why", "found by hand", "--miss").returncode, 0)
        last = log_rows("standing-close")[-1]
        self.assertEqual((last["id"], last["state"], last["miss"]), ("NOPE2", "miss", True))

    def test_a_told_finding_stands_in_one_line_a_day_until_it_is_done(self):
        w = self.w
        w.cycle(0, new=[("the nightly export job", None)])
        self.assertFalse(w.inputs(1 / 24)["wake"], "nothing new and told today: no model")
        for k in (1, 2, 3, 9):   # after the skipped days one line, not six
            out, s, new = w.cycle(k, chat=False)
            self.assertEqual(([r["reason"] for r in new], w.ledger()[0]["first_seen"]), (["standing"], "2030-01-03"), k)
            self.assertFalse(w.inputs(k + 1 / 24)["wake"], k)
        self.assertEqual(w.cycle(10, chat=False, verdicts={"the nightly export job": "DONE"})[2], [])
        self.assertEqual(w.ledger(), [])
        self.assertFalse(w.inputs(11)["wake"])

    def test_a_told_finding_is_not_judged_between_its_daily_lines(self):
        w = self.w
        w.cycle(0, new=[("the nightly export job", None)])
        w.msg(iso(N0 + datetime.timedelta(minutes=30)))
        out, s, new = w.cycle(1 / 24, new=[("another", None)], chat=False)
        self.assertEqual((s.returncode, [(r["target"], r["reason"]) for r in new]), (0, [("another", "new")]))
        self.assertEqual(tsv_rows(Path(out) / "carry.tsv"), [])
        self.assertEqual([r["target"] for r in w.ledger()], ["the nightly export job", "another"])

    def test_a_verdict_that_moves_to_and_fro_sends_nothing_more_that_day(self):
        w = self.w
        w.cycle(0, new=[("a", None)])
        sent = []
        for k, v in ((1, "GATED"), (1 + 1 / 24, "PARTIAL"), (1 + 2 / 24, "DROPPED"), (2, "PARTIAL")):
            w.msg(iso(N0 + k * DAY - datetime.timedelta(minutes=30)))
            sent.append([(r["reason"], r["verdict"]) for r in w.cycle(k, verdicts={"a": v}, chat=False)[2]])
        self.assertEqual(sent, [[], [("standing", "PARTIAL")], [], [("standing", "PARTIAL")]])
        self.assertEqual(w.ledger()[0]["first_seen"], "2030-01-03")

    def test_a_request_somebody_still_works_on_is_not_sent_until_the_work_stops(self):
        w = self.w
        out, s, new = w.cycle(0, new=[("in work", None)], verdicts={"in work": "GATED"})
        self.assertEqual((s.returncode, new), (0, []))
        self.assertEqual(w.ledger()[0]["state"], "tracked")
        self.assertEqual(w.cycle(1, verdicts={"in work": "GATED"})[2], [])
        self.assertEqual([r["reason"] for r in w.cycle(2, chat=False)[2]], ["changed"], "the owner wrote nothing more, and the check looks all the same")

    def test_work_in_progress_starts_one_run_a_day_by_itself_and_is_judged_in_every_run(self):
        w = self.w
        w.cycle(0, new=[("in work", None)], verdicts={"in work": "GATED"})
        for hour in (1, 5):
            self.assertFalse(w.inputs(hour / 24)["wake"], "the owner is silent and it was judged today")
        w.msg(iso(N0 + datetime.timedelta(hours=5, minutes=30)))
        self.assertEqual([r["reason"] for r in w.cycle(6 / 24, chat=False)[2]], ["changed"], "a run for his message judges it too")

    def test_a_finding_told_shortly_before_midnight_is_not_repeated_an_hour_later(self):
        w, late = self.w, -30 / 1440
        _, s, new = w.cycle(late - 10 / 1440, new=[("late finding", None)], now=w.day(late - 1 / 1440), ack_now=w.day(late))
        self.assertEqual((s.returncode, [r["reason"] for r in new]), (0, ["new"]))
        self.assertFalse(w.inputs(late + 1 / 24)["wake"], "00:30 next day must not repeat a finding told an hour earlier")
        self.assertFalse(w.inputs(late + 7 / 24 + 59 / 1440)["wake"], "07:29 next day is 7h59m after delivery even though 8h after settlement")
        self.assertTrue(w.inputs(late + 8 / 24)["wake"], "07:30 next day is due again 8 hours after delivery")
        _, s2, new2 = w.cycle(late + 8 / 24, chat=False)
        self.assertEqual((s2.returncode, [r["reason"] for r in new2]), (0, ["standing"]))
        self.assertFalse(w.inputs(late + 9 / 24)["wake"], "08:30 same day must not repeat again")
        w2 = World()
        _, s3, new3 = w2.cycle(-5 / 1440, new=[("midnight crossing", None)], now=w2.day(-2 / 86400), ack_now=w2.day(2 / 86400))
        self.assertEqual((s3.returncode, [r["reason"] for r in new3]), (0, ["new"]))
        self.assertFalse(w2.inputs(8 / 24 + 1 / 1440)["wake"], "settled at 23:59:58 and delivered at 00:00:02 must not repeat on the delivery day")
        midnight = N0.astimezone().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(datetime.timezone.utc)
        sent_late = midnight - datetime.timedelta(minutes=30)
        self.assertFalse(standing.is_due({"state": "open", "last_sent": iso(sent_late)}, sent_late + datetime.timedelta(hours=7, minutes=59, seconds=59)))
        self.assertTrue(standing.is_due({"state": "open", "last_sent": iso(sent_late)}, sent_late + datetime.timedelta(hours=8)))
        sent_early = midnight + datetime.timedelta(hours=1)
        self.assertFalse(standing.is_due({"state": "open", "last_sent": iso(sent_early)}, sent_early + datetime.timedelta(hours=9)))
        self.assertTrue(standing.is_due({"state": "open", "last_sent": standing.day_of(midnight - datetime.timedelta(days=1))}, midnight))
        self.assertFalse(standing.is_due({"state": "open", "last_sent": standing.day_of(midnight)}, midnight))

    def test_two_silent_days_get_one_look_each_also_when_the_last_run_ended_after_midnight(self):
        w, late = self.w, -6 / 1440   # 23:54, as on 24 December; it ended at 00:05
        w.cycle(late, new=[("in work", None)], verdicts={"in work": "GATED"}, now=w.day(late + 15 / 1440))
        for day in (0, 1):
            first = late + day + 1 / 24
            w.cycle(first, verdicts={"in work": "GATED"}, chat=False)
            for hour in (1, 22):
                self.assertFalse(w.inputs(first + hour / 24)["wake"], "one look a day")

    def test_a_comment_on_a_page_starts_a_run_like_a_message(self):
        w = self.w
        w.cycle(0, new=[("in work", None)], verdicts={"in work": "GATED"})
        comments, broken = [{"author": "agent", "created_at": "2030-01-03T00:20:00.5Z"}, {"author": "you", "created_at": "2030-01-02T23:59:59.9Z"}], {}
        pages = support.page_server(self, {"p1": [], "p2": comments, "p3": []}, broken)

        def check(k=1 / 24):
            return stand("inputs", "--now", w.day(k), "--t3-home", w.t3, env={"SHARTIFACTS_URL": pages})
        self.assertIn('"wake": false', check().stdout, "an agent's comment, and one from before the window")
        broken["p3"] = 404
        self.assertIn('"wake": false', check().stdout, "a page deleted meanwhile")
        for page, code in ((None, 404), ("p3", 500), ("p3", "cut off")):
            broken.clear()
            broken[page] = code
            r = check()
            self.assertEqual((r.returncode, f"{page or 'archived'}" in r.stderr, "wake" in r.stdout), (1, True, False), "pages that cannot be read are no quiet hour")
        comments.append({"author": "you", "created_at": "2030-01-03T00:00:00.123456789Z", "parent": "x"})
        self.assertIn("comments of the owner on pages: 1", check().stdout, "what was read counts, whatever happened to another page")
        os.environ["SHARTIFACTS_URL"], nobody = pages, os.environ["SHARTIFACTS_URL"]
        self.addCleanup(os.environ.update, SHARTIFACTS_URL=nobody)
        broken.clear()
        w.cycle(1 / 24, verdicts={"in work": "GATED"}, chat=False)
        self.assertFalse(w.inputs(2 / 24)["wake"], "read once")

    def test_open_to_gated_clears_pending_and_sends_nothing_more(self):
        w = self.w
        w.cycle(0, new=[("x", None)], ack=False)
        self.assertTrue(w.ledger()[0]["pending"])
        out, s, new = w.cycle(1, verdicts={"x": "GATED"})
        self.assertEqual((new, w.ledger()[0]["state"], w.ledger()[0]["pending"]), ([], "tracked", ""))
        self.assertEqual(w.cycle(2, chat=False, verdicts={"x": "GATED"})[2], [])

    def test_an_unacknowledged_send_wakes_the_next_run_and_goes_out_again_until_acked(self):
        w = self.w
        w.cycle(0, new=[("x", None)], ack=False)
        info = w.inputs(1)
        self.assertTrue(info["wake"])
        self.assertEqual(info["counts"]["unacked"], 1)
        out, s, new = w.cycle(1, chat=False, ack=False)
        self.assertEqual([r["reason"] for r in new], ["redeliver"])
        self.assertEqual(stand("ack", "--run-id", "nope").returncode, 0)
        self.assertTrue(w.ledger()[0]["pending"])
        stand("ack", "--run-id", json.loads((Path(out) / "standing-window.json").read_text())["run_id"])
        self.assertEqual(w.ledger()[0]["pending"], "")
        self.assertFalse(w.inputs(1 + 1 / 24)["wake"])

    def test_close_clears_pending_so_a_closed_finding_wakes_nothing(self):
        w = self.w
        w.cycle(0, new=[("x", None)], ack=False)
        stand("close", "F20300103-1", "--why", "no")
        self.assertFalse(w.inputs(1)["wake"])

    # ---- a run every hour ----
    def test_hourly_runs_read_every_message_once_also_after_a_skipped_and_a_failed_run(self):
        w, hour = self.w, datetime.timedelta(hours=1)
        for n in range(24 + 8):   # one message an hour, from the start of the first window to after the end of the last
            w.msg(iso(N0 - DAY + n * hour), text=f"note {n}.")
        ends, read = [iso(N0 - DAY)], []
        for run in (0, 1, 2, 4, 5, 6):   # run 3 was skipped, because run 2 was still going
            if run == 5:
                self.assertTrue(w.inputs(run / 24)["wake"])   # started, and never settled
                continue
            out, s, _ = w.cycle(run / 24, new=[("the nightly export job", None)], chat=False)
            self.assertEqual(s.returncode, 0, s.stderr)
            win = json.loads((Path(out) / "standing-window.json").read_text())
            self.assertEqual((win["start"], win["end"]), (ends[-1], iso(N0 + run * hour)))
            ends.append(win["end"])
            read += [m["text"] for m in json.loads((Path(out) / "threads" / "t-lead.json").read_text())["messages"]]
        self.assertEqual(read, [f"note {n}." for n in range(24 + 6)])

    def test_hourly_runs_send_a_finding_once_and_then_one_line_a_day(self):
        w, sent = self.w, {}
        for run in range(0, 60, 3):
            w.msg(iso(N0 + run * DAY / 24 - datetime.timedelta(minutes=30)))   # so that every run wakes
            out, s, new = w.cycle(run / 24, new=[("the nightly export job", None)], chat=False)
            self.assertEqual(s.returncode, 0, s.stderr)
            sent.update({run: [r["reason"] for r in new]} if new else {})
        days = {k // 24 for k in sent}
        self.assertEqual(([v for v in sent.values()], len(days) >= 2), ([["new"]] + [["standing"]] * (len(sent) - 1), True))
        self.assertLessEqual(len(sent), 4)

    def test_ids_of_one_day_do_not_repeat_when_an_earlier_finding_was_closed(self):
        w = self.w
        for run, target in enumerate(("one", "two", "three")):
            w.msg(iso(N0 + run * DAY / 3 - datetime.timedelta(hours=1)))
            out, s, new = w.cycle(run / 3, new=[(target, None)], chat=False)
            self.assertEqual([(r["id"], r["target"]) for r in new], [(f"F20300103-{run + 1}", target)])
            self.assertEqual(stand("close", new[0]["id"], "--why", "no").returncode, 0)

    def test_an_id_is_not_given_again_on_the_day_its_finding_was_done(self):
        w = self.w
        w.cycle(0, new=[("one", None)], ack=False)   # not acknowledged, so the next run judges it again
        self.assertEqual(w.cycle(1 / 3, verdicts={"one": "DONE"}, chat=False)[1].returncode, 0)
        self.assertEqual(w.ledger(), [])
        w.msg(iso(N0 + 2 * DAY / 3 - datetime.timedelta(hours=1)))
        _, _, new = w.cycle(2 / 3, new=[("two", None)], chat=False)
        self.assertEqual([(r["id"], r["target"]) for r in new], [("F20300103-2", "two")])

    def test_an_id_seen_only_in_the_open_list_is_not_given_again_either(self):
        w = self.w
        self.assertEqual(w.cycle(0, new=[("one", None)], verdicts={"one": "GATED"})[2], [])   # in work: in the list, in no message
        w.msg(iso(N0 + DAY / 3 - datetime.timedelta(hours=1)))
        w.cycle(1 / 3, verdicts={"one": "DONE"}, chat=False)
        w.msg(iso(N0 + 2 * DAY / 3 - datetime.timedelta(hours=1)))
        w.cycle(2 / 3, new=[("two", None)], chat=False)
        self.assertEqual([(r["id"], r["target"]) for r in w.ledger()], [("F20300103-2", "two")])

    # ---- settle refuses ----
    def test_settle_refuses_a_register_that_leaves_out_a_carried_finding_and_changes_nothing(self):
        w = self.w
        w.cycle(0, new=[("one", None), ("two", None)])
        before = (STATE / "standing" / "open.tsv").read_bytes()
        out, s, new = w.cycle(1, new=[("three", None)], merge_carry=False)
        self.assertEqual(s.returncode, 1)
        self.assertIn("F20300103-1", s.stderr)
        self.assertIn("F20300103-2", s.stderr)
        self.assertEqual((STATE / "standing" / "open.tsv").read_bytes(), before)
        self.assertEqual(w.inputs(1)["wake"], True)

    def test_a_stale_run_folder_cannot_move_the_window_back(self):
        w = self.w
        w.chat(0)
        w.chat(1)
        a = w.inputs(0)["out"]
        b_info = w.inputs(1)
        for out in (a, b_info["out"]):
            stand("carry", "--out", out)
            Path(out, "extract.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(["", "s", "L1", "no time", "ask", "explicit", "w", "t", "c"]) + "\n")
            isolated(support.SCRIPTS / "merge_obligations.py", str(Path(out) / "extract.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv"), check=True)
            w.verdicts(out, {})
        self.assertEqual(stand("settle", "--out", b_info["out"], "--now", w.day(1)).returncode, 0)
        before = (STATE / "standing" / "open.tsv").read_bytes()
        late = stand("settle", "--out", a, "--now", w.day(1))
        self.assertEqual(late.returncode, 1)
        self.assertIn("stale", late.stderr)
        stale = log_rows("standing-settle")[-1]
        self.assertEqual((stale["outcome"], stale["run_id"]), ("refused", json.loads((Path(a) / "standing-window.json").read_text())["run_id"]))
        self.assertEqual((STATE / "standing" / "open.tsv").read_bytes(), before)

    def test_a_finding_closed_between_carry_and_settle_stays_closed_and_is_not_sent(self):
        w = self.w
        w.cycle(0, new=[("one", None)])
        w.chat(1)
        info = w.inputs(1)
        out = info["out"]
        stand("carry", "--out", out)
        self.assertEqual(stand("close", "F20300103-1", "--why", "declined", "--false").returncode, 0)
        Path(out, "extract.tsv").write_text("\t".join(obligations.COLUMNS) + "\n")
        isolated(support.SCRIPTS / "merge_obligations.py", str(Path(out) / "carry.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv"), check=True)
        w.verdicts(out, {})
        s = stand("settle", "--out", out, "--now", w.day(1))
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual(tsv_rows(Path(out) / "NEW.tsv"), [])
        self.assertEqual(w.ledger()[0]["state"], "false")
        self.assertEqual(log_rows("standing-settle")[-1]["closed_midrun"], 1)

    def test_empty_settle_is_allowed_only_without_open_or_tracked_findings(self):
        w = self.w
        w.chat(0)
        out = w.inputs(0)["out"]
        self.assertEqual(stand("settle", "--out", out, "--empty", "--now", w.day(0)).returncode, 0)
        self.assertEqual(log_rows("standing-settle")[-1]["total"], 0)
        w2 = World()
        w2.cycle(0, new=[("one", None)])
        w2.chat(1)
        out2 = w2.inputs(1)["out"]
        r = stand("settle", "--out", out2, "--empty", "--now", w2.day(1))
        self.assertEqual(r.returncode, 1)

    def test_a_notice_about_the_thread_does_not_hold_back_its_dropped_request(self):
        w = self.w
        w.watchdog_row("2030-01-02T00:00:00.000Z", "t-lead")
        self.assertEqual([r["reason"] for r in w.cycle(0, new=[("the nightly export job", None)])[2]], ["new"])

    def test_the_day_changes_at_midnight_on_this_computer_and_not_in_utc(self):
        w, hour = self.w, 1 / 24
        before = os.environ.get("TZ")
        self.addCleanup(lambda: os.environ.pop("TZ") if before is None else os.environ.update(TZ=before))
        os.environ["TZ"] = "America/Los_Angeles"
        w.msg(iso(N0 + datetime.timedelta(hours=22)))
        self.assertEqual([r["reason"] for r in w.cycle(23 * hour, new=[("x", None)], chat=False)[2]], ["new"])   # 15:00 on 3 January
        self.assertFalse(w.inputs(25 * hour)["wake"], "17:00 of the same day, already the next day in UTC")
        self.assertEqual([r["reason"] for r in w.cycle(33 * hour, chat=False)[2]], ["standing"])   # 01:00 on 4 January

    def test_every_source_spelling_maps_to_its_thread_and_an_unknown_one_is_unmapped(self):
        w = self.w
        w.thread("t-chat", "A chat")
        w.chat(0)
        w.chat(0, "t-chat")
        out = w.inputs(0)["out"]
        a = isolated(support.SCRIPTS / "adapt_inputs.py", out, *shlex.split((Path(out) / "ADAPT-ARGS.txt").read_text()), text=True)
        self.assertEqual(a.returncode, 0, a.stderr)
        src = tsv_rows(Path(out) / "SOURCES.tsv")
        threads = {r["thread_id"]: r for r in tsv_rows(Path(out) / "THREADS.tsv")}
        chat_file = next(r for r in src if r["origin"] == threads["t-chat"]["file"])
        lead_file = next(r for r in src if r["origin"] == threads["t-lead"]["file"])
        resolve = standing.make_resolver(out)
        name = lambda r: os.path.basename(r["file"])
        for thread, r in (("t-chat", chat_file), ("t-lead", lead_file)):
            self.assertEqual([resolve(s) for s in (r["file"], f"{out}/{r['file']}", name(r), r["origin"], f"threads/{thread}.json")], [thread] * 5)
        self.assertEqual(resolve("https://shartifacts.internal.cartwmic.com/view/abc"), "-")
        self.assertEqual(resolve("sources/does-not-exist.md"), "-")
        # two files with one bare name: ambiguous, so no thread
        rows = tsv_rows(Path(out) / "SOURCES.tsv")
        dup = dict(rows[0], file="elsewhere/" + os.path.basename(rows[0]["file"]), origin=rows[1]["origin"])
        text = "file\tkind\torigin\tunits\tchars\n" + "".join("\t".join([r["file"], r["kind"], r["origin"], r["units"], r["chars"]]) + "\n" for r in rows + [dup])
        Path(out, "SOURCES.tsv").write_text(text)
        self.assertEqual(standing.make_resolver(out)(os.path.basename(rows[0]["file"])), "-")
        # an origin written by a worker (not the sources/ file) maps to its thread too; a page has none
        row = ["", chat_file["origin"], "L1", "2030-01-01T05:00:00Z", "ask", "explicit", "w", "t", "c"]
        Path(out, "extract.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row) + "\n" + "\t".join(["", "https://shartifacts.internal.cartwmic.com/view/abc", "c1", "no time", "ask", "explicit", "w2", "t2", "c"]) + "\n")
        isolated(support.SCRIPTS / "merge_obligations.py", str(Path(out) / "extract.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv"), check=True)
        w.verdicts(out, {})
        self.assertEqual(stand("settle", "--out", out, "--now", w.day(0)).returncode, 0)
        self.assertEqual([r["target"] for r in tsv_rows(Path(out) / "NEW.tsv")], ["t", "t2"])
        self.assertEqual({r["target"]: r["thread"] for r in w.ledger()}, {"t": "t-chat", "t2": "-"})
        self.assertEqual(log_rows("standing-settle")[-1]["unmapped"], 1)

    def test_the_daily_check_says_nothing_about_cost(self):
        w = self.w
        w.cycle(0, new=[("x", None)])
        reader = support.fake_executable(Path(support.SCRATCH) / "session-cost", 'echo "$*" >> "$0.calls"\necho "window: list \\$12.50"\n')   # one left on PATH is not run
        for wakes in (False, True):
            w.msg(iso(N0 + datetime.timedelta(minutes=30))) if wakes else None
            info = w.inputs(1 / 24, env={"PATH": "%s:%s" % (reader.parent, os.environ["PATH"])})
            self.assertEqual(info["wake"], wakes)
            self.assertNotIn("cost", json.dumps(info))
        self.assertFalse(Path(str(reader) + ".calls").exists())

    def test_the_cli_names_its_exit_codes_and_refuses_no_arguments(self):
        self.assertIn("Exit codes", stand("--help").stdout)
        before = len(support.log_lines())
        self.assertEqual(stand().returncode, 2)
        self.assertEqual([(l["script"], l["outcome"]) for l in support.log_lines()[before:]], [("standing.py", "refused")])


if __name__ == "__main__":
    unittest.main()
