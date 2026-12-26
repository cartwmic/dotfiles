"""The op shim must not start itself without end (cartwmic/dotfiles#1158).

    python3 tests/pi-op-shim/test_op_shim_reentry.py -v

Three promises, each with a stand-in, never a real op:

(a) Re-entry guard. The stand-in for the real op starts `op` from PATH again, as a version-manager shim does when it falls
    through to the next `op`. Every start appends a line to one shared counter file, and a start past MAX_STARTS exits at once, so
    a shim without the guard cannot run away here: the test goes red on a count above 1, not on a fork bomb. With the guard the
    first start is the only one: the second shim sees the marker and refuses with exit 70.
(b) A cut-off Connect attempt kills what it started. The stand-in starts a grandchild that outlives it; after the limit the
    grandchild must be gone. OP_CONNECT_TIMEOUT_SECONDS shortens the limit to one second.
(c) A mise shim is resolved to the installed binary under the caller's own HOME, before the shim changes HOME.

NEVER copy the unfixed shim against a stand-in that has no start cap.
"""
import os
import shutil
import signal
import subprocess
import threading
import time
import unittest
from pathlib import Path

from connect_support import FAKE_CONNECT, FAKE_OP, FAKE_SA, SA_SHIM, SHIM, ShimCase

MAX_STARTS = 5  # a stand-in refuses to go on past this many starts, in total
REENTRY_EXIT = 70
DEPTH_LIMIT = 3  # REENTRY_LIMIT in both shims: the third nested shim refuses, so the stand-in starts 3 times and no more

# The stand-in real op for (a). $REENTRY_COUNT is the shared counter; $FAKE_NEXT_OP_PATH is the PATH the next start gets.
REENTRY_OP = r"""#!/bin/sh
[ -n "$REENTRY_COUNT" ] || exit 98
echo start >> "$REENTRY_COUNT"
if [ "$(wc -l < "$REENTRY_COUNT")" -gt %(max)d ]; then
  echo "stand-in op: more than %(max)d starts, refusing to go on" >&2
  exit 99
fi
op "$@"
""" % {"max": MAX_STARTS}


def starts(path):
    return len(path.read_text().splitlines()) if path.exists() else 0


class ReentryBase:
    """Mixed into a ShimCase subclass; shim_source names the variant."""

    def setUp(self):
        super().setUp()
        (self.real_dir / "op").write_text(REENTRY_OP)
        self.count = self.tmp / "starts.txt"
        self.guard_log = self.tmp / "guard.jsonl"
        # The zsh name, as dot_zshenv puts it first on every zsh's PATH (the no-token path that execs the real op runs here).
        self.zsh_dir = self.home / ".local/share/op-shim"
        self.zsh_dir.mkdir(parents=True)
        (self.zsh_dir / "op").symlink_to(self.shim)

    def extra_env(self):
        return {}

    def env(self, extra=None):
        return {"REENTRY_COUNT": str(self.count), "AGENT_HARNESS_GUARD_LOG": str(self.guard_log), **self.extra_env(), **(extra or {})}

    def assert_refused_once(self, result):
        """The re-entry stand-in was refused at depth DEPTH_LIMIT: started DEPTH_LIMIT times, never up to its own cap."""
        self.assertNotIn("refusing to go on", result.stderr, "the stand-in hit its own cap: " + result.stderr)
        self.assertEqual(starts(self.count), DEPTH_LIMIT, "the real op was started again and again: %s" % result.stderr)
        self.assertEqual(result.returncode, REENTRY_EXIT, result.stderr)
        lines = [l for l in result.stderr.splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("resolved back to the op shim", lines[0])
        self.assertIn("depth %d of %d" % (DEPTH_LIMIT, DEPTH_LIMIT), lines[0])
        logged = self.guard_log.read_text().splitlines()
        self.assertEqual(len(logged), 1, logged)
        self.assertIn('"rule": "op-shim"', logged[0])
        self.assertIn('"reason": "re-entry depth %d"' % DEPTH_LIMIT, logged[0])
        self.assertFalse(self.fallback_log.exists(), "a refusal is not a Connect fallback")
        self.assert_no_secret_in_output(result)

    def test_reentry_service_account_path(self):
        self.write_service_token()
        self.assert_refused_once(self.run_shim(["whoami"], env=self.env()))

    def test_reentry_no_token_path_that_execs_the_real_op(self):
        # No service-account token and the zsh name outside an agent shell: the shim execs the real op unchanged.
        env = {**self.shim_env(self.env()), "PATH": f"{self.zsh_dir}:{self.real_dir}:/usr/bin:/bin"}
        for marker in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CODEX_SANDBOX"):
            env.pop(marker, None)
        result = subprocess.run(["op", "whoami"], env=env, capture_output=True, text=True, timeout=60)
        self.assert_refused_once(result)

    def test_a_call_that_does_not_re_enter_still_works_and_sets_no_marker_for_the_shim_itself(self):
        # The marker is set for the real op only: the shim's own start is clean, so a plain stand-in is run once.
        plain = self.real_dir / "op"
        plain.write_text("#!/bin/sh\necho start >> \"$REENTRY_COUNT\"\nprintf '%s' \"${OP_SHIM_ACTIVE-unset}\"\n")
        self.write_service_token()
        result = self.run_shim(["whoami"], env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(starts(self.count), 1)
        self.assertEqual(result.stdout, "1", "the real op must be started with the marker set")


    # A: the marker is a depth count.

    def plain_op_printing_the_count(self):
        self.write_service_token()
        (self.real_dir / "op").write_text("#!/bin/sh\n[ -n \"$REENTRY_COUNT\" ] || exit 98\necho start >> \"$REENTRY_COUNT\"\nprintf '%s' \"${OP_SHIM_ACTIVE-unset}\"\n")

    def test_depth_the_count_a_shim_starts_the_real_op_with_is_one_more_than_it_came_in_with(self):
        self.plain_op_printing_the_count()
        for incoming, expected in (("1", "2"), ("2", "3")):
            with self.subTest(incoming=incoming):
                result = self.run_shim(["whoami"], env=self.env({"OP_SHIM_ACTIVE": incoming}))
                self.assertEqual((result.returncode, result.stdout), (0, expected), result.stderr)

    def test_depth_a_count_that_is_not_a_number_is_zero(self):
        self.plain_op_printing_the_count()
        for garbage in ("", "abc", "1.5", "-1", "2x", "007", " 2"):
            with self.subTest(garbage=garbage):
                result = self.run_shim(["whoami"], env=self.env({"OP_SHIM_ACTIVE": garbage}))
                self.assertEqual((result.returncode, result.stdout), (0, "1"), result.stderr)

    def test_depth_a_huge_count_is_refused_not_overflowed(self):
        self.plain_op_printing_the_count()
        result = self.run_shim(["whoami"], env=self.env({"OP_SHIM_ACTIVE": "99999999999999999999"}))
        self.assertEqual(result.returncode, REENTRY_EXIT, result.stderr)
        self.assertEqual(starts(self.count), 0)

    def test_depth_a_command_under_op_run_that_calls_op_once_works(self):
        # A Terraform provider in CLI mode, a script: a working call, not a loop.
        self.write_service_token()
        (self.real_dir / "op").write_text(
            "#!/bin/sh\n[ -n \"$REENTRY_COUNT\" ] || exit 98\necho start >> \"$REENTRY_COUNT\"\n"
            "if [ \"$1\" = run ]; then shift; [ \"$1\" = -- ] && shift; exec \"$@\"; fi\nprintf 'the-value'\n")
        result = self.run_shim(["run", "--", "sh", "-c", "op read op://v/i/f"], env=self.env())
        self.assertEqual((result.returncode, result.stdout), (0, "the-value"), result.stderr)
        self.assertEqual(starts(self.count), 2, "op run, then the one op the command called")
        self.assertFalse(self.guard_log.exists(), "no refusal for a working call")

    # B: a source copy run by a template picks the real op, not the deployed shim first on PATH.

    def test_a_source_copy_skips_the_deployed_copy_first_on_path_and_runs_the_real_op_once(self):
        self.write_service_token()
        (self.real_dir / "op").write_text(FAKE_OP)
        source = self.tmp / "source/op-shim-copy"
        source.parent.mkdir()
        source.write_text(self.shim_source.read_text())
        source.chmod(0o755)
        result = subprocess.run(["sh", str(source), "read", "op://v/i/f"], env=self.shim_env({"FAKE_OP_LOG": str(self.log)}),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (0, "from-service-account"), result.stderr)
        self.assertEqual(len(self.calls()), 1, "the deployed shim was run as the real op")

    # D: the guard-log line goes to the passwd home, not under the HOME the nested shim runs with.

    def test_the_default_guard_log_is_under_the_passwd_home_not_the_changed_home(self):
        passwd_home = self.tmp / "passwd-home"
        passwd_home.mkdir()
        fakebin = self.tmp / "fakebin"
        fakebin.mkdir()
        (fakebin / "perl").write_text("#!/bin/sh\nprintf '%s' \"$FAKE_PASSWD_HOME\"\n")  # the shim's passwd-home lookup
        (fakebin / "perl").chmod(0o755)
        changed = self.tmp / "changed-home"
        changed.mkdir()
        env = self.shim_env({"OP_SHIM_ACTIVE": str(DEPTH_LIMIT), "HOME": str(changed), "FAKE_PASSWD_HOME": str(passwd_home),
                             "PATH": f"{fakebin}:{self.bin}:{self.real_dir}:/usr/bin:/bin"})
        env.pop("AGENT_HARNESS_GUARD_LOG", None)
        env.pop("XDG_STATE_HOME", None)
        result = subprocess.run(["op", "whoami"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, REENTRY_EXIT, result.stderr)
        logged = (passwd_home / ".local/state/agent-harness/guard.jsonl").read_text().splitlines()
        self.assertEqual(len(logged), 1, logged)
        self.assertFalse((changed / ".local/state/agent-harness/guard.jsonl").exists())

    # J: a caller's environment cannot put text into the JSON line.

    def test_a_refusal_label_in_the_callers_environment_cannot_change_the_guard_log_line(self):
        import json
        result = self.run_shim(["whoami"], env=self.env({"refusal_label": 'x", "evil": "1'}))  # Pi name, no token: refused 69
        self.assertEqual(result.returncode, 69, result.stderr)
        line = json.loads(self.guard_log.read_text().splitlines()[0])
        self.assertEqual(line["reason"], "pi name")
        self.assertNotIn("evil", line)


class ReentryConnect(ReentryBase, ShimCase):
    shim_source = SHIM

    def connect_env(self, extra=None):
        return self.env({"OP_CONNECT_TOKEN": FAKE_CONNECT, "OP_CONNECT_HOST": "https://connect.example.test", **(extra or {})})

    def no_clock(self):
        """The depth guard is under test here, not the Connect limit: the runner's clock is never started (TIMER_HOOK with no gate, see below). Three nested shim starts
        are slow on a loaded host, and a 4 s limit that came first would end the chain before the guard refused it and send it on to the service account."""
        self.watch_the_timer(hold=True)

    def test_reentry_connect_path_with_a_service_account_does_not_retry(self):
        self.no_clock()
        self.write_service_token()
        self.assert_refused_once(self.run_shim(["read", "op://v/i/f"], env=self.connect_env()))

    def test_reentry_connect_path_without_a_service_account(self):
        self.no_clock()
        self.assert_refused_once(self.run_shim(["read", "op://v/i/f"], env=self.connect_env()))

    def test_reentry_op_run(self):
        self.no_clock()
        self.write_service_token()
        self.assert_refused_once(self.run_shim(["run", "--", "cmd"], env=self.connect_env()))

    def test_depth_a_command_under_op_run_that_calls_op_once_works_on_the_connect_path(self):
        self.no_clock()
        (self.real_dir / "op").write_text(
            "#!/bin/sh\n[ -n \"$REENTRY_COUNT\" ] || exit 98\necho start >> \"$REENTRY_COUNT\"\n"
            "if [ \"$1\" = run ]; then shift; [ \"$1\" = -- ] && shift; exec \"$@\"; fi\nprintf 'the-value'\n")
        result = self.run_shim(["run", "--", "sh", "-c", "op read op://v/i/f"], env=self.connect_env())
        self.assertEqual((result.returncode, result.stdout), (0, "the-value"), result.stderr)
        self.assertEqual(starts(self.count), 2)

    # (b) a cut-off Connect attempt kills everything it started.

    def hung_op_with_grandchild(self):
        self.pids = self.tmp / "grandchild.pid"
        (self.real_dir / "op").write_text(
            "#!/bin/sh\n"
            "if [ -n \"${OP_CONNECT_TOKEN-}\" ]; then\n"
            # real-clock: Keep a live descendant beyond the cutoff so a missed group kill is visible.
            "  sleep 300 >/dev/null 2>&1 </dev/null &\n"
            "  echo $! > \"$GRANDCHILD_PID\"\n"
            "  [ -z \"${TEST_TIMER_GATE-}\" ] || echo ready > \"$TEST_TIMER_GATE\"\n"   # the attempt is running: its clock may start
            "  wait\n"
            "fi\n"
            "printf from-service-account\n")

    # What the PATH `perl` stand-in puts in front of the shim's runner: it replaces `alarm`, the one call that starts the runner's clock, which comes after the runner has
    # put its signal handlers in place. TEST_TIMER_GATE names a pipe: the outermost runner's alarm waits there until a stand-in writes to it, so the cut-off can only come
    # after the attempt has done what the test needs it to have done. A nested runner's own limit is not the one under test and is never started. With no gate the alarm is
    # not started at all. TEST_TIMER_ARMED names a pipe the runner writes to when it reaches the alarm: its handlers are in place by then.
    TIMER_HOOK = r"""BEGIN { *CORE::GLOBAL::alarm = sub (;$) {
    my $n = shift;
    return CORE::alarm($n) unless $n;
    return 0 if ($ENV{OP_SHIM_ACTIVE} // 0) > 1;
    if ($ENV{TEST_FIRE_ALARM}) { kill "ALRM", $$; return 0; }
    if (my $armed = $ENV{TEST_TIMER_ARMED}) { open(my $a, ">", $armed) or die "armed: $!"; print $a "armed\n"; close $a; }
    my $gate = $ENV{TEST_TIMER_GATE} or return 0;
    open(my $g, "<", $gate) or die "gate: $!"; <$g>; close $g;
    if (my $log = $ENV{TEST_TIMER_LOG}) { open(my $l, ">>", $log) or die "log: $!"; print $l "gate opened\n"; close $l; }
    return CORE::alarm($n);
} }"""

    def watch_the_timer(self, hold=False):
        """A stand-in perl after the shim's own folder on PATH. It logs the limit the shim hands its runner (`perl -e SCRIPT -- LIMIT ...`) and runs the
        real perl. Returns a function that gives the limits logged so far. The limit is the shim's timer budget: checking it needs no clock.
        With hold, the runner also gets TIMER_HOOK, so its clock starts when the test says (timer_gate, timer_armed)."""
        log = self.tmp / "limits"
        real = shutil.which("perl", path="/usr/bin:/bin")
        start = "exec %s -e '%s' -e \"$script\" -- \"$@\"" % (real, self.TIMER_HOOK) if hold else "exec %s -e \"$script\" -- \"$@\"" % real
        (self.real_dir / "perl").write_text(
            '#!/bin/sh\n'
            'if [ "$3" = -- ]; then\n'   # the runner: perl -e SCRIPT -- LIMIT OP ARGS...
            '  script=$2; echo "$4" >> "%s"; shift 3\n'
            '  %s\n'
            'fi\n'
            'exec %s "$@"\n' % (log, start, real))
        (self.real_dir / "perl").chmod(0o755)
        return lambda: log.read_text().split() if log.exists() else []

    def timer_gate(self):
        """The pipe a stand-in writes to when the attempt is ready to be cut off; returns the env that makes the runner's alarm wait for it. If nothing ever writes, the
        runner waits for ever and the test fails on its own limit, never passes: tearDown lets any waiting runner go."""
        gate = self.tmp / "timer-gate"
        os.mkfifo(gate)
        self.gate = gate
        self.gate_log = self.tmp / "timer-gate.log"
        return {"TEST_TIMER_GATE": str(gate), "TEST_TIMER_LOG": str(self.gate_log)}

    def assert_the_clock_waited_for_the_gate(self):
        """The runner's clock started only after the gate was written to. A hook that no longer takes effect (a change in the runner's text) would leave the clock running
        from the start, and a fast host would still pass: this is what says so."""
        self.assertEqual(self.gate_log.read_text().splitlines() if self.gate_log.exists() else [], ["gate opened"], "the runner's clock did not wait for the gate")

    def timer_armed(self):
        """Returns (env, wait): the runner writes to a pipe when it reaches its alarm, which is after its signal handlers are in place; wait() returns when it has."""
        armed = self.tmp / "timer-armed"
        os.mkfifo(armed)
        self.armed = armed
        reached = threading.Event()

        def read():
            with open(armed) as pipe:
                pipe.read()
            reached.set()
        threading.Thread(target=read, daemon=True).start()

        def wait():
            self.assertTrue(reached.wait(60), "the runner never reached its alarm")
        return {"TEST_TIMER_ARMED": str(armed)}, wait

    def gone(self, pid):
        # ps, not /proc: macOS has no /proc. No state means no such process; a zombie is dead, its parent has not reaped it yet.
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return state == "" or state.startswith("Z")

    def tearDown(self):
        self.kill_grandchild()  # before the scratch folder (and the pid file in it) goes
        self.release_pipes()
        super().tearDown()

    def release_pipes(self):
        """A runner still waiting on a timer pipe (a test that failed before its stand-in wrote) is let go: opening the other end for a moment is all it needs."""
        for name in ("gate", "armed"):
            pipe = getattr(self, name, None)
            if pipe is not None:
                try:
                    os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
                except OSError:
                    pass  # nobody is waiting on it

    def kill_grandchild(self):
        if getattr(self, "pids", None) and self.pids.exists():
            try:
                os.kill(int(self.pids.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass

    def assert_grandchild_gone(self, pid, message):
        deadline = time.monotonic() + 60
        # safety-deadline: Fail before the descendant could exit by itself.
        while not self.gone(pid):
            if time.monotonic() >= deadline:
                self.fail(message)
            time.sleep(0.05)

    def test_a_cut_off_connect_attempt_leaves_no_descendant_and_still_exits_124(self):
        self.hung_op_with_grandchild()
        limits = self.watch_the_timer(hold=True)  # the clock starts once the stand-in has started its grandchild: whatever the host's load, the cut-off finds one to end
        result = self.run_shim(["read", "op://v/i/f"], env=self.connect_env({"GRANDCHILD_PID": str(self.tmp / "grandchild.pid"), **self.timer_gate(),
                                                                              "OP_CONNECT_TIMEOUT_SECONDS": "1"}))
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assert_the_clock_waited_for_the_gate()
        self.assertEqual(limits(), ["1"], "OP_CONNECT_TIMEOUT_SECONDS should shorten the limit the shim's runner is started with")
        grandchild = int((self.tmp / "grandchild.pid").read_text())
        self.assert_grandchild_gone(grandchild, "the grandchild of the cut-off attempt is still running")
        self.assertIn("timed out after 1 s", result.stderr)

    def test_a_hangup_to_the_shims_process_group_during_the_connect_attempt_still_ends_op(self):
        # op runs in its own process group so the limit can kill it whole, so a terminal's signal (one sent to the shim's group) no
        # longer reaches op directly: the runner must pass it on. The limit is long so the alarm cannot be what ends op.
        self.hung_op_with_grandchild()
        self.watch_the_timer(hold=True)  # no clock at all: nothing but the signal can end op while the grandchild is running, so a load that delays the signal cannot let the limit win
        armed_env, runner_armed = self.timer_armed()
        proc = subprocess.Popen(["op", "read", "op://v/i/f"], start_new_session=True,
                                env=self.shim_env(self.connect_env({"GRANDCHILD_PID": str(self.tmp / "grandchild.pid"), **armed_env,
                                                                     "OP_CONNECT_TIMEOUT_SECONDS": "30"})),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        runner_armed()  # the runner has put its signal handlers in place
        deadline = time.monotonic() + 60
        started = lambda: (self.tmp / "grandchild.pid").exists() and (self.tmp / "grandchild.pid").read_text().endswith("\n")   # the file is there before the id is in it
        # safety-deadline: Send the signal only once the grandchild is running.
        while not started():
            if time.monotonic() >= deadline:
                self.fail("the stand-in never started")
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGHUP)  # what closing a terminal sends; INT and TERM take the same path in the runner
        _, err = proc.communicate(timeout=60)
        # A shim that waited for the limit would report the cut-off and answer from the service account (exit 0); one that ends on the signal does neither.
        self.assertNotIn("timed out", err, "the shim waited for the limit instead of ending")
        self.assertNotEqual(proc.returncode, 0)
        grandchild = int((self.tmp / "grandchild.pid").read_text())
        self.assert_grandchild_gone(grandchild, "op's group was left running after the shim was hung up")


    # E: the override may only shorten the limit.

    def test_the_timeout_override_cannot_switch_the_limit_off(self):
        limits = self.watch_the_timer(hold=True)
        for value in ("99999", "4294967296", "5"):
            with self.subTest(value=value):
                result = self.run_shim(["read", "op://v/i/f"], env=self.connect_env({"OP_CONNECT_TIMEOUT_SECONDS": value, "TEST_FIRE_ALARM": "1"}))
                self.assertEqual(result.returncode, 124, result.stderr)
                self.assertIn("timed out after 4 s", result.stderr)
                self.assertEqual(limits()[-1:], ["4"], "the shim's runner is started with the 4 s limit, whatever the override says")

    # G: a nested runner stays in the outer attempt's process group, so the outer cut-off ends it too.

    def test_a_nested_attempt_dies_with_the_outer_cut_off(self):
        # The outer clock starts only once the nested attempt's stand-in has started its grandchild (it writes to the gate then), so the cut-off cannot come before there is
        # a nested attempt to end, and the nested runner's own limit cannot come first. The grandchild outlives the poll below by far, so only the cut-off can end it.
        self.watch_the_timer(hold=True)
        env = self.timer_gate()
        (self.real_dir / "op").write_text(
            "#!/bin/sh\n"
            "if [ \"${OP_SHIM_ACTIVE-}\" = 1 ]; then OP_CONNECT_TIMEOUT_SECONDS=4 op read nested; exit $?; fi\n"
            # real-clock: Keep a live nested descendant beyond both alarms to expose a missed group kill.
            "sleep 300 >/dev/null 2>&1 </dev/null &\n"
            "echo $! > \"$GRANDCHILD_PID\"\n"
            "echo ready > \"$TEST_TIMER_GATE\"\n"
            "wait\n")
        self.pids = self.tmp / "grandchild.pid"
        result = self.run_shim(["read", "op://v/i/f"], env=self.connect_env({"GRANDCHILD_PID": str(self.pids), **env, "OP_CONNECT_TIMEOUT_SECONDS": "1"}))
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assert_the_clock_waited_for_the_gate()
        grandchild = int(self.pids.read_text())
        self.assert_grandchild_gone(grandchild, "the nested attempt's process group outlived the outer cut-off")


class ReentryServiceAccount(ReentryBase, ShimCase):
    shim_source = SA_SHIM


# (c) a mise shim as the real op.

FAKE_MISE = r"""#!/bin/sh
# Stands in for mise. Called as `mise which op` it names the installed op. Called through the shims symlink named op it behaves as
# mise does when it finds no version of op under a changed HOME: it starts the next op on PATH after its own folder, which is the
# shim. Every start is counted and capped, so it cannot run away.
if [ "$(basename "$0")" = mise ]; then
  [ "$1" = which ] && [ "$2" = op ] || exit 2
  if [ -n "${FAKE_MISE_WHICH_CALLS_OP-}" ]; then  # a resolver that itself runs op; capped like the stand-ins
    echo which >> "$WHICH_COUNT"
    [ "$(wc -l < "$WHICH_COUNT")" -gt %(max)d ] && { echo "stand-in mise which: more than %(max)d starts" >&2; exit 99; }
    op whoami > /dev/null 2>&1 || true
  fi
  [ -z "${FAKE_MISE_WHICH_FAILS-}" ] || { echo "mise ERROR: no op" >&2; exit 1; }
  printf '%%s\n' "$FAKE_INSTALLED_OP"
  exit 0
fi
[ -n "$REENTRY_COUNT" ] || exit 98
echo start >> "$REENTRY_COUNT"
if [ "$(wc -l < "$REENTRY_COUNT")" -gt %(max)d ]; then echo "stand-in mise: more than %(max)d starts" >&2; exit 99; fi
if [ "$HOME" = "$FAKE_CALLER_HOME" ]; then exec "$FAKE_INSTALLED_OP" "$@"; fi
own=$(dirname "$0")
IFS=:
for dir in $PATH; do
  [ "$dir" = "$own" ] && continue
  [ -x "$dir/op" ] && exec "$dir/op" "$@"
done
exit 127
""" % {"max": MAX_STARTS}


class MiseShimAsRealOp(ShimCase):
    shim_source = SHIM  # the personal shim; the subclasses add the Connect call and the work-profile shim

    def setUp(self):
        super().setUp()
        self.shims = self.tmp / "mise-home/.local/share/mise/shims"
        self.shims.mkdir(parents=True)
        mise_bin = self.tmp / "mise-bin"
        mise_bin.mkdir()
        mise = mise_bin / "mise"
        mise.write_text(FAKE_MISE)
        mise.chmod(0o755)
        (self.shims / "op").symlink_to(mise)
        self.installed = self.real_dir / "op"  # the installed op: the fake from connect_support
        self.count = self.tmp / "starts.txt"
        self.which_count = self.tmp / "which.txt"
        self.later_dir = self.tmp / "later-bin"  # a real op after the mise shims folder on PATH
        self.later_dir.mkdir()
        (self.later_dir / "op").write_text(FAKE_OP)
        (self.later_dir / "op").chmod(0o755)
        self.write_service_token()

    def env(self, extra=None):
        return {"PATH": f"{self.bin}:{self.shims}:/usr/bin:/bin", "FAKE_INSTALLED_OP": str(self.installed),
                "FAKE_CALLER_HOME": str(self.home), "REENTRY_COUNT": str(self.count), "WHICH_COUNT": str(self.which_count),
                "AGENT_HARNESS_GUARD_LOG": str(self.tmp / "guard.jsonl"), **(extra or {})}

    def test_the_installed_binary_is_run_not_the_shim_when_the_shim_changes_home(self):
        # With a service-account token the shim runs op under its own empty HOME. mise shims find no version there.
        result = self.run_shim(["whoami"], env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-service-account")
        self.assertEqual(starts(self.count), 0, "the mise shim was run instead of the installed binary")
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["token"], "match")
        self.assertNotEqual(calls[0]["HOME"], str(self.home))

    def test_a_mise_shim_that_cannot_be_resolved_exits_127_with_the_not_installed_line(self):
        result = self.run_shim(["whoami"], env=self.env({"FAKE_MISE_WHICH_FAILS": "1"}))
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn("the 1Password CLI is not installed", result.stderr)
        self.assertEqual(starts(self.count), 0)
        self.assertEqual(self.calls(), [])


    def test_a_resolver_that_calls_op_is_bounded_by_the_depth_count(self):
        # The count is exported before mise which runs, so a which that starts op again is refused at the limit.
        result = self.run_shim(["whoami"], env=self.env({"FAKE_MISE_WHICH_CALLS_OP": "1"}))
        self.assertNotIn("more than", result.stderr, "the stand-in hit its own cap: " + result.stderr)
        self.assertEqual(len(self.which_count.read_text().splitlines()), DEPTH_LIMIT)
        self.assertEqual(starts(self.count), 0)

    def test_a_mise_shim_that_cannot_be_resolved_is_skipped_and_a_later_real_op_runs(self):
        path = f"{self.bin}:{self.shims}:{self.later_dir}:/usr/bin:/bin"
        result = self.run_shim(["whoami"], env=self.env({"FAKE_MISE_WHICH_FAILS": "1", "PATH": path}))
        self.assertEqual((result.returncode, result.stdout), (0, "from-service-account"), result.stderr)
        self.assertEqual(starts(self.count), 0)
        self.assertEqual(len(self.calls()), 1)


class MiseShimAsRealOpConnect(MiseShimAsRealOp):
    def test_a_connect_call_runs_the_installed_binary_too(self):
        result = self.run_shim(["read", "op://v/i/f"], env=self.env({"OP_CONNECT_TOKEN": FAKE_CONNECT}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from-connect")
        self.assertEqual(starts(self.count), 0)


class MiseShimAsRealOpServiceAccount(MiseShimAsRealOp):
    shim_source = SA_SHIM


if __name__ == "__main__":
    unittest.main()
