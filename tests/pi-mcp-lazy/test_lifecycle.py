import os
import signal
import subprocess
import sys
import time
import unittest

from harness import Env, IdleClock, Session, STANDIN, pid_alive, procs, text_of, wait_until, write_copy
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402


def standin_module():
    """The stand-in's own source, loaded as a module (it has no .py name), for its timer constants."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("pi_mcp_lazy_under_test", STANDIN)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


PI_KILL_DEADLINE = 2.5  # Pi SIGKILLs the stand-in this long after it SIGTERMs it
EXIT_HANG_GUARD = 60  # a tidy-up that never ends fails after this long; the promise itself is checked on the timers and the signals, below


class LifecycleTests(unittest.TestCase):
    def _reap_strays(self):
        for line in procs(self.e.marker):
            try:
                os.kill(int(line.split()[0]), signal.SIGKILL)
            except (ValueError, ProcessLookupError, PermissionError):
                pass

    def setUp(self):
        self.e = Env()
        self.addCleanup(self.e.cleanup)
        self.addCleanup(self._reap_strays)  # runs first (cleanups are LIFO): a test must not leave processes of its own behind
        write_copy(self.e.state, "fake", self.e.key("--grandchild"))

    def sess(self, idle=2, *a, **k):
        s = Session(self.e, "fake", idle, "--grandchild", *a, **k)
        self.addCleanup(s.close)
        s.initialize()
        return s

    def test_idle_stop_kills_server_and_grandchild_then_restarts(self):
        s = self.sess(2)
        self.assertEqual(text_of(s.call("echo", {"text": "1"})), "echo:1")
        first = self.e.server_pid()
        self.assertEqual(len(procs(self.e.marker)), 2, procs(self.e.marker))
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD), procs(self.e.marker))
        self.assertTrue(wait_until(lambda: not pid_alive(first), timeout=EXIT_HANG_GUARD), "server process not reaped")
        self.assertEqual(text_of(s.call("echo", {"text": "2"})), "echo:2")
        self.assertEqual(self.e.starts(), 2)
        self.assertNotEqual(self.e.server_pid(), first)
        self.assertEqual(len(procs(self.e.marker)), 2)

    def test_server_keepalive_pings_do_not_hold_the_server_up(self):
        # Idle period 3 s, on the stand-in's test clock (see IdleClock). The clock is moved to 2.9 s after the call and held there while the
        # server's pings go through (they come every 0.4 s of real time): a ping that counted as activity would move the last-activity time to
        # 2.9 s. Then the clock moves to 3.0 s: the server must be stopped (3.0 s after the call), which a ping at 2.9 s would have prevented.
        write_copy(self.e.state, "fake", self.e.key("--grandchild", "--ping-every", "0.4"))
        clock = IdleClock(self.e)
        s = Session(self.e, "fake", 3, "--grandchild", "--ping-every", "0.4", extra_env=clock.env())
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "p"})), "echo:p")
        self.assertEqual(len(procs(self.e.marker)), 2)
        clock.advance(2.9)
        seen = s.pings
        # the second ping after this point was handled after the clock moved (the first may have been handled just before it)
        self.assertTrue(wait_until(lambda: s.pings >= seen + 2, timeout=EXIT_HANG_GUARD), "the server's pings stopped")
        self.assertTrue(clock.looked_at(), "the idle watcher never looked at the clock")
        self.assertEqual(len(procs(self.e.marker)), 2, "stopped 2.9 s after the call although the idle period is 3 s")
        clock.set(clock.START + 3.0)
        self.assertTrue(clock.looked_at(), "the idle watcher never looked at the clock")
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD),
                        "a server ping held the server up: %r" % procs(self.e.marker))

    def test_long_call_is_never_interrupted(self):
        # Idle period 1 s on the test clock. The call lasts until the test releases it; while it is in flight the clock moves 100 idle
        # periods on, and the watcher looks at that: the server must be up still. After the answer the idle clock runs again.
        clock = IdleClock(self.e)
        s = self.sess(1, extra_env=clock.env())
        release = self.e.tmp / "slow.release"
        s.n += 1
        rid = s.n
        s.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "slow", "arguments": {"until": str(release)}}})
        self.assertTrue(wait_until((self.e.fdir / "slow.started").exists, timeout=EXIT_HANG_GUARD), "the server never began the call")
        clock.advance(100)
        self.assertTrue(clock.looked_at(), "the idle watcher never looked at the clock")
        self.assertEqual(len(procs(self.e.marker)), 2, "stopped under a call in flight")
        release.write_text("1")
        self.assertEqual(text_of(s.answer_to(rid, "the slow call", timeout=EXIT_HANG_GUARD)), "slow-done")
        self.assertEqual(self.e.starts(), 1)  # answered by the server that was started for it: never stopped under the call
        clock.advance(1)  # one idle period after the answer
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD))

    def _wait_for_exit(self, p, what, after="SIGTERM"):
        try:
            p.wait(timeout=EXIT_HANG_GUARD)
        except subprocess.TimeoutExpired:
            self.fail("%s did not exit within %d s of %s: its tidy-up never ends" % (what, EXIT_HANG_GUARD, after))

    def _sigterms_sent(self):
        """How many SIGTERMs the tidy-up sent the SIGTERM-ignoring processes: the fake server and its grandchild each note one
        character per SIGTERM they get, in their own file; the server may already be gone (it ends on a closed stdin) while the
        grandchild stays, so the count is the larger of the two."""
        counts = [len(p.read_text()) for p in (self.e.fdir / "term.seen", self.e.fdir / "gc-term.seen") if p.exists()]
        return max(counts, default=0)  # 0: the processes were killed before they set their handlers

    def _check_tidy_up_fits_pis_deadline(self):
        """The promise "the stand-in has stopped the server before Pi kills it at 2.5 s" is checked on what the stand-in does, not on
        how long a run took (a loaded machine stretches any measured time; no measure of the tidy-up is immune to that): the longest
        its tidy-up can take is its own timers (the grace, then the SIGKILL wait) and the tidy-up sends the server SIGTERM once."""
        m = standin_module()
        budget = m.GRACE_DEFAULT + m.KILL_WAIT
        self.assertLessEqual(budget, PI_KILL_DEADLINE - 0.1,
                             "grace %.1fs + SIGKILL wait %.1fs = %.1fs of tidy-up leaves no room before Pi kills the stand-in at %.1fs"
                             % (m.GRACE_DEFAULT, m.KILL_WAIT, budget, PI_KILL_DEADLINE))
        sigterms = self._sigterms_sent()
        self.assertLessEqual(sigterms, 1, "the server was sent SIGTERM %d times: the tidy-up waited out a second grace" % sigterms)

    def _send_hang_call(self, s):
        s.n += 1
        rid = s.n
        s.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "hang", "arguments": {"seconds": 0.3}}})
        return rid

    def test_cancelled_call_with_no_reply_does_not_keep_the_server_up(self):
        # Pi cancels on abort and timeout; a server such as rea then sends no reply at all. Idle period 2 s on the test clock.
        clock = IdleClock(self.e)
        s = self.sess(2, extra_env=clock.env())
        rid = self._send_hang_call(s)
        self.assertTrue(wait_until((self.e.fdir / "hang.done").exists, timeout=EXIT_HANG_GUARD), "the server did not finish its work")  # and will never answer
        s.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid, "reason": "Aborted"}})
        s.request("ping")  # the stand-in reads Pi's lines one at a time: its answer means the cancel has been handled
        clock.advance(2)
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD), "server kept up after a cancelled call: %r" % procs(self.e.marker))
        self.assertEqual(text_of(s.call("echo", {"text": "again"})), "echo:again")
        self.assertEqual(self.e.starts(), 2)

    def test_uncancelled_call_with_no_reply_is_still_protected(self):
        # without the cancel the request is still in flight: never stopped under it. Idle period 2 s on the test clock, which moves 5 s on.
        clock = IdleClock(self.e)
        s = self.sess(2, extra_env=clock.env())
        self._send_hang_call(s)
        self.assertTrue(wait_until((self.e.fdir / "hang.done").exists, timeout=EXIT_HANG_GUARD), "the server did not finish its work")
        clock.advance(5)
        self.assertTrue(clock.looked_at(), "the idle watcher never looked at the clock")
        self.assertEqual(len(procs(self.e.marker)), 2, "stopped under a request still in flight")

    def test_idle_clock_counts_from_last_activity(self):
        # idle period 6 s on the test clock; the second call comes 3 s after the first. The stand-in must stop 6 s after the SECOND call:
        # a clock that ran from the first call would stop it 3 s after the second. The clock is moved to 5 s after the second call (8 s
        # after the first): the server must be up still; then to 6 s after the second call: it must be stopped. The test waits for the
        # idle watcher to have looked at each value, so what it sees does not depend on how long anything took.
        clock = IdleClock(self.e)
        s = self.sess(6, extra_env=clock.env())
        s.call("echo", {"text": "a"})
        clock.advance(3)
        s.call("echo", {"text": "b"})
        clock.advance(5)
        self.assertTrue(clock.looked_at(), "the idle watcher never looked at the clock")
        self.assertEqual(len(procs(self.e.marker)), 2, "stopped 5 s after the last call although the idle period is 6 s")
        clock.advance(1)
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD, step=0.05), "never stopped")
        self.assertEqual(self.e.starts(), 1)

    def _exit_leaves_nothing(self, how):
        s = self.sess(600)
        s.call("echo", {"text": "x"})
        self.assertEqual(len(procs(self.e.marker)), 2)
        how(s)
        self._wait_for_exit(s.p, "the stand-in", "the exit signal")
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD), procs(self.e.marker))

    def _pi_style_exit(self, send_sigterm):
        """Exit the way Pi 1.2.0 does: close stdin; SIGTERM the stand-in 0.5 s later; SIGKILL its group at 2.5 s. The real
        server and its helper ignore SIGTERM and run in their own group, so only the stand-in's own escalation can stop them.
        Production default grace (PI_MCP_LAZY_GRACE removed)."""
        write_copy(self.e.state, "fake", self.e.key("--grandchild", "--ignore-term"))
        s = Session(self.e, "fake", 600, "--grandchild", "--ignore-term", extra_env={"PI_MCP_LAZY_GRACE": None})
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        self.assertEqual(len(procs(self.e.marker)), 2)
        s.p.stdin.close()
        if send_sigterm:
            time.sleep(0.5)
            s.p.send_signal(signal.SIGTERM)
        self._wait_for_exit(s.p, "the stand-in", "closing its stdin")
        left = procs(self.e.marker)
        # Pi would SIGKILL the stand-in at 2.5 s; the cleanup of the separate group must fit before that: checked on the tidy-up's own timers
        # and signals, not on how long this run took (see _check_tidy_up_fits_pis_deadline)
        self.assertEqual(left, [], "SIGTERM-ignoring server survived the stand-in's exit: %r" % left)
        self._check_tidy_up_fits_pis_deadline()

    def test_sigterm_ignoring_server_is_gone_within_pis_deadline_after_stdin_close(self):
        self._pi_style_exit(send_sigterm=False)

    def test_sigterm_ignoring_server_is_gone_within_pis_deadline_with_pis_sigterm(self):
        self._pi_style_exit(send_sigterm=True)

    def _held_in_grace(self):
        """The session environment for a test that signals the stand-in during a first stop: production grace, and the first stop stays
        in its grace period (test hook, right after its SIGTERM) until the process is gone. The second stop is then the only thing that can
        end the tidy-up, whatever the order or speed of the test thread (a first stop that ends by its own grace timer, 1 s after the
        SIGTERM, would leave a late test signalling a stand-in whose second stop never runs)."""
        return {"PI_MCP_LAZY_GRACE": None, "PI_MCP_LAZY_TEST_HOLD_AFTER_TERM": str(self.e.fdir / "term.hold")}

    def _signal_during_cleanup(self, s, started):
        """Wait until the first stop has sent the real server its SIGTERM and is held in its grace period (cleanup under way), then do
        what Pi does on exit: SIGTERM the stand-in. The server ignores SIGTERM, so only the stand-in's own SIGKILL can stop it. The
        first stop never goes on by itself (see _held_in_grace), so this signal is always the second stop, in every ordering."""
        term_seen = self.e.fdir / "term.seen"
        self.assertTrue(wait_until(lambda: (self.e.fdir / "term.hold").exists(), timeout=EXIT_HANG_GUARD), "the first stop never sent SIGTERM")
        # not empty, not merely there: the server's handler creates the file and then writes the note in a second step, and a stand-in
        # signalled between the two kills the server (SIGKILL) with the note unwritten, so _sigterms_sent would count none
        self.assertTrue(wait_until(lambda: term_seen.exists() and term_seen.stat().st_size > 0, timeout=EXIT_HANG_GUARD), "cleanup never started")
        s.p.send_signal(signal.SIGTERM)
        self._wait_for_exit(s.p, "the stand-in")
        left = procs(self.e.marker)
        self.assertEqual(left, [], "SIGTERM-ignoring server survived a stand-in exit during %s: %r" % (started, left))
        # "Does not wait for the cleanup already under way": the second stop goes straight to SIGKILL and waits at most KILL_WAIT for it, so
        # the server was sent SIGTERM only the once, by the first stop (a second stop that began a new grace would send it again). Checked on
        # the signals and the timer, not on how long this run took.
        self.assertLessEqual(standin_module().KILL_WAIT, 1.0, "the second stop may wait up to %.1fs for its SIGKILL" % standin_module().KILL_WAIT)
        self.assertEqual(self._sigterms_sent(), 1, "the server was sent SIGTERM again: the second stop waited out a new grace")

    def test_exit_during_failed_start_cleanup_still_kills_a_sigterm_ignoring_server(self):
        # the server answers initialize with an error and ignores SIGTERM: the start fails and the cleanup of the failed child is in its
        # grace period when Pi's SIGTERM arrives. The failure is the server's own answer, not a timer: a timer from the spawn could expire
        # before a slow server had installed its SIGTERM handler, and the SIGTERM would then just kill it (no note, no test).
        # --hold-on-eof: see test_second_stop_still_reaches_a_helper_reparented_by_the_first
        write_copy(self.e.state, "fake", self.e.key("--ignore-term", "--hold-on-eof", "--fail-initialize"))
        # the start timeout (20 s in the harness by default) is raised past the guard so that the guard is the only clock left
        s = Session(self.e, "fake", 600, "--ignore-term", "--hold-on-eof", "--fail-initialize",
                    extra_env=dict(self._held_in_grace(), PI_MCP_LAZY_START_TIMEOUT=str(EXIT_HANG_GUARD * 2)))
        self.addCleanup(s.close)
        s.initialize()
        s.n += 1
        s.send({"jsonrpc": "2.0", "id": s.n, "method": "tools/call", "params": {"name": "echo", "arguments": {}}})
        self._signal_during_cleanup(s, "failed-start cleanup")

    def test_start_that_gets_no_answer_fails_after_the_start_timeout_and_is_cleaned_up(self):
        # the failure by timer (the failed-start test above fails by the server's answer): the server never answers initialize. Nothing
        # here depends on how far the server got when the timer expires: the error is the same, and the stop ends it either way.
        write_copy(self.e.state, "fake", self.e.key("--start-delay", "60"))
        s = Session(self.e, "fake", 600, "--start-delay", "60", extra_env={"PI_MCP_LAZY_START_TIMEOUT": "2"})
        self.addCleanup(s.close)
        s.initialize()
        r = s.call("echo", {"text": "x"}, timeout=EXIT_HANG_GUARD)
        self.assertIn("no answer within 2s", r["error"]["message"])
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD), procs(self.e.marker))

    def test_exit_during_idle_stop_still_kills_a_sigterm_ignoring_server(self):
        # --hold-on-eof: see test_second_stop_still_reaches_a_helper_reparented_by_the_first
        write_copy(self.e.state, "fake", self.e.key("--grandchild", "--ignore-term", "--hold-on-eof"))
        s = Session(self.e, "fake", 1, "--grandchild", "--ignore-term", "--hold-on-eof", extra_env=self._held_in_grace())
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        self.assertEqual(len(procs(self.e.marker)), 2)
        self._signal_during_cleanup(s, "idle stop")

    def test_exit_between_spawn_and_registration_still_kills_the_server(self):
        # test hook: the stand-in is held right after spawning the server, before anything could have registered it (it says so with HOLD.held),
        # until a signal asks it to exit; Pi's SIGTERM arrives in that window, however long the test took to get there. The server
        # ignores SIGTERM and has its own process group.
        write_copy(self.e.state, "fake", self.e.key("--ignore-term", "--start-delay", "60"))
        hold = self.e.tmp / "spawned"
        s = Session(self.e, "fake", 600, "--ignore-term", "--start-delay", "60",
                    extra_env={"PI_MCP_LAZY_GRACE": None, "PI_MCP_LAZY_TEST_HOLD_AFTER_SPAWN": str(hold)})
        self.addCleanup(s.close)
        s.initialize()
        s.n += 1
        s.send({"jsonrpc": "2.0", "id": s.n, "method": "tools/call", "params": {"name": "echo", "arguments": {}}})
        self.assertTrue(wait_until(lambda: os.path.exists(str(hold) + ".held"), timeout=EXIT_HANG_GUARD), "server was not spawned")
        s.p.send_signal(signal.SIGTERM)
        self._wait_for_exit(s.p, "the stand-in")
        left = procs(self.e.marker)
        self.assertEqual(left, [], "server spawned just before the signal survived: %r" % left)
        self._check_tidy_up_fits_pis_deadline()

    def test_second_stop_still_reaches_a_helper_reparented_by_the_first(self):
        # the server exits on SIGTERM; its helper (own session) ignores it and is re-parented. Pi's SIGTERM arrives while the
        # first stop is in its grace period: the second stop must still find that helper.
        # --hold-on-eof: the server does not end when the stop closes its stdin, so the stop's SIGTERM (what the test waits for, as term.seen)
        # always reaches it; without it a server that ends on EOF can be gone before the SIGTERM is sent and the marker never appears.
        # The server has its SIGTERM handler and wake-up pipe in place before it answers the first call, and the stop only follows that answer.
        write_copy(self.e.state, "fake", self.e.key("--escaped-helper", "--hold-on-eof"))
        s = Session(self.e, "fake", 1, "--escaped-helper", "--hold-on-eof", extra_env=self._held_in_grace())
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        self.assertTrue(wait_until(lambda: (self.e.fdir / "helper.pid").exists(), timeout=EXIT_HANG_GUARD))
        self._signal_during_cleanup(s, "idle stop with an escaped helper")

    def test_interrupted_refresh_does_not_leave_the_server_running(self):
        cmd = [sys.executable, STANDIN, "--refresh", "fake", "--"] + self.e.fake_cmd("--ignore-term", "--start-delay", "60")
        p = subprocess.Popen(cmd, env=self.e.env(PI_MCP_LAZY_GRACE=None), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        self.assertTrue(wait_until(lambda: len(procs(self.e.marker)) >= 1, timeout=EXIT_HANG_GUARD), "refresh did not start the server")
        time.sleep(0.5)
        p.send_signal(signal.SIGTERM)
        self._wait_for_exit(p, "the interrupted refresh")
        left = procs(self.e.marker)
        self.assertEqual(left, [], "refresh interrupted by SIGTERM left the server running: %r" % left)
        self._check_tidy_up_fits_pis_deadline()

    def test_pis_group_sigkill_takes_the_server_and_its_same_group_helper_with_it(self):
        # Pi kills the stand-in's whole process group. The stand-in cannot tidy up (SIGKILL), the server and its helper ignore
        # SIGTERM; because they share the stand-in's group they die with it. (With the server in a separate session of its own,
        # this is exactly what survived.)
        write_copy(self.e.state, "fake", self.e.key("--grandchild", "--ignore-term"))
        s = Session(self.e, "fake", 600, "--grandchild", "--ignore-term", extra_env={"PI_MCP_LAZY_GRACE": None})
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        self.assertEqual(len(procs(self.e.marker)), 2)
        os.killpg(s.p.pid, signal.SIGKILL)
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD),
                        "server or helper outlived a group SIGKILL of the stand-in: %r" % procs(self.e.marker))

    def test_pis_exit_sequence_on_the_group_leaves_nothing(self):
        # Pi 1.2.0: close stdin, SIGTERM the group at +0.5 s, SIGKILL the group at +2.5 s; production default grace
        write_copy(self.e.state, "fake", self.e.key("--grandchild", "--ignore-term"))
        s = Session(self.e, "fake", 600, "--grandchild", "--ignore-term", extra_env={"PI_MCP_LAZY_GRACE": None})
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        t0 = time.time()
        s.p.stdin.close()
        for sig, at in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 2.5)):
            time.sleep(max(0, at - (time.time() - t0)))
            try:
                os.killpg(s.p.pid, sig)
            except (ProcessLookupError, PermissionError):  # the group is already gone (macOS says EPERM for that)
                pass
        self._wait_for_exit(s.p, "the stand-in", "the group SIGKILL")
        self.assertTrue(wait_until(lambda: procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD), procs(self.e.marker))

    def test_idle_stop_stops_a_helper_detached_into_its_own_session(self):
        # the shape of Playwright's Chromium: started by the server in a session of its own, ignores SIGTERM
        write_copy(self.e.state, "fake", self.e.key("--escaped-helper"))
        clock = IdleClock(self.e)  # idle period 2 s on the test clock
        s = Session(self.e, "fake", 2, "--escaped-helper", extra_env={"PI_MCP_LAZY_GRACE": None, **clock.env()})
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        self.assertTrue(wait_until(lambda: (self.e.fdir / "helper.pid").exists(), timeout=EXIT_HANG_GUARD))
        helper = int((self.e.fdir / "helper.pid").read_text())
        self.assertTrue(pid_alive(helper))
        clock.advance(2)
        self.assertTrue(wait_until(lambda: not pid_alive(helper) and procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD),
                        "detached helper survived the idle stop: %r" % procs(self.e.marker))
        self.assertEqual(text_of(s.call("echo", {"text": "again"})), "echo:again")

    def test_idle_stop_reaches_a_process_a_helper_forks_after_the_first_walk(self):
        # The helper (own session, dies on SIGTERM) forks a SIGTERM-ignoring child AFTER stop()'s first walk. The walk made again just
        # before the signals finds that child while its parent lives; the single early walk of the previous code did not. The
        # stand-in is held right after its first walk (test hook) until the fork has happened, so no clock decides the order.
        hold = self.e.fdir / "hold"
        write_copy(self.e.state, "fake", self.e.key("--late-fork"))
        clock = IdleClock(self.e)  # idle period 2 s on the test clock
        s = Session(self.e, "fake", 2, "--late-fork", extra_env={"PI_MCP_LAZY_GRACE": None, "PI_MCP_LAZY_TEST_HOLD_AFTER_WALK": str(hold), **clock.env()})
        self.addCleanup(s.close)
        s.initialize()
        self.assertEqual(text_of(s.call("echo", {"text": "x"})), "echo:x")
        self.assertTrue(wait_until(lambda: (self.e.fdir / "helper.pid").exists(), timeout=EXIT_HANG_GUARD))
        clock.advance(2)
        self.assertTrue(wait_until(lambda: os.path.exists(str(hold) + ".held"), timeout=EXIT_HANG_GUARD), "the idle stop never made its first walk")
        (self.e.fdir / "fork.now").write_text("1")
        self.assertTrue(wait_until(lambda: (self.e.fdir / "late.pid").exists(), timeout=EXIT_HANG_GUARD), "the helper did not fork")
        open(str(hold) + ".release", "w").write("1")
        late = int((self.e.fdir / "late.pid").read_text())
        self.assertTrue(wait_until(lambda: not pid_alive(late) and procs(self.e.marker) == [], timeout=EXIT_HANG_GUARD),
                        "process forked after the first walk survived the stop: %r" % procs(self.e.marker))

    def test_stdin_close_leaves_nothing(self):
        self._exit_leaves_nothing(lambda s: s.p.stdin.close())

    def test_sigterm_leaves_nothing(self):
        self._exit_leaves_nothing(lambda s: s.p.send_signal(signal.SIGTERM))

    def test_sighup_leaves_nothing(self):
        self._exit_leaves_nothing(lambda s: s.p.send_signal(signal.SIGHUP))

    def test_sigkill_observation(self):
        """Stated limit: SIGKILL gives the stand-in no chance to clean up. Record what happens."""
        s = self.sess(600)
        s.call("echo", {"text": "x"})
        s.p.kill()
        self._wait_for_exit(s.p, "the stand-in", "SIGKILL")
        time.sleep(1.5)
        left = procs(self.e.marker)
        print("\nSIGKILL observation: %d marker process(es) remain after the stand-in is killed: %s"
              % (len(left), [l.split(None, 1)[0] for l in left]))
        for l in left:
            try:
                os.kill(int(l.split()[0]), signal.SIGKILL)
            except Exception:
                pass

    def test_unexpected_server_exit_errors_inflight_and_restarts(self):
        s = self.sess(600)
        s.call("echo", {"text": "x"})
        pid = self.e.server_pid()
        s.n += 1
        rid = s.n
        s.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "slow", "arguments": {"seconds": 30}}})
        self.assertTrue(wait_until((self.e.fdir / "slow.started").exists, timeout=EXIT_HANG_GUARD), "the server never began the call")  # killed under the call, not before it
        os.kill(pid, signal.SIGKILL)
        r = None
        end = time.time() + EXIT_HANG_GUARD
        while time.time() < end and r is None:
            try:
                m = s.q.get(timeout=0.5)
                if m.get("id") == rid:
                    r = m
            except Exception:
                pass
        self.assertIsNotNone(r)
        self.assertIn("exited unexpectedly", r["error"]["message"])
        self.assertEqual(text_of(s.call("echo", {"text": "after"})), "echo:after")
        # Stated limit: the crashed server's own grandchild was re-parented before the stand-in could walk the tree and stays
        # until Pi's exit kills the group, exactly as under a direct launch; _reap_strays tidies it for the test.


if __name__ == "__main__":
    unittest.main()
