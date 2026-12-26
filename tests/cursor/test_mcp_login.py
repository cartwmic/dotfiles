"""cursor-mcp-login signs in Cursor MCP servers for one folder, one at a time, and prints each server's state.

A stub `cursor-agent` on PATH stands in for the real one. `mcp list --workspace DIR` prints `name: state` for every server in
the stub's state file; `mcp login NAME --workspace DIR` acts by server name: `good-*` becomes ready, `hang-*` hangs, `bad-*`
exits 1, `quiet-*` exits 0 and changes nothing, `late-*` becomes ready and then exits 1. Every test runs the real script.

    python3 tests/cursor/test_mcp_login.py -v
"""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_cursor-mcp-login"
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402  the first run of the script is a real start, later runs in this process as `python script` (tests/support/inproc.py)
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
SECRET = "SECRET-VALUE-do-not-print"

STUB = """#!/usr/bin/env python3
import json, os, signal, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as handle:
    handle.write(" ".join(args) + "\\n")
state_path = os.environ["STUB_STATE"]
states = dict(line.rstrip("\\n").split(": ", 1) for line in open(state_path) if line.strip())
if args[:2] == ["mcp", "list"]:
    assert args[2] == "--workspace", args
    mode = os.environ.get("STUB_LIST", "")
    if mode == "hang":
        signal.pause()
    if mode == "fail":
        sys.exit(1)
    for name, state in states.items():
        print(name + ": " + state)
    print("noise line without a state delimiter " + "%s")
    sys.exit(0)
assert args[:2] == ["mcp", "login"] and args[3] == "--workspace", args
name = args[2]
def become_ready():
    states[name] = "ready"
    open(state_path, "w").write("".join(k + ": " + v + "\\n" for k, v in states.items()))
if name.startswith("hang-"):
    pidfile = os.environ["STUB_PID"]
    with open(pidfile + ".tmp", "w") as handle:
        handle.write(str(os.getpid()))
    os.replace(pidfile + ".tmp", pidfile)
    signal.pause()
if name.startswith("bad-"):
    print("stub: login failed for " + name)
    sys.exit(1)
if name.startswith("quiet-"):
    sys.exit(0)
become_ready()
if name.startswith("late-"):
    sys.exit(1)
""" % SECRET

# The same stand-in as a shell script, for every test that does not make it hang. A start of the Python one cost about 38 ms of CPU and the suite started it
# 53 times; a shell script costs about a tenth of that. The tests that need a hang (a `hang-*` login, `STUB_LIST=hang`) call hanging_stub() for the Python one,
# which can sleep; this one refuses those inputs loudly, so a test that forgets fails instead of running a stand-in that cannot hang.
# StubContract below runs the same calls through both and holds them to the same output, exit code, call log and state file.
STUB_SH = """#!/bin/sh
printf '%%s\\n' "$*" >> "$STUB_LOG"
if [ "$1 $2" = "mcp list" ]; then
  [ "$3" = "--workspace" ] || { echo "AssertionError: $*" >&2; exit 1; }
  case "${STUB_LIST:-}" in
    hang) echo "this stub cannot hang: call hanging_stub()" >&2; exit 97 ;;
    fail) exit 1 ;;
  esac
  cat "$STUB_STATE" || exit 1
  echo "noise line without a state delimiter %s"
  exit 0
fi
{ [ "$1 $2" = "mcp login" ] && [ "$4" = "--workspace" ]; } || { echo "AssertionError: $*" >&2; exit 1; }
name=$3
case "$name" in
  hang-*) echo "this stub cannot hang: call hanging_stub()" >&2; exit 97 ;;
  bad-*) echo "stub: login failed for $name"; exit 1 ;;
  quiet-*) exit 0 ;;
esac
awk -v n="$name" 'index($0, n ": ") == 1 { print n ": ready"; found = 1; next } { print } END { if (!found) print n ": ready" }' "$STUB_STATE" > "$STUB_STATE.new" \
  && mv "$STUB_STATE.new" "$STUB_STATE"
case "$name" in late-*) exit 1 ;; esac
exit 0
""" % SECRET


class Login(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "ws"
        self.work.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.stub = self.bin / "cursor-agent"
        self.stub.write_text(STUB_SH)
        self.stub.chmod(0o755)
        self.log = self.tmp / "stub.log"
        self.pidfile = self.tmp / "stub.pid"
        self.state = self.tmp / "state.txt"

    def hanging_stub(self):
        """Put the Python stand-in, which can hang, in place of the shell one: for the tests that make a login or the list hang."""
        self.stub.write_text(STUB)

    def servers(self, **states):
        self.state.write_text("".join("%s: %s\n" % item for item in states.items()))

    def env(self, extra_path=True, **more):
        env = dict(os.environ, HOME=str(self.home), STUB_LOG=str(self.log), STUB_PID=str(self.pidfile), STUB_STATE=str(self.state),
                   PATH=(str(self.bin) + os.pathsep if extra_path else "") + os.environ["PATH"], **more)
        for name in ("STUB_LIST", "CURSOR_MCP_LOGIN_LIST_TIMEOUT"):
            if name not in more:
                env.pop(name, None)
        return env

    def run_script(self, *args, extra_path=True, **more):
        return inproc.run(SCRIPT, "--workspace", str(self.work), *args, env=self.env(extra_path, **more), timeout=60, isolated=False)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def logins(self):
        return [line.split()[2] for line in self.calls() if line.startswith("mcp login")]

    def table(self, out):
        rows = out.split("SERVER", 1)[1].split("\n\n")[0].splitlines()[1:]  # the table ends at the first blank line
        return {line.split()[0]: " ".join(line.split()[1:]) for line in rows if line.strip()}

    def test_only_servers_needing_sign_in_are_picked(self):
        self.servers(**{"good-a": "requires_authentication", "ready-b": "ready", "good-c": "requires_authentication",
                        "err-d": "Error: Connection failed"})
        out = self.run_script()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.logins(), ["good-a", "good-c"])
        self.assertEqual(self.table(out.stdout), {"good-a": "ready", "ready-b": "ready", "good-c": "ready", "err-d": "Error: Connection failed"})

    def test_servers_that_need_no_sign_in_make_nothing_to_do(self):
        self.servers(**{"ready-a": "ready", "ready-b": "ready"})
        out = self.run_script()
        self.assertEqual(out.returncode, 0)
        self.assertEqual(self.logins(), [])
        self.assertIn("nothing to sign in", out.stdout)

    def test_names_take_only_those_servers(self):
        self.servers(**{"good-a": "requires_authentication", "good-b": "requires_authentication", "ready-c": "ready"})
        out = self.run_script("good-b", "ready-c")
        self.assertEqual(self.logins(), ["good-b", "ready-c"])
        self.assertEqual(out.returncode, 0)

    def test_a_name_cursor_agent_does_not_list_is_refused(self):
        self.servers(**{"good-a": "requires_authentication"})
        out = self.run_script("nope")
        self.assertEqual(out.returncode, 2)
        self.assertEqual(self.logins(), [])
        self.assertIn("nope", out.stderr)

    def test_the_state_comes_from_the_same_folder_the_login_uses(self):
        self.servers(**{"good-a": "requires_authentication"})
        self.run_script()
        want = "--workspace " + str(self.work)
        self.assertEqual(self.calls(), ["mcp list " + want, "mcp login good-a " + want, "mcp list " + want])

    def test_a_hang_times_out_and_the_loop_goes_on(self):
        self.hanging_stub()
        self.servers(**{"hang-a": "requires_authentication", "ok-b": "requires_authentication"})
        out = self.run_script("--timeout", "2")
        self.assertEqual(out.returncode, 1)
        self.assertIn("-> hang-a: TIMED OUT after 2s", out.stdout)
        self.assertEqual(self.logins(), ["hang-a", "ok-b"])
        self.assertEqual(self.table(out.stdout), {"hang-a": "requires_authentication", "ok-b": "ready"})
        with self.assertRaises(ProcessLookupError):  # the hung login was killed, not left holding a port
            os.kill(int(self.pidfile.read_text()), 0)

    def test_a_failure_is_reported_and_the_loop_goes_on(self):
        self.servers(**{"bad-a": "requires_authentication", "good-b": "requires_authentication"})
        out = self.run_script()
        self.assertEqual(out.returncode, 1)
        self.assertIn("-> bad-a: FAILED (exit 1)", out.stdout)
        self.assertEqual(self.logins(), ["bad-a", "good-b"])
        self.assertEqual(self.table(out.stdout), {"bad-a": "requires_authentication", "good-b": "ready"})

    def test_the_final_state_decides_not_the_exit_code(self):
        self.servers(**{"quiet-a": "requires_authentication", "late-b": "requires_authentication"})
        out = self.run_script()
        self.assertIn("-> quiet-a: login finished", out.stdout)  # exit 0, but nothing was saved
        self.assertIn("-> late-b: FAILED (exit 1)", out.stdout)  # exit 1, but it is signed in
        self.assertEqual(self.table(out.stdout), {"quiet-a": "requires_authentication", "late-b": "ready"})
        self.assertEqual(out.returncode, 1)

    def test_check_runs_no_login(self):
        self.servers(**{"good-a": "requires_authentication", "ready-b": "ready"})
        out = self.run_script("--check")
        self.assertEqual(self.calls(), ["mcp list --workspace " + str(self.work)])  # one read, no login
        self.assertEqual(self.table(out.stdout), {"good-a": "requires_authentication", "ready-b": "ready"})
        self.assertEqual(out.returncode, 1)

    def test_restart_line_only_after_a_sign_in(self):
        restart = "T3 must be restarted before its Cursor sessions see the new sign-ins."
        self.servers(**{"good-a": "requires_authentication", "bad-b": "requires_authentication"})
        self.assertIn(restart, self.run_script().stdout)  # good-a signed in, bad-b did not
        self.servers(**{"bad-a": "requires_authentication", "quiet-b": "requires_authentication"})
        self.assertNotIn(restart, self.run_script().stdout)  # nothing signed in
        self.servers(**{"ready-a": "ready"})
        self.assertNotIn(restart, self.run_script().stdout)  # nothing to do
        self.assertNotIn(restart, self.run_script("ready-a").stdout)  # named, but already ready
        self.servers(**{"good-a": "requires_authentication"})
        self.assertNotIn(restart, self.run_script("--check").stdout)

    def test_check_says_the_table_is_the_file_on_disk(self):
        self.servers(**{"good-a": "requires_authentication"})
        out = self.run_script("--check")
        self.assertIn("The table shows what is on disk. T3's Cursor sessions see it only after T3 restarts.", out.stdout)
        self.assertNotIn("on disk", self.run_script().stdout)

    def test_exit_codes(self):
        self.servers(**{"ready-a": "ready", "err-b": "Error: Connection failed", "good-c": "requires_authentication"})
        self.assertEqual(self.run_script("--check", "ready-a").returncode, 0)
        self.assertEqual(self.run_script("--check", "err-b").returncode, 1)  # named and not ready
        self.assertEqual(self.run_script("--check").returncode, 1)  # good-c is picked and not ready
        self.servers(**{"ready-a": "ready", "err-b": "Error: Connection failed"})
        self.assertEqual(self.run_script("--check").returncode, 0)  # an error state that was not picked does not fail the run

    def test_mcp_list_failure_or_hang_exits_2(self):
        self.hanging_stub()
        self.servers(**{"good-a": "requires_authentication"})
        for mode in ({"STUB_LIST": "fail"}, {"STUB_LIST": "hang", "CURSOR_MCP_LOGIN_LIST_TIMEOUT": "2"}):
            out = self.run_script(**mode)
            self.assertEqual(out.returncode, 2, mode)
            self.assertIn("failed or did not finish", out.stderr)
            self.assertEqual(self.logins(), [])

    def test_no_cursor_agent_exits_2(self):
        out = subprocess.run([sys.executable, str(SCRIPT), "--workspace", str(self.work), "--check"],
                             env=dict(os.environ, HOME=str(self.home), PATH=str(self.tmp / "nowhere")), capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(out.returncode, 2)
        self.assertIn("cursor-agent is not on PATH", out.stderr)

    def test_only_name_and_state_lines_are_printed(self):
        self.servers(**{"good-a": "requires_authentication", "ready-b": "ready"})
        for args in ((), ("--check",), ("good-a", "ready-b")):
            out = self.run_script(*args)
            self.assertNotIn(SECRET, out.stdout + out.stderr)  # the stub's list output carries an unrecognised line with a value

    def test_ctrl_c_stops_the_login(self):
        self.hanging_stub()
        self.servers(**{"hang-a": "requires_authentication", "ok-b": "requires_authentication"})
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "--workspace", str(self.work)], env=self.env(), stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        deadline = time.time() + 30
        # safety-deadline: send SIGINT only after the login publishes its pid
        while not self.pidfile.exists() and time.time() < deadline:
            time.sleep(0.05)
        if not self.pidfile.exists():
            self.fail("the stub login never started")
        pid = int(self.pidfile.read_text())
        proc.send_signal(signal.SIGINT)
        err = proc.communicate(timeout=30)[1]
        self.assertEqual(proc.returncode, 130)
        self.assertNotIn("Traceback", err)
        deadline = time.time() + 10
        # safety-deadline: fail if the interrupted login keeps the callback port open
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("login survived interruption")
        with self.assertRaises(ProcessLookupError):  # no login left holding the OAuth callback port
            os.kill(pid, 0)
        self.assertEqual(self.logins(), ["hang-a"])  # and no later server was started

    def test_timeout_must_be_positive(self):
        self.servers(**{"good-a": "requires_authentication"})
        out = self.run_script("--timeout", "0")
        self.assertEqual(out.returncode, 2)
        self.assertEqual(self.calls(), [])


class StubContract(unittest.TestCase):
    """The shell stand-in does what the Python one does, on every input that does not make it hang: the same output, exit code, call log and state file."""

    STATE = "good-a: requires_authentication\nready-b: ready\nerr-c: Error: Connection failed\n"

    def run_stub(self, source, args, env_extra=None):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        stub = tmp / "cursor-agent"
        stub.write_text(source)
        stub.chmod(0o755)
        (tmp / "state.txt").write_text(self.STATE)
        env = {k: v for k, v in os.environ.items() if k != "STUB_LIST"}
        env.update(STUB_LOG=str(tmp / "log"), STUB_STATE=str(tmp / "state.txt"), **(env_extra or {}))
        out = subprocess.run([str(stub), *args], env=env, capture_output=True, text=True, timeout=60)
        log = (tmp / "log").read_text() if (tmp / "log").exists() else ""
        return out.returncode, out.stdout, log, (tmp / "state.txt").read_text()

    def same(self, args, env_extra=None, compare_exit_only=False):
        py, sh = self.run_stub(STUB, args, env_extra), self.run_stub(STUB_SH, args, env_extra)
        if compare_exit_only:   # a Python assertion prints a traceback; the shell one a line: both exit 1 and log the call
            self.assertEqual((py[0], py[2]), (sh[0], sh[2]), args)
        else:
            self.assertEqual(py, sh, args)
        return sh

    def test_list_prints_every_server_then_the_unrecognised_line(self):
        out = self.same(["mcp", "list", "--workspace", "/w"])
        self.assertIn("good-a: requires_authentication\n", out[1])
        self.assertIn(SECRET, out[1])

    def test_list_that_fails_exits_1(self):
        self.assertEqual(self.same(["mcp", "list", "--workspace", "/w"], {"STUB_LIST": "fail"})[0], 1)

    def test_every_kind_of_login_ends_the_same_way(self):
        for name, code in (("good-a", 0), ("new-d", 0), ("bad-x", 1), ("quiet-y", 0), ("late-z", 1)):
            with self.subTest(name):
                out = self.same(["mcp", "login", name, "--workspace", "/w"])
                self.assertEqual(out[0], code)
        self.assertIn("good-a: ready\n", self.same(["mcp", "login", "good-a", "--workspace", "/w"])[3])
        self.assertIn("new-d: ready\n", self.same(["mcp", "login", "new-d", "--workspace", "/w"])[3])   # a name the state file lacks is added
        self.assertEqual(self.same(["mcp", "login", "quiet-y", "--workspace", "/w"])[3], self.STATE)       # a login that does nothing leaves the file as it was

    def test_a_call_with_the_wrong_arguments_exits_1_and_is_logged(self):
        self.same(["mcp", "list", "/w"], compare_exit_only=True)
        self.same(["mcp", "login", "good-a", "/w", "--workspace"], compare_exit_only=True)
        self.same(["status"], compare_exit_only=True)

    def test_the_shell_stub_refuses_to_hang(self):
        self.assertEqual(self.run_stub(STUB_SH, ["mcp", "list", "--workspace", "/w"], {"STUB_LIST": "hang"})[0], 97)
        self.assertEqual(self.run_stub(STUB_SH, ["mcp", "login", "hang-a", "--workspace", "/w"])[0], 97)


if __name__ == "__main__":
    unittest.main()
