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


def iso(dt, ms="000"):
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms}Z"


def stand(*args, env=None):
    e = {**os.environ, **(env or {})}
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *map(str, args)], capture_output=True, text=True, env=e, stdin=subprocess.DEVNULL)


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

    def cycle(self, k, new=(), verdicts=None, now=None, settle_args=(), merge_carry=True, chat=True, ack=True):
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
        m = subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "merge_obligations.py"), *files, "--out", str(Path(out) / "OBLIGATIONS.tsv")], capture_output=True, text=True)
        if m.returncode != 0:
            return out, m, []
        self.verdicts(out, verdicts or {})
        s = stand("settle", "--out", out, "--now", self.day(k) if now is None else now, *settle_args)
        new_rows = tsv_rows(Path(out) / "NEW.tsv") if (Path(out) / "NEW.tsv").exists() and s.returncode == 0 else []
        if ack and s.returncode == 0 and new_rows:
            self.assertion_ok(stand("ack", "--run-id", json.loads((Path(out) / "standing-window.json").read_text())["run_id"]))
        return out, s, new_rows

    def verdicts(self, out, by_target, default="DROPPED"):
        reg = tsv_rows(Path(out) / "OBLIGATIONS.tsv")
        lines = ["\t".join(obligations.VERDICT_COLUMNS)]
        for r in reg:
            v, _, evidence = by_target.get(r["time"], by_target.get(r["words"], by_target.get(r["target"], default))).partition("|")
            lines.append("\t".join([r["id"], v, PROBE[0] if v in obligations.NEEDS_PROBE else "", PROBE[1] if v in obligations.NEEDS_PROBE else "", evidence or f"saw {v}"]))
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
        subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "merge_obligations.py"), str(Path(info["out"]) / "extract.tsv"), "--out", str(Path(info["out"]) / "OBLIGATIONS.tsv")], check=True, capture_output=True)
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
            subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "merge_obligations.py"), str(Path(out) / "extract.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv")], check=True, capture_output=True)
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
        subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "merge_obligations.py"), str(Path(out) / "carry.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv")], check=True, capture_output=True)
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

    # ---- a request that a board item holds ----
    def board(self, **changed):
        """A stand-in for `plane-item updated AGENT`: item number -> hours after N0 when it last changed; without arguments the board cannot be read."""
        tool = self.w.t3 / "plane-item"
        lines = "".join(f"AGENT-{k[1:]}\t{iso(N0 + datetime.timedelta(hours=h), '512345')}\n" for k, h in changed.items())
        tool.write_text(f"#!/bin/sh\n[ \"$1 $2\" = 'updated AGENT' ] || exit 2\ncat <<'X'\n{lines}X\n" if changed else "#!/bin/sh\necho 'Plane is down' >&2\nexit 1\n")
        tool.chmod(0o755)
        os.environ["STANDING_PLANE_ITEM"] = str(tool)
        self.addCleanup(os.environ.pop, "STANDING_PLANE_ITEM", None)

    def held(self, evidence="On the board: AGENT-7, AGENT-9. Its Finished when covers it"):
        out, s, new = self.w.cycle(0, new=[("explore it together", None)], verdicts={"explore it together": "DONE|" + evidence})
        self.assertEqual((s.returncode, new), (0, []), s.stderr)
        return self.w.ledger()

    def test_a_request_that_an_item_holds_is_silent_until_the_item_changes_and_is_raised_when_the_item_was_closed_without_it(self):
        w, hour = self.w, 1 / 24
        self.assertEqual([(r["state"], r["noticed"]) for r in self.held()], [("covered", "AGENT-7 AGENT-9 2030-01-03T00:00:00.000Z")])
        self.board(n7=-1, n9=-2)
        self.assertFalse(w.inputs(7)["wake"], "nothing has changed in a week")
        self.board(n7=-1, n9=7 * 24 + 1)
        out, s, new = w.cycle(7 + 2 * hour, verdicts={"explore it together": "PARTIAL"}, chat=False)
        self.assertEqual([(r["reason"], r["words"], r["verdict"]) for r in new], [("changed", "Do: explore it together", "PARTIAL")], s.stderr)
        self.assertEqual([(r["state"], r["noticed"]) for r in w.ledger()], [("open", "")])

    def test_an_item_that_changed_and_still_holds_the_request_is_watched_on_from_the_new_time(self):
        w, hour = self.w, 1 / 24
        self.held()
        self.board(n7=1.5, n9=-2)
        out, s, new = w.cycle(2 * hour, verdicts={"explore it together": "DONE|On the board: AGENT-7"}, chat=False)
        self.assertEqual((s.returncode, new), (0, []), s.stderr)
        self.assertEqual([(r["state"], r["noticed"]) for r in w.ledger()], [("covered", "AGENT-7 2030-01-03T02:00:00.000Z")])
        self.assertFalse(w.inputs(3 * hour)["wake"])

    def test_a_deleted_item_wakes_and_a_held_request_that_is_live_leaves_the_ledger(self):
        w, hour = self.w, 1 / 24
        self.held()
        self.board(n9=-2)
        out, s, new = w.cycle(2 * hour, verdicts={"explore it together": "DONE"}, chat=False)
        self.assertEqual((s.returncode, new, w.ledger()), (0, [], []), s.stderr)

    def test_a_board_that_cannot_be_read_stops_no_run_and_loses_no_change(self):
        w, hour = self.w, 1 / 24
        self.held()
        self.board()
        self.assertIn("Plane is down", w.inputs(1 * hour)["text"])
        w.msg(iso(N0 + datetime.timedelta(hours=1)))
        out, s, new = w.cycle(2 * hour, new=[("x", None)], verdicts={"x": "DONE"}, chat=False)
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertIn("Plane is down", (Path(out) / "NOT-READ.txt").read_text())
        self.board(n7=0.5, n9=-2)
        self.assertTrue(w.inputs(3 * hour)["wake"], "the change of before the failed read is still found")

    def test_missing_item_number_refuses_settlement(self):
        _, s, _ = self.w.cycle(0, new=[("measure", None)], verdicts={"measure": "DONE|On the board: an open item"})
        self.assertEqual(s.returncode, 1)
        self.assertIn("name the board item", s.stderr)

    def test_board_evidence_with_statuses_keeps_both_items(self):
        rows = self.held("On the board and Live: open item AGENT-7 (In Progress) and AGENT-9 (Backlog) both quote it")
        self.assertEqual([r["noticed"].split()[:-1] for r in rows], [["AGENT-7", "AGENT-9"]])

    def test_a_later_reply_with_a_link_reopens_the_covered_request(self):
        asked = iso(N0 - datetime.timedelta(hours=23), "250")
        self.w.cycle(0, new=[("measure", None, "measure", asked)], verdicts={"measure": "DONE|On the board: AGENT-7"})
        self.board(n7=-1)
        self.w.msg(iso(N0 + datetime.timedelta(minutes=5)), role="assistant", text="See https://example.org/other", run="other")
        self.assertFalse(self.w.inputs(0.15 / 24)["wake"])
        self.w.msg(iso(N0 + datetime.timedelta(minutes=10)), role="assistant", text="See https://example.org/results", run="r2")
        self.assertTrue(self.w.inputs(1 / 24)["wake"])

    def test_a_result_link_after_a_helper_finishes_reopens_its_request(self):
        asked = iso(N0 - datetime.timedelta(hours=23), "250")
        self.w.cycle(0, new=[("measure", None, "measure", asked)], verdicts={"measure": "DONE|On the board: AGENT-7"})
        self.board(n7=-1)
        self.w.msg(iso(N0 + datetime.timedelta(minutes=4)), by="agent", run="later", payload={"delegatedCompletion": {"parentRunId": "r2"}})
        self.w.msg(iso(N0 + datetime.timedelta(minutes=5)), role="assistant", text="See https://example.org/results", run="later")
        self.assertTrue(self.w.inputs(1 / 24)["wake"])

    def test_later_untold_result_on_same_item_is_reported(self):
        w = self.w
        first = "PARTIAL|On the board: AGENT-7. [not told: speed]"
        w.cycle(0, new=[("measure", None)], verdicts={"measure": first})
        self.board(n7=0.5)
        _, s, new = w.cycle(1 / 24, verdicts={"measure": first + ". [not told: size]"}, chat=False)
        self.assertEqual([r["reason"] for r in new], ["changed"], s.stderr)
        self.board(n7=1.5)
        _, s, new = w.cycle(2 / 24, verdicts={"measure": first + ". [not told: size]"}, chat=False)
        self.assertEqual(new, [], s.stderr)

    def test_an_answered_or_live_request_is_not_kept(self):
        self.assertEqual(self.held("Answered in the thread; AGENT-7 is about something else"), [])

    def test_a_reopened_covered_request_that_was_previously_sent_sends_immediately_as_changed(self):
        w, hour = self.w, 1 / 24
        # Hour 0: open and sent today; not acked so it is re-judged at hour 1 and becomes covered.
        out, s, new = w.cycle(0, new=[("explore it together", None)], verdicts={"explore it together": "PARTIAL"}, ack=False)
        self.assertEqual([r["reason"] for r in new], ["new"], s.stderr)
        out, s, new = w.cycle(1 * hour, verdicts={"explore it together": "DONE|On the board: AGENT-7, AGENT-8, and AGENT-9"}, chat=False)
        self.assertEqual((s.returncode, new), (0, []), s.stderr)
        self.assertEqual([(r["state"], r["last_sent"], r["noticed"]) for r in w.ledger()], [("covered", "", "AGENT-7 AGENT-8 AGENT-9 2030-01-03T01:00:00.000Z")])
        # Hour 2 (same day): covering item closes without finishing it -> sent immediately as changed.
        self.board(n7=0.5, n8=0.5, n9=1.5)
        out, s, new = w.cycle(2 * hour, verdicts={"explore it together": "PARTIAL"}, chat=False)
        self.assertEqual([(r["reason"], r["verdict"]) for r in new], [("changed", "PARTIAL")], s.stderr)

    def test_malformed_board_output_records_unread_instead_of_crashing(self):
        w, hour = self.w, 1 / 24
        self.held()
        tool = w.t3 / "plane-item"
        tool.write_text("#!/bin/sh\necho 'AGENT-7\tnot-a-timestamp'\n")
        tool.chmod(0o755)
        os.environ["STANDING_PLANE_ITEM"] = str(tool)
        self.addCleanup(os.environ.pop, "STANDING_PLANE_ITEM", None)
        res = w.inputs(1 * hour)
        self.assertFalse(res["wake"])
        self.assertIn("unreadable timestamp", res["text"])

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
        a = subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "adapt_inputs.py"), out, *shlex.split((Path(out) / "ADAPT-ARGS.txt").read_text())], capture_output=True, text=True)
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
        subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "merge_obligations.py"), str(Path(out) / "extract.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv")], check=True, capture_output=True)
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
