"""standing.py: the window, the ledger of open findings, what is new, and closing a finding. A made-up T3 store, made-up records, the real cut_window.py, adapt_inputs.py and merge_obligations.py.

Run: python3 tests/auditing-obligations/test_standing.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import datetime
import json
import os
import shutil
import sqlite3
import weakref
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(support.SCRIPTS))
import obligations  # noqa: E402
import standing  # noqa: E402
import thread_seats  # noqa: E402

SCRIPT = support.SCRIPTS / "standing.py"
STATE = Path(support.STATE) / "auditing-obligations"
N0 = datetime.datetime(2030, 1, 3, 0, 0, 0, tzinfo=datetime.timezone.utc)
DAY = datetime.timedelta(days=1)
PROBE = ("a live read", "2030-01-04T00:00:00Z")


def iso(dt, ms="000"):
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms}Z"


def stand(*args, env=None):
    e = {**os.environ, "STANDING_SESSION_COST_BIN": "/bin/false", **(env or {})}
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
        self.t3 = tempfile.mkdtemp(dir=support.SCRATCH)
        (Path(self.t3) / "userdata").mkdir()
        self.db = sqlite3.connect(Path(self.t3) / "userdata" / "statev2.sqlite")
        weakref.finalize(self, self.db.close)
        self.db.executescript("""
            CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, provider_instance_id TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, created_at TEXT, streaming INTEGER, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, driver TEXT, payload_json TEXT);""")
        self.n = 0
        self.thread("t-lead", "A lead thread", "seat-lead")
        self.log = Path(support.STATE) / "agent-ops" / "workflows.jsonl"
        if self.log.exists():
            self.log.unlink()

    def thread(self, tid, title, seat, payload="{}"):
        self.db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,NULL,NULL,?)", (tid, title, seat, payload))
        self.db.commit()

    def msg(self, at, thread="t-lead", text="please move the export first", by="user", role="user", payload=None):
        self.n += 1
        p = {"createdBy": by, "text": text, **(payload or {})}
        self.db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,0,?)", (f"m{self.n}", thread, role, at, json.dumps(p)))
        self.db.commit()

    def record(self, thread, driver, native):
        self.db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", (f"p{self.n}{native}", thread, driver, json.dumps({"nativeThreadRef": {"nativeId": native}})))
        self.n += 1
        self.db.commit()

    def day(self, k):
        return iso(N0 + k * DAY, "000").replace(".000Z", "Z")

    def window(self, k):
        """The window of run k when the runs are consecutive from run 0: [N0-48h+k d, N0-24h+k d)."""
        return N0 - 2 * DAY + k * DAY, N0 - DAY + k * DAY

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
        """One whole run: inputs, carry, a register of the carried rows plus `new` (target, source) pairs, a verdict by target, settle. Returns (out, settle result, NEW rows)."""
        if chat:
            self.chat(k)
        info = self.inputs(k)
        assert info["wake"], info
        out = info["out"]
        r = stand("carry", "--out", out)
        self.assertion_ok(r)
        extract = Path(out) / "extract.tsv"
        rows = [["", src or f"{out}/threads/t-lead.md", "L1", "2030-01-01T05:00:00Z", "ask", "explicit", f"Do: {t}", t, "read the live state"] for t, src in new]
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
            v = by_target.get(r["target"], default)
            lines.append("\t".join([r["id"], v, PROBE[0] if v in obligations.NEEDS_PROBE else "", PROBE[1] if v in obligations.NEEDS_PROBE else "", f"saw {v}"]))
        (Path(out) / "VERDICTS.tsv").write_text("\n".join(lines) + "\n")

    def ledger(self):
        lines = (STATE / "standing" / "open.tsv").read_text().splitlines()
        cols = lines[1].split("\t")
        return [dict(zip(cols, l.split("\t"))) for l in lines[2:]]

    def watchdog_row(self, utc, thread, verdict="handoff", action="watchdog-quiet", notice="sent", outcome="judged"):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log, "a") as f:
            f.write(json.dumps({"utc": utc, "workflow": "watchdog-hourly", "action": action, "outcome": outcome, "notice": notice, "threads": [{"threadId": thread, "verdict": verdict}]}) + "\n")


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
        out2, s2, new2 = w.cycle(1, verdicts={})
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
            w.msg(at, text=f"message {n}")
        first = w.inputs(0)
        self.assertEqual(tsv_rows(Path(first["out"]) / "THREADS.tsv")[0]["messages"], "1")
        self.assertIn("message 1", Path(first["out"], "threads", "t-lead.md").read_text())
        self.assertNotIn("message 0", Path(first["out"], "threads", "t-lead.md").read_text())
        w.cycle(0, chat=False)
        second = w.inputs(1)
        self.assertEqual(tsv_rows(Path(second["out"]) / "THREADS.tsv")[0]["messages"], "3")
        body = Path(second["out"], "threads", "t-lead.md").read_text()
        for n in (2, 3, 4):
            self.assertIn(f"message {n}", body)
        self.assertNotIn("message 1", body)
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
    def test_a_restated_ask_folds_only_on_the_exact_target_text(self):
        w = self.w
        w.cycle(0, new=[("the nightly export job", None)])
        out, s, new = w.cycle(1, new=[("the nightly export job", None), ("The Nightly  Export Job", None)])
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual([r["target"] for r in new], ["The Nightly  Export Job"])
        self.assertEqual(len(w.ledger()), 2)

    def test_close_false_declines_a_finding_and_keeps_a_restated_ask_out(self):
        w = self.w
        w.cycle(0, new=[("the nightly export job", None)])
        self.assertEqual(stand("close", "F20300103-1", "--why", "never real", "--false").returncode, 0)
        self.assertEqual(w.ledger()[0]["state"], "false")
        row = log_rows("standing-close")[-1]
        self.assertEqual((row["id"], row["state"], row["false"], row["miss"], row["why"]), ("F20300103-1", "false", True, False, "never real"))
        out, s, new = w.cycle(1, new=[("the nightly export job", None)])
        self.assertEqual((s.returncode, new), (0, []))
        self.assertEqual(tsv_rows(Path(out) / "carry.tsv"), [])
        self.assertEqual(stand("close", "NOPE", "--why", "x").returncode, 2)
        self.assertEqual((log_rows("standing-close")[-1]["id"], log_rows("standing-close")[-1]["reason"]), ("NOPE", "unknown id"))
        self.assertEqual(stand("close", "NOPE2", "--why", "found by hand", "--miss").returncode, 0)
        last = log_rows("standing-close")[-1]
        self.assertEqual((last["id"], last["state"], last["miss"]), ("NOPE2", "miss", True))

    def test_an_open_finding_is_sent_again_at_day_3_and_day_7_and_not_between(self):
        w = self.w
        w.cycle(0, new=[("the nightly export job", None)])
        seen = {}
        for k in (1, 2):
            self.assertFalse(w.inputs(k)["wake"], k)   # nothing new, nothing due: no model
        for k in (3, 4, 5, 6, 7, 8):
            info = w.inputs(k)
            if not info["wake"]:
                seen[k] = []
                continue
            out, s, new = w.cycle(k, chat=False)
            self.assertEqual(s.returncode, 0, s.stderr)
            seen[k] = [r["reason"] for r in new]
        self.assertEqual(seen, {3: ["resend-3"], 4: [], 5: [], 6: [], 7: ["resend-7"], 8: []})

    def test_a_skipped_day_3_sends_once_on_day_4_and_a_skipped_week_sends_one_resend_7(self):
        w = self.w
        w.cycle(0, new=[("the nightly export job", None)])
        self.assertEqual([r["reason"] for r in w.cycle(4, chat=False)[2]], ["resend-3"])
        self.assertFalse(w.inputs(5)["wake"])
        w2 = World()
        w2.cycle(0, new=[("the nightly export job", None)])
        self.assertEqual([r["reason"] for r in w2.cycle(8, chat=False)[2]], ["resend-7"])
        self.assertFalse(w2.inputs(9)["wake"])

    def test_a_changed_verdict_is_sent_the_same_one_is_not_and_gated_goes_quiet(self):
        w = self.w
        w.cycle(0, new=[("a", None), ("b", None)])
        out, s, new = w.cycle(1, verdicts={"a": "PARTIAL", "b": "GATED"})
        self.assertEqual([(r["target"], r["reason"]) for r in new], [("a", "changed")])
        self.assertEqual({r["target"]: r["state"] for r in w.ledger()}, {"a": "open", "b": "tracked"})
        self.assertEqual(w.cycle(2, verdicts={"a": "PARTIAL", "b": "GATED"})[2], [])
        out, s, new = w.cycle(3, verdicts={"a": "DONE", "b": "DROPPED"})
        self.assertEqual([(r["target"], r["reason"]) for r in new], [("b", "changed")])
        self.assertEqual([r["target"] for r in w.ledger()], ["b"])
        self.assertEqual(log_rows("standing-settle")[-1]["done"], 1)

    def test_a_first_sight_gated_row_is_sent_once_then_stays_silent(self):
        w = self.w
        out, s, new = w.cycle(0, new=[("waits on a plane item", None)], verdicts={"waits on a plane item": "GATED"})
        self.assertEqual([r["reason"] for r in new], ["new"])
        self.assertEqual(w.ledger()[0]["state"], "tracked")
        self.assertEqual(w.cycle(1, verdicts={"waits on a plane item": "GATED"})[2], [])
        for k in (4, 8):
            self.assertFalse(w.inputs(k)["wake"], k)   # a tracked finding is never due and wakes nothing

    def test_open_to_gated_clears_pending_and_the_next_quiet_day_wakes_nothing(self):
        w = self.w
        w.cycle(0, new=[("x", None)], ack=False)
        self.assertTrue(w.ledger()[0]["pending"])
        out, s, new = w.cycle(1, verdicts={"x": "GATED"})
        self.assertEqual((new, w.ledger()[0]["state"], w.ledger()[0]["pending"]), ([], "tracked", ""))
        self.assertFalse(w.inputs(2)["wake"])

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
        self.assertFalse(w.inputs(2)["wake"])

    def test_close_clears_pending_so_a_closed_finding_wakes_nothing(self):
        w = self.w
        w.cycle(0, new=[("x", None)], ack=False)
        stand("close", "F20300103-1", "--why", "no")
        self.assertFalse(w.inputs(1)["wake"])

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

    # ---- already noticed ----
    def test_a_thread_the_detector_reported_holds_its_finding_until_day_3(self):
        w = self.w
        w.watchdog_row("2030-01-02T00:00:00.000Z", "t-lead")
        w.watchdog_row("2030-01-02T00:00:00.000Z", "t-lead", action="watchdog-quiet-proof")
        out, s, new = w.cycle(0, new=[("the nightly export job", None)])
        self.assertEqual(new, [])
        self.assertEqual((w.ledger()[0]["noticed"], w.ledger()[0]["last_sent"]), ("1", ""))
        self.assertEqual(w.cycle(3, chat=False)[2][0]["reason"], "resend-3")

    def test_only_a_sent_handoff_row_at_or_after_the_ask_marks_a_thread(self):
        for kw in ({"action": "watchdog-quiet-proof"}, {"verdict": "waiting"}, {"notice": "send-error"}):
            w = World()
            w.watchdog_row("2030-01-02T00:00:00.000Z", "t-lead", **kw)
            self.assertEqual(len(w.cycle(0, new=[("t", None)])[2]), 1, kw)
        w = World()
        w.watchdog_row("2029-12-31T00:00:00.000Z", "t-lead")   # before the window: an ask with no time is not covered
        row = ["", f"x", "L1", "no time", "ask", "explicit", "w", "t", "c"]
        w.chat(0)
        out = w.inputs(0)["out"]
        row[1] = f"{out}/threads/t-lead.md"
        Path(out, "extract.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row) + "\n")
        subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "merge_obligations.py"), str(Path(out) / "extract.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv")], check=True, capture_output=True)
        w.verdicts(out, {})
        self.assertEqual(stand("settle", "--out", out, "--now", w.day(0)).returncode, 0)
        self.assertEqual(len(tsv_rows(Path(out) / "NEW.tsv")), 1)

    # ---- which threads are read ----
    AGENT = {"createdBy": "agent"}
    DEFAULT_INSTANCES = ("claudeAgent", "codex", "antigravity", "cursor", "pi")

    def started(self, tid, instance, brief, payload=None, title="A thread", brief_payload=None):
        """A thread started ten days before the window, whose first message is `brief`, with one message inside the window of run 0 that quotes another seat's line."""
        self.w.thread(tid, title, instance, json.dumps(self.AGENT if payload is None else payload))
        self.w.msg(iso(N0 - 10 * DAY), tid, brief, by="agent", payload=brief_payload)
        self.w.msg(iso(self.w.window(0)[0] + datetime.timedelta(hours=1)), tid, "Seat: builder\nThis is what the builder was told")

    def threads_read(self):
        self.w.chat(0)   # t-lead always has a message, so a run always has a folder
        return {r["thread_id"] for r in tsv_rows(Path(self.w.inputs(0)["out"]) / "THREADS.tsv")} - {"t-lead"}

    def test_a_lead_on_every_default_instance_is_read(self):
        for instance in self.DEFAULT_INSTANCES:
            self.started(f"t-{instance}", instance, "Seat: Lead · model some-model high\n\nGoal: the export.")
        self.assertEqual(self.threads_read(), {f"t-{i}" for i in self.DEFAULT_INSTANCES})

    def test_an_agent_started_thread_that_names_no_seat_is_read_on_every_default_instance(self):
        for instance in self.DEFAULT_INSTANCES:
            self.started(f"t-{instance}", instance, "Please own the export. Ask the reviewer seat for a review.")
        self.assertEqual(self.threads_read(), {f"t-{i}" for i in self.DEFAULT_INSTANCES})

    def test_a_thread_on_the_old_lead_instance_is_read_whatever_its_first_message_says(self):
        self.started("t-old", "seat-lead", "Seat: scout, a model", payload={})
        self.assertEqual(self.threads_read(), {"t-old"})

    def test_main_and_the_coordinator_are_read(self):
        self.started("t-main", "claudeAgent", "hello", payload={"createdBy": "user"}, title="Main")
        self.started("t-coordinator", "coordinator", "Seat: Coordinator, a model")
        self.started("t-moved", "claudeAgent", "Seat: Coordinator, a model")
        self.assertEqual(self.threads_read(), {"t-main", "t-coordinator", "t-moved"})

    def test_a_thread_that_is_not_a_lead_is_not_read(self):
        for n, brief in enumerate(("Seat: Builder · model x", "Seat: Reviewer astra, a model", "Seat: planner. Model: x", "**Seat:** scout", "Seat: computer use (x)", "Read your brief first.\n\nSeat: builder")):
            self.started(f"t-seat-{n}", "claudeAgent", brief)
        for instance in ("seat-builder", "seat-reviewer", "seat-planner", "seat-computer", "seat-scout", "claude-judge", "seat-homelab-chat"):
            self.started(f"t-kept-{instance}", instance, "Please do the export")
        lead = "Seat: Lead, a model"
        self.started("t-chat", "seat-homelab-chat", lead)
        self.started("t-helper", "codex", lead, payload={**self.AGENT, "lineage": {"relationshipToParent": "subagent"}})
        self.started("t-delegated", "codex", lead, payload={**self.AGENT, "delegatedFrom": {"threadId": "t-lead"}})
        self.started("workflow:1", "claudeAgent", lead)
        self.started("t-steward", "claudeAgent", lead, title="steward-daily")
        self.started("t-scheduled", "claudeAgent", "Run the weekly check", brief_payload={"scheduledTaskId": "scheduled-task:1"})
        self.started("t-owner", "claudeAgent", "My own question", payload={"createdBy": "user"})
        self.assertEqual(self.threads_read(), set())

    def store(self):
        db = standing.open_store(self.w.t3)
        self.addCleanup(db.close)
        return db

    def test_a_stored_thread_is_known_by_its_first_user_message(self):
        lead = "Seat: Lead, a model"
        self.w.thread("t-two", "Export", "claudeAgent", json.dumps(self.AGENT))
        self.w.msg(iso(N0 - 8 * DAY), "t-two", "Seat: Reviewer, a model", by="agent")   # stored first, sent last
        self.w.msg(iso(N0 - 9 * DAY), "t-two", lead, by="agent")
        self.w.msg(iso(N0 - 10 * DAY), "t-two", "Seat: Builder, a model", by="agent", role="assistant")
        self.w.thread("t-silent", "Export", "codex", json.dumps(self.AGENT))
        seats = thread_seats.Seats(self.store())
        self.assertEqual(seats.thread("t-two"), thread_seats.Thread("claudeAgent", True, True, False, lead))
        self.assertEqual(seats.thread("t-two").brief, lead)
        self.assertEqual(seats.thread("t-silent"), thread_seats.Thread("codex", True, True, False, ""))
        self.assertEqual(seats.thread("t-unknown"), thread_seats.UNKNOWN)
        self.assertEqual((seats.is_lead("t-unknown"), seats.seat_of("t-unknown")), (False, ""))

    def test_the_threads_of_a_window_are_main_and_the_leads_with_a_message_in_it(self):
        self.started("t-export", "codex", "Seat: Lead, a model", title="Export")
        self.started("t-builder", "codex", "Seat: Builder, a model")
        self.started("t-main", "claudeAgent", "hello", payload={"createdBy": "user"}, title="Main")
        start, end = map(iso, self.w.window(0))
        db = self.store()
        self.assertEqual(standing.threads_in(db, start, end), [("t-export", "Export", "codex", 1), ("t-main", "Main", "claudeAgent", 1)])
        for k in (-1, 1):   # the day before and the day after hold no message
            with self.subTest(window=k):
                self.assertEqual(standing.threads_in(db, *map(iso, self.w.window(k))), [])

    def test_the_seat_a_brief_names(self):
        for brief, seat in (("Seat: lead. Model: x", "lead"), ("Seat: lead — Model: x", "lead"), ("Seat: Lead (model: x)", "lead"), ("Seat: Fast-Ship Lead (model: x)", "lead"), ("**Seat:** Lead\nBar: y", "lead"),
                            ("Read your brief.\n\nSeat: Lead, x", "lead"), ("Seat: Builder · model x", "builder"), ("Seat: builder - the lead is t-1", "builder"), ("Seat: Builder under the lead", "builder"), ("Seat: Reviewer astra, x", "reviewer"),
                            ("Seat: review", "reviewer"), ("Seat: Planner — x", "planner"), ("Seat: Coordinator — x", "coordinator"), ("Seat: helper to the export lead", "helper"), ("Seat: Computer use, x", "computer use"),
                            ("", ""), ("Lead, x (seat-lead). Brief from the owner", ""), ("The seat: builder is not named here", ""), ("One\nTwo\nThree\nSeat: builder", "")):
            with self.subTest(brief=brief):
                self.assertEqual(thread_seats.named_seat(brief), seat)

    # ---- records, cuts, sources ----
    def claude_world(self):
        w = self.w
        w.thread("t-claude", "A coordinator thread", "coordinator")
        home = Path(os.environ["HOME"])
        rec = home / ".claude" / "projects" / "proj" / "native-1.jsonl"
        rec.parent.mkdir(parents=True, exist_ok=True)
        support.session_record(rec)
        w.record("t-claude", "claudeAgent", "native-1")
        w.record("t-claude", "claudeAgent", "native-1")   # one record listed twice
        w.msg("2030-01-01T10:00:00.250Z", thread="t-claude", text="Please make the nightly export run before the report job starts")
        return w

    def test_a_good_record_is_cut_and_a_record_listed_twice_is_one_row(self):
        w = self.claude_world()
        info = w.inputs(0)
        rows = {r["thread_id"]: r for r in tsv_rows(Path(info["out"]) / "THREADS.tsv")}
        self.assertEqual((rows["t-claude"]["via"], rows["t-claude"]["driver"]), ("cut", "claudeAgent"))
        self.assertEqual(len([r for r in tsv_rows(Path(info["out"]) / "THREADS.tsv") if r["thread_id"] == "t-claude"]), 1)
        self.assertNotIn("t-claude", (Path(info["out"]) / "NOT-READ.txt").read_text())
        args = (Path(info["out"]) / "ADAPT-ARGS.txt").read_text()
        self.assertIn(f"--transcript {rows['t-claude']['adapted']}", args)
        self.assertTrue(Path(rows["t-claude"]["adapted"], "user-001.md").exists())

    def test_every_source_spelling_maps_to_its_thread_and_an_unknown_one_is_unmapped(self):
        w = self.claude_world()
        w.chat(0)
        info = w.inputs(0)
        out = info["out"]
        import shlex
        a = subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "adapt_inputs.py"), out, *shlex.split((Path(out) / "ADAPT-ARGS.txt").read_text())], capture_output=True, text=True)
        self.assertEqual(a.returncode, 0, a.stderr)
        src = tsv_rows(Path(out) / "SOURCES.tsv")
        threads = {r["thread_id"]: r for r in tsv_rows(Path(out) / "THREADS.tsv")}
        cut_file = next(r for r in src if r["origin"] == threads["t-claude"]["adapted"])
        lead_file = next(r for r in src if r["origin"] == threads["t-lead"]["adapted"])
        resolve = standing.make_resolver(out)
        name = lambda r: os.path.basename(r["file"])
        self.assertEqual(
            [resolve(s) for s in (cut_file["file"], f"{out}/{cut_file['file']}", name(cut_file), cut_file["origin"], f"{cut_file['origin']}/user-001.md", "cut-1")],
            ["t-claude"] * 4 + ["t-claude", "t-claude"])
        self.assertEqual(
            [resolve(s) for s in (lead_file["file"], f"{out}/{lead_file['file']}", name(lead_file), lead_file["origin"], "threads/t-lead.md")], ["t-lead"] * 5)
        self.assertEqual(resolve("https://shartifacts.internal.cartwmic.com/view/abc"), "-")
        self.assertEqual(resolve("sources/does-not-exist.md"), "-")
        # two files with one bare name: ambiguous, so no thread
        rows = tsv_rows(Path(out) / "SOURCES.tsv")
        dup = dict(rows[0], file="elsewhere/" + os.path.basename(rows[0]["file"]), origin=rows[1]["origin"])
        text = "file\tkind\torigin\tunits\tchars\n" + "".join("\t".join([r["file"], r["kind"], r["origin"], r["units"], r["chars"]]) + "\n" for r in rows + [dup])
        Path(out, "SOURCES.tsv").write_text(text)
        self.assertEqual(standing.make_resolver(out)(os.path.basename(rows[0]["file"])), "-")
        # an origin written by a worker (not the sources/ file) is reported-thread aware: held as already noticed
        w.watchdog_row("2030-01-02T00:00:00.000Z", "t-claude")
        row = ["", cut_file["origin"], "L1", "2030-01-01T05:00:00Z", "ask", "explicit", "w", "t", "c"]
        Path(out, "extract.tsv").write_text("\t".join(obligations.COLUMNS) + "\n" + "\t".join(row) + "\n" + "\t".join(["", "https://shartifacts.internal.cartwmic.com/view/abc", "c1", "no time", "ask", "explicit", "w2", "t2", "c"]) + "\n")
        subprocess.run([sys.executable, "-I", str(support.SCRIPTS / "merge_obligations.py"), str(Path(out) / "extract.tsv"), "--out", str(Path(out) / "OBLIGATIONS.tsv")], check=True, capture_output=True)
        w.verdicts(out, {})
        self.assertEqual(stand("settle", "--out", out, "--now", w.day(0)).returncode, 0)
        self.assertEqual([r["target"] for r in tsv_rows(Path(out) / "NEW.tsv")], ["t2"])   # t is held as already noticed; the page-comment row is not
        self.assertEqual({r["target"]: r["noticed"] for r in w.ledger()}, {"t": "1", "t2": ""})
        self.assertEqual(log_rows("standing-settle")[-1]["unmapped"], 1)

    def test_a_thread_whose_records_give_no_cut_falls_back_to_its_export_and_says_so(self):
        w = self.claude_world()
        stub = support.fake_executable(Path(support.SCRATCH) / "cut-stub", 'exit "${STANDING_TEST_RC:-0}"\n')
        for rc, why in ((1, "all records empty"), (2, "reader refused rc 2")):
            info = w.inputs(0, env={"STANDING_CUT_BIN": str(stub), "STANDING_TEST_RC": str(rc)})
            rows = {r["thread_id"]: r for r in tsv_rows(Path(info["out"]) / "THREADS.tsv")}
            self.assertEqual((rows["t-claude"]["via"], rows["t-claude"]["status"]), ("export", why))
            self.assertIn(f"t-claude A coordinator thread: read from T3 export, not the record ({why})", (Path(info["out"]) / "NOT-READ.txt").read_text())
            self.assertIn("--intent", (Path(info["out"]) / "ADAPT-ARGS.txt").read_text())
            self.assertTrue(Path(rows["t-claude"]["adapted"]).exists())
        slow = support.fake_executable(Path(support.SCRATCH) / "cut-slow", "exec tail -f /dev/null\n")
        info = w.inputs(0, env={"STANDING_CUT_BIN": str(slow), "STANDING_CUT_SECONDS": "0.3"})
        self.assertIn("timeout", (Path(info["out"]) / "NOT-READ.txt").read_text())
        w.chat(0)
        info = w.inputs(0)   # t-lead has no record at all
        self.assertIn("t-lead A lead thread: read from T3 export, not the record (no record)", (Path(info["out"]) / "NOT-READ.txt").read_text())

    # ---- cost ----
    def test_the_previous_runs_cost_is_logged_once_and_a_failing_reader_changes_nothing(self):
        w = self.w
        w.cycle(0, new=[("x", None)])
        good = support.fake_executable(Path(support.SCRATCH) / "cost-ok", 'echo "window:   2030-01-02T00:13Z to 2030-01-02T05:59Z, 9881 requests over 0.24 days, list \\$12.50"\n')
        before = len(log_rows("standing-cost"))
        info = w.inputs(1, env={"STANDING_SESSION_COST_BIN": str(good)})
        self.assertEqual(info["prev_cost_usd"], 12.5)
        w.inputs(1, env={"STANDING_SESSION_COST_BIN": str(good)})
        self.assertEqual(len(log_rows("standing-cost")) - before, 1)
        self.assertEqual(log_rows("standing-cost")[-1]["list_usd"], 12.5)
        w2 = World()
        w2.cycle(0, new=[("x", None)])
        info = w2.inputs(1)
        self.assertEqual(info["prev_cost_usd"], None)
        self.assertEqual(log_rows("standing-cost")[-1]["outcome"], "failed")

    def test_the_cli_names_its_exit_codes_and_refuses_no_arguments(self):
        self.assertIn("Exit codes", stand("--help").stdout)
        before = len(support.log_lines())
        self.assertEqual(stand().returncode, 2)
        self.assertEqual([(l["script"], l["outcome"]) for l in support.log_lines()[before:]], [("standing.py", "refused")])


if __name__ == "__main__":
    unittest.main()
