"""Black-box tests for dot_local/bin/executable_run-and-wake.tmpl (rendered here for the personal profile).

The real script runs as a real process and its job really detaches. Only T3 is scripted: a fake `t3` first on PATH records each
`thread send` (argv and stdin) and can say the server is down or refuses the thread. Everything is checked from outside: the launcher's
output and exit code, the messages the fake `t3` received, and the job log, read back as the replay of each job.
"""
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HEAVY_GATE = ROOT / "dot_local/bin/executable_heavy-gate"
HOOK = ROOT / "dot_local/share/agent-harness/hooks/stop_running_jobs.py"  # the Stop hook of the work profile's builder seat, whose wait_hint the launcher's message must match
sys.path.insert(0, str(ROOT / "tests/heavy-gate"))
from test_heavy_gate import FAKES as GATE_FAKES, QUIET as GATE_QUIET  # noqa: E402  (the gate's scripted host figures)
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from fake_clock import Hold
import bin_render  # noqa: E402
from old_suite import pruned  # noqa: E402

SCRIPT = Path(os.environ.get("RUN_AND_WAKE_SCRIPT") or bin_render.script("run-and-wake", bin_render.PERSONAL))

FAKE_T3_PY = r'''import json, os, sys
fake = os.environ["FAKE"]
if sys.argv[1:3] == ["thread", "show"]:
    # `thread show --json` is what the watcher asks before it wakes a thread: is it in a turn? Recorded apart from the sends. Answers, by file:
    # t3_show_fail (exit 1), t3_show_raw (printed as it is), t3_show_busy ("all", or how many more answers say a run is active), else idle.
    with open(os.path.join(fake, "t3_shows"), "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    if os.path.exists(os.path.join(fake, "t3_show_fail")):
        print("Could not reach the T3 Code server at http://127.0.0.1:3773. fetch failed", file=sys.stderr)
        sys.exit(1)
    if os.path.exists(os.path.join(fake, "t3_show_raw")):
        sys.stdout.write(open(os.path.join(fake, "t3_show_raw")).read())
        sys.exit(0)
    busy = os.path.join(fake, "t3_show_busy")
    left = open(busy).read().strip() if os.path.exists(busy) else "0"
    if left not in ("0", "all"):
        open(busy, "w").write(str(int(left) - 1))
    run = "run:thread:t:ordinal:1" if left != "0" else None
    print(json.dumps({"thread": {"threadId": sys.argv[-1], "status": "running" if run else "completed", "activeRunId": run, "latestRunId": "run:thread:t:ordinal:1"}, "messages": []}))
    sys.exit(0)
with open(os.path.join(fake, "t3_sends"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\n")
# The two answers the real CLI gives (probed 2026-11-15, t3 0.1.10-nightly.20261113.4643), both exit 1:
# no server (down: the file holds how many more calls fail, "all" until it is removed) and a server that refuses (t3_error: thread unknown).
down = os.path.join(fake, "t3_down")
if os.path.exists(down):
    left = open(down).read().strip()
    if left != "all":
        if int(left) <= 1:
            os.unlink(down)
        else:
            open(down, "w").write(str(int(left) - 1))
    print("Could not reach the T3 Code server at http://127.0.0.1:3773. fetch failed", file=sys.stderr)
    sys.exit(1)
if os.path.exists(os.path.join(fake, "t3_error")):
    print(f"Thread {sys.argv[3]} was not found.", file=sys.stderr)
    sys.exit(1)
'''
assert "'" not in FAKE_T3_PY  # it is embedded in the sh fake below between single quotes

# The fake t3 is a POSIX sh script: the watcher starts it about 300 times in this suite, and a shell start costs a small part of a Python start. It answers
# in sh, writing the same bytes json.dumps writes, and hands a call it cannot copy byte for byte (a byte outside printable ASCII and newline: json.dumps
# \u-escapes those) to the Python original above, with the same argv and stdin.
FAKE_T3 = r'''#!/bin/sh
PY='@BODY@'
nl='
'
LC_ALL=C
slow() { printf '%s' "$in" | python3 -c "$PY" "$@"; exit $?; }
safe() { case $1 in *[!\ -~"$nl"]*) return 1;; esac; }
# esc STRING: sets R to STRING as the inside of a JSON string
esc() {
    s=$1; R=
    while :; do
        case $s in *[\\\"$nl]*) ;; *) R=$R$s; return;; esac
        pre=${s%%[\\\"$nl]*}; rest=${s#"$pre"}; c=${rest%"${rest#?}"}; s=${rest#?}
        case $c in '\') c='\\';; '"') c='\"';; *) c='\n';; esac
        R=$R$pre$c
    done
}
# jlist ARGS...: sets L to json.dumps(list of the args)
jlist() {
    L=; sep=
    for a; do safe "$a" || return 1; esc "$a"; L=$L$sep\"$R\"; sep=', '; done
    L="[$L]"
}
in=
if [ "$1 $2" = "thread show" ]; then
    jlist "$@" || slow "$@"
    printf '%s\n' "$L" >> "$FAKE/t3_shows"
    if [ -e "$FAKE/t3_show_fail" ]; then
        echo "Could not reach the T3 Code server at http://127.0.0.1:3773. fetch failed" >&2
        exit 1
    fi
    if [ -e "$FAKE/t3_show_raw" ]; then
        cat "$FAKE/t3_show_raw"
        exit 0
    fi
    left=0
    # leave_the_turn can remove the file between the test and the read: a failed read is the turn ended (idle), and nothing is written back
    if [ -e "$FAKE/t3_show_busy" ]; then left=$(cat "$FAKE/t3_show_busy") || left=0; left=${left# }; left=${left% }; [ -n "$left" ] || left=0; fi
    case $left in
        0|all) ;;
        *[!0-9]*) slow "$@";;
        *) printf '%s' "$((left - 1))" > "$FAKE/t3_show_busy";;
    esac
    for last; do :; done
    safe "$last" || slow "$@"
    esc "$last"
    if [ "$left" != 0 ]; then
        printf '{"thread": {"threadId": "%s", "status": "running", "activeRunId": "run:thread:t:ordinal:1", "latestRunId": "run:thread:t:ordinal:1"}, "messages": []}\n' "$R"
    else
        printf '{"thread": {"threadId": "%s", "status": "completed", "activeRunId": null, "latestRunId": "run:thread:t:ordinal:1"}, "messages": []}\n' "$R"
    fi
    exit 0
fi
in=$(cat; echo x); in=${in%x}
jlist "$@" || slow "$@"
safe "$in" || slow "$@"
esc "$in"
printf '{"argv": %s, "stdin": "%s"}\n' "$L" "$R" >> "$FAKE/t3_sends"
down=$FAKE/t3_down
if [ -e "$down" ]; then
    left=$(cat "$down"); left=${left# }; left=${left% }
    if [ "$left" != all ]; then
        case $left in ''|*[!0-9]*) slow "$@";; esac
        if [ "$left" -le 1 ]; then rm -f "$down"; else printf '%s' "$((left - 1))" > "$down"; fi
    fi
    echo "Could not reach the T3 Code server at http://127.0.0.1:3773. fetch failed" >&2
    exit 1
fi
if [ -e "$FAKE/t3_error" ]; then
    echo "Thread $3 was not found." >&2
    exit 1
fi
'''.replace("@BODY@", FAKE_T3_PY)

THREAD = "thread-7f3a"
# systemd-run, scripted. Off: no user manager (a CI runner, a kgate pod), so every call fails. Recording: logs argv, answers the
# probe, and does what `--scope` does (runs the command in place of itself).
FAKE_SYSTEMD_OFF = """#!/bin/sh
echo "systemd-run: Failed to connect to bus: No medium found" >&2
exit 1
"""
FAKE_SYSTEMD_SCOPE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.path.join(os.environ["FAKE"], "systemd_run"), "a") as f:
    f.write(json.dumps(args) + "\n")
assert "--expand-environment=no" in args, "without it systemd-run expands $VAR in the command (254-257, and always before 258 outside --scope)"
rest = args[args.index("--") + 1:]
if rest == ["true"]:
    sys.exit(0)
os.execvp(rest[0], rest)
'''
# systemctl, scripted for the slice check only: answers `show app-t3code-agents.slice --property=MemoryMax --value` from the file $FAKE/slice_memory_max.
FAKE_SYSTEMCTL = """#!/bin/sh
cat "$FAKE/slice_memory_max" 2>/dev/null || echo infinity
"""
FAKE_TOKEN = "ops_fake-token-for-tests-only"  # a stand-in service-account token; never a real one


def user_scopes_work():
    """True where `systemd-run --user --scope` really starts a scope (the Linux desktop), as the script's own probe asks."""
    run = shutil.which("systemd-run")
    if not run or not sys.platform.startswith("linux"):
        return False
    try:
        return subprocess.run([run, "--user", "--scope", "--quiet", "--collect", "--", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def until(condition, what, safety=120):
    """Returns once `condition()` is true. It is a wait on the thing itself, not on time: `safety` is only the stop for a test that would otherwise hang, and it fails loudly."""
    end = time.monotonic() + safety
    # safety-deadline: a condition that never comes fails the test, naming what it waited for
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"{what} did not happen within {safety} s")


def process_running(pid):
    """True while the process exists and is not a zombie. One that exits between the check and the read is gone: reading its stat then fails, and that is an answer, not an error."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def scope_active(unit):
    return subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit]).returncode == 0


PROBE = """import contextlib, io, runpy, sys
script, names = sys.argv[1], sys.argv[2:]
sys.argv = [script, "-h"]
try:
    with contextlib.redirect_stdout(io.StringIO()):
        runpy.run_path(script, run_name="__main__")
except SystemExit:
    pass
print(" ".join(n for n in names if n in sys.modules))
"""


class RunAndWake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.wait_for_watchers)  # runs before the folder is removed: no watcher is left writing into it
        root = Path(self.tmp.name)
        self.root = root
        self.fake = root / "fake"
        self.fake.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        (self.bin / "t3").write_text(FAKE_T3)
        (self.bin / "t3").chmod(0o755)
        self.systemd_off = root / "systemd-off"  # first on PATH by default: a host with no user manager, whatever the real one is
        self.systemd_off.mkdir()
        (self.systemd_off / "systemd-run").write_text(FAKE_SYSTEMD_OFF)
        (self.systemd_off / "systemd-run").chmod(0o755)
        self.state = root / "state"
        self.log = self.state / "run-and-wake/log.jsonl"
        env = {k: v for k, v in os.environ.items() if k not in ("T3CODE_THREAD_ID", "T3CODE_CLI_PATH", "OP_SERVICE_ACCOUNT_TOKEN") and not k.startswith("HEAVY_GATE_")}
        self.op_home = root / "op-home"  # HOME with no token file, so the real ~/.config is never read
        self.op_home.mkdir()
        self.path = env["PATH"]
        self.env = {**env, "PATH": f"{self.systemd_off}:{self.bin}:{self.path}", "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state),
                    "T3CODE_THREAD_ID": THREAD, "T3CODE_CLI_PATH": str(self.bin / "t3"), "HOME": str(self.op_home),
                    "RUN_AND_WAKE_COALESCE": "0"}  # the merge window is off unless a test turns it on, so a lone wake goes out at once

    # --- the scripted t3 ---
    def t3_sends(self):
        path = self.fake / "t3_sends"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def texts(self):
        return [send["stdin"] for send in self.t3_sends()]

    def thread_in_a_turn(self, answer="all"):
        """The scripted thread is in a turn for `answer` more asks ("all": until leave_the_turn)."""
        (self.fake / "t3_show_busy").write_text(str(answer))

    def leave_the_turn(self):
        (self.fake / "t3_show_busy").unlink()

    def t3_shows(self):
        path = self.fake / "t3_shows"
        return path.read_text().splitlines() if path.exists() else []

    # --- the script ---
    def launch(self, *cmd, env=None, timeout=20, script=SCRIPT):
        started = time.monotonic()
        result = subprocess.run([sys.executable, str(script), *cmd], env={**self.env, **(env or {})}, cwd=self.root,
                                text=True, capture_output=True, timeout=timeout)
        result.seconds = time.monotonic() - started
        return result

    def job_id(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        line = next(line for line in result.stdout.splitlines() if " job " in line)
        return line.split(" job ")[1].split()[0]

    def replay(self, job):
        """The job's records from the log alone, once it has a final wake or skip record. A test that needs the wake to come at once holds every timer
        the script has (merge window, busy poll, T3 retry) far above the safety stop, so a wake that waited for one would fail here."""
        mine = []

        def final():
            nonlocal mine
            records = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
            mine = [r for r in records if r["job"] == job]
            return bool(mine) and mine[-1]["event"] in ("wake", "skip")
        until(final, f"job {job} getting a final record")
        return mine

    def hold(self, name):
        gate = Hold(self.root / name)
        self.addCleanup(gate.close)
        return gate

    def held_job(self, name="release", then="echo released"):
        gate = self.hold(name)
        return ["sh", "-c", f"{gate.cmd}; {then}"], gate.release

    FAKE_TIME = {"PYTHONPATH": str(Path(__file__).resolve().parent / "fake_time")}  # see fake_time/sitecustomize.py

    def fake_clock(self, seconds):
        """Sets the launcher's clock. Returns the env that gives a launch that clock."""
        clock = self.root / "fake-monotonic"
        clock.write_text(str(seconds))
        self.set_clock = lambda value: clock.write_text(str(value))
        return {**self.FAKE_TIME, "FAKE_MONOTONIC": str(clock)}

    def token_file(self, token):
        path = self.op_home / ".config/agent-harness/op-service-token"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n")

    def assertReplay(self, records, *events):
        self.assertEqual([r["event"] for r in records], list(events))
        for r in records:
            self.assertRegex(r["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", "UTC time on every record")

    def wait_for_watchers(self):
        """Returns once no job's watcher is alive. A watcher holds jobs/<job>.lock until it has woken and removed it, and it is detached: the
        launching call returns while it still writes its records and runs the scripted t3. Removing the folder under it fails
        with "Directory not empty". Every test starts jobs, so this is the one place that waits for all of them."""
        jobs = self.state / "run-and-wake/jobs"
        for lock in sorted(jobs.glob("*.lock")) if jobs.is_dir() else []:
            try:
                fd = os.open(lock, os.O_RDONLY)
            except FileNotFoundError:
                continue  # the watcher finished and removed it
            try:
                until(lambda: self.lock_is_free(fd), f"the watcher of {lock.stem} finishing")
            finally:
                os.close(fd)

    @staticmethod
    def lock_is_free(fd):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    # --- the journey ---
    def test_returns_at_once_then_wakes_the_launching_session_once(self):
        cmd, release = self.held_job(then="echo job-output; exit 7")
        result = self.launch("--", *cmd, env=self.fake_clock(1000))
        job = self.job_id(result)
        self.assertEqual([r["event"] for r in self.records_of(job)], ["start"], "the launching call returns while the job still runs")
        self.assertIn(f"T3 thread {THREAD} gets one message tagged [run-and-wake k:{job}]", result.stdout)
        self.set_clock(1002)  # the job has run for two seconds
        release()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        start, end, wake = records
        self.assertEqual(start["cmd"], cmd)
        self.assertEqual([start["thread"], start["cwd"]], [THREAD, os.path.realpath(self.root)])
        self.assertNotIn("pane", start, "the start record no longer carries herdr fields")
        self.assertNotIn("session", start)
        self.assertIsInstance(start["pid"], int)
        self.assertEqual([end["exit"], end["signal"]], [7, None])
        self.assertGreaterEqual(end["duration_s"], 2)  # the fake clock moved two seconds while the job ran
        self.assertEqual(wake["result"], "sent")
        self.assertEqual(Path(start["output"]).read_text(), "job-output\n", "the job's output is in its output file")
        self.wait_for_watchers()  # the watcher has finished: nothing more can be sent
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1, "exactly one send, and never a second one")
        self.assertEqual(sends[0]["argv"], ["thread", "send", THREAD, "-"], "the message is read from stdin")
        text = sends[0]["stdin"]
        self.assertTrue(text.startswith(f"[run-and-wake k:{job}] job finished: exit 7 after 2s: "), text)
        self.assertIn(shlex.join(cmd), text)
        self.assertIn(f"Output: {start['output']}", text)
        self.assertRegex(text, r"\A[^\n]+\nJob: as %s at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\nSeat: as %s\Z" % (THREAD, THREAD),
                         "one line, then what the thread worked on when it started the job, for the cost reports")

    def test_exit_statuses_reach_the_session(self):
        cases = [(["true"], "exit 0", {"exit": 0, "signal": None}),
                 (["sh", "-c", "exit 75"], "exit 75", {"exit": 75, "signal": None}),
                 (["no-such-command-xyz"], "could not start", {"exit": 127})]
        for cmd, said, end in cases:
            with self.subTest(cmd=cmd):
                job = self.job_id(self.launch("--", *cmd))
                records = self.replay(job)
                self.assertReplay(records, "start", "end", "wake")
                self.assertEqual({k: records[1][k] for k in end}, end)
                text = next(t for t in self.texts() if f"k:{job}]" in t)
                self.assertIn(f"job finished: {said}", text)

    def test_the_job_gets_the_token_from_its_file_when_this_process_has_none(self):
        self.token_file(FAKE_TOKEN)
        probe = self.root / "probe"  # the job writes the token here: not to its output, so the job log holds none of it
        result = self.launch("--", "sh", "-c", f'printf %s "$OP_SERVICE_ACCOUNT_TOKEN" > {probe}')
        records = self.replay(self.job_id(result))
        self.assertEqual(probe.read_text(), FAKE_TOKEN)
        self.assertEqual(records[0]["op_token"], "file", "the replay says where the token came from, never its value")
        for text in (result.stdout, result.stderr, self.log.read_text(), Path(records[0]["output"]).read_text(), json.dumps(records)):
            self.assertNotIn(FAKE_TOKEN, text)

    def test_a_token_in_this_environment_is_passed_on_and_the_file_is_not_used(self):
        self.token_file(FAKE_TOKEN)
        probe = self.root / "probe"
        records = self.replay(self.job_id(self.launch("--", "sh", "-c", f'printf %s "$OP_SERVICE_ACCOUNT_TOKEN" > {probe}',
                                                       env={"OP_SERVICE_ACCOUNT_TOKEN": "ops_from-the-environment"})))
        self.assertEqual(probe.read_text(), "ops_from-the-environment")
        self.assertEqual(records[0]["op_token"], "env")
        self.assertNotIn(FAKE_TOKEN, json.dumps(records))

    def test_no_token_in_the_environment_or_the_file_means_the_job_has_none(self):
        probe = self.root / "probe"
        records = self.replay(self.job_id(self.launch("--", "sh", "-c", f'printf %s "${{OP_SERVICE_ACCOUNT_TOKEN-unset}}" > {probe}')))
        self.assertEqual(probe.read_text(), "unset")
        self.assertIsNone(records[0]["op_token"])
        self.assertEqual(records[-1]["event"], "wake")

    def test_a_start_does_not_import_traceback(self):
        # Importing it costs every start about 30 ms of CPU, and only a crashed watcher prints a traceback (the import sits in that handler).
        r = subprocess.run([sys.executable, "-c", PROBE, str(SCRIPT), "traceback"], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, ""), r.stderr)

    def test_the_job_sees_its_own_id_in_RUN_AND_WAKE_JOB(self):
        # kgate keys its record by it, so a record can be joined to this log by id
        out = self.root / "seen-id"
        job = self.job_id(self.launch("--", "sh", "-c", f'printf %s "$RUN_AND_WAKE_JOB" > {out}'))
        self.replay(job)
        self.assertEqual(out.read_text(), job)

    def test_a_killed_job_still_wakes(self):
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd)
        job = self.job_id(result)
        pid = int(result.stdout.split(", pid ")[1].split(",")[0])
        os.kill(pid, signal.SIGTERM)
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[1]["exit"], records[1]["signal"]], [None, "SIGTERM"])
        self.assertIn("job finished: killed by SIGTERM", self.texts()[0])

    def test_the_job_outlives_the_launching_process_group(self):
        # Pi ends a bash call by SIGKILLing its process group; the job must not die with it.
        cmd, release = self.held_job()
        shell = subprocess.Popen(["sh", "-c", f'{sys.executable} "$0" "$@"; exec cat', str(SCRIPT), "--", *cmd], env=self.env, cwd=self.root,  # cat reads the open pipe: the shell's group stays up until the test kills it
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(shell.wait)
        self.addCleanup(shell.stdin.close)
        until(lambda: self.log.exists() and self.log.read_text(), "the job's start record")
        job = json.loads(self.log.read_text().splitlines()[0])["job"]
        os.killpg(shell.pid, signal.SIGKILL)
        release()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual(records[1]["exit"], 0, "the job ran to its end after the launcher's group was killed")

    # --- a job outlives an idle T3 session: T3 (0.1.15 on) kills every process whose environment holds the agent CLI marker, or that is still a child of the CLI ---
    MARKER = "T3CODE_CLAUDE_CLI"

    def proc_environ(self, pid):
        return [entry.split("=", 1)[0] for entry in Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace").split("\0") if entry]

    def proc_stat(self, pid):
        """(ppid, sid) from /proc/<pid>/stat, read past the command name, which may hold spaces and brackets."""
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[1]), int(fields[3])

    def ancestors(self, pid):
        chain = []
        while pid > 1:
            pid = self.proc_stat(pid)[0]
            chain.append(pid)
        return chain

    def started_from_an_agent_session(self, env):
        """Launch a held job from a caller whose environment holds the agent marker, as in a T3 session; returns (job, the job's pid, the watcher's pid, what the job saw)."""
        cmd, release = self.held_job()
        self.addCleanup(release)
        result = self.launch("--", "sh", "-c", f'printf %s "${{{self.MARKER}-unset}}:$T3CODE_THREAD_ID" > {self.root}/seen; ' + cmd[2], env={**env, self.MARKER: "agent-uuid"})
        job = self.job_id(result)
        until(lambda: (self.root / "seen").exists(), "the job writing seen")
        start = json.loads(next(line for line in self.log.read_text().splitlines() if job in line))
        return job, start["pid"], start["watcher"], (self.root / "seen").read_text()

    def check_no_marker(self, env):
        job, job_pid, watcher, seen = self.started_from_an_agent_session(env)
        self.assertEqual(seen, f"unset:{THREAD}", "the job lacks the marker and keeps every other variable")
        for who, pid in (("job", job_pid), ("watcher", watcher)):
            self.assertNotIn(self.MARKER, self.proc_environ(pid), f"the {who} was started with the marker, so T3 would kill it: /proc/{pid}/environ is what T3 reads")

    def check_not_the_callers_child(self, env):
        job, job_pid, watcher, _ = self.started_from_an_agent_session(env)
        for who, pid in (("job", job_pid), ("watcher", watcher)):
            self.assertNotIn(os.getpid(), self.ancestors(pid), f"the {who} is still a descendant of the caller (the agent's CLI), which T3 also kills")
        self.assertEqual(self.proc_stat(watcher)[1], watcher, "the watcher leads its own session")
        self.assertNotEqual(self.proc_stat(job_pid)[1], self.proc_stat(os.getpid())[1])

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc, as T3 does")
    def test_the_job_and_watcher_carry_no_agent_marker(self):
        self.check_no_marker({})

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc, as T3 does")
    def test_the_job_and_watcher_carry_no_agent_marker_inside_a_systemd_scope(self):
        self.check_no_marker(self.scope_env())

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc, as T3 does")
    def test_the_job_and_watcher_are_not_the_callers_descendants(self):
        self.check_not_the_callers_child({})

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc, as T3 does")
    def test_the_job_and_watcher_are_not_the_callers_descendants_inside_a_systemd_scope(self):
        self.check_not_the_callers_child(self.scope_env())

    # --- seeded faults ---
    NO_TARGET = {"T3CODE_THREAD_ID": ""}

    def test_no_thread_waits_for_the_job_and_prints_its_result(self):
        """A caller nothing can wake (a Pi child T3 runs: no thread) gets the result in the same call, not a lost wake."""
        result = self.launch("--", "sh", "-c", "exit 3", env=self.NO_TARGET)
        self.assertIn("WARN: no T3CODE_THREAD_ID: nothing could wake you", result.stdout)
        self.assertEqual(result.returncode, 3, "the launcher exits with the job's status")
        job = next(line for line in result.stdout.splitlines() if " job " in line).split(" job ")[1].split()[0]
        self.assertIn("[run-and-wake k:%s]" % job, result.stdout, "the line the wake would carry is printed")
        events = [json.loads(l)["event"] for l in self.log.read_text().splitlines() if json.loads(l)["job"] == job]
        self.assertEqual(events[:2], ["start", "end"], "the job had ended when the launcher returned")
        self.assertEqual(sorted(events[2:]), ["read", "skip"], "the watcher's skip and the launcher's read, in either order")
        self.assertEqual([r["reason"] for r in self.records_of(job) if r["event"] == "skip"], ["no-thread"])
        self.assertEqual(self.t3_sends(), [], "nobody is messaged")

    def test_a_waiting_launcher_killed_with_its_process_group_leaves_the_job_running(self):
        """A caller's tool timeout kills the waiting launcher (and its process group): the job must finish anyway, and --wait must still get it."""
        done = self.root / "done"
        cmd, release = self.held_job(then=f"touch {done}")
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "--", *cmd],
                                env={**self.env, **self.NO_TARGET}, cwd=self.root, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        lines = []
        while not any("--wait" in line for line in lines):      # the job id and the --wait command come before the wait starts
            line = proc.stdout.readline()
            self.assertTrue(line, "the launcher printed its job id and the --wait command before waiting")
            lines.append(line)
        job = next(line for line in lines if " job " in line).split(" job ")[1].split()[0]
        self.assertIn("run-and-wake --wait %s" % job, "".join(lines))
        os.killpg(proc.pid, signal.SIGKILL)                     # the whole group the launcher started in
        proc.wait(timeout=10)
        release()  # the launcher and its group are dead; now the job may end
        until(done.exists, "the job running to its end after its launcher's process group was killed")
        waited = subprocess.run([sys.executable, str(SCRIPT), "--wait", job], env={**self.env, **self.NO_TARGET}, cwd=self.root,
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(waited.returncode, 0, waited.stderr)
        self.assertIn("[run-and-wake k:%s] job finished: exit 0" % job, waited.stdout)

    def read_records_until_final(self, safety=120):
        """The records the watcher writes to the log FIFO, read until a final wake or skip record. `safety` is only the stop for a hung test: it fails loudly.

        The reader opens the FIFO once, for reading and writing, and keeps it open: a record the watcher writes at any moment lands in the
        pipe and is read, none is lost. (A reader that reads to EOF, closes and reopens loses a record whose writer opens in the gap
        between the EOF and the close: the open succeeds because the reader is still there, and the close discards what it wrote.)
        Holding the write end too means there is no EOF to react to; the wait is on the descriptor becoming readable.
        """
        records, pending = [], b""
        fd = os.open(self.log, os.O_RDWR | os.O_NONBLOCK)  # opens at once; the watcher's blocked open of the log goes through
        try:
            while not (records and records[-1]["event"] in ("wake", "skip")):
                if not select.select([fd], [], [], safety)[0]:
                    self.fail(f"the watcher wrote no record for {safety} s: {records}")
                pending += os.read(fd, 65536)
                *lines, pending = pending.split(b"\n")      # whole lines only: a record is one write, but never trust a boundary
                records.extend(json.loads(line) for line in lines)
        finally:
            os.close(fd)
        return records

    def test_the_watcher_survives_the_launcher_dying_before_it_reports(self):
        # The watcher tells the launcher the job's pid. If Pi has already killed the launcher's process group, that report
        # fails; the job must still be watched to its end and woken. The log is a FIFO so the watcher is held at its first
        # record (the start record, written after the job starts and before the report) until the launcher is dead.
        self.log.parent.mkdir(parents=True)
        os.mkfifo(self.log)
        started = self.root / "started"
        gate = self.hold("release")
        release = gate.release
        cmd = ["sh", "-c", f"touch {started}; {gate.cmd}"]
        launcher = subprocess.Popen([sys.executable, str(SCRIPT), "--", *cmd], env=self.env, cwd=self.root,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        # Ready: the job runs, so the watcher has forked, left the launcher's session and started it. Its next step is the
        # start record, which blocks on the FIFO until a reader opens it; the report comes after that.
        until(started.exists, "the job starting")
        self.assertIsNone(launcher.poll(), "the launcher is still waiting for the report")
        os.killpg(launcher.pid, signal.SIGKILL)
        launcher.wait()
        release()
        records = self.read_records_until_final()
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual(records[1]["exit"], 0)
        self.assertEqual(len(self.t3_sends()), 1)

    def test_composes_with_heavy_gate_and_its_give_up_status(self):
        for name, body in GATE_FAKES.items():
            (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
            (self.bin / name).chmod(0o755)
        (self.bin / "heavy-gate").symlink_to(HEAVY_GATE)
        for key, value in {**GATE_QUIET, "pressure": "4"}.items():  # memory pressure stays critical: the gate gives up
            (self.fake / key).write_text(value + "\n")
        gate_env = {"HEAVY_GATE_LOCK": str(self.root / "gate.lock"), "HEAVY_GATE_PRIORITIES": str(self.root / "priorities"),
                    "HEAVY_GATE_SLOTS_FILE": str(self.root / "slots"), "HEAVY_GATE_CHECK_WINDOW": "1", "HEAVY_GATE_POLL": "1",
                    "WORKSTREAM_RANK_FILE": str(self.root / "rank")}
        # The gate's first pressure read holds until the test writes the release file, so the job cannot end before launch returns: a launch that
        # waited for its job would run into its own 20 s timeout. A condition, not a clock (a 1.5 s bar failed at 1.513 s in a loaded pod).
        gate = self.hold("release")
        release = gate.release
        (self.fake / "on_pressure").write_text(gate.cmd + "\n")
        result = self.launch("--", "heavy-gate", "--wait", "1", "--", "echo", "never-runs", env=gate_env)
        job = self.job_id(result)
        logged = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        self.assertNotIn("end", [r["event"] for r in logged if r["job"] == job], "launch returned before its job ended")
        release()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual(records[1]["exit"], 75)
        self.assertIn("job finished: exit 75", self.texts()[0])
        output = Path(records[0]["output"]).read_text()
        self.assertIn("[heavy-gate] WARN: still refused", output, "the gate's own messages are in the job output")
        self.assertNotIn("never-runs", output.splitlines(), "the gated command never ran")

    # --- the wake is one `t3 thread send` ---
    def t3_env(self, **extra):
        return {"T3CODE_THREAD_ID": THREAD, "T3CODE_CLI_PATH": str(self.bin / "t3"), **extra}

    def test_a_t3_thread_is_woken_with_the_same_text(self):
        cmd, release = self.held_job(then="echo job-output; exit 7")
        result = self.launch("--", *cmd, env=self.t3_env(**self.fake_clock(1000)))
        job = self.job_id(result)
        self.assertIn(f"T3 thread {THREAD} gets one message tagged [run-and-wake k:{job}]", result.stdout)
        self.assertNotIn("WARN", result.stdout)
        self.set_clock(1001)  # the job has run for one second
        release()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual(records[0]["thread"], THREAD)
        spec = importlib.util.spec_from_file_location("stop_running_jobs", HOOK)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        command = hook.run_and_wake_wait_hint(job).split("`")[1]  # the wait the Stop hook names for this job
        self.assertEqual(command, f"run-and-wake --wait {job}")
        self.assertIn(f"wait with `{command}` in Bash", result.stdout, "the caller is told how to wait, with the hook's command")
        self.assertIn("You can end your turn", result.stdout)
        self.assertNotIn("Stop hook", result.stdout)
        self.assertIn("t3_background_wait", result.stdout)
        self.assertEqual([records[-1]["target"], records[-1]["result"]], ["t3", "sent"])
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1, "exactly one send")
        self.assertEqual(sends[0]["argv"], ["thread", "send", THREAD, "-"], "the message is read from stdin")
        text = sends[0]["stdin"]
        self.assertTrue(text.startswith(f"[run-and-wake k:{job}] job finished: exit 7 after 1s: "), text)
        self.assertIn(shlex.join(cmd), text)
        self.assertIn(f"Output: {records[0]['output']}", text)

    def test_the_work_profile_still_names_its_stop_hook(self):
        result = self.launch("--", "true", env=self.t3_env(), script=bin_render.script("run-and-wake", bin_render.WORK))
        self.replay(self.job_id(result))
        self.assertNotIn("\n", self.t3_sends()[0]["stdin"], "no cost reports there, so its message stays one line")
        self.assertIn("The Stop hook refuses to stop while the job runs.", result.stdout)

    def test_the_t3_cli_defaults_to_the_one_in_home(self):
        home = self.root / "home"
        (home / ".t3/bin").mkdir(parents=True)
        (home / ".t3/bin/t3").symlink_to(self.bin / "t3")
        env = self.t3_env(HOME=str(home), T3CODE_CLI_PATH="")
        records = self.replay(self.job_id(self.launch("--", "true", env=env)))
        self.assertEqual([records[-1]["target"], records[-1]["result"]], ["t3", "sent"])
        self.assertEqual(len(self.t3_sends()), 1)

    def test_a_failed_t3_send_is_logged_and_not_retried(self):
        (self.fake / "t3_error").write_text("")
        records = self.replay(self.job_id(self.launch("--", "true", env=self.t3_env())))
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[-1]["target"], records[-1]["result"]], ["t3", "failed"])
        self.assertEqual(records[-1]["error"], f"exit 1: Thread {THREAD} was not found.", "the server answered and refused: that is not retried")
        self.wait_for_watchers()  # the watcher gave up: nothing can send again
        self.assertEqual(len(self.t3_sends()), 1, "one attempt per job")

    def test_a_missing_t3_cli_is_logged_as_a_failed_wake(self):
        records = self.replay(self.job_id(self.launch("--", "true", env=self.t3_env(T3CODE_CLI_PATH=str(self.root / "nope")))))
        self.assertEqual([records[-1]["target"], records[-1]["result"]], ["t3", "failed"])
        self.assertIn("t3-missing", records[-1]["error"])

    def test_herdr_variables_in_the_environment_change_nothing(self):
        # Before herdr support was removed a pane with its Pi session won over the thread; now the thread is the only wake target.
        job = self.job_id(self.launch("--", "true", env={"HERDR_PANE_ID": "w1A:p5", "PI_SESSION_FILE": "/sessions/launching.jsonl"}))
        records = self.replay(job)
        self.assertEqual([records[-1]["target"], records[-1]["result"]], ["t3", "sent"])
        self.assertEqual([s["argv"][2] for s in self.t3_sends()], [THREAD])

    def test_a_job_whose_processes_linux_ended_for_memory_says_so(self):
        spec = importlib.machinery.SourceFileLoader("run_and_wake_mod", str(SCRIPT))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("run_and_wake_mod", spec))
        spec.exec_module(mod)
        own, group = self.root / "own-cgroup", self.root / "cgroup/user.slice/job.scope"
        group.mkdir(parents=True)
        own.write_text("0::/user.slice/job.scope\n")
        read = lambda: mod.ended_for_memory(str(own), str(self.root / "cgroup"))
        self.assertEqual(read(), 0, "no such file")
        for text, want in (("low 0\nhigh 9\nmax 4\noom 2\noom_kill 0\noom_group_kill 0\n", 0), ("oom 2\noom_kill 3\noom_group_kill 0\n", 3), ("oom_kill x\n", 0)):
            (group / "memory.events").write_text(text)
            self.assertEqual(read(), want, text)
        said = mod.status_of({"exit": 1, "signal": None, "ended_for_memory": 3})
        self.assertIn("exit 1 (memory ran out: Linux ended 3 of its processes", said)
        self.assertEqual(mod.status_of({"exit": 1, "signal": None}), "exit 1")

    def test_a_wait_says_that_memory_ran_out(self):
        result = self.launch("--", "true")
        job = self.job_id(result)
        self.replay(job)
        lines = self.log.read_text().splitlines()
        self.log.write_text("".join(json.dumps({**r, "ended_for_memory": 2} if r["event"] == "end" and r["job"] == job else r) + "\n" for r in map(json.loads, lines)))
        self.assertIn("memory ran out: Linux ended 2 of its processes", self.launch("--wait", job).stdout)

    # --- a job outlives the systemd scope of the session that started it (T3 stops a Claude session's scope, killing its cgroup) ---
    def scope_env(self):
        (self.root / "systemd-scope").mkdir()
        (self.root / "systemd-scope/systemd-run").write_text(FAKE_SYSTEMD_SCOPE)
        (self.root / "systemd-scope/systemd-run").chmod(0o755)
        (self.root / "systemd-scope/systemctl").write_text(FAKE_SYSTEMCTL)
        (self.root / "systemd-scope/systemctl").chmod(0o755)
        (self.fake / "slice_memory_max").write_text("29139927040\n")  # T3 has set its agents slice's limit (the default for these tests)
        return {"PATH": f"{self.root / 'systemd-scope'}:{self.bin}:{self.path}"}

    def systemd_calls(self):
        path = self.fake / "systemd_run"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_with_a_user_manager_the_job_runs_in_its_own_scope(self):
        result = self.launch("--", "sh", "-c", "echo $PWD > seen; echo $T3CODE_THREAD_ID >> seen", env={**self.scope_env(), **self.t3_env()})
        job = self.job_id(result)
        records = self.replay(job)
        probe, scoped = self.systemd_calls()
        head = ["--user", "--scope", "--quiet", "--collect", "--expand-environment=no", "--property=OOMPolicy=continue", "--slice=app-t3code-agents.slice"]
        self.assertEqual(probe, [*head, "--", "true"], "it asks first, as an exec cannot fall back, with the same placement")
        self.assertEqual(scoped[:7], head, "T3's agents slice: its memory limit and CPU weight apply to the job")
        self.assertEqual(scoped[7], f"--unit=run-and-wake-{job}", "the scope is named after the job")
        self.assertEqual(scoped[scoped.index("--") + 3 :], ["--scoped", job, "sh", "-c", "echo $PWD > seen; echo $T3CODE_THREAD_ID >> seen"])  # as typed: systemd-run is told not to expand
        self.assertEqual(records[0]["scope"], f"run-and-wake-{job}.scope", "the start record names the scope")
        self.assertIn("slice", records[0], "and the slice the kernel put it in (read from /proc; the fake systemd-run puts nothing anywhere)")
        self.assertIn(f"scope run-and-wake-{job}.scope in ", result.stdout)
        self.assertEqual((self.root / "seen").read_text().split(), [str(self.root), THREAD], "cwd and environment carry into the scope")
        self.assertEqual(len(self.t3_sends()), 1, "one wake, as before")

    def memory_limit_args(self, args):
        return sorted(a for a in args if a.startswith(("--property=Memory", "--slice")))

    def test_the_scope_goes_in_the_agents_slice_only_when_that_slice_has_a_memory_limit(self):
        env = self.scope_env()
        (self.fake / "slice_memory_max").write_text("infinity\n")  # T3 has not run since boot: the slice is absent or unlimited
        self.replay(self.job_id(self.launch("--", "true", env=env)))
        probe, scoped = self.systemd_calls()
        for call in (probe, scoped):
            limits = self.memory_limit_args(call)
            self.assertEqual([a.rsplit("=", 1)[0] for a in limits], ["--property=MemoryHigh", "--property=MemoryMax"], "no agents slice: the limits go on the scope")
            high, top = (int(a.rsplit("=", 1)[1]) for a in limits)
            self.assertTrue(0 < high <= top < 1 << 50)
        self.assertEqual(self.memory_limit_args(probe), self.memory_limit_args(scoped), "the probe asks for what the exec will use")

    def test_no_systemctl_means_the_scope_carries_the_limits(self):
        env = self.scope_env()
        (self.root / "systemd-scope/systemctl").unlink()
        bare = self.root / "systemd-scope"
        for name in ("python3", "sh", "sleep", "true"):
            (bare / name).symlink_to(shutil.which(name))
        (bare / "t3").symlink_to(self.bin / "t3")
        self.replay(self.job_id(self.launch("--", "true", env={"PATH": str(bare)})))
        self.assertEqual([a.rsplit("=", 1)[0] for a in self.memory_limit_args(self.systemd_calls()[1])], ["--property=MemoryHigh", "--property=MemoryMax"])

    def test_dollars_in_the_job_reach_it_as_typed(self):
        # systemd-run expands $VAR and ${VAR} in the command's arguments (in --scope mode before 258): the launcher turns that off
        seen = self.root / "seen"
        probe = f"import sys; open({str(seen)!r}, 'w').write(repr(sys.argv[1:]))"
        args = ["$HOME", "${NOPE-dflt}", "$$", "a $x b", "100%"]
        self.replay(self.job_id(self.launch("--", sys.executable, "-c", probe, *args, env=self.scope_env())))
        self.assertEqual(seen.read_text(), repr(args))

    @unittest.skipUnless(user_scopes_work(), "needs a systemd user manager (not a CI runner or the work Mac)")
    def test_dollars_in_the_job_reach_it_as_typed_through_the_real_systemd_run(self):
        seen = self.root / "seen"
        probe = f"import sys; open({str(seen)!r}, 'w').write(repr(sys.argv[1:]))"
        args = ["$HOME", "${NOPE-dflt}", "$$", "a $x b", "100%"]
        env = {"PATH": f"{self.bin}:{self.path}"}  # the real systemd-run
        self.replay(self.job_id(self.launch("--", sys.executable, "-c", probe, *args, env=env)))
        self.assertEqual(seen.read_text(), repr(args))

    def test_a_scoped_launch_is_one_launch_with_one_job_id(self):
        job = self.job_id(self.launch("--", "true", env=self.scope_env()))
        self.replay(job)
        self.assertEqual(len([line for line in self.log.read_text().splitlines() if '"start"' in line]), 1)

    def test_without_a_user_manager_the_job_runs_as_before(self):
        # systemd-run exists but cannot start a scope (a CI runner, a kgate pod): the probe fails and nothing is exec'd
        job = self.job_id(self.launch("--", "true"))
        records = self.replay(job)
        self.assertIsNone(records[0]["scope"])
        self.assertEqual([r["event"] for r in records], ["start", "end", "wake"])

    def test_without_systemd_run_the_job_runs_as_before(self):
        # the work Mac: no systemd-run on PATH at all
        bare = self.root / "bare"
        bare.mkdir()
        for name in ("python3", "sh", "sleep", "true"):
            (bare / name).symlink_to(shutil.which(name))
        (bare / "t3").symlink_to(self.bin / "t3")
        result = self.launch("--", "true", env={"PATH": str(bare)})
        records = self.replay(self.job_id(result))
        self.assertIsNone(records[0]["scope"])
        self.assertNotIn("scope run-and-wake", result.stdout)
        self.assertEqual([r["event"] for r in records], ["start", "end", "wake"])

    @unittest.skipUnless(user_scopes_work(), "needs a systemd user manager (not a CI runner or the work Mac); the live proof covers it")
    def test_the_job_finishes_and_wakes_after_the_session_scope_is_stopped(self):
        # The real thing, with a scope of our own standing in for T3's t3code-claude-<id>.scope. A holder keeps it populated
        # so the stop has something to kill, as T3's does.
        outer = f"raw-test-outer-{secrets.token_hex(3)}"
        cmd, release = self.held_job()
        env = {**self.env, "PATH": f"{self.bin}:{self.path}"}  # the real systemd-run
        holder = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={outer}", "--", "sh", "-c",
                                   'python3 "$0" "$@"; exec cat', str(SCRIPT), "--", *cmd],  # cat reads the open pipe: the scope stays populated until the stop
                                  env=env, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(holder.stdin.close)
        self.addCleanup(lambda: subprocess.run(["systemctl", "--user", "stop", f"{outer}.scope"], capture_output=True))
        self.addCleanup(holder.wait)
        until(lambda: self.log.exists() and self.log.read_text(), "the job's start record")
        job = json.loads(self.log.read_text().splitlines()[0])["job"]
        self.addCleanup(lambda: (release(), subprocess.run(["systemctl", "--user", "stop", f"run-and-wake-{job}.scope"], capture_output=True)))
        self.assertTrue(scope_active(f"{outer}.scope"))
        subprocess.run(["systemctl", "--user", "stop", f"{outer}.scope"], check=True)  # what T3 does when it releases the session
        self.assertFalse(scope_active(f"{outer}.scope"), "the session's scope is gone")
        release()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual(records[1]["exit"], 0, "the job ran to its end after the session's scope was stopped")
        self.assertEqual(len(self.t3_sends()), 1)
        self.assertTrue(records[0]["slice"].endswith(".slice"), "the start record shows the slice the scope landed in")

    # --- a stop that signals the watcher as well as the job ---
    @staticmethod
    def group_gone(group):
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        return False

    @staticmethod
    def kill_group_quietly(group):
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def watcher_of(self, result):
        pid = int(result.stdout.split(", pid ")[1].split(",")[0])
        with open(f"/proc/{pid}/stat") as stat:
            return pid, int(stat.read().rsplit(")", 1)[1].split()[1])  # the job's parent is the watcher

    @unittest.skipUnless(os.path.isdir("/proc"), "reads the watcher's pid from /proc")
    def test_a_signal_to_the_whole_group_still_ends_in_an_end_record_and_a_wake(self):
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd)
        job = self.job_id(result)
        _, watcher = self.watcher_of(result)
        os.killpg(watcher, signal.SIGTERM)  # the watcher is its session's leader: this is the job and the watcher together
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[1]["exit"], records[1]["signal"]], [None, "SIGTERM"])
        self.assertIn("job finished: killed by SIGTERM", self.texts()[0])

    @unittest.skipUnless(os.path.isdir("/proc"), "reads the watcher's pid from /proc")
    def test_a_signal_to_the_watcher_alone_is_passed_to_the_job(self):
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd)
        job = self.job_id(result)
        _, watcher = self.watcher_of(result)
        os.kill(watcher, signal.SIGHUP)
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[1]["exit"], records[1]["signal"]], [None, "SIGHUP"])

    def test_stop_during_job_launch(self):
        from procscan import stop_at_launch
        watcher = stop_at_launch(SCRIPT, self.root / "watcher")
        job = self.job_id(self.launch("--", sys.executable, "-c", "import signal; signal.alarm(3); signal.pause()", script=watcher))
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual(records[1]["signal"], "SIGTERM")
        self.assertEqual(records[1]["stopped"], ["SIGTERM"])

    def test_the_job_does_not_inherit_the_watchers_signal_handling(self):
        # the watcher must not ignore TERM/HUP/INT for its job (SIG_IGN would survive exec)
        seen = self.root / "seen"
        probe = ("import signal; print([signal.getsignal(s) is signal.SIG_IGN for s in "
                 f"(signal.SIGTERM, signal.SIGHUP, signal.SIGINT)], file=open({str(seen)!r}, 'w'))")
        job = self.job_id(self.launch("--", sys.executable, "-c", probe))
        self.replay(job)
        self.assertEqual(seen.read_text().strip(), "[False, False, False]")

    def test_a_signal_ignored_at_launch_stays_ignored_for_the_job(self):
        # `nohup run-and-wake …`: SIGHUP ignored on the way in is ignored by the job, as before the watcher forwarded signals
        seen = self.root / "seen"
        probe = f"import signal; print(signal.getsignal(signal.SIGHUP) is signal.SIG_IGN, file=open({str(seen)!r}, 'w'))"
        result = subprocess.run([sys.executable, str(SCRIPT), "--", sys.executable, "-c", probe], env=self.env, cwd=self.root, text=True,
                                capture_output=True, timeout=20, preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        self.replay(self.job_id(result))
        self.assertEqual(seen.read_text().strip(), "True")

    def test_a_job_killed_with_sigkill_gets_an_end_record_with_the_signal(self):
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd)
        job = self.job_id(result)
        os.kill(int(result.stdout.split(", pid ")[1].split(",")[0]), signal.SIGKILL)
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[1]["exit"], records[1]["signal"]], [None, "SIGKILL"])
        self.assertIn("job finished: killed by SIGKILL", self.texts()[0])

    # --- a host restart, or T3 down when the job ends: the wake is delivered, once, when T3 is back ---
    def recover(self, **extra):
        return subprocess.run([sys.executable, str(SCRIPT), "--recover"], env={**self.env, **self.t3_env(), "RUN_AND_WAKE_T3_RETRY": "0.05:1", **extra},
                              cwd=self.root, text=True, capture_output=True, timeout=30)

    def seed(self, job, boot, *, end=None, wake=None, thread=THREAD, pane=None, pid=4242, start_ts="2026-11-15T18:05:02.470Z"):
        """Append a job's records as an earlier run of this script left them (a foreign boot id is a host restart). `pane` writes the herdr fields older versions put on `start`."""
        self.log.parent.mkdir(parents=True, exist_ok=True)
        records = [{"ts": start_ts, "job": job, "event": "start", "cmd": ["amz-check.sh", "plus3h"], "cwd": "/w", **({"pane": pane, "session": "/sessions/old.jsonl"} if pane else {}),
                    "thread": thread, "pid": pid, "output": f"/o/{job}.log", "op_token": None, "scope": f"run-and-wake-{job}.scope",
                    "slice": "app-t3code-agents.slice", **({"boot": boot} if boot else {})}]
        if end:
            records.append({"ts": "2026-11-15T19:46:25.454Z", "job": job, "event": "end", "duration_s": 6083.0, "signal": None, "exit": None, **end})
        if wake:
            records.append({"ts": "2026-11-15T19:46:26.705Z", "job": job, "event": "wake", "target": "t3", "duration_s": 1.2, **wake})
        with open(self.log, "a") as f:
            f.writelines(json.dumps(r) + "\n" for r in records)

    def records_of(self, job):
        return [json.loads(line) for line in self.log.read_text().splitlines() if json.loads(line)["job"] == job]

    def boot_started(self):
        btime = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(btime))

    LINUX_BOOT = unittest.skipUnless(os.path.exists("/proc/sys/kernel/random/boot_id"), "--recover works from the Linux boot id")
    ELSEWHERE = "00000000-0000-0000-0000-000000000000"
    DOWN = "Could not reach the T3 Code server at http://127.0.0.1:3773. fetch failed"

    @LINUX_BOOT
    def test_the_start_record_names_the_boot(self):
        records = self.replay(self.job_id(self.launch("--", "true", env=self.t3_env())))
        self.assertEqual(records[0]["boot"], Path("/proc/sys/kernel/random/boot_id").read_text().strip())

    def test_t3_down_for_a_few_tries_still_gets_one_wake(self):
        (self.fake / "t3_down").write_text("2")  # the first two sends find no server: T3 is restarting
        records = self.replay(self.job_id(self.launch("--", "true", env=self.t3_env(RUN_AND_WAKE_T3_RETRY="0.1:20"))))
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[-1]["result"], records[-1]["attempts"]], ["sent", 3])
        sends = self.t3_sends()
        self.assertEqual(len(sends), 3)
        self.assertEqual(len({s["stdin"] for s in sends}), 1, "the same text each try")

    def test_a_refused_send_is_not_retried_even_with_a_window(self):
        (self.fake / "t3_error").write_text("")
        records = self.replay(self.job_id(self.launch("--", "true", env=self.t3_env(RUN_AND_WAKE_T3_RETRY="0.05:20"))))
        self.assertEqual(records[-1]["result"], "failed")
        self.wait_for_watchers()  # it has recorded the failure and gone, so no retry can follow
        self.assertEqual(len(self.t3_sends()), 1)

    @LINUX_BOOT
    def test_t3_down_past_the_window_leaves_a_failed_wake_that_recover_delivers_once(self):
        (self.fake / "t3_down").write_text("all")
        job = self.job_id(self.launch("--", "sh", "-c", "exit 3", env=self.t3_env(RUN_AND_WAKE_T3_RETRY="0.05:0.3")))
        records = self.replay(job)
        self.assertEqual([records[-1]["result"], records[-1]["error"]], ["failed", f"exit 1: {self.DOWN}"])
        self.assertGreater(records[-1].get("attempts", 1), 1, "the wake was tried again before it gave up")
        before = len(self.t3_sends())
        (self.fake / "t3_down").unlink()  # T3 is back
        done = self.recover()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        sent = self.t3_sends()[before:]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["argv"], ["thread", "send", THREAD, "-"])
        self.assertTrue(sent[0]["stdin"].startswith(f"[run-and-wake k:{job}] job finished: exit 3 after "), sent[0]["stdin"])
        self.assertIn("delivered late", sent[0]["stdin"])
        last = self.records_of(job)[-1]
        self.assertEqual([last["event"], last["result"], last["recover"]], ["wake", "sent", True])
        self.recover()
        self.assertEqual(len(self.t3_sends()), before + 1, "a second recover sends nothing")

    def test_a_stopped_job_makes_one_attempt_and_does_not_hold_a_shutdown_up(self):
        # The shutdown sends ONE SIGTERM, while the job runs. Once the job is gone the watcher must not sit retrying (with a 10 minute window)
        # until the scope's stop timeout kills it: it tries once, records the failure and exits; --recover owes the wake.
        (self.fake / "t3_down").write_text("all")
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.t3_env(RUN_AND_WAKE_T3_RETRY="0.2:600"))
        job = self.job_id(result)
        group = os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0]))
        os.killpg(group, signal.SIGTERM)
        records = self.replay(job)  # the retry window is 600 s: a watcher that retried would still be waiting when the safety stop fails the test
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[-1]["result"], records[-1].get("attempts")], ["failed", None], "one attempt, no waiting")
        self.addCleanup(self.kill_group_quietly, group)
        until(lambda: self.group_gone(group), "the watcher ending after its one attempt")

    def test_a_watcher_killed_while_waiting_for_t3_leaves_the_wake_owed(self):
        (self.fake / "t3_down").write_text("all")
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.t3_env(RUN_AND_WAKE_T3_RETRY="0.2:600"))
        job = self.job_id(result)
        pid = int(result.stdout.split(", pid ")[1].split(",")[0])
        group = os.getpgid(pid)
        self.addCleanup(self.kill_group_quietly, group)
        os.kill(pid, signal.SIGKILL)  # the job ends; the watcher is retrying a send that cannot succeed
        until(lambda: len(self.t3_sends()) >= 2, "the watcher retrying the send")
        os.killpg(group, signal.SIGTERM)  # a stop now ends the waiting watcher at once (its handlers are back to default)
        until(lambda: self.group_gone(group), "the watcher ending on SIGTERM")
        self.assertEqual([r["event"] for r in self.records_of(job)], ["start", "end"], "killed mid-wait: no wake record")

    @LINUX_BOOT
    def test_a_job_cut_off_by_a_restart_is_woken_with_the_did_not_finish_text(self):
        # The incident: the host reboots, scope stop sends SIGTERM, the wake finds T3 gone, the host comes back. Seed what that left behind.
        self.seed("20261115T180502Z-57edd4", self.ELSEWHERE, end={"signal": "SIGTERM", "stopped": ["SIGTERM"]},
                  wake={"result": "failed", "error": f"exit 1: {self.DOWN}"})
        self.seed("20261115T200510Z-60a37c", self.ELSEWHERE)  # started, never ended: the watcher was killed too
        done = self.recover()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        texts = {s["stdin"].split("]")[0]: s["stdin"] for s in self.t3_sends()}
        restarted = f"the host restarted at {self.boot_started()} and the job was killed. Rerun it; this is not a result."
        self.assertEqual(sorted(texts), ["[run-and-wake k:20261115T180502Z-57edd4", "[run-and-wake k:20261115T200510Z-60a37c"])
        for job, text in ((j[len("[run-and-wake k:"):], t) for j, t in texts.items()):
            self.assertIn(f"[run-and-wake k:{job}] job did NOT finish: {restarted}", text)
            self.assertNotIn("job finished", text)
            self.assertIn("amz-check.sh plus3h", text)
            self.assertIn(f"Partial output: /o/{job}.log", text)
            self.assertRegex(text, r"\A[^\n]+\nJob: as %s at 2026-11-15T[\d:.]+Z\nSeat: as %s\Z" % (THREAD, THREAD), "the job it had when the command started, not at the restart")
        self.assertIn("an end at 2026-11-15T19:46:25.454Z (killed by SIGTERM), is not a result either", texts["[run-and-wake k:20261115T180502Z-57edd4"])
        self.assertNotIn("is not a result either", texts["[run-and-wake k:20261115T200510Z-60a37c"], "no status was written, so none is quoted")
        no_end = self.records_of("20261115T200510Z-60a37c")
        self.assertEqual([r["event"] for r in no_end], ["start", "end", "wake"])
        self.assertEqual([no_end[1]["error"], no_end[1]["recovered"], no_end[1]["exit"]], ["host-restarted", True, None])
        self.assertEqual([no_end[2]["result"], no_end[2]["recover"]], ["sent", True])

    @LINUX_BOOT
    def test_a_shutdown_exit_status_is_never_passed_off_as_a_result(self):
        # f2796c as the log has it (21:02:33.579Z, with the SIGTERM ends at .38): a `bash -c "kgate ...; echo exit $?"` wrapper whose inner job died
        # first, so it exited 0 with no signal and no `stopped`. Its end record says exit 0; the job did not finish.
        self.seed("20261115T204024Z-f2796c", self.ELSEWHERE, end={"exit": 0})
        self.recover()
        (text,) = [s["stdin"] for s in self.t3_sends()]
        self.assertIn("job did NOT finish", text)
        self.assertIn("(exit 0), is not a result either", text)
        self.assertNotIn("job finished", text)

    @LINUX_BOOT
    def test_an_earlier_boot_job_is_never_sent_as_a_result_even_when_its_wake_only_found_t3_down(self):
        self.seed("20261115T170000Z-aaaaaa", self.ELSEWHERE, end={"exit": 0, "duration_s": 61.0}, wake={"result": "failed", "error": f"exit 1: {self.DOWN}"})
        self.recover()
        (text,) = [s["stdin"] for s in self.t3_sends()]
        self.assertIn("job did NOT finish", text)
        self.assertNotIn("job finished", text)

    @LINUX_BOOT
    def test_recover_leaves_alone_what_it_does_not_owe(self):
        here = Path("/proc/sys/kernel/random/boot_id").read_text().strip() if os.path.exists("/proc/sys/kernel/random/boot_id") else self.ELSEWHERE
        self.seed("old-record", None)  # before the boot field: never replayed
        self.seed("pane-job", self.ELSEWHERE, thread=None, pane="w1:p1")  # a Pi pane died with the host
        self.seed("still-running", here)  # this boot, no end: alive
        self.seed("delivered", self.ELSEWHERE, end={"exit": 0}, wake={"result": "sent"})
        self.seed("refused", self.ELSEWHERE, end={"exit": 0}, wake={"result": "failed", "error": f"exit 1: Thread {THREAD} was not found."})
        self.seed("skipped", self.ELSEWHERE, end={"exit": 0})
        with open(self.log, "a") as f:
            f.write(json.dumps({"ts": "2026-11-15T19:46:26.705Z", "job": "skipped", "event": "skip", "reason": "pane-gone"}) + "\n")
        before = self.log.read_text()
        done = self.recover()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.t3_sends(), [])
        self.assertEqual(self.log.read_text(), before, "nothing is written either")

    @LINUX_BOOT
    def test_recover_exits_1_and_keeps_the_debt_when_t3_never_comes_back(self):
        self.seed("20261115T200510Z-60a37c", self.ELSEWHERE)
        (self.fake / "t3_down").write_text("all")
        self.assertEqual(self.recover().returncode, 1)
        (self.fake / "t3_down").unlink()
        self.assertEqual(self.recover().returncode, 0, "the next run delivers it")
        delivered = [r for r in self.records_of("20261115T200510Z-60a37c") if r["event"] == "wake" and r["result"] == "sent"]
        self.assertEqual(len(delivered), 1, "delivered once, after the failed run left it owed")

    @LINUX_BOOT
    def test_the_real_path_a_stopped_job_whose_wake_could_not_be_sent_is_recovered_after_a_restart(self):
        # A real job and watcher; the stop reaches both (as a scope stop does); T3 is down; then "the host restarts" (the boot id on the
        # records changes) and T3 is back: recover tells the thread the job did not finish.
        (self.fake / "t3_down").write_text("all")
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.t3_env(RUN_AND_WAKE_T3_RETRY="0.05:0.3"))
        job = self.job_id(result)
        os.killpg(os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0])), signal.SIGTERM)
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual([records[1]["signal"], records[1]["stopped"]], ["SIGTERM", ["SIGTERM"]])
        self.assertEqual(records[2]["result"], "failed")
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        for r in lines:
            if r["event"] == "start" and r["job"] == job:
                r["boot"] = self.ELSEWHERE
        self.log.write_text("".join(json.dumps(r) + "\n" for r in lines))
        (self.fake / "t3_down").unlink()
        before = len(self.t3_sends())
        self.assertEqual(self.recover().returncode, 0)
        (sent,) = self.t3_sends()[before:]
        text = sent["stdin"]
        self.assertIn(f"[run-and-wake k:{job}] job did NOT finish: the host restarted at {self.boot_started()}", text)
        self.assertIn("(killed by SIGTERM), is not a result either", text)

    def test_a_malformed_retry_setting_warns_and_the_default_is_used(self):
        for setting in ("garbage", "5", "x:y", "0:10", "-1:5"):
            with self.subTest(setting=setting):
                result = self.launch("--", "true", env=self.t3_env(RUN_AND_WAKE_T3_RETRY=setting))
                self.assertIn(f"WARN: RUN_AND_WAKE_T3_RETRY={setting!r} is not <interval>:<window>", result.stderr)
                self.assertEqual(self.replay(self.job_id(result))[-1]["result"], "sent", "the job still runs and wakes")

    @LINUX_BOOT
    def test_a_log_line_that_is_json_but_not_a_record_is_skipped_by_recover(self):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text('[1, 2]\n"text"\nnull\n3\n{"job": 7, "event": "start"}\n{"no": "job"}\n{"job": "j", "event": 5}\n')
        self.seed("20261115T200510Z-60a37c", self.ELSEWHERE)
        done = self.recover()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("job did NOT finish", self.t3_sends()[0]["stdin"], "the real record after the odd lines is still recovered")

    # --- wakes that say nothing new: dropped (waited, cancelled) or merged (a burst) ---
    def wait_for(self, job, timeout=20):
        """`--wait` run from the session the T3 jobs were started in (the owner)."""
        return subprocess.run([sys.executable, str(SCRIPT), "--wait", job], env={**self.env, **self.t3_env()}, cwd=self.root, text=True, capture_output=True, timeout=timeout)

    def wait_until_blocked(self, job):
        """Returns once a `--wait` process holds the job's wait lock, the state the watcher reads as "the session already has the result". Release a held job only after this:
        a fixed sleep lets a loaded runner end the job before its waiter has started, and then the wake goes out and no `skip` is written."""
        lock = self.state / f"run-and-wake/jobs/{job}.wait"

        def held():
            try:
                fd = os.open(lock, os.O_RDONLY)
            except OSError:
                return False
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True  # held: the waiter is blocked on the job
            finally:
                os.close(fd)
            return False
        until(held, f"a --wait taking the wait lock of job {job}")

    def final_records(self, job, event):
        """The job's records once one of `event` is in the log."""
        mine = []

        def has_event():
            nonlocal mine
            mine = [r for r in (json.loads(line) for line in self.log.read_text().splitlines()) if r["job"] == job] if self.log.exists() else []
            return any(r["event"] == event for r in mine)
        until(has_event, f"job {job} getting a {event} record")
        return mine

    def test_a_waiter_gets_the_result_and_the_job_sends_no_wake(self):
        cmd, release = self.held_job(then="echo out; exit 7")
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        waiter = subprocess.Popen([sys.executable, str(SCRIPT), "--wait", job], env={**self.env, **self.t3_env()}, cwd=self.root, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.wait_until_blocked(job)  # the waiter holds its lock before the job may end
        release()
        stdout, _ = waiter.communicate(timeout=120)
        self.assertEqual(waiter.returncode, 7, "the waiter exits with the job's status")
        self.assertTrue(stdout.startswith(f"[run-and-wake k:{job}] job finished: exit 7 after "), stdout)
        self.assertEqual(len(stdout.splitlines()), 1)
        records = self.final_records(job, "skip")
        self.assertEqual(sorted(r["event"] for r in records), ["end", "read", "skip", "start"])
        self.assertEqual(next(r for r in records if r["event"] == "skip")["reason"], "waited")
        self.wait_for_watchers()  # the watcher has decided and gone: it can send nothing more
        self.assertEqual(self.t3_sends(), [], "the result came once, from the waiter")

    def test_a_waiter_that_died_does_not_hide_the_wake(self):
        cmd, release = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        waiter = subprocess.Popen([sys.executable, str(SCRIPT), "--wait", job], env={**self.env, **self.t3_env()}, cwd=self.root, stdout=subprocess.DEVNULL)
        until((self.state / f"run-and-wake/jobs/{job}.wait").exists, "the waiter creating its wait lock")
        waiter.kill()
        waiter.wait()
        release()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertEqual(len(self.t3_sends()), 1, "no waiter was alive when the job ended, so the wake goes out")

    def test_waiting_for_a_job_that_already_ended_prints_at_once_and_exits_with_its_status(self):
        job = self.job_id(self.launch("--", "sh", "-c", "exit 3", env=self.t3_env()))
        self.replay(job)
        waited = self.wait_for(job, timeout=5)
        self.assertEqual(waited.returncode, 3)
        self.assertIn("job finished: exit 3 after", waited.stdout)
        self.assertEqual(len(self.t3_sends()), 1, "the wake had already gone; a late waiter does not remove it")

    def test_a_signal_death_is_128_plus_the_signal_for_the_waiter(self):
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.t3_env())
        job = self.job_id(result)
        waiter = subprocess.Popen([sys.executable, str(SCRIPT), "--wait", job], env={**self.env, **self.t3_env()}, cwd=self.root, text=True, stdout=subprocess.PIPE)
        self.wait_until_blocked(job)
        os.kill(int(result.stdout.split(", pid ")[1].split(",")[0]), signal.SIGTERM)
        out = waiter.communicate(timeout=10)[0]
        self.assertEqual(waiter.returncode, 128 + signal.SIGTERM)
        self.assertIn("killed by SIGTERM", out)

    def test_waiting_for_an_unknown_job_is_refused(self):
        done = self.wait_for("20261116T000000Z-nojob0", timeout=5)
        self.assertEqual(done.returncode, 64)
        self.assertEqual(self.wait_for("", timeout=5).returncode, 64)
        done = subprocess.run([sys.executable, str(SCRIPT), "--wait"], env=self.env, text=True, capture_output=True, timeout=5)
        self.assertEqual(done.returncode, 2)
        self.assertIn("Usage: run-and-wake", done.stderr)

    @LINUX_BOOT
    def test_waiting_for_a_job_a_restart_cut_off_says_it_did_not_finish(self):
        self.seed("20261115T200510Z-60a37c", self.ELSEWHERE)
        done = self.wait_for("20261115T200510Z-60a37c", timeout=5)
        self.assertEqual(done.returncode, 1)
        self.assertIn("job did NOT finish", done.stdout)

    def test_a_job_the_session_cancelled_itself_sends_no_wake(self):
        line = '{"id": "kgate-1-1", "job": "%s", "exit": 143, "reason": "cancelled by kgate cancel", "cancelled": true}'
        cmd = f'mkdir -p "$XDG_STATE_HOME/kgate"; printf \'{line}\\n\' "$RUN_AND_WAKE_JOB" >> "$XDG_STATE_HOME/kgate/log.jsonl"; exit 143'
        job = self.job_id(self.launch("--", "sh", "-c", cmd, env=self.t3_env()))
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "skip")
        self.assertEqual([records[1]["exit"], records[2]["reason"]], [143, "cancelled"])
        self.wait_for_watchers()  # the watcher has recorded its skip and gone
        self.assertEqual(self.t3_sends(), [])

    def test_a_kgate_run_that_ended_on_its_own_still_wakes_and_so_does_a_cancel_of_another_job(self):
        ended = '{"id": "kgate-1-1", "job": "%s", "exit": 1, "cancelled": false}'
        other = '{"id": "kgate-2-2", "job": "20261116T000000Z-other0", "exit": 143, "cancelled": true}'
        cmd = f'mkdir -p "$XDG_STATE_HOME/kgate"; printf \'{ended}\\n{other}\\n\' "$RUN_AND_WAKE_JOB" >> "$XDG_STATE_HOME/kgate/log.jsonl"; exit 1'
        job = self.job_id(self.launch("--", "sh", "-c", cmd, env=self.t3_env()))
        self.assertReplay(self.replay(job), "start", "end", "wake")
        self.assertEqual(len(self.t3_sends()), 1)

    def merged(self, **extra):
        return self.t3_env(**{"RUN_AND_WAKE_COALESCE": "1.5", **extra})

    def test_a_burst_of_jobs_ending_together_is_one_message_and_each_job_keeps_its_own_line_and_record(self):
        # the jobs are held until all three have started, then released in order, each once the one before waits in the merge queue,
        # so they end close together however slowly a loaded machine starts them (ending at their own launch, they drifted past the
        # window when the whole suite ran beside them), and the message's lines, in queue order, keep the launch order
        # real-clock: the test releases separate jobs in order inside the real notification window
        jobs = [self.job_id(self.launch("--", "sh", "-c", f"while [ ! -f {self.root / f'burst{n}'} ]; do sleep 0.05; done; exit {n}",
                                        env=self.merged(RUN_AND_WAKE_COALESCE="4"))) for n in (0, 1, 2)]
        for n in (0, 1, 2):
            (self.root / f"burst{n}").touch()
            self.wait_until_queued(n + 1)
        records = {j: self.replay(j) for j in jobs}
        self.wait_for_watchers()  # every watcher has finished: no second message can follow
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1, "three jobs, one message")
        self.assertEqual(sends[0]["argv"], ["thread", "send", THREAD, "-"])
        lines = sends[0]["stdin"].splitlines()
        self.assertEqual(len(lines), 5)
        named = re.findall(r"as %s at (\S+Z)" % THREAD, lines[3])
        before = ""
        for start, told in zip((records[j][0]["ts"] for j in jobs), named, strict=True):
            self.assertTrue(before < told <= start, "each command's own start: after the one before it, and not its end or the send")
            before = start
        self.assertEqual([lines[3][:5], lines[4]], ["Job: ", f"Seat: as {THREAD}"], "the thread may have moved to another job between two starts, so each start is named")
        for job, n, line in zip(jobs, (0, 1, 2), lines):
            self.assertTrue(line.startswith(f"[run-and-wake k:{job}] job finished: exit {n} after "), line)
        for j in jobs:
            self.assertReplay(records[j], "start", "end", "wake")
            wake = records[j][-1]
            self.assertEqual([wake["target"], wake["result"]], ["t3", "sent"])
            self.assertEqual(sorted(wake["merged_with"]), sorted(set(jobs) - {j}))

    def test_a_lone_job_is_sent_alone_after_the_window_with_the_text_it_always_had(self):
        result = self.launch("--", "sh", "-c", "exit 7", env=self.merged())
        job = self.job_id(result)
        self.assertEqual(self.t3_sends(), [], "held for the window")
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertNotIn("merged_with", records[-1])
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0]["stdin"].startswith(f"[run-and-wake k:{job}] job finished: exit 7 after "))
        self.assertEqual(len(sends[0]["stdin"].splitlines()), 3, "the line, and its job and seat")

    def test_jobs_of_two_threads_are_not_merged(self):
        a = self.job_id(self.launch("--", "true", env=self.merged()))
        b = self.job_id(self.launch("--", "true", env=self.merged(T3CODE_THREAD_ID="thread-other")))
        self.replay(a)
        self.replay(b)
        self.assertEqual(sorted(s["argv"][2] for s in self.t3_sends()), sorted([THREAD, "thread-other"]))

    def test_jobs_further_apart_than_the_window_are_two_messages(self):
        a = self.job_id(self.launch("--", "true", env=self.merged()))
        self.replay(a)
        b = self.job_id(self.launch("--", "true", env=self.merged()))
        self.replay(b)
        self.assertEqual(len(self.t3_sends()), 2)

    def test_a_result_read_during_the_window_is_not_sent(self):
        # The window is an hour and the test closes it with a stop signal once A is read, so it never sits out a timer and no load can close it early
        # (a 2 s timer did, with the whole suite running beside it). The stop signal sends the queue at once, by the same settled-or-send pass.
        a = self.job_id(self.launch("--", "true", env=self.merged(RUN_AND_WAKE_COALESCE="3600")))
        b = self.job_id(self.launch("--", "sh", "-c", "exit 4", env=self.merged(RUN_AND_WAKE_COALESCE="3600")))
        self.final_records(a, "end")
        self.assertEqual(self.wait_for(a, timeout=30).returncode, 0)  # the session reads A's result itself, inside the window
        self.wait_until_queued(2)  # both watchers are in the window
        self.wait_until_caught(self.records_of(a)[0]["watcher"], self.records_of(b)[0]["watcher"])  # and have put their signal handlers in place
        self.assertEqual(self.t3_sends(), [], "held for the window")
        os.kill(self.records_of(b)[0]["watcher"], signal.SIGTERM)  # close B's window now: its watcher sends the queue at once
        records_b = self.replay(b)
        os.kill(self.records_of(a)[0]["watcher"], signal.SIGTERM)  # A's watcher finds its job handled by B's send and ends
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]["stdin"].count("[run-and-wake k:"), 1, "only B is in the message")
        self.assertIn(f"k:{b}]", sends[0]["stdin"])
        self.assertNotIn("merged_with", records_b[-1])
        records_a = self.records_of(a)
        self.assertEqual([r["event"] for r in records_a], ["start", "end", "read", "skip"])
        self.assertEqual(records_a[-1]["reason"], "waited")

    def wait_until_queued(self, count):
        """Returns once `count` finished jobs wait in the merge window's queue (the spool)."""
        spool = self.state / "run-and-wake/spool"
        until(lambda: sum(len(f.read_text().splitlines()) for f in spool.glob("*.jsonl")) >= count, f"{count} jobs waiting in the merge window's queue")

    @staticmethod
    def catches(pid, signum):
        """True once the process has a handler for `signum` (SigCgt in /proc/<pid>/status): a signal sent now is handled, not fatal."""
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("SigCgt:"):
                    return bool(int(line.split()[1], 16) >> (signum - 1) & 1)
        except OSError:
            pass
        return False

    def wait_until_caught(self, *pids):
        """Returns once each watcher has put its stop-signal handler in place (it does that after queueing its wake, just before it sits out the merge window)."""
        for pid in pids:
            until(lambda: self.catches(pid, signal.SIGTERM), f"watcher {pid} catching SIGTERM")

    def test_a_stop_signal_during_the_window_sends_at_once(self):
        cmd, release = self.held_job()
        result = self.launch("--", *cmd, env=self.t3_env(RUN_AND_WAKE_COALESCE="3600"))
        job = self.job_id(result)
        group = os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0]))  # the watcher's group, still there after the job is gone
        release()
        self.final_records(job, "end")
        self.wait_until_queued(1)  # the watcher is in its window now: it asked the thread's state first, which can take a while on a slow host
        self.wait_until_caught(self.records_of(job)[0]["watcher"])  # and has put its signal handler in place
        self.assertEqual(self.t3_sends(), [], "held for the window")
        os.killpg(group, signal.SIGTERM)  # the host is going down: do not sit out the window
        records = self.replay(job)  # the window is an hour: a watcher that sat it out would still be waiting when the safety stop fails the test
        self.assertEqual([records[-1]["event"], records[-1]["result"]], ["wake", "sent"])
        self.assertEqual(len(self.t3_sends()), 1)

    def test_a_job_that_was_stopped_is_sent_at_once_whatever_the_window(self):
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.t3_env(RUN_AND_WAKE_COALESCE="3600"))
        job = self.job_id(result)
        os.killpg(os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0])), signal.SIGTERM)
        records = self.replay(job)
        self.assertEqual(records[-1]["result"], "sent")

    def test_the_merge_window_setting(self):
        spec = importlib.machinery.SourceFileLoader("run_and_wake_mod", str(SCRIPT))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("run_and_wake_mod", spec))
        spec.exec_module(mod)
        for setting, want in ((None, 10.0), ("", 10.0), ("0", 0.0), ("2.5", 2.5), ("abc", 10.0), ("-1", 10.0)):
            with self.subTest(setting=setting):
                old = os.environ.pop("RUN_AND_WAKE_COALESCE", None)
                if setting is not None:
                    os.environ["RUN_AND_WAKE_COALESCE"] = setting
                try:
                    self.assertEqual(mod.coalesce_window(), want)
                finally:
                    os.environ.pop("RUN_AND_WAKE_COALESCE", None)
                    if old is not None:
                        os.environ["RUN_AND_WAKE_COALESCE"] = old
        self.assertEqual(mod.wait_command("20261116T000000Z-abc123"), "run-and-wake --wait 20261116T000000Z-abc123")

    def test_a_wait_from_another_thread_prints_the_result_and_leaves_the_owners_wake(self):
        cmd, release = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env(T3CODE_THREAD_ID="builder-thread")))
        polling = self.root / "waiter-polling"
        other = subprocess.Popen([sys.executable, str(SCRIPT), "--wait", job], cwd=self.root, text=True, stdout=subprocess.PIPE,
                                 env={**self.env, **self.t3_env(T3CODE_THREAD_ID="lead-thread"), **self.FAKE_TIME, "FAKE_SLEEPING": str(polling)})
        until(polling.exists, "the other thread's --wait reaching its poll of the job")  # it has read the start record and found no end: it waits for the job
        release()
        out = other.communicate(timeout=10)[0]
        self.assertEqual(other.returncode, 0)
        self.assertIn(f"[run-and-wake k:{job}] job finished: exit 0", out, "the lead gets the result printed")
        self.final_records(job, "read")
        records = self.final_records(job, "wake")  # the waiter's `read` and the owner's `wake` are written by two processes: wait for both, in either order
        self.assertEqual([r["event"] for r in records[:2]], ["start", "end"])
        self.assertEqual(sorted(r["event"] for r in records[2:]), ["read", "wake"])
        sends = self.t3_sends()
        self.assertEqual([s["argv"][2] for s in sends], ["builder-thread"], "the thread that started the job is still woken")
        self.assertEqual([r["owner"] for r in self.records_of(job) if r["event"] == "read"], [False])
        self.assertFalse((self.state / f"run-and-wake/jobs/{job}.read").exists(), "a stranger leaves no marker")

    def test_a_wait_from_the_owners_own_thread_drops_the_wake_and_another_thread_does_not(self):
        cmd, release = self.held_job()
        job = self.job_id(self.launch("--", *cmd))  # started from THREAD
        stranger = {**self.env, "T3CODE_THREAD_ID": "other-thread"}
        mine = subprocess.Popen([sys.executable, str(SCRIPT), "--wait", job], env=self.env, cwd=self.root, text=True, stdout=subprocess.PIPE)
        other = subprocess.Popen([sys.executable, str(SCRIPT), "--wait", job], env=stranger, cwd=self.root, text=True, stdout=subprocess.PIPE)
        self.wait_until_blocked(job)  # the owner's wait must hold its lock before the job ends, or the wake goes out
        release()
        mine.communicate(timeout=10)
        other.communicate(timeout=10)
        records = self.final_records(job, "skip")
        self.assertEqual(next(r for r in records if r["event"] == "skip")["reason"], "waited")
        self.assertEqual(self.t3_sends(), [], "the owner's own wait stood in for the wake")
        self.assertEqual(sorted(r["owner"] for r in self.records_of(job) if r["event"] == "read"), [False, True])

    # --- a watcher that is gone (the pod's container restarted, or it was killed): the job still gets an end and its owner a wake ---
    def crash(self, job):
        """What a container restart does: the watcher and the job die together, with no chance to write anything. Returns once both are gone."""
        start = self.records_of(job)[0]
        for pid in (start["watcher"], start["pid"]):
            os.kill(pid, signal.SIGKILL)
        until(lambda: not any(process_running(p) for p in (start["watcher"], start["pid"])), "the watcher and the job ending")

    def sweep_by_launching(self, timeout=20, **env):
        """Any later call runs the sweep: the next agent that starts a job. Returns its job id. `timeout` is a hang guard for the call."""
        return self.job_id(self.launch("--", "true", env=self.t3_env(**env), timeout=timeout))

    def lost_records(self, job):
        return [r for r in self.records_of(job) if r["event"] in ("end", "wake", "skip")]

    def test_a_job_whose_watcher_and_process_were_killed_gets_a_lost_end_and_a_wake_on_the_next_call(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.assertEqual(self.records_of(job)[0]["pid_start"], Path(f"/proc/{self.records_of(job)[0]['pid']}/stat").read_text().rsplit(")", 1)[1].split()[19] if sys.platform.startswith("linux") else self.records_of(job)[0]["pid_start"])
        self.crash(job)
        self.assertEqual([r["event"] for r in self.records_of(job)], ["start"], "nothing wrote an end: the old behaviour")
        self.sweep_by_launching()
        end, wake = self.lost_records(job)
        self.assertEqual([end["event"], end["error"], end["lost"], end["exit"], end["signal"]], ["end", "lost", True, None, None])
        self.assertEqual([wake["event"], wake["result"], wake["swept"]], ["wake", "sent", True])
        sends = [s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]["argv"], ["thread", "send", THREAD, "-"])
        text = sends[0]["stdin"]
        self.assertIn(f"[run-and-wake k:{job}] job did NOT finish: its watcher is gone and sent no result", text)
        self.assertIn("its status is unknown. Rerun it; this is not a result.", text)
        self.assertNotIn("job finished", text)
        self.assertNotIn("exit None", text)
        self.assertFalse((self.state / f"run-and-wake/jobs/{job}.lock").exists(), "settled: nothing left to sweep")
        self.sweep_by_launching()
        self.assertEqual(len([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]), 1, "a second sweep sends nothing again")

    def test_a_job_that_finished_normally_leaves_no_lock_and_a_running_one_is_not_swept(self):
        done = self.job_id(self.launch("--", "true", env=self.t3_env()))
        self.replay(done)
        lock = self.state / f"run-and-wake/jobs/{done}.lock"
        until(lambda: not lock.exists(), "the watcher removing its lock once it has woken")  # removed by the watcher itself: no sweep has run since
        cmd, release = self.held_job()
        running = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.assertTrue((self.state / f"run-and-wake/jobs/{running}.lock").exists())
        self.sweep_by_launching()
        self.assertEqual([r["event"] for r in self.records_of(running)], ["start"], "a live watcher holds its lock: no end, no wake")
        release()
        self.replay(running)

    def test_the_job_does_not_inherit_the_watchers_lock(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("reads /proc/<pid>/fd")
        cmd, release = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        start = self.records_of(job)[0]
        held = [os.readlink(f"/proc/{start['pid']}/fd/{fd}") for fd in os.listdir(f"/proc/{start['pid']}/fd") if os.path.exists(f"/proc/{start['pid']}/fd/{fd}")]
        self.assertFalse([h for h in held if h.endswith(f"{job}.lock")], held)
        release()
        self.replay(job)

    def test_a_dead_watcher_with_a_live_job_is_left_alone_until_the_job_is_gone_too(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        start = self.records_of(job)[0]
        os.kill(start["watcher"], signal.SIGKILL)
        until(lambda: not process_running(start["watcher"]), "the watcher ending")
        self.sweep_by_launching()
        self.assertEqual([r["event"] for r in self.records_of(job)], ["start"], "the job still runs: it is not lost")
        os.kill(start["pid"], signal.SIGKILL)
        until(lambda: not process_running(start["pid"]), "the job ending")
        self.sweep_by_launching()
        self.assertEqual([r["event"] for r in self.lost_records(job)], ["end", "wake"])

    def test_a_recycled_pid_is_not_taken_for_the_job(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.crash(job)
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        start = next(r for r in records if r["job"] == job)
        start["pid"], start["pid_start"] = os.getpid(), "1"  # a live process now holds the old pid, started at another time
        self.log.write_text("".join(json.dumps(start if r["job"] == job else r) + "\n" for r in records))
        self.sweep_by_launching()
        self.assertEqual([r["event"] for r in self.lost_records(job)], ["end", "wake"])

    def test_recover_ends_and_wakes_a_lost_job_and_waits_for_t3(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.crash(job)
        (self.fake / "t3_down").write_text("2\n")  # the next two sends find no server: T3 is still starting
        done = self.recover(**{"RUN_AND_WAKE_T3_RETRY": "0.05:5"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        events = self.lost_records(job)
        self.assertEqual([e["event"] for e in events], ["end", "wake"])
        self.assertEqual([events[1]["result"], events[1]["attempts"]], ["sent", 3])
        self.assertEqual(len([s for s in self.t3_sends() if f"k:{job}] job did NOT finish" in s["stdin"]]), 3, "two tries found no server, the third was delivered")

    def test_a_sweep_that_finds_t3_down_tries_again_on_the_next_call(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.crash(job)
        (self.fake / "t3_down").write_text("all\n")
        self.sweep_by_launching()
        first = self.lost_records(job)
        self.assertEqual([e["event"] for e in first], ["end", "wake"])
        self.assertEqual(first[1]["result"], "failed")
        self.assertTrue((self.state / f"run-and-wake/jobs/{job}.lock").exists(), "still owed: kept for the next sweep")
        (self.fake / "t3_down").unlink()
        self.sweep_by_launching()
        events = [(e["event"], e.get("result")) for e in self.lost_records(job)]
        self.assertEqual(events, [("end", None), ("wake", "failed"), ("wake", "sent")])
        self.assertFalse((self.state / f"run-and-wake/jobs/{job}.lock").exists())

    def test_waiting_for_a_lost_job_says_it_did_not_finish_and_the_wake_is_not_repeated(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.crash(job)
        done = self.wait_for(job, timeout=10)
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"[run-and-wake k:{job}] job did NOT finish", done.stdout)
        self.assertNotIn("exit None", done.stdout)
        self.assertEqual([(e["event"], e.get("reason")) for e in self.lost_records(job)], [("end", None), ("skip", "waited")])
        self.assertEqual([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]], [], "the owner's own wait stood in for the wake")

    # --- logs written by older versions: a job started from a herdr pane has `pane` and `session` on its `start` and no thread ---
    def old_pane_job(self, name, **kw):
        """An old pane job as this boot's earlier run left it: started in this boot, so only the sweep and --wait can look at it."""
        here = Path("/proc/sys/kernel/random/boot_id").read_text().strip() if os.path.exists("/proc/sys/kernel/random/boot_id") else None
        self.seed(name, here, thread=None, pane="w1A:p5", pid=2**22 + 7, **kw)  # a pid nothing runs as
        return name

    @LINUX_BOOT
    def test_an_old_start_line_with_a_pane_is_read_by_wait(self):
        job = self.old_pane_job("20261115T170000Z-pane01", end={"exit": 7, "duration_s": 3.0})
        done = self.wait_for(job, timeout=10)
        self.assertEqual(done.returncode, 7)
        self.assertIn(f"[run-and-wake k:{job}] job finished: exit 7 after 3s: amz-check.sh plus3h", done.stdout)
        self.assertEqual([r["owner"] for r in self.records_of(job) if r["event"] == "read"], [False], "no thread to be the owner of an old pane job")

    @LINUX_BOOT
    def test_an_old_pane_job_whose_watcher_died_is_ended_and_skipped_not_woken(self):
        job = self.old_pane_job("20261115T170000Z-pane02")
        self.unheld_lock(job)
        self.sweep_by_launching()
        records = [r for r in self.records_of(job) if r["event"] in ("end", "wake", "skip")]
        self.assertEqual([(r["event"], r.get("error"), r.get("reason")) for r in records], [("end", "lost", None), ("skip", None, "no-thread")])
        self.assertEqual([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]], [], "there is no pane to wake any more")
        self.assertFalse((self.state / f"run-and-wake/jobs/{job}.lock").exists(), "settled: nothing left to sweep")

    def unheld_lock(self, job):
        jobs = self.state / "run-and-wake/jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        (jobs / f"{job}.lock").write_text("")  # a watcher that died: its file is still there and nobody holds it

    def test_a_watcher_that_died_between_the_end_and_the_wake_never_sends_its_status_as_a_result(self):
        job = "20261122T150000Z-aaaaaa"
        self.seed(job, None, end={"exit": 0, "signal": None})  # no boot id (macOS): nothing says it is an earlier boot
        self.log.write_text(self.log.read_text().replace('"pid": 4242', f'"pid": {2**22 + 7}'))
        self.unheld_lock(job)
        self.sweep_by_launching()
        sends = [s["stdin"] for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]
        self.assertEqual(len(sends), 1)
        self.assertIn("job did NOT finish: its watcher is gone and sent no result", sends[0])
        self.assertNotIn("job finished", sends[0])
        self.assertNotIn("Memory ran out", sends[0])
        self.assertEqual([e["event"] for e in self.records_of(job)], ["start", "end", "wake"], "its own end stays as written; no second end")

    def test_a_watcher_that_died_after_a_memory_death_still_passes_that_on(self):
        job = "20261122T150000Z-bbbbbb"
        self.seed(job, None, end={"exit": 1, "signal": None, "ended_for_memory": 2})
        self.log.write_text(self.log.read_text().replace('"pid": 4242', f'"pid": {2**22 + 7}'))
        self.unheld_lock(job)
        self.sweep_by_launching()
        send, = [s["stdin"] for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]
        self.assertIn("Memory ran out while it ran: Linux ended 2 of its processes", send)

    @LINUX_BOOT
    def test_the_job_keeps_its_kill_score_and_the_watcher_takes_the_chats(self):
        raise_it = "import os,sys;open('/proc/self/oom_score_adj','w').write('1000');os.execv(sys.argv[1],sys.argv[1:])"
        # real-clock: the job polls a kernel file that another process writes; there is no event for it
        result = subprocess.run([sys.executable, "-c", raise_it, sys.executable, str(SCRIPT), "--", "sh", "-c", "i=0; until [ $(cat /proc/$PPID/oom_score_adj) -le 300 ] || [ $i -ge 30 ]; do i=$((i+1)); sleep 0.1; done; cat /proc/self/oom_score_adj /proc/$PPID/oom_score_adj > scores"],
                                env=self.env, cwd=self.root, text=True, capture_output=True, timeout=20)
        self.replay(self.job_id(result))
        job, watcher = map(int, (self.root / "scores").read_text().split())
        self.assertEqual(job, 1000)
        if watcher == 1000:
            self.skipTest("this machine lets nobody lower a kill score")
        self.assertEqual(watcher, 300)

    @LINUX_BOOT
    def test_a_shutdown_cut_job_with_a_clean_exit_gets_recovers_text_from_the_sweep_and_not_a_result(self):
        # the reviewer's repro: the host rebooted, the wrapper shell wrote exit 0 as the job inside died, the watcher died before its wake; the lock stayed
        job = "20261115T194000Z-abcdef"
        self.seed(job, self.ELSEWHERE, end={"exit": 0, "signal": None, "stopped": ["SIGTERM"]})
        self.unheld_lock(job)
        self.sweep_by_launching()
        sends = [s["stdin"] for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]
        self.assertEqual(len(sends), 1)
        self.assertIn(f"job did NOT finish: the host restarted at {self.boot_started()} and the job was killed", sends[0])
        self.assertNotIn("job finished", sends[0])
        self.assertEqual([e["event"] for e in self.records_of(job)], ["start", "end", "wake"])
        self.assertTrue(self.records_of(job)[2]["recover"], "recover's wake, the one text for an earlier boot")
        self.sweep_by_launching()
        self.assertEqual(len([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]), 1)
        self.assertFalse((self.state / f"run-and-wake/jobs/{job}.lock").exists(), "settled by recover: the next sweep clears the lock")

    @LINUX_BOOT
    def test_the_sweeps_recover_wakes_only_the_swept_jobs_and_not_jobs_from_before_the_lock_existed(self):
        old, swept = "20261118T100000Z-0ld000", "20261115T200510Z-60a37c"
        self.seed(old, self.ELSEWHERE, start_ts="2026-11-18T10:00:00.000Z")  # an earlier boot, no lock file: recover would wake it, the sweep must not
        self.seed(swept, self.ELSEWHERE)
        self.unheld_lock(swept)
        self.sweep_by_launching()
        self.assertEqual(len([s for s in self.t3_sends() if f"k:{swept}]" in s["stdin"]]), 1)
        self.assertEqual([s for s in self.t3_sends() if f"k:{old}]" in s["stdin"]], [], "a job from before the lock existed is left alone")
        self.assertEqual([r["event"] for r in self.records_of(old)], ["start"])

    @LINUX_BOOT
    def test_an_earlier_boot_job_with_no_end_is_left_to_recover_and_told_the_restart_text(self):
        job = "20261115T200510Z-60a37c"  # the pod moved to another node: a new boot id, no systemd to run --recover
        self.seed(job, self.ELSEWHERE)
        self.unheld_lock(job)
        self.sweep_by_launching()
        sends = [s["stdin"] for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]
        self.assertEqual(len(sends), 1)
        self.assertIn("the host restarted at", sends[0])
        records = self.records_of(job)
        self.assertEqual([r["event"] for r in records], ["start", "end", "wake"])
        self.assertEqual([records[1].get("error"), records[1].get("lost")], ["host-restarted", None], "written by recover, not by the sweep")

    @LINUX_BOOT
    def test_recover_does_not_quote_a_lost_end_as_a_status_after_a_reboot(self):
        # swept in an earlier boot, its wake found T3 down, then the host rebooted: recover owes it, and must not print the null exit as "exit None"
        self.seed("20261122T150000Z-cccccc", self.ELSEWHERE, end={"error": "lost", "lost": True}, wake={"result": "failed", "error": f"exit 1: {self.DOWN}"})
        done = self.recover()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("job did NOT finish: the host restarted", sends[0]["stdin"])
        self.assertNotIn("is not a result either", sends[0]["stdin"])
        self.assertNotIn("exit None", sends[0]["stdin"])

    def test_a_sweep_that_fails_leaves_an_error_record_and_does_not_stop_the_call(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.crash(job)
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        for r in records:
            if r["job"] == job and r["event"] == "start":
                r["cmd"] = None  # a record shape the sweep cannot read
        self.log.write_text("".join(json.dumps(r) + "\n" for r in records))
        second = self.launch("--", "true", env=self.t3_env())
        self.assertEqual(second.returncode, 0, second.stderr)
        errors = [r for r in self.records_of(job) if r["event"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["step"], "sweep")
        self.assertIn("TypeError", errors[0]["error"])
        self.assertEqual(self.sweep_failed_elsewhere(), [], "the other jobs are not blocked")

    def sweep_failed_elsewhere(self):
        return [r for r in (json.loads(line) for line in self.log.read_text().splitlines()) if r["event"] == "error" and r["job"] == "run-and-wake"]

    def test_a_sweep_that_cannot_run_at_all_is_logged_too(self):
        (self.state / "run-and-wake/jobs").mkdir(parents=True)
        (self.state / "run-and-wake/jobs/20261122T150000Z-dddddd.lock").write_text("")
        (self.state / "run-and-wake/sweep.lock").mkdir()  # opening it as a file fails: the sweep itself raises
        self.sweep_by_launching()
        errors = [r for r in (json.loads(line) for line in self.log.read_text().splitlines()) if r["event"] == "error"]
        self.assertEqual([(r["job"], r["step"]) for r in errors], [("run-and-wake", "sweep")])

    @LINUX_BOOT
    def test_a_sweep_that_runs_recover_does_not_wait_for_t3(self):
        job = "20261115T200510Z-60a37c"
        self.seed(job, self.ELSEWHERE)
        self.unheld_lock(job)
        (self.fake / "t3_down").write_text("all\n")
        self.addCleanup((self.fake / "t3_down").unlink)  # T3 comes back at the end, so the new job's own watcher, retrying for its window, delivers and ends
        # A 90 s retry window the call must not sit through. The call's hang guard (60 s) is shorter than the window, so a sweep that waited
        # for T3 fails by the guard however slow the machine is; no bar on the wall time of a call that does return. A wake that was tried
        # again would carry an "attempts" count.
        self.sweep_by_launching(timeout=60, RUN_AND_WAKE_T3_RETRY="1:90")
        wakes = [r for r in self.records_of(job) if r["event"] == "wake"]
        self.assertEqual([r["result"] for r in wakes], ["failed"], "one try; the next call tries again")
        self.assertNotIn("attempts", wakes[0], "the sweep tried T3 more than once")
        self.assertTrue((self.state / f"run-and-wake/jobs/{job}.lock").exists())

    def test_recover_that_cannot_reach_t3_still_sweeps(self):
        cmd, _ = self.held_job()
        job = self.job_id(self.launch("--", *cmd, env=self.t3_env()))
        self.crash(job)
        self.seed("20261115T200510Z-60a37c", self.ELSEWHERE)  # an earlier-boot job: recover owes it and T3 never answers, so recover itself returns 1
        (self.fake / "t3_down").write_text("all\n")
        done = self.recover()
        self.assertEqual(done.returncode, 1, "T3 never answered")
        self.assertEqual([e["event"] for e in self.lost_records(job)][:1], ["end"], "the end was written all the same")

    def test_a_job_logged_before_the_lock_existed_is_never_swept(self):
        self.seed("20261122T150000Z-bbbbbb", "b00t")
        self.sweep_by_launching()
        self.assertEqual([e["event"] for e in self.records_of("20261122T150000Z-bbbbbb")], ["start"])

    def test_a_process_stamp_is_read_from_ps_where_there_is_no_proc(self):
        spec = importlib.machinery.SourceFileLoader("run_and_wake_mod", str(SCRIPT))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("run_and_wake_mod", spec))
        spec.exec_module(mod)
        fake = self.root / "psbin"
        fake.mkdir()
        (fake / "ps").write_text("#!/bin/sh\n[ \"$4\" = 31337 ] && echo 'Sun Nov 22 12:00:00 2026'\n")
        (fake / "ps").chmod(0o755)
        with unittest.mock.patch.dict(os.environ, {"PATH": f"{fake}:{self.path}"}), unittest.mock.patch("os.path.isdir", return_value=False):
            self.assertEqual(mod.proc_start(31337), "Sun Nov 22 12:00:00 2026")
            self.assertIsNone(mod.proc_start(31338))
        self.assertIsNone(mod.proc_start(2**22 + 5), "no such process on Linux")
        self.assertIsNone(mod.proc_start(0 or 2**22 + 6))

    # --- a wake is sent when the thread can act on it ---
    def busy(self, **extra):
        """The environment of a thread whose turn the test controls; the watcher asks again every 0.2 s."""
        return self.t3_env(RUN_AND_WAKE_BUSY_POLL="0.2", **extra)

    def another_process_reads(self, job):
        """What any other tool does with a finished job: read its output file, and scan the whole jobs folder (an indexer, a grep -r). Neither is the owner reading."""
        self.final_records(job, "end")
        (self.state / f"run-and-wake/jobs/{job}.log").read_text()
        subprocess.run(["grep", "-r", "-q", "no-such-text", str(self.state / "run-and-wake/jobs")])

    def watcher_asks_again(self, times=2):
        """Returns once the watcher has asked the thread's state `times` more times, each ask a full decision to keep holding: what it did in that time is what it does while the turn runs."""
        asked = len(self.t3_shows())
        until(lambda: len(self.t3_shows()) >= asked + times, f"the watcher asking the thread's state {times} more times")

    def owner_waits(self, job):
        """What the owner does with a finished job: `run-and-wake --wait JOB` from its own thread (the one read path that marks the result as read)."""
        self.final_records(job, "end")
        return self.wait_for(job, timeout=120)

    def test_busy_thread_wake_is_dropped_when_the_owner_waited(self):
        # The wake would run as a new turn after the turn the owner is in; the owner has the result from `--wait`, so nothing is queued behind the turn.
        self.thread_in_a_turn()
        job = self.job_id(self.launch("--", "sh", "-c", "exit 64", env=self.busy()))
        self.assertEqual(self.owner_waits(job).returncode, 64)
        self.watcher_asks_again()
        self.assertEqual(self.t3_sends(), [], "nothing is queued behind the turn")
        self.leave_the_turn()
        records = self.replay(job)
        self.assertEqual(records[-1]["event"], "skip")
        self.assertEqual(records[-1]["reason"], "waited")
        self.assertGreater(records[-1]["held_s"], 0, "the wake was held for the turn")
        self.assertEqual(self.t3_sends(), [], "and never sent")

    def test_busy_thread_wake_waits_for_the_turn_to_end_and_is_sent_if_unread(self):
        self.thread_in_a_turn()
        job = self.job_id(self.launch("--", "true", env=self.busy()))
        self.final_records(job, "end")
        until(lambda: len(self.t3_shows()) > 2, "the watcher asking the thread's state three times")
        self.assertEqual(self.t3_sends(), [], "nothing is sent while the turn runs")
        self.assertGreater(len(self.t3_shows()), 2, "the watcher keeps asking")
        self.assertEqual(json.loads(self.t3_shows()[0])[:5], ["thread", "show", "--json", "--messages", "0"], "it asks for the JSON, with no messages")
        self.leave_the_turn()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "hold", "wake")
        self.assertEqual([records[-1]["result"], len(self.t3_sends())], ["sent", 1], "one send, after the turn")
        self.assertGreater(records[-1]["held_s"], 0)

    def test_a_held_wake_logs_a_hold_record(self):
        # One line when the hold starts, while the turn is still running, so a job's wait for a turn can be seen and counted in the log.
        self.thread_in_a_turn()
        job = self.job_id(self.launch("--", "true", env=self.busy()))
        records = self.final_records(job, "hold")
        self.assertEqual([r["event"] for r in records], ["start", "end", "hold"])
        self.assertEqual(records[-1]["poll_s"], 0.2)
        self.assertEqual(self.t3_sends(), [], "the turn is still running")
        until(lambda: len(self.t3_shows()) > 3, "the watcher asking the thread's state four times")
        self.leave_the_turn()
        records = self.replay(job)
        self.assertEqual([r["event"] for r in records], ["start", "end", "hold", "wake"], "one hold record, however many times it asked")

    def test_a_read_of_the_output_by_another_process_does_not_drop_the_wake(self):
        # The output file's access time says only that something read it: a scan of the jobs folder reads thousands of files a minute. The owner is still woken.
        self.thread_in_a_turn()
        job = self.job_id(self.launch("--", "sh", "-c", "exit 3", env=self.busy()))
        self.another_process_reads(job)
        self.watcher_asks_again()
        self.assertEqual(self.t3_sends(), [], "held for the turn")
        self.leave_the_turn()
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "hold", "wake")
        self.assertEqual([records[-1]["result"], len(self.t3_sends())], ["sent", 1])
        self.assertGreater(records[-1]["held_s"], 0)

    def test_an_output_read_does_not_drop_an_idle_wake(self):
        job = self.job_id(self.launch("--", "true", env=self.busy(RUN_AND_WAKE_COALESCE="1.5")))
        self.another_process_reads(job)
        records = self.replay(job)
        self.assertReplay(records, "start", "end", "wake")
        self.assertNotIn("held_s", records[-1], "the thread was not in a turn")
        self.assertEqual(len(self.t3_sends()), 1)

    def close_windows(self, jobs):
        """Ends the merge window of every watcher of `jobs` now, as a host going down does: a stop signal sends the queue at once. Every watcher is in its window (see
        wait_until_queued), so none has ended before its own signal."""
        for job in jobs:
            os.kill(self.records_of(job)[0]["watcher"], signal.SIGTERM)

    def end_windows(self, jobs):
        for job in jobs:
            try:
                os.kill(self.records_of(job)[0]["watcher"], signal.SIGTERM)
            except (ProcessLookupError, IndexError, OSError):
                pass  # the watcher has ended

    def test_a_burst_held_for_a_turn_keeps_held_s_on_each_record(self):
        # Three jobs end while the thread is in a turn: when it ends they share one merge window. The owner waits for one inside the window, the other two go out as one message.
        # No clock decides which side of the window's end the owner's read falls on: the window is long, every job is queued before the owner reads, and the test ends the
        # window itself with a stop signal once the owner has read.
        self.thread_in_a_turn()
        env = self.busy(RUN_AND_WAKE_COALESCE="600")
        waited = self.job_id(self.launch("--", "true", env=env))
        first = self.job_id(self.launch("--", "sh", "-c", "exit 4", env=env))
        second = self.job_id(self.launch("--", "sh", "-c", "exit 5", env=env))
        jobs = (waited, first, second)
        self.addCleanup(self.end_windows, jobs)  # a failed test leaves no 10 minute window behind
        for job in jobs:
            self.final_records(job, "end")
        self.watcher_asks_again()
        self.assertEqual(self.t3_sends(), [], "nothing is sent while the turn runs")
        self.leave_the_turn()
        self.wait_until_queued(3)  # all three are in the window now
        self.assertEqual(self.wait_for(waited, timeout=120).returncode, 0)  # the owner reads one of them inside the window, after the turn
        self.close_windows(jobs)
        dropped, sent_first, sent_second = self.replay(waited)[-1], self.replay(first)[-1], self.replay(second)[-1]
        self.assertEqual([dropped["event"], dropped["reason"]], ["skip", "waited"])
        self.assertGreater(dropped["held_s"], 0)
        self.assertEqual([sent_first["result"], sent_second["result"]], ["sent", "sent"])
        self.assertGreater(sent_first["held_s"], 0)
        self.assertGreater(sent_second["held_s"], 0)
        self.assertEqual([sent_first["merged_with"], sent_second["merged_with"]], [[second], [first]])
        self.assertEqual(len(self.t3_sends()), 1, "one message")

    def test_unknown_thread_state_sends_the_wake(self):
        for name, setup in (("show fails", lambda: (self.fake / "t3_show_fail").write_text("")),
                            ("prints nothing", lambda: (self.fake / "t3_show_raw").write_text("")),
                            ("prints text", lambda: (self.fake / "t3_show_raw").write_text("not json")),
                            ("prints another shape", lambda: (self.fake / "t3_show_raw").write_text('{"thread": {}}')),
                            ("no active run", lambda: (self.fake / "t3_show_raw").write_text('{"thread": {"activeRunId": null}}'))):
            with self.subTest(name):
                for stale in ("t3_show_fail", "t3_show_raw"):
                    (self.fake / stale).unlink(missing_ok=True)
                setup()
                before = len(self.t3_sends())
                job = self.job_id(self.launch("--", "true", env=self.busy()))
                records = self.replay(job)
                self.assertEqual([r["event"] for r in records], ["start", "end", "wake"])
                self.assertNotIn("held_s", records[-1])
                self.assertEqual(len(self.t3_sends()), before + 1)

    def stop_a_held_job(self, env):
        """A job the agent stops itself with SIGTERM (its process group), as it does with a `gh run watch` it no longer needs. Returns the job id once its end is recorded."""
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=env)
        job = self.job_id(result)
        os.killpg(os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0])), signal.SIGTERM)
        self.final_records(job, "end")
        return job

    def test_a_stopped_job_in_a_turn_is_decided_at_once_without_a_hold(self):
        # The real case (a builder that stopped its own `gh run watch`): the wake ran as a stale turn after the final report. A stopped job is looked at once, as the sweep does:
        # a held one can be taken by the scope stop's SIGKILL before it decides.
        self.thread_in_a_turn()
        job = self.stop_a_held_job(self.busy())
        records = self.replay(job)  # the turn is still running
        self.assertReplay(records, "start", "end", "skip")
        self.assertEqual([records[-1]["reason"], records[-1]["stopped"]], ["stopped-in-turn", ["SIGTERM"]])
        self.assertNotIn("held_s", records[-1], "nothing was held")
        self.assertEqual(self.t3_sends(), [], "nothing is queued behind the turn")
        self.leave_the_turn()
        self.wait_for_watchers()  # the watcher decided and went: nothing is left to send
        self.assertEqual(self.t3_sends(), [], "and nothing after it")

    def test_a_stopped_job_is_not_woken_by_the_sweep_when_the_watcher_is_killed_after_the_stop(self):
        # `systemctl --user stop` on the job's scope: SIGTERM at once, SIGKILL at the stop timeout (90 s). The watcher has decided before that, so the sweep owes nothing.
        self.thread_in_a_turn()
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.busy())
        job = self.job_id(result)
        os.killpg(os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0])), signal.SIGTERM)
        start = next(r for r in self.final_records(job, "end") if r["event"] == "start")
        until(lambda: self.records_of(job)[-1]["event"] == "skip", "the watcher deciding the stopped job")  # it decides before the stop timeout, while the owner's turn goes on
        try:
            os.kill(start["watcher"], signal.SIGKILL)  # the stop timeout's SIGKILL
        except ProcessLookupError:
            pass
        until(lambda: not process_running(start["watcher"]), "the watcher ending")
        self.leave_the_turn()  # the owner finishes its turn
        self.sweep_by_launching(RUN_AND_WAKE_BUSY_POLL="0.2")
        self.assertEqual([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]], [], "no stale did-not-finish text")
        self.assertEqual([r["event"] for r in self.records_of(job)], ["start", "end", "skip"])

    def test_a_stopped_job_the_owner_waited_for_is_dropped_as_waited(self):
        self.thread_in_a_turn()
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.busy())
        job = self.job_id(result)
        waiter = subprocess.Popen([sys.executable, str(SCRIPT), "--wait", job], env={**self.env, **self.t3_env()}, cwd=self.root, text=True, stdout=subprocess.PIPE)
        self.wait_until_blocked(job)
        os.killpg(os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0])), signal.SIGTERM)
        waiter.communicate(timeout=10)
        skip = next(r for r in self.final_records(job, "skip") if r["event"] == "skip")  # the waiter's own `read` record may land after it
        self.assertEqual(skip["reason"], "waited")
        self.assertEqual(self.t3_sends(), [])

    def test_stopped_on_an_idle_or_unreadable_thread_still_sends_at_once(self):
        for name, setup in (("idle", lambda: None), ("show fails", lambda: (self.fake / "t3_show_fail").write_text(""))):
            with self.subTest(name):
                (self.fake / "t3_show_fail").unlink(missing_ok=True)
                setup()
                before, asks = len(self.t3_sends()), len(self.t3_shows())
                job = self.stop_a_held_job(self.busy())
                records = self.replay(job)
                self.assertReplay(records, "start", "end", "wake")
                self.assertEqual([records[-1]["result"], len(self.t3_sends())], ["sent", before + 1])
                self.assertNotIn("held_s", records[-1])
                self.assertEqual(len(self.t3_shows()) - asks, 1, "one look at the thread, no waiting")

    # --- guard: a stop gives the watcher until the stopper's SIGKILL, so no wait may outlast it (class: dotfiles#346 r1.n2, #1028 r1.F1) ---
    # Every timer the watcher has (busy poll, merge window, T3 retry) is an hour, so a watcher that waited for one instead of deciding at the stop
    # is still waiting when the safety stop fails the test. SIGKILL at the stop timeout then finds the record already written.
    HOUR = {"RUN_AND_WAKE_BUSY_POLL": "3600", "RUN_AND_WAKE_COALESCE": "3600", "RUN_AND_WAKE_T3_RETRY": "3600:3600"}

    def check_a_stopped_watcher_writes_its_record_before_sigkill(self, busy, env, t3_down=False):
        if busy:
            self.thread_in_a_turn()
        if t3_down:
            (self.fake / "t3_down").write_text("all")
        cmd, _ = self.held_job()
        result = self.launch("--", *cmd, env=self.t3_env(**{**env, **self.HOUR}))
        job = self.job_id(result)
        os.killpg(os.getpgid(int(result.stdout.split(", pid ")[1].split(",")[0])), signal.SIGTERM)  # systemctl --user stop <scope>
        watcher = self.final_records(job, "end")[0]["watcher"]
        self.addCleanup(self.kill_quietly, watcher)
        until(lambda: any(r["event"] in ("wake", "skip") for r in self.records_of(job)), "the watcher writing its wake or skip record, before any stop timeout")
        try:
            os.kill(watcher, signal.SIGKILL)  # the stopper's SIGKILL at the stop timeout
        except ProcessLookupError:
            pass

    @staticmethod
    def kill_quietly(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_a_stopped_job_on_a_busy_thread_is_decided_before_the_stop_timeout(self):
        self.check_a_stopped_watcher_writes_its_record_before_sigkill(busy=True, env={})

    def test_a_stopped_job_on_a_busy_thread_with_a_merge_window_is_decided_before_the_stop_timeout(self):
        self.check_a_stopped_watcher_writes_its_record_before_sigkill(busy=True, env={"RUN_AND_WAKE_COALESCE": "60"})

    def test_a_stopped_job_in_the_merge_window_is_decided_before_the_stop_timeout(self):
        self.check_a_stopped_watcher_writes_its_record_before_sigkill(busy=False, env={"RUN_AND_WAKE_COALESCE": "60"})

    def test_a_stopped_job_with_t3_down_is_decided_before_the_stop_timeout(self):
        self.check_a_stopped_watcher_writes_its_record_before_sigkill(busy=False, env={}, t3_down=True)

    # --- guard: only the owner's own act drops the owner's wake (class: dotfiles#516 r1.f1, #1028 r1.F2) ---
    def test_a_scan_of_the_jobs_folder_does_not_hide_the_owners_wake(self):
        self.thread_in_a_turn()
        job = self.job_id(self.launch("--", "sh", "-c", "exit 3", env=self.busy()))
        self.final_records(job, "end")
        subprocess.run(["grep", "-r", "-q", "no-such-text", str(self.state / "run-and-wake/jobs")])  # another tool scans the folder; the owner reads nothing
        self.leave_the_turn()
        records = self.replay(job)
        self.assertEqual([records[-1]["event"], records[-1].get("result")], ["wake", "sent"], "the owner never saw the result, so it is woken")

    def swept(self, job, thread_state, *, end, output_read=False, waited=False):
        """A job whose watcher died after its end (what a stop that took the watcher with it leaves), found by the next call's sweep. `output_read`: something read its output file after
        the end; `waited`: the owner's `--wait` printed its result. Returns once the sweep call has returned: the sweep never waits for a turn."""
        self.seed(job, None, end=end)
        self.log.write_text(self.log.read_text().replace('"pid": 4242', f'"pid": {2**22 + 7}'))
        self.unheld_lock(job)
        if output_read:
            path = self.state / f"run-and-wake/jobs/{job}.log"
            path.write_text("partial output\n")
            path.read_text()
        if waited:
            (self.state / f"run-and-wake/jobs/{job}.read").write_text("")
        (self.fake / "t3_show_busy").unlink(missing_ok=True)
        (self.fake / "t3_show_fail").unlink(missing_ok=True)
        if thread_state == "busy":
            self.thread_in_a_turn()
        elif thread_state == "unreadable":
            (self.fake / "t3_show_fail").write_text("")
        self.sweep_by_launching(RUN_AND_WAKE_BUSY_POLL="0.2")
        (self.fake / "t3_show_busy").unlink(missing_ok=True)  # the call's own job waits for the turn to end, like any other
        return [r for r in self.records_of(job) if r["event"] in ("end", "wake", "skip")]

    STOPPED = {"exit": None, "signal": "SIGTERM", "stopped": ["SIGTERM"]}

    def test_the_sweep_drops_a_stopped_job_when_the_thread_is_in_a_turn(self):
        # The same real case through the sweep: the watcher died during the stop, and the next call found the builder in its turn.
        job = "20261128T034540Z-bda53f"
        records = self.swept(job, "busy", end=self.STOPPED)
        self.assertEqual([r["event"] for r in records], ["end", "skip"])
        self.assertEqual([records[-1]["reason"], records[-1]["stopped"]], ["stopped-in-turn", ["SIGTERM"]])
        self.assertEqual([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]], [], "no did-not-finish text reaches the turn")
        self.assertFalse((self.state / f"run-and-wake/jobs/{job}.lock").exists(), "settled: nothing left to sweep")

    def test_the_sweep_drops_a_job_the_owner_waited_for(self):
        job = "20261128T034541Z-a96302"
        records = self.swept(job, "busy", end={"exit": 0, "signal": None}, waited=True)
        self.assertEqual([r["event"] for r in records], ["end", "skip"])
        self.assertEqual(records[-1]["reason"], "waited")
        self.assertEqual([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]], [])

    def test_the_sweep_does_not_drop_a_job_because_its_output_was_read(self):
        for state in ("idle", "busy"):
            with self.subTest(state):
                job = f"20261128T0345{'42' if state == 'idle' else '43'}Z-a96303"
                records = self.swept(job, state, end={"exit": 0, "signal": None}, output_read=True)
                self.assertEqual([r["event"] for r in records], ["end", "wake"])
                self.assertEqual(len([s for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]), 1)

    def test_the_sweep_still_sends_what_it_has_no_evidence_to_drop(self):
        cases = (("not stopped, thread in a turn", "busy", {"exit": 0, "signal": None}),
                 ("stopped, thread idle", "idle", self.STOPPED),
                 ("stopped, thread state unreadable", "unreadable", self.STOPPED))
        for number, (name, state, end) in enumerate(cases):
            with self.subTest(name):
                job = f"20261128T03460{number}Z-0000{number}0"
                records = self.swept(job, state, end=end)
                self.assertEqual([r["event"] for r in records], ["end", "wake"])
                self.assertEqual([records[-1]["result"], records[-1]["swept"]], ["sent", True])
                (text,) = [s["stdin"] for s in self.t3_sends() if f"k:{job}]" in s["stdin"]]
                self.assertIn("job did NOT finish: its watcher is gone and sent no result", text)

    def test_the_busy_poll_setting(self):
        spec = importlib.machinery.SourceFileLoader("run_and_wake_mod", str(SCRIPT))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("run_and_wake_mod", spec))
        spec.exec_module(mod)
        for setting, want in ((None, 30.0), ("", 30.0), ("0.2", 0.2), ("abc", 30.0), ("0", 30.0), ("-1", 30.0)):
            with self.subTest(setting=setting):
                old = os.environ.pop("RUN_AND_WAKE_BUSY_POLL", None)
                if setting is not None:
                    os.environ["RUN_AND_WAKE_BUSY_POLL"] = setting
                try:
                    self.assertEqual(mod.busy_poll(), want)
                finally:
                    os.environ.pop("RUN_AND_WAKE_BUSY_POLL", None)
                    if old is not None:
                        os.environ["RUN_AND_WAKE_BUSY_POLL"] = old

    def test_usage(self):
        for args in ([], ["--"], ["--log", "x", "--", "true"]):
            with self.subTest(args=args):
                result = self.launch(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Usage: run-and-wake", result.stderr)
        self.assertFalse(self.log.exists(), "no job was started")


if __name__ == "__main__":
    unittest.main()
