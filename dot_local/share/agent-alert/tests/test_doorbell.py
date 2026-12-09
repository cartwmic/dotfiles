"""Black-box tests of the Claude doorbell sink.

Run (from the repository root):

    PYTHONDONTWRITEBYTECODE=1 python3 dot_local/share/agent-alert/tests/test_doorbell.py

The real claude is never called. Every test puts a scripted `claude` (a small
shell script that records its arguments) on PATH, or no claude at all, and runs
the real adapters/claude-doorbell/doorbell.py from a deployed-layout copy that
chezmoi archived with adapters/ kept, in a scratch HOME. The session id used is
a scratch value, not a real one.

A held ring is delivered by a short-lived detached process of the doorbell itself, which
waits for the 30-second window to end. The tests never wait 30 seconds: they write a
doorbell state whose last ring is 28 seconds old, so the window ends about two seconds
later. Every test stops the held-ring process it caused before its scratch directory goes.
"""

import contextlib
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import inproc  # noqa: E402  (common put tests/support on sys.path)

SCRATCH_SESSION_ID = "scratch-session-0000"
SYSTEM_PATH = "/usr/bin:/bin"

EVENT_LINE = '{"version":1,"seq":7,"time":"2026-10-17T12:30:05.123Z","worker":"pane-3","kind":"finished"}\n'
UNKNOWN_KIND_LINE = (
    '{"version":1,"seq":9,"time":"2026-10-17T12:30:05.123Z","worker":"pane-4",'
    '"kind":"paused","extra":{"a":1},"future_member":[1,2]}\n'
)


class DoorbellTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.copy = common.deployed_copy(delete_adapters=False)
        cls.doorbell = cls.copy / "adapters" / "claude-doorbell" / "doorbell.py"
        cls.core = cls.copy / "core" / "agent-alert"

    def setUp(self):
        self.scratch = common.Scratch(cli=self.core)
        self.addCleanup(self.scratch.cleanup)
        self.root = self.scratch.root
        self.fake_bin = self.root / "fakebin"
        self.fake_bin.mkdir()
        self.empty_bin = self.root / "emptybin"
        self.empty_bin.mkdir()
        # The only program on this PATH is python3, so `claude` is not found but the
        # doorbell's own `#!/usr/bin/env python3` line still works.
        (self.empty_bin / "python3").symlink_to(sys.executable)
        self.record = self.root / "claude-record.txt"
        self.doorbell_config = self.root / "claude-doorbell.json"
        # Runs before the scratch directory is removed: a held-ring process must not outlive its test.
        self.addCleanup(self.stop_flusher)

    # -- helpers ---------------------------------------------------------

    def install_fake_claude(self, body):
        """A scripted claude that records its arguments, one per line, then runs body."""
        script = self.fake_bin / "claude"
        script.write_text(
            "#!/bin/sh\n"
            'for argument in "$@"; do printf \'%s\\n\' "$argument" >> "$FAKE_CLAUDE_RECORD"; done\n'
            + body
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    def write_doorbell_config(self, **values):
        self.doorbell_config.write_text(json.dumps(values))

    def recorded_arguments(self):
        if not self.record.exists():
            return None
        return self.record.read_text(encoding="utf-8").splitlines()

    def env(self, path=None, **extra):
        environment = self.scratch.env(
            PATH=path if path is not None else "%s:%s" % (self.fake_bin, SYSTEM_PATH),
            AGENT_ALERT_DOORBELL_CONFIG=str(self.doorbell_config),
            FAKE_CLAUDE_RECORD=str(self.record),
        )
        if self.frozen_now is not None:
            environment["AGENT_ALERT_DOORBELL_NOW"] = repr(self.frozen_now)
        environment.update(extra)
        return environment

    frozen_now = None

    def freeze_clock(self):
        """Hold the doorbell's clock still from here on (the product's AGENT_ALERT_DOORBELL_NOW, in every doorbell and flusher this test starts): a window that
        was opened is open until the state says it is over, however long the calls between take on a loaded machine."""
        self.frozen_now = time.time()

    def now(self):
        return self.frozen_now if self.frozen_now is not None else time.time()

    def run_doorbell(self, line=EVENT_LINE, timeout=30, real=False, **env_options):
        """Run the doorbell directly, with the event line on standard input. The first run in this test process starts the real file (its shebang, its
        exit code, its streams); every later run calls the same script in this process (tests/support/inproc.py: same arguments, input, environment and
        exit code), and costs no new interpreter. `claude` and the held-ring process (`--flush`) are still real processes. real=True starts the real file
        (a test of the process itself: what it leaves open)."""
        started = time.monotonic()
        if real:
            result = subprocess.run(
                [sys.executable, str(self.doorbell)],
                input=line,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env(**env_options),
                timeout=timeout,
                text=True,
                encoding="utf-8",
            )
        else:
            result = inproc.run(self.doorbell, input=line, env=self.env(**env_options), timeout=timeout, isolated=False)
        result.elapsed = time.monotonic() - started
        return result

    def throttle_file(self):
        self.scratch.log.parent.mkdir(parents=True, exist_ok=True)
        return self.scratch.log.parent / "claude-doorbell.last"

    # The state file is shared with the held-ring process, which rewrites it in place (truncate, then write) under an exclusive flock. Every
    # touch from a test takes the same flock, shared to read and exclusive to write: an unlocked read can land between the truncate and the
    # write and see an empty state (no flusher, nothing held), and an unlocked write can be read by the held-ring process half done.
    @contextlib.contextmanager
    def locked_state_file(self, exclusive):
        """The state file's contents (None if there is none) under the doorbell's lock; `exclusive` also yields a `put(text)` that replaces them."""
        path = self.throttle_file()
        try:
            handle = open(path, "a+" if exclusive else "r", encoding="utf-8")
        except FileNotFoundError:
            handle = None
        if handle is None:
            yield None, None
            return
        with handle:
            fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            handle.seek(0)
            raw = handle.read()

            def put(text):
                handle.seek(0)
                handle.truncate()
                handle.write(text)
            yield raw, put

    def put_state_text(self, text):
        """Replace the state file's contents (creating it) under the exclusive lock."""
        with self.locked_state_file(True) as (_, put):
            put(text)

    def raw_state(self):
        """The state file's text, read under the shared lock; None if there is no file."""
        with self.locked_state_file(False) as (raw, _):
            return raw

    def age_throttle(self, seconds=31):
        """Make the last ring look `seconds` old, instead of sleeping."""
        self.put_state_text(repr(time.time() - seconds))

    def read_state(self):
        try:
            stored = json.loads(self.raw_state() or "")
        except ValueError:
            return {}
        return stored if isinstance(stored, dict) else {}

    def state_for(self, seconds_ago, held=None, more=0, latest=None, flusher=None):
        return json.dumps({"last": self.now() - seconds_ago, "held": held or [], "more": more, "latest": latest, "flusher": flusher})

    def write_state(self, seconds_ago, held=None, more=0, latest=None, flusher=None):
        """Write the doorbell state as if the last ring were `seconds_ago` old."""
        self.put_state_text(self.state_for(seconds_ago, held, more, latest, flusher))

    def flusher_pid(self):
        flusher = self.read_state().get("flusher")
        return flusher["pid"] if flusher else None

    def stop_flusher(self):
        self.stop_flusher_pid(self.flusher_pid())

    def stop_flusher_locked(self, raw):
        """Kill the flusher the state text `raw` names (the caller holds the exclusive lock)."""
        try:
            flusher = json.loads(raw or "").get("flusher")
        except (ValueError, AttributeError):
            flusher = None
        self.stop_flusher_pid(flusher["pid"] if flusher else None)

    @staticmethod
    def stop_flusher_pid(pid):
        if pid:
            try:
                os.kill(pid, 9)
            except OSError:
                pass

    def end_window_now(self, **env_options):
        """End the throttle window now and let a flusher ring what is held, without waiting on the clock.

        A flusher sleeps once for the whole of a window, so a test that made the window end "soon" raced the clock: on a slow
        machine its events arrived after the window had ended, and the flusher rang between them. A test now leaves the window
        open (the first event opened a full one), sends its events, then calls this: it stops the flusher that is sleeping, ages
        the window, and starts a flusher by hand (`--flush`), which finds the window over and rings what is held at once.
        Returns that flusher's process; `env_options` are the doorbell's environment, as for `run_doorbell`.
        """
        # One exclusive lock across the kill, the read and the write: a flusher killed between its truncate and its write would leave an empty
        # file (the held events lost), and one that is mid-write when the lock is asked for finishes first.
        with self.locked_state_file(True) as (raw, put):
            self.stop_flusher_locked(raw)
            try:
                state = json.loads(raw or "")
            except ValueError:
                state = {}
            state = state if isinstance(state, dict) else {}
            put(self.state_for(100, state.get("held"), state.get("more", 0), state.get("latest")))
        flusher = subprocess.Popen(
            [sys.executable, str(self.doorbell), "--flush"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=self.env(**env_options),
        )
        self.addCleanup(lambda: (flusher.poll() is None and flusher.kill(), flusher.wait()))
        return flusher

    def end_window_in_state(self):
        """End the throttle window by the state alone: the last ring is made to look 100 s old, under the doorbell's own lock.

        The flusher that is sleeping for the window looks at the state about once a second and rings when it says the window is over,
        so this does not stop or replace it. What is held and which flusher is registered stay as they are.
        """
        with open(self.throttle_file(), "r+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            state = json.loads(handle.read())
            state["last"] = self.now() - 100
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps(state))

    def rings(self):
        """The message of every claude call so far (one call records six arguments)."""
        lines = self.recorded_arguments() or []
        return lines[3::6]

    def wait_for_rings(self, count, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.rings()) >= count:
                return self.rings()
            time.sleep(0.1)
        self.fail("expected %d rings, saw %r" % (count, self.rings()))

    def wait_until(self, condition, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.1)
        return False

    @staticmethod
    def pid_alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    @staticmethod
    def running(pid):
        """True while pid runs (a zombie that nobody reaped does not count: in a pod, pid 1 may never reap it)."""
        try:
            with open("/proc/%d/stat" % pid) as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            return False
        except OSError:   # no /proc (macOS)
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False

    @staticmethod
    def process_gone(pid):
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.1)
        return False

    @staticmethod
    def event_line(seq, worker, kind="finished", **extra):
        event = {"version": 1, "seq": seq, "time": "2026-10-17T12:30:05.123Z", "worker": worker, "kind": kind}
        event.update(extra)
        return json.dumps(event, separators=(",", ":")) + "\n"

    def doorbell_log_lines(self):
        return [line for line in self.scratch.log_text().splitlines() if " claude-doorbell: " in line]

    def assert_rang_with(self, worker, kind, seq=None, session=None):
        arguments = self.recorded_arguments()
        self.assertIsNotNone(arguments, "claude was not run")
        self.assertEqual(arguments[:3], ["--safe-mode", "--no-session-persistence", "-p"], arguments)
        self.assertEqual(len(arguments), 6, arguments)
        self.assertEqual(arguments[4], "--cloud")
        self.assertEqual(arguments[5], session or SCRATCH_SESSION_ID)
        message = arguments[3]
        self.assertIn(worker, message)
        self.assertIn(kind, message)
        if seq is not None:
            self.assertIn("#%s" % seq, message)
        self.assertLessEqual(len(message.encode("utf-8")), 48, message)
        return message


class DeployedFileTests(DoorbellTestCase):
    def test_deployed_doorbell_is_executable(self):
        self.assertTrue(self.doorbell.is_file())
        self.assertTrue(os.access(self.doorbell, os.X_OK))


class DirectSinkTests(DoorbellTestCase):
    def test_success_runs_claude_with_p_message_and_cloud_id(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        result = self.run_doorbell()
        self.assertEqual(result.returncode, 0, result.stderr)
        message = self.assert_rang_with("pane-3", "finished", seq=7)
        self.assertNotIn("\n", message)
        self.assertEqual(self.doorbell_log_lines(), [])

    def test_environment_session_id_overrides_the_file(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id="id-from-file")
        result = self.run_doorbell(AGENT_ALERT_DOORBELL_SESSION=SCRATCH_SESSION_ID)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_rang_with("pane-3", "finished")

    def test_session_id_is_read_fresh_on_every_ring(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id="first-session")
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.assert_rang_with("pane-3", "finished", session="first-session")
        self.record.unlink()
        self.age_throttle()
        self.write_doorbell_config(session_id="second-session")  # changed between rings, no restart
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.assert_rang_with("pane-3", "finished", session="second-session")

    def test_nonzero_exit_is_logged_with_cause_and_exits_zero(self):
        self.install_fake_claude("exit 1\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        result = self.run_doorbell()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_rang_with("pane-3", "finished")
        log = self.doorbell_log_lines()
        self.assertEqual(len(log), 1, log)
        self.assertIn("exited with status 1", log[0])

    def test_claude_not_found_is_logged_and_exits_zero(self):
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        result = self.run_doorbell(path=str(self.empty_bin))
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.doorbell_log_lines()
        self.assertEqual(len(log), 1, log)
        self.assertIn("claude command not found", log[0])

    def test_no_session_id_is_logged_and_claude_is_not_run(self):
        self.install_fake_claude("exit 0\n")
        # No doorbell config file at all.
        result = self.run_doorbell()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.doorbell_log_lines()
        self.assertEqual(len(log), 1, log)
        self.assertIn("no session id configured", log[0])
        self.assertIsNone(self.recorded_arguments())

    def test_claude_that_sleeps_past_the_limit_is_killed_logged_and_exit_is_zero(self):
        pid_file = self.root / "pid.txt"
        self.install_fake_claude('echo $$ > "%s"\nexec sleep 600\n' % pid_file)   # never ends by itself: only the doorbell's limit can end it
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        result = self.run_doorbell(timeout=60)   # a hang guard: the run returning at all shows the limit fired (no bar on its wall time)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.doorbell_log_lines()
        self.assertEqual(len(log), 1, log)
        self.assertIn("timed out after 4 seconds", log[0])
        self.assertTrue(self.process_gone(int(pid_file.read_text())), "claude survived the kill")

    def test_message_is_short_and_names_worker_kind_and_seq(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.assertEqual(self.assert_rang_with("pane-3", "finished", seq=7), "agent-alert: pane-3 finished #7")

    def test_claude_runs_lean_from_a_neutral_directory_without_claude_md(self):
        cwd_file = self.root / "claude-cwd.txt"
        self.install_fake_claude('pwd -P >> "%s"\nexit 0\n' % cwd_file)
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.assertEqual(self.run_doorbell().returncode, 0)
        cwd = Path(cwd_file.read_text().strip())
        self.assertEqual(cwd, self.scratch.log.parent.resolve())
        for name in ("CLAUDE.md", "AGENTS.md", ".claude", ".mcp.json"):
            self.assertFalse((cwd / name).exists(), name)

    def test_second_event_inside_the_window_is_not_rung_and_nothing_is_logged(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.assertEqual(self.run_doorbell().returncode, 0)
        first = self.recorded_arguments()
        second = self.run_doorbell(line=UNKNOWN_KIND_LINE)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.recorded_arguments(), first, "a second ring was sent inside the window")
        self.assertEqual(self.doorbell_log_lines(), [])

    def test_event_after_the_window_rings_again(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.record.unlink()
        self.age_throttle(31)
        self.assertEqual(self.run_doorbell(line=UNKNOWN_KIND_LINE).returncode, 0)
        self.assert_rang_with("pane-4", "paused", seq=9)

    def test_event_just_inside_the_window_is_still_held_back(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.age_throttle(20)
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.assertIsNone(self.recorded_arguments())

    def test_six_doorbells_started_together_ring_exactly_once(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        processes = [
            subprocess.Popen([sys.executable, str(self.doorbell)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=self.env(), text=True)
            for _ in range(6)
        ]
        for process in processes:
            process.communicate(EVENT_LINE, timeout=30)
            self.assertEqual(process.returncode, 0)
        arguments = self.recorded_arguments()
        self.assertEqual(len(arguments), 6, arguments)  # one claude call = six recorded arguments

    def test_unreadable_throttle_state_still_rings(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.put_state_text("not a number")
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.assert_rang_with("pane-3", "finished", seq=7)

    def test_a_ring_that_fails_still_opens_the_window(self):
        self.install_fake_claude("exit 1\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.assertEqual(len(self.doorbell_log_lines()), 1)
        self.assertEqual(self.run_doorbell().returncode, 0)
        self.assertEqual(len(self.doorbell_log_lines()), 1, "the second event rang inside the window")

    def test_hand_written_event_of_an_unknown_kind_is_rung(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        result = self.run_doorbell(line=UNKNOWN_KIND_LINE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_rang_with("pane-4", "paused", seq=9)
        self.assertEqual(self.doorbell_log_lines(), [])

    @staticmethod
    def event_line(kind="finished", context=None, seq=7):
        event = {"version": 1, "seq": seq, "time": "2026-10-17T12:30:05.123Z", "worker": "pane-3", "kind": kind}
        if context is not None:
            event["context"] = context
        return json.dumps(event, separators=(",", ":")) + "\n"

    def test_every_event_rings_whatever_its_context_says(self):
        # The doorbell has no quiet rule: a source that does not want a ring does not emit.
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        cases = [("finished", {"awaiting": "none"}), ("question", {"awaiting": "none"}), ("blocked", None),
                 ("exited", {"agent": "pi"}), ("finished", ["awaiting", "none"])]
        for seq, (kind, context) in enumerate(cases, 1):
            with self.subTest(kind=kind, context=context):
                self.record.unlink(missing_ok=True)
                self.throttle_file().unlink(missing_ok=True)
                self.assertEqual(self.run_doorbell(line=self.event_line(kind, context, seq)).returncode, 0)
                self.assert_rang_with("pane-3", kind, seq=seq)

    def test_line_that_is_not_a_json_object_is_logged_and_not_rung(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        for text in ("not json at all\n", "[1,2]\n", ""):
            with self.subTest(text=text):
                self.scratch.log.unlink(missing_ok=True)
                result = self.run_doorbell(line=text)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(self.recorded_arguments())
                self.assertIn("not a JSON object", "".join(self.doorbell_log_lines()))



class HeldRingTests(DoorbellTestCase):
    """An event inside the window is held and rung once, combined, when the window ends."""

    def setUp(self):
        super().setUp()
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)

    def last_ring(self):
        """The last ring's time from the state file (either format), or None."""
        try:
            stored = json.loads(self.raw_state() or "")
        except ValueError:
            return None
        return stored.get("last") if isinstance(stored, dict) else stored

    def run_held(self, line, real=False):
        # An event inside an open window is held, and the flusher it relies on sleeps until the window ends. The doorbell has detached if it
        # returned while that flusher still sleeps: one that waited for the window (or for the flusher's pipes) returns only after the flusher
        # rang and ended. A condition, not a clock (a 3 s bar failed at 4.29 s in a loaded pod). Every test that holds an event opens its window
        # fresh (age 0 or the first ring), so the window cannot end inside a slow call, and ends it by hand with end_window_now().
        last = self.last_ring()
        held = last is not None and 0 <= self.now() - last < 30
        result = self.run_doorbell(line=line, real=real)
        self.assertEqual(result.returncode, 0, result.stderr)
        if held:
            pid = self.flusher_pid()
            self.assertTrue(pid and self.running(pid), "the doorbell waited for the window instead of detaching")
        return result

    def run_during_lock(self, holder, target):
        """Run `holder(release)` in a thread that holds the state file's lock as the held-ring process does, and `target()` in another that
        wants the same lock. Returns once `target` has either asked for the lock (it blocks there until `release` is set) or finished
        without asking; `finish()` then releases the holder and returns `target`'s result. A condition, not a clock."""
        settled, release, in_lock = threading.Event(), threading.Event(), threading.Event()
        results = []
        real_flock = fcntl.flock
        reader = None

        def watching_flock(handle, operation):
            if threading.current_thread() is reader:
                settled.set()               # the caller is about to wait for (or take) the lock
            return real_flock(handle, operation)

        def hold():
            holder(in_lock, release)

        def want():
            try:
                results.append(target())
            finally:
                settled.set()

        patch = mock.patch.object(fcntl, "flock", watching_flock)
        patch.start()
        self.addCleanup(patch.stop)
        holding = threading.Thread(target=hold, daemon=True)
        holding.start()
        self.assertTrue(in_lock.wait(20), "the holder has the lock")
        reader = threading.Thread(target=want, daemon=True)
        reader.start()
        self.assertTrue(settled.wait(20), "the caller reached the lock or finished")

        def finish():
            release.set()
            reader.join(20)
            holding.join(20)
            self.assertFalse(reader.is_alive() or holding.is_alive(), "both threads ended")
            return results[0]
        return finish

    def test_reading_the_state_waits_for_a_rewrite_in_progress(self):
        # The held-ring process rewrites the state in place: truncate, then write, under the lock. A read that did not take the lock could land
        # between the two and see an empty state: no flusher, nothing held.
        sleeper = subprocess.Popen(["sleep", "30"])    # a registered held-ring process: the cleanup kills the pid the state names
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        full = self.state_for(0, held=[["pane-4", "finished", "8"]], flusher={"pid": sleeper.pid, "until": time.time() + 40})
        self.put_state_text(full)

        def rewriting(in_lock, release):
            with open(self.throttle_file(), "a+", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                handle.seek(0)
                handle.truncate()
                in_lock.set()               # the file is empty now
                release.wait(20)
                handle.write(full)

        finish = self.run_during_lock(rewriting, self.read_state)
        self.assertEqual(finish(), json.loads(full), "a read saw the state half written")

    def test_writing_the_state_waits_for_a_reader_holding_the_lock(self):
        # The held-ring process reads the state under the lock. A test's write that did not take it would truncate the file under that reader.
        full = self.state_for(0, held=[["pane-4", "finished", "8"]])
        self.put_state_text(full)

        seen = []

        def reading(in_lock, release):
            with open(self.throttle_file(), encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_SH)
                in_lock.set()
                release.wait(20)
                seen.append(handle.read())

        finish = self.run_during_lock(reading, lambda: self.write_state(100))
        finish()
        self.assertEqual(seen, [full], "the reader's state was changed under it")
        self.assertLess(json.loads(self.raw_state())["last"], time.time() - 90)

    def test_single_event_rings_at_once_and_holds_nothing(self):
        self.run_held(EVENT_LINE)
        self.assertEqual(self.rings(), ["agent-alert: pane-3 finished #7"])
        state = self.read_state()
        self.assertEqual((state["held"], state["more"], state["flusher"]), ([], 0, None))
        self.assertEqual(self.doorbell_log_lines(), [])

    def test_second_event_inside_the_window_is_rung_after_the_window(self):
        self.run_held(EVENT_LINE)
        self.assertEqual(len(self.rings()), 1)
        self.run_held(self.event_line(8, "pane-4"))
        self.assertEqual(len(self.rings()), 1, "the held event was rung inside the window")
        self.assertEqual(self.read_state()["held"], [["pane-4", "finished", "8"]])
        self.assertIsNotNone(self.flusher_pid())
        flusher = self.end_window_now()
        self.assertEqual(self.wait_for_rings(2)[1], "agent-alert: pane-4 finished #8")
        self.assertTrue(self.wait_until(lambda: flusher.poll() is not None), "the held-ring process did not end")
        state = self.read_state()
        self.assertEqual((state["held"], state["flusher"]), ([], None))
        self.assertEqual(self.doorbell_log_lines(), [])
        # the delivery opened a new window: a third event is held again, not rung
        self.run_held(self.event_line(9, "pane-5"))
        self.assertEqual(len(self.rings()), 2)

    def test_two_held_events_arrive_as_one_combined_ring_with_one_process(self):
        self.run_held(EVENT_LINE)
        self.run_held(self.event_line(134, "w15:p3V"))
        pid = self.flusher_pid()
        self.run_held(self.event_line(133, "w19:p1", kind="question"))
        self.assertEqual(self.flusher_pid(), pid, "a second held-ring process was started")
        self.end_window_now()
        rings = self.wait_for_rings(2)
        self.assertEqual(rings[1], "agent-alert: 2 events: w15:p3V finished #134, w19:p1 question #133")
        time.sleep(1)
        self.assertEqual(len(self.rings()), 2, "the held events were rung more than once")

    def test_many_held_events_are_coalesced_into_one_short_ring(self):
        self.freeze_clock()   # ten calls can outlast the 30 s window in a loaded pod: the window then ended and a second flusher started
        self.run_held(EVENT_LINE)
        pids = set()
        for seq in range(10, 20):
            self.run_held(self.event_line(seq, "w1:p%d" % seq))
            pids.add(self.flusher_pid())
        self.assertEqual(len(pids), 1, pids)
        flusher = self.end_window_now()
        rings = self.wait_for_rings(2)
        self.assertEqual(
            rings[1],
            "agent-alert: 10 events: w1:p10 finished #10, w1:p11 finished #11, w1:p12 finished #12, "
            "w1:p13 finished #13, +6 more (latest #19)",
        )
        self.assertLess(len(rings[1].encode("utf-8")), 200)
        self.assertTrue(self.wait_until(lambda: flusher.poll() is not None))   # it ends when nothing is held: a ring it had not sent would come before
        self.assertEqual(len(self.rings()), 2)

    def test_held_state_names_only_worker_kind_and_seq_never_message_text(self):
        self.run_held(EVENT_LINE)
        line = self.event_line(8, "pane-4", context={"workspace_label": "SECRET-LABEL"}, summary="SECRET-TEXT")
        self.run_held(line)
        stored = self.raw_state()
        self.assertNotIn("SECRET", stored)
        self.assertEqual(self.read_state()["held"], [["pane-4", "finished", "8"]])
        self.end_window_now()
        self.assertEqual(self.wait_for_rings(2)[1], "agent-alert: pane-4 finished #8")
        self.assertNotIn("SECRET", self.record.read_text(encoding="utf-8"))

    def test_failing_claude_for_a_held_ring_is_logged_once_and_not_retried(self):
        self.install_fake_claude("exit 1\n")
        self.write_state(0)  # a window has just opened: the two events are held
        self.run_held(self.event_line(8, "pane-4"))
        self.run_held(self.event_line(9, "pane-5"))
        flusher = self.end_window_now()
        self.assertEqual(self.wait_for_rings(1)[0], "agent-alert: 2 events: pane-4 finished #8, pane-5 finished #9")
        self.assertTrue(self.wait_until(lambda: len(self.doorbell_log_lines()) == 1))
        self.assertIn("exited with status 1", self.doorbell_log_lines()[0])
        self.assertTrue(self.wait_until(lambda: flusher.poll() is not None))
        time.sleep(1)
        self.assertEqual(len(self.rings()), 1, "a failed held ring was retried")
        state = self.read_state()
        self.assertEqual((state["held"], state["flusher"]), ([], None))
        self.assertLess(time.time() - state["last"], 10)  # the failed ring still opened a new window

    def test_missing_claude_for_a_held_ring_is_logged_and_the_process_still_ends(self):
        self.write_state(0)
        result = self.run_doorbell(line=self.event_line(8, "pane-4"), path=str(self.empty_bin))
        self.assertEqual(result.returncode, 0, result.stderr)
        flusher = self.end_window_now(path=str(self.empty_bin))
        self.assertTrue(self.wait_until(lambda: any("claude command not found" in line for line in self.doorbell_log_lines())))
        self.assertTrue(self.wait_until(lambda: flusher.poll() is not None))

    def test_hanging_claude_for_a_held_ring_is_killed_at_four_seconds(self):
        pid_file = self.root / "pid.txt"
        self.install_fake_claude('echo $$ > "%s"\nexec sleep 30\n' % pid_file)
        self.write_state(0)
        self.run_held(self.event_line(8, "pane-4"))
        flusher = self.end_window_now()
        self.assertTrue(self.wait_until(lambda: any("timed out after 4 seconds" in line for line in self.doorbell_log_lines())))
        self.assertTrue(self.process_gone(int(pid_file.read_text())), "claude survived the kill")
        self.assertTrue(self.wait_until(lambda: flusher.poll() is not None))

    def test_no_session_id_for_a_held_ring_is_logged_and_nothing_is_rung(self):
        self.write_state(0)
        self.run_held(self.event_line(8, "pane-4"))
        self.doorbell_config.unlink()  # the id went away between the hold and the delivery
        flusher = self.end_window_now()
        self.assertTrue(self.wait_until(lambda: any("no session id configured" in line for line in self.doorbell_log_lines())))
        self.assertTrue(self.wait_until(lambda: flusher.poll() is not None))
        self.assertIsNone(self.recorded_arguments())

    def test_events_left_held_by_a_dead_process_ride_with_the_next_ring(self):
        self.write_state(100, held=[["pane-1", "finished", "1"]], latest="1")
        self.run_held(EVENT_LINE)
        self.assertEqual(self.rings(), ["agent-alert: 2 events: pane-1 finished #1, pane-3 finished #7"])
        self.assertEqual(self.read_state()["held"], [])

    def test_a_registered_process_that_is_gone_is_replaced(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.write_state(0, held=[["pane-1", "finished", "1"]], latest="1",
                         flusher={"pid": dead.pid, "until": time.time() + 40})
        self.run_held(self.event_line(8, "pane-4"))
        pid = self.flusher_pid()
        self.assertNotEqual(pid, dead.pid)
        self.end_window_now()
        self.assertEqual(self.wait_for_rings(1)[0], "agent-alert: 2 events: pane-1 finished #1, pane-4 finished #8")

    def test_an_old_plain_number_state_file_still_means_the_last_ring_time(self):
        self.age_throttle(0)  # the format earlier doorbells wrote
        self.run_held(EVENT_LINE)
        self.assertIsNone(self.recorded_arguments())
        self.assertEqual(self.read_state()["held"], [["pane-3", "finished", "7"]])

    def load_doorbell(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("doorbell_under_test", str(self.doorbell))
        spec = importlib.util.spec_from_loader("doorbell_under_test", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    def with_doorbell_env(self):
        saved = dict(os.environ)
        os.environ.update(self.env())
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))

    def test_a_flusher_with_nothing_held_clears_its_registration_in_the_same_locked_step(self):
        # The interleaving that stranded events: the flusher sees nothing held, an event then arrives
        # and finds the flusher still registered. Retirement must clear the registration at once, so
        # the arriving event starts a replacement instead.
        doorbell = self.load_doorbell()
        self.with_doorbell_env()
        self.write_state(0, flusher={"pid": os.getpid(), "until": time.time() + 40})
        doorbell.flush_held()  # as that flusher: nothing is held, so it retires
        self.assertIsNone(self.read_state()["flusher"])
        # an event arriving now sees no live flusher and starts one for its held ring
        self.run_held(self.event_line(8, "pane-4"))
        self.assertIsNotNone(self.flusher_pid())
        self.assertNotEqual(self.flusher_pid(), os.getpid())
        self.end_window_now()
        self.assertEqual(self.wait_for_rings(1)[0], "agent-alert: pane-4 finished #8")

    def test_a_flusher_does_not_clear_a_replacements_registration(self):
        doorbell = self.load_doorbell()
        self.with_doorbell_env()
        other = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        self.write_state(10, flusher={"pid": other.pid, "until": time.time() + 40})
        doorbell.flush_held()  # another live flusher is registered: leave it alone
        self.assertEqual(self.flusher_pid(), other.pid)

    def test_a_flusher_stops_rather_than_cross_its_lifetime_bound(self):
        doorbell = self.load_doorbell()
        self.with_doorbell_env()
        doorbell.FLUSHER_MAX_SECONDS = 2
        self.write_state(0, held=[["pane-4", "finished", "8"]], latest="8", flusher={"pid": os.getpid(), "until": time.time() + 40})
        # the registered flusher is this very process: if the call below fails, forget it before the cleanup that kills a registered flusher
        self.addCleanup(self.write_state, 0)
        # The window ends in 30 s, far past the 2 s budget, so the flusher must return without waiting at all: no sleep, however slow
        # the machine is (a bar of 2 s on the call's wall time failed in loaded pods).
        with mock.patch.object(doorbell.time, "sleep", side_effect=AssertionError("the flusher waited for a window past its budget")):
            doorbell.flush_held()
        self.assertIsNone(self.recorded_arguments())
        state = self.read_state()
        self.assertEqual((state["held"], state["flusher"]), ([["pane-4", "finished", "8"]], None))
        # the held event rides with the next ring
        held = self.read_state()["held"]
        self.write_state(31, held=held, latest="8")
        self.run_held(self.event_line(9, "pane-5"))
        self.assertEqual(self.rings(), ["agent-alert: 2 events: pane-4 finished #8, pane-5 finished #9"])

    def test_held_ring_process_is_detached_and_leaves_no_pipe_open(self):
        # subprocess.run waits for end-of-file on the pipes; if the held-ring process kept them
        # open this would take until the window ended (the whole of it: the first event opened a full window).
        self.run_held(EVENT_LINE, real=True)   # real processes: only a started one can leave a pipe open
        result = self.run_held(self.event_line(8, "pane-4"), real=True)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertIsNotNone(self.flusher_pid())


class ThroughCoreTests(DoorbellTestCase):
    """The doorbell started by the real core's sink runner."""

    def configure_core(self, sink_timeout_seconds=5):
        self.scratch.write_config(sink=[str(self.doorbell)], sink_timeout_seconds=sink_timeout_seconds)

    def emit(self, kind="finished", worker="pane-3"):
        started = time.monotonic()
        result = self.scratch.emit(worker=worker, kind=kind, env=self.env())
        result.elapsed = time.monotonic() - started
        return result

    def test_event_is_in_inbox_and_claude_is_rung_with_the_configured_id(self):
        self.install_fake_claude("exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.configure_core()
        result = self.emit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([e["worker"] for e in self.scratch.events()], ["pane-3"])
        self.assert_rang_with("pane-3", "finished", seq=1)
        self.assertEqual(self.scratch.log_text(), "")

    # The two limits below are separate promises, each tested with the other's timer out of the way, so neither depends on which one
    # wins in a loaded pod: the core's bound on a sink, with a sink that never ends on its own; the doorbell's own limit on claude,
    # with the core's bound set so high that it never fires.

    def test_a_hung_sink_does_not_hold_emit_past_the_bound_and_event_is_kept(self):
        # The sink never ends by itself (ten minutes), so emit can only return because the core cut it off at its bound.
        sink = self.root / "hung-sink.sh"
        pid_file = self.root / "sink.pid"
        sink.write_text('#!/bin/sh\necho $$ > "%s"\nexec sleep 600\n' % pid_file)
        sink.chmod(0o755)
        self.scratch.write_config(sink=[str(sink)], sink_timeout_seconds=1)
        result = self.emit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.scratch.events()), 1)
        self.assertIn("timed out after 1 seconds and was killed", self.scratch.log_text())
        self.assertFalse(self.running(int(pid_file.read_text())), "the core left the sink running")

    def test_sleeping_claude_is_killed_and_logged_by_the_doorbells_own_limit_and_event_is_kept(self):
        # claude never ends by itself (ten minutes) and the core's bound is high, so only the doorbell's own limit can end it.
        pid_file = self.root / "claude.pid"
        self.install_fake_claude('echo $$ > "%s"\nexec sleep 600\n' % pid_file)
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.configure_core(sink_timeout_seconds=600)
        result = self.emit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.scratch.events()), 1)
        log = self.scratch.log_text()
        self.assertIn("claude-doorbell: claude timed out", log)
        self.assertNotIn("core: sink", log, "the core's bound fired before the doorbell's limit")
        self.assertFalse(self.running(int(pid_file.read_text())), "claude survived the doorbell's limit")

    def test_held_ring_survives_the_core_killing_the_sink_group(self):
        # A sink wrapper that runs the real doorbell to its end, then SIGKILLs its own process group, as the core's kill of a sink does. The
        # kill waits for the doorbell to finish (a condition), not for a clock; the core's bound is high here so that its timer never fires
        # (test_a_hung_sink_does_not_hold_emit_past_the_bound_and_event_is_kept covers the core's own kill at the bound). The held-ring
        # process is in its own session, so it must survive, and it must be the one that rings: the fake claude records which process called it.
        wrapper = self.root / "wrapper.sh"
        wrapper_pid = self.root / "wrapper.pid"
        wrapper.write_text('#!/bin/sh\necho $$ > "%s"\n"%s" || true\nkill -KILL 0\nsleep 30\n' % (wrapper_pid, self.doorbell))
        wrapper.chmod(0o755)
        self.install_fake_claude(
            'echo "$PPID $(cut -d" " -f6 /proc/$PPID/stat)" >> "$FAKE_CLAUDE_RECORD.from"\n'   # parent pid and its session
            "exit 0\n")
        self.write_doorbell_config(session_id=SCRATCH_SESSION_ID)
        self.configure_core()   # the first event rings at once, through the doorbell alone
        self.assertEqual(self.emit(worker="w15:p3V").returncode, 0)
        self.assertEqual(self.rings(), ["agent-alert: w15:p3V finished #1"])
        # A full window is open, so it cannot end inside a slow emit. The second event is held and a flusher (its own session) is started.
        self.scratch.write_config(sink=[str(wrapper)], sink_timeout_seconds=600)
        self.write_state(0)
        second = self.emit(worker="w19:p1", kind="finished")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("exited with status -9", self.scratch.log_text())  # the wrapper's group was killed
        wrapper_group = int(wrapper_pid.read_text())
        self.assertFalse(self.running(wrapper_group), "the wrapper is gone")
        # the held-ring process is still there, sleeping for the window, in a session of its own
        pid = self.flusher_pid()
        self.assertTrue(pid and self.running(pid), "the group kill took the held-ring process with it, or emit waited for the window")
        self.assertEqual(os.getsid(pid), pid, "the held-ring process is not in its own session")
        self.assertNotEqual(os.getpgid(pid), wrapper_group)
        self.assertEqual(len(self.rings()), 1)
        # End the window as the state says it (the flusher reads the state), without replacing the flusher. First wait until that process
        # has read the window and says which end it waits for: one that has not yet read the state would see the ended window at once,
        # which proves nothing about noticing a change.
        window_end = self.read_state()["last"] + 30
        self.assertTrue(self.wait_until(lambda: (self.read_state().get("flusher") or {}).get("window_end") == window_end),
                        "the held-ring process is waiting for the window")
        self.end_window_in_state()
        self.assertEqual(self.wait_for_rings(2)[1], "agent-alert: w19:p1 finished #2")
        callers = Path(str(self.record) + ".from")   # the fake claude writes its caller after the arguments: wait for the second line
        self.assertTrue(self.wait_until(lambda: callers.exists() and len(callers.read_text().splitlines()) >= 2), "the second ring named its caller")
        caller, caller_session = callers.read_text().splitlines()[1].split()
        self.assertEqual((int(caller), int(caller_session)), (pid, pid), "the ring came from the surviving held-ring process")
        self.assertTrue(self.wait_until(lambda: not self.running(pid)), "the held-ring process did not end")
        self.assertEqual([e["worker"] for e in self.scratch.events()], ["w15:p3V", "w19:p1"])


class SourceTreeTests(unittest.TestCase):
    SESSION_SHAPES = [
        re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
        re.compile(r"\bsession_[A-Za-z0-9]{10,}"),
        re.compile(r"\bcse_[A-Za-z0-9]{8,}"),
        re.compile(r"claude\.ai/code/[A-Za-z0-9_-]{8,}"),
    ]

    def test_source_tree_holds_no_session_id_shape(self):
        tree = common.TOOL_SOURCE_DIR
        checked = 0
        for path in sorted(tree.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            checked += 1
            for shape in self.SESSION_SHAPES:
                self.assertIsNone(shape.search(text), "%s looks like it holds a session id" % path)
        self.assertGreater(checked, 3)


if __name__ == "__main__":
    unittest.main()
