"""coordinatord-keeper: the marker, the parked acknowledgement, the port probe and the link-renewal ordering rule.
A stand-in supervisor (a thread) plays the coordinatord container: it listens on a free port, parks when the marker appears (closes the port, THEN writes the
acknowledgement) and unparks when it goes (removes the acknowledgement, THEN listens again). Nothing here touches a real container, port 8400 or the real HOME.
Run: python3 tests/coordinatord-keeper/test_keeper.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import inproc  # noqa: E402
import old_suite  # noqa: E402

KEEPER = REPO / "dot_local/bin/executable_coordinatord-keeper"
LINK_RENEW = REPO / "dot_local/bin/executable_t3-link-renew"
_KEEPER_CONTRACT_RAN = False


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Supervisor(threading.Thread):
    """The container's supervisor loop, with switches for the ways it can misbehave."""

    def __init__(self, keeper_dir, port, ack_after_close=True, write_ack=True, listen=True, delay=0.0):
        super().__init__(daemon=True)
        self.dir, self.port, self.stop_flag = Path(keeper_dir), port, threading.Event()
        self.ack_after_close, self.write_ack, self.delay = ack_after_close, write_ack, delay
        self.sock = None
        self.parked_seen = False
        if listen:
            self.listen()

    def listen(self):
        if self.sock is None:
            self.sock = socket.socket()
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", self.port))
            self.sock.listen(8)

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def run(self):
        marker, ack = self.dir / "disabled", self.dir / "parked"
        while not self.stop_flag.is_set():
            time.sleep(0.02)
            if marker.exists() and self.sock is not None:
                time.sleep(self.delay)
                self.close()
                if self.write_ack:
                    ack.write_text(json.dumps({"at": "2026-12-04T00:00:00Z"}))
                self.parked_seen = True
            elif not marker.exists() and self.sock is None and self.parked_seen:
                if ack.exists():
                    ack.unlink()
                time.sleep(self.delay)
                self.listen()
                self.parked_seen = False

    def finish(self):
        self.stop_flag.set()
        self.join(timeout=2)
        self.close()


class KeeperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.dir, self.log, self.cfg, self.linklog, self.container = t / "keeper", t / "ops/keeper.jsonl", t / "t3-links.json", t / "ops/t3-link-renew.jsonl", t / "container"
        (t / "ops").mkdir()
        self.container.write_text("true\n")
        self.cfg.write_text(json.dumps({"links": [{"environment": "env-a", "link_url": "u", "holder": "omarchy"}, {"environment": "env-b", "link_url": "u2"}]}))
        os.utime(self.cfg, (time.time() - 3600, time.time() - 3600))   # the config is an hour old: renewals since then count
        self.port = free_port()
        self.env = {**os.environ, "HOME": str(t / "home"), "COORDINATORD_KEEPER_DIR": str(self.dir), "COORDINATORD_KEEPER_LOG": str(self.log),
                    "COORDINATORD_KEEPER_CONTAINER_FILE": str(self.container), "COORDINATORD_KEEPER_PORT": str(self.port),
                    "COORDINATORD_KEEPER_LINKS_CONFIG": str(self.cfg), "COORDINATORD_KEEPER_LINK_LOG": str(self.linklog), "COORDINATORD_KEEPER_POLL_MS": "50"}
        self.sup = None

    def tearDown(self):
        if self.sup:
            self.sup.finish()

    def supervise(self, **kw):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.sup = Supervisor(self.dir, self.port, **kw)
        self.sup.start()
        return self.sup

    def keeper(self, *args):
        global _KEEPER_CONTRACT_RAN
        if old_suite.OLD or not _KEEPER_CONTRACT_RAN:
            _KEEPER_CONTRACT_RAN = True
            return subprocess.run([sys.executable, str(KEEPER), *args], capture_output=True, text=True, env=self.env, timeout=60)
        return inproc.run_script(KEEPER, *args, env=self.env, isolated=False)

    def renewed(self, *names, forced=True, action="renew", outcome="renewed", seconds_ago=60):
        rows = [{"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago)), "action": action, "link": n, "outcome": outcome, "forced": forced} for n in names]
        with open(self.linklog, "a") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)

    def both_renewed(self):
        self.renewed("link:env-a@omarchy", "link:env-b@local")

    def log_rows(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    # ---- park ----
    def test_disable_writes_the_marker_waits_for_the_acknowledgement_and_exits_0(self):
        self.both_renewed()
        self.supervise()
        r = self.keeper("disable", "--reason", "phase 4 cutover", "--timeout", "10")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        marker = json.loads((self.dir / "disabled").read_text())
        self.assertEqual(marker["reason"], "phase 4 cutover")
        self.assertTrue(marker["at"] and marker["by"])
        self.assertTrue((self.dir / "parked").exists())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1)
        self.assertEqual([x["outcome"] for x in self.log_rows()], ["parked"])

    def test_disable_without_an_acknowledgement_is_unconfirmed_and_exit_1(self):
        # the port closed but nothing acknowledged: the keeper does not take the closed port as proof
        self.both_renewed()
        self.supervise(write_ack=False)
        r = self.keeper("disable", "--reason", "x", "--timeout", "1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("UNCONFIRMED", r.stderr)
        self.assertIn("acknowledgement missing", r.stderr)
        self.assertTrue((self.dir / "disabled").exists(), "the marker stays so a slow supervisor still parks it")
        self.assertEqual(self.log_rows()[-1]["outcome"], "unconfirmed")

    def test_disable_with_the_port_still_open_is_unconfirmed_even_with_a_stale_acknowledgement(self):
        self.both_renewed()
        self.dir.mkdir(parents=True)
        (self.dir / "parked").write_text('{"at": "old"}')
        listener = socket.socket()
        listener.bind(("127.0.0.1", self.port))
        listener.listen(128)
        self.addCleanup(listener.close)
        r = self.keeper("disable", "--reason", "x", "--timeout", "1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("still answers", r.stderr)

    def test_the_keeper_never_writes_or_removes_the_acknowledgement(self):
        self.both_renewed()
        r = self.keeper("disable", "--reason", "x", "--timeout", "1")
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.dir / "parked").exists())
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "parked").write_text("{}")
        self.keeper("enable", "--timeout", "1")
        self.assertTrue((self.dir / "parked").exists(), "enable removes the marker only; the container removes its own acknowledgement")

    def test_a_slow_supervisor_within_the_timeout_still_confirms(self):
        self.both_renewed()
        self.supervise(delay=0.5)
        r = self.keeper("disable", "--reason", "x", "--timeout", "10")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_blank_reason_is_refused(self):
        self.both_renewed()
        r = self.keeper("disable", "--reason", "  ")
        self.assertEqual(r.returncode, 2)
        self.assertFalse((self.dir / "disabled").exists())
        self.assertEqual(self.keeper("disable").returncode, 2)

    def test_it_refuses_anywhere_but_the_pod(self):
        self.both_renewed()
        for body in ("false\n", ""):
            self.container.write_text(body)
            for cmd in (("disable", "--reason", "x"), ("enable",)):
                r = self.keeper(*cmd)
                self.assertEqual(r.returncode, 2, (body, cmd))
                self.assertIn("not the agent host pod", r.stderr)
        self.container.unlink()
        self.assertEqual(self.keeper("enable").returncode, 2)
        self.assertFalse((self.dir / "disabled").exists())
        self.assertEqual(self.log_rows()[-1]["outcome"], "refused")

    # ---- the ordering rule: a forced real renewal per link first ----
    def test_disable_is_refused_until_every_configured_link_has_a_forced_renewal(self):
        cases = {
            "no renewal log at all": lambda: None,
            "one link renewed, the other not": lambda: self.renewed("link:env-a@omarchy"),
            "a renewal that was not forced": lambda: self.renewed("link:env-a@omarchy", "link:env-b@local", forced=False),
            "a failed forced renewal": lambda: self.renewed("link:env-a@omarchy", "link:env-b@local", outcome="failed"),
            "a check, not a renewal": lambda: self.renewed("link:env-a@omarchy", "link:env-b@local", action="check"),
            "renewals older than the config": lambda: self.renewed("link:env-a@omarchy", "link:env-b@local", seconds_ago=7200),
        }
        for what, setup in cases.items():
            if self.linklog.exists():
                self.linklog.unlink()
            setup()
            self.supervise()
            r = self.keeper("disable", "--reason", "x", "--timeout", "1")
            self.assertEqual(r.returncode, 2, what)
            self.assertIn("no forced renewal", r.stderr, what)
            self.assertFalse((self.dir / "disabled").exists(), "%s: a refused disable writes no marker" % what)
            self.sup.finish()
            self.sup = None

    def test_the_refusal_names_the_links_still_missing(self):
        self.renewed("link:env-a@omarchy")
        r = self.keeper("disable", "--reason", "x")
        self.assertIn("link:env-b@local", r.stderr)
        self.assertNotIn("link:env-a@omarchy", r.stderr)

    def test_a_missing_or_bad_link_config_is_a_refusal_never_a_pass(self):
        self.both_renewed()
        for what, setup in {"missing": lambda: self.cfg.unlink(), "not json": lambda: self.cfg.write_text("{nope"), "no links": lambda: self.cfg.write_text('{"links": []}'),
                            "no environment": lambda: self.cfg.write_text('{"links": [{"link_url": "u"}]}')}.items():
            setup()
            r = self.keeper("disable", "--reason", "x")
            self.assertEqual(r.returncode, 2, what)
            self.assertIn("cannot check the link renewals", r.stderr, what)

    def test_a_real_forced_renewal_in_the_same_second_the_config_was_written_is_accepted(self):
        # The contract between the two scripts, end to end: t3-link-renew logs whole-second UTC, the config's mtime has a fraction.
        # Write the config, run the real `t3-link-renew --force` straight away (a fake `t3` on its PATH), and `disable` must accept the row it wrote.
        t = Path(self.tmp.name)
        self.cfg.write_text(json.dumps({"links": [{"environment": "env-a", "link_url": "https://a.example"}]}))
        state = t / "fake-t3.json"
        fake = t / "t3"
        fake.write_text("#!/usr/bin/env python3\n" + (
            "import json, sys, os\n"
            "from datetime import datetime, timedelta, timezone\n"
            "st = os.environ['FAKE_T3_STATE']\n"
            "def when(d): return (datetime.now(timezone.utc) + timedelta(days=d)).strftime('%Y-%m-%dT%H:%M:%S.000Z')\n"
            "if not os.path.exists(st): json.dump({'exp': when(3)}, open(st, 'w'))\n"
            "a = sys.argv[1:]\n"
            "if a[:2] == ['environment', 'list']: print(json.dumps([{'environmentId': 'env-a', 'expiresAt': json.load(open(st))['exp']}]))\n"
            "elif a[:1] == ['pair']: print('Token: FAKECODE')\n"
            "elif a[:2] == ['environment', 'link']: json.dump({'exp': when(30)}, open(st, 'w'))\n"
            "else: sys.exit(3)\n"))
        fake.chmod(0o755)
        env = {**self.env, "FAKE_T3_STATE": str(state), "T3_LINK_RENEW_BIN": str(fake), "T3_LINK_RENEW_CONFIG": str(self.cfg), "T3_LINK_RENEW_LOG": str(self.linklog)}
        # On a busy runner the renewal's start-up can take more than the rest of the second, which breaks the premise (written and logged in one second), so a try that
        # missed it is made again, up to 8 times. The accepted row is checked after the loop as before.
        for _ in range(8):
            time.sleep(1 - time.time() % 1 + 0.01)   # start of a fresh second: the config's mtime is x.01, the renewal's logged second is x
            self.cfg.write_text(self.cfg.read_text())
            written = os.path.getmtime(self.cfg)
            r = subprocess.run([sys.executable, str(LINK_RENEW), "--force"], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            row = json.loads(self.linklog.read_text().splitlines()[-1])
            self.assertEqual((row["outcome"], row["forced"], row["link"]), ("renewed", True, "link:env-a@local"))
            logged = datetime.strptime(row["utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            if int(logged) == int(written):
                break
        self.assertLess(logged, written, "the premise: the logged whole second is earlier than the config's fractional mtime")
        self.assertEqual(int(logged), int(written), "and in the same wall-clock second")
        self.supervise()
        d = self.keeper("disable", "--reason", "x", "--timeout", "10")
        self.assertEqual(d.returncode, 0, d.stderr + d.stdout)

    def test_the_comparison_is_at_whole_second_resolution(self):
        # A renewal logged in the same whole second as the config's (fractional) mtime counts; one logged the second before does not.
        now = int(time.time())
        os.utime(self.cfg, (now + 0.9, now + 0.9))
        self.renewed("link:env-a@omarchy", "link:env-b@local", seconds_ago=time.time() - now)
        self.assertEqual(self.keeper("disable", "--reason", "x", "--timeout", "1").returncode, 1, "the same-second renewal is accepted (then the unsupervised park is unconfirmed, not refused)")
        self.linklog.unlink()
        self.renewed("link:env-a@omarchy", "link:env-b@local", seconds_ago=time.time() - now + 1)
        self.assertEqual(self.keeper("disable", "--reason", "x", "--timeout", "1").returncode, 2)

    # ---- unpark ----
    def test_enable_removes_the_marker_and_waits_for_the_daemon_to_answer(self):
        self.both_renewed()
        self.supervise()
        self.assertEqual(self.keeper("disable", "--reason", "x", "--timeout", "10").returncode, 0)
        r = self.keeper("enable", "--timeout", "10")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertFalse((self.dir / "disabled").exists())
        self.assertFalse((self.dir / "parked").exists())
        socket.create_connection(("127.0.0.1", self.port), timeout=2).close()
        self.assertEqual([x["outcome"] for x in self.log_rows()], ["parked", "running"])

    def test_enable_works_with_no_link_evidence_and_when_nothing_is_parked(self):
        self.supervise()   # running
        r = self.keeper("enable", "--timeout", "5")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_enable_when_the_daemon_does_not_come_back_is_exit_1_with_the_marker_gone(self):
        self.dir.mkdir(parents=True)
        (self.dir / "disabled").write_text("{}")
        r = self.keeper("enable", "--timeout", "1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("UNCONFIRMED", r.stderr)
        self.assertFalse((self.dir / "disabled").exists(), "the marker is removed first, so an unparked supervisor starts the daemon whatever the keeper sees")

    def test_enable_is_idempotent(self):
        self.supervise()
        self.assertEqual(self.keeper("enable", "--timeout", "5").returncode, 0)
        self.assertEqual(self.keeper("enable", "--timeout", "5").returncode, 0)

    # ---- status ----
    def test_status_shows_marker_acknowledgement_and_port_side_by_side(self):
        r = self.keeper("status", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["state"], "down")
        self.supervise()
        self.assertEqual(json.loads(self.keeper("status", "--json").stdout)["state"], "running")
        self.sup.finish()
        self.sup = None
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "disabled").write_text(json.dumps({"at": "t", "by": "u", "reason": "r"}))
        self.assertEqual(json.loads(self.keeper("status", "--json").stdout)["state"], "pending-park")
        (self.dir / "parked").write_text("{}")
        snap = json.loads(self.keeper("status", "--json").stdout)
        self.assertEqual((snap["state"], snap["parked"]), ("parked", True))
        (self.dir / "disabled").unlink()
        self.assertEqual(json.loads(self.keeper("status", "--json").stdout)["state"], "pending-start")
        self.assertIn("pending-start", self.keeper("status").stdout)

    def test_status_works_outside_the_pod(self):
        self.container.write_text("false\n")
        self.assertEqual(self.keeper("status").returncode, 0)

    def test_a_damaged_marker_is_reported_not_trusted_as_parked(self):
        self.dir.mkdir(parents=True)
        (self.dir / "disabled").write_text("{nope")
        (self.dir / "parked").write_text("{}")
        snap = json.loads(self.keeper("status", "--json").stdout)
        self.assertEqual(snap["marker"], {"error": "marker is not JSON"})
        self.assertIs(snap["parked"], False)
        self.assertEqual(snap["state"], "pending-park")

    def test_every_command_logs_a_row_with_a_run_id_and_a_duration(self):
        self.both_renewed()
        self.supervise()
        self.assertEqual(self.keeper("status").returncode, 0)
        self.assertEqual(self.keeper("status", "--json").returncode, 0)
        self.assertEqual(self.keeper("disable", "--reason", "x", "--timeout", "10").returncode, 0)
        self.assertEqual(self.keeper("enable", "--timeout", "10").returncode, 0)
        self.container.write_text("false\n")
        self.assertEqual(self.keeper("enable").returncode, 2)
        rows = self.log_rows()
        self.assertEqual([r["command"] for r in rows], ["status", "status", "disable", "enable", "enable"])
        self.assertEqual(len({r["run_id"] for r in rows}), len(rows), "one run_id per invocation")
        for r in rows:
            self.assertRegex(r["run_id"], r"^[0-9a-f]{12}$")
            self.assertIsInstance(r["duration_ms"], int)


if __name__ == "__main__":
    unittest.main()
