"""scripts/ci-pyfork-server.py and scripts/ci-pyfork-client.c: a `python3` call through the fork server is what real python3 does, byte for
byte, and only the calls the server can reproduce go through it.

Each case runs the call through the shim and through real python3 and compares stdout, stderr and the exit status. Every compared script
starts by printing its parent's pid: the server's when the call was served, this process's when it fell back to real python3. So a call
that silently fell back cannot pass the comparison. The fallback cases must have this process as their parent.

The benchmarks are not tests: PyforkBench's methods are not discovered by unittest, so no skip is recorded for them. `--bench` runs them: 200
starts of `python3 -c`, a proof that a suite's python3 calls reach the server, and each real suite with the shim off and on. They run on kgate only
(run-and-wake -- kgate -- python3 tests/ci-par/test_pyfork.py --bench).
"""
import json
import os
import pty
import re
import resource
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "scripts" / "ci-pyfork-server.py"
CLIENT = ROOT / "scripts" / "ci-pyfork-client.c"
# Inside a CI run, sys.executable can be the shim (ci-par-suites.py and ci-par-fork.py set it); CI_PY_FORK_REAL_PYTHON is always real python3.
REAL = os.environ.get("CI_PY_FORK_REAL_PYTHON") or sys.executable
PROBE = "import os as _os\nprint('ppid', _os.getppid())\n"
# The control runs' environment: only these keys, so no CI_PY_FORK_* from a CI run reaches a real python3 run.
BASE = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE") if k in os.environ}
SUITE_ENV = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "CI_PY_FORK"))}


class Lines:
    """Lines from a pipe's descriptor. It waits for each line (select, bounded), and keeps its own buffer, so a buffered file object
    never hides a line that select cannot see."""

    def __init__(self, fd):
        self.fd, self.buf = fd, b""

    def line(self, seconds=30):
        while b"\n" not in self.buf:
            ready, _, _ = select.select([self.fd], [], [], seconds)
            if not ready:
                raise AssertionError(f"no output within {seconds} s")
            chunk = os.read(self.fd, 65536)
            if not chunk:
                raise AssertionError("the pipe ended before a line")
            self.buf += chunk
        line, _, self.buf = self.buf.partition(b"\n")
        return line + b"\n"


def first_line(data):
    return data.split(b"\n", 1)[0].decode("latin-1")


def rest(data):
    return data.split(b"\n", 1)[1] if b"\n" in data else b""


def ended(pid, seconds=30):
    """True once pid has ended. A pidfd is readable when the process exits: no polling loop. A pid already reaped is ended."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    try:
        ready, _, _ = select.select([fd], [], [], seconds)
        return bool(ready)
    finally:
        os.close(fd)


def pod_cpu_seconds():
    """The CPU seconds this pod's cgroup has used (cgroup v2 cpu.stat usage_usec, the counter ci-par-suites.py reads)."""
    with open("/proc/self/cgroup") as f:
        rel = next(line.strip().split(":", 2)[2] for line in f if line.startswith("0::"))
    with open(os.path.join("/sys/fs/cgroup", rel.lstrip("/"), "cpu.stat")) as f:
        return int(next(line.split()[1] for line in f if line.startswith("usage_usec "))) / 1e6


class ServerCase(unittest.TestCase):
    """Starts the server once for the class, with the shim compiled from ci-pyfork-client.c. Holds no tests itself."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="pf-", dir="/tmp"))   # short: a socket path holds 108 bytes at most
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.shim = cls.tmp / "bin" / "python3"
        cls.shim.parent.mkdir()
        cc = subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-o", str(cls.shim), str(CLIENT)], capture_output=True, text=True)
        if cc.returncode or cc.stderr:
            raise AssertionError(f"cc failed (rc {cc.returncode}) or warned:\n{cc.stderr}")
        cls.sock = cls.tmp / "s.sock"
        log = open(cls.tmp / "server.log", "wb")
        cls.addClassCleanup(log.close)
        cls.server = subprocess.Popen([REAL, str(SERVER), "--socket", str(cls.sock), "--real-python", REAL], env=BASE,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log)
        cls.addClassCleanup(cls.stop_server)
        if Lines(cls.server.stdout.fileno()).line() != b"ready\n":
            raise AssertionError("the server did not start:\n" + (cls.tmp / "server.log").read_text(errors="replace"))
        cls.work = cls.tmp / "work"
        cls.work.mkdir()

    @classmethod
    def stop_server(cls):
        cls.server.terminate()
        cls.server.wait(timeout=20)
        cls.server.stdout.close()

    def env(self, extra=None):
        return dict(BASE, CI_PY_FORK_SOCK=str(self.sock), CI_PY_FORK_REAL_PYTHON=REAL, **(extra or {}))

    def shim_run(self, args, *, env=None, cwd=None, stdin=b""):
        return subprocess.run([str(self.shim), *args], env=self.env(env), cwd=cwd or self.work, input=stdin, capture_output=True, timeout=60)

    def real_run(self, args, *, env=None, cwd=None, stdin=b""):
        return subprocess.run([REAL, *args], env=dict(BASE, **(env or {})), cwd=cwd or self.work, input=stdin, capture_output=True, timeout=60)

    def script(self, name, body):
        path = self.work / name
        path.write_text(PROBE + body, encoding="utf-8")
        return str(path)

    def compare(self, args, *, env=None, cwd=None, stdin=b"", served=True):
        """The call through the shim and through real python3 agree on stdout, stderr and exit status. Line 1 of stdout is the parent pid."""
        got = self.shim_run(args, env=env, cwd=cwd, stdin=stdin)
        want = self.real_run(args, env=env, cwd=cwd, stdin=stdin)
        self.assertEqual(first_line(got.stdout), f"ppid {self.server.pid if served else os.getpid()}", "the call's parent")
        self.assertEqual(first_line(want.stdout), f"ppid {os.getpid()}", "real python3's parent")
        self.assertEqual((got.returncode, rest(got.stdout), got.stderr), (want.returncode, rest(want.stdout), want.stderr))
        return got

    def same_output(self, args, *, stdin=b""):
        """For a call with no probe in its output: stdout, stderr and exit status agree."""
        got = self.shim_run(args, stdin=stdin)
        want = self.real_run(args, stdin=stdin)
        self.assertEqual((got.returncode, got.stdout, got.stderr), (want.returncode, want.stdout, want.stderr))
        return got


class PyforkContract(ServerCase):
    def test_script_gets_its_argv_file_and_name(self):
        path = self.script("show.py", "import sys\nprint(sys.argv, __file__, __name__, sys.path[0])\n")
        self.compare([path, "one", "two words", "-x"])

    def test_cwd_env_and_stdin(self):
        path = self.script("env.py", "import os, sys\nprint(os.getcwd())\n"
                                     "print(sorted((k, v) for k, v in os.environ.items() if not k.startswith('CI_PY_FORK')))\n"
                                     "print(os.environ.get('UNSET_FOR_TEST'), os.environ.get('SET_FOR_TEST'))\n"
                                     "print(repr(sys.stdin.read()))\n")
        sub = self.work / "sub"
        sub.mkdir(exist_ok=True)
        got = self.compare([path], env={"SET_FOR_TEST": "x y"}, cwd=sub, stdin=b"in put\n")
        self.assertIn(b"/sub\n", got.stdout)
        self.assertIn(b"None x y\n", got.stdout)
        self.assertIn(b"'in put\\n'", got.stdout)

    def test_flags_I_s_P_u_and_c(self):
        lib = self.work / "lib"
        lib.mkdir(exist_ok=True)
        (lib / "pthmod_pf.py").write_text("VALUE = 'found'\n")
        (self.work / "sib_pf.py").write_text("VALUE = 'found'\n")   # next to the script: found only when the script's folder is on sys.path
        path = self.script("flags.py", "import sys\n"
                                       "try:\n    import pthmod_pf\n    print('pthmod', pthmod_pf.VALUE)\n"
                                       "except ImportError:\n    print('pthmod missing')\n"
                                       "try:\n    import sib_pf\n    print('sib', sib_pf.VALUE)\n"
                                       "except ImportError:\n    print('sib missing')\n"
                                       "print(sys.path)\n")
        env = {"PYTHONPATH": str(lib)}
        for flag in ("-I", "-s", "-P", "-u"):
            with self.subTest(flag=flag):
                got = self.compare([flag, path], env=env)
                if flag == "-I":
                    self.assertIn(b"pthmod missing", got.stdout)   # -I ignores PYTHONPATH
                if flag == "-P":
                    self.assertIn(b"sib missing", got.stdout)      # -P keeps the script's folder off sys.path
        code = PROBE + ("import sys\ntry:\n    import pthmod_pf\n    print('pthmod', pthmod_pf.VALUE)\n"
                        "except ImportError:\n    print('pthmod missing')\nprint(sys.argv, sys.path[0] == '')\n")
        for flags in ([], ["-I"], ["-s"]):
            with self.subTest(c_flags=flags):
                self.compare([*flags, "-c", code, "a", "b"], env=env, cwd=self.work)

    def test_plain_pythonpath_entries_are_served_as_they_are(self):
        libs = [self.work / "lib2", self.work / "lib3"]
        for lib in libs:
            lib.mkdir(exist_ok=True)
        path = self.script("pp.py", "import sys\nprint(sys.path)\n")
        self.compare([path], env={"PYTHONPATH": os.pathsep.join(map(str, libs))})

    def test_pythonpath_real_python3_rewrites_falls_back(self):
        # An empty entry, a repeat, a relative entry and a trailing slash: real python3 rewrites each, so the server declines them.
        lib = self.work / "lib2"
        lib.mkdir(exist_ok=True)
        path = self.script("pp2.py", "import sys\nprint(sys.path)\n")
        for pp in (f"{lib}{os.pathsep}{os.pathsep}{lib}", f"{lib}{os.pathsep}{lib}", "lib2", f"{lib}/"):
            with self.subTest(pythonpath=pp):
                self.compare([path], env={"PYTHONPATH": pp}, served=False)

    def test_pythonpath_with_sitecustomize_falls_back(self):
        # The server already ran site.main() before forking, so a PYTHONPATH carrying sitecustomize/usercustomize must run real python3.
        path = self.script("sc_probe.py", "import sys\nprint('sc', 'sitecustomize' in sys.modules, 'uc', 'usercustomize' in sys.modules)\n")
        for rel in ("sitecustomize.py", "sitecustomize/__init__.py", "usercustomize.py", "usercustomize/__init__.py"):
            with self.subTest(hook=rel):
                hook_dir = self.work / f"hook_{rel.replace('/', '_').replace('.', '_')}"
                target = hook_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("# startup hook\n", encoding="utf-8")
                self.compare([path], env={"PYTHONPATH": str(hook_dir)}, served=False)

    def test_exit_statuses(self):
        cases = {"sys.exit(0)": 0, "sys.exit(7)": 7, "sys.exit('boom')": 1, "sys.exit()": 0, "sys.exit(-1)": 255, "sys.exit(256)": 0}
        for i, (stmt, rc) in enumerate(cases.items()):
            with self.subTest(stmt=stmt):
                got = self.compare([self.script(f"exit{i}.py", f"import sys\n{stmt}\n")])
                self.assertEqual(got.returncode, rc)
                if stmt == "sys.exit('boom')":
                    self.assertEqual(got.stderr, b"boom\n")

    def test_uncaught_exceptions_print_the_real_traceback(self):
        deep = self.script("deep.py", "def inner():\n    raise ValueError('deep')\n\ndef outer():\n    inner()\n\nouter()\n")
        got = self.compare([deep])
        self.assertEqual(got.returncode, 1)
        self.assertNotIn(b"ci-pyfork", got.stderr)   # no frame of the server's own code
        self.same_output([self.script("syntax.py", "print((\n")])   # a compile error runs no probe line, so there is no parent pid to check
        got = self.compare(["-c", PROBE + "x = 1\nraise KeyError('k')\n"])
        self.assertIn(b"raise KeyError('k')", got.stderr)   # the -c source line, as real python3 shows it

    def test_keyboard_interrupt_ends_by_sigint_as_real_python3_does(self):
        got = self.compare([self.script("ki.py", "raise KeyboardInterrupt\n")])
        self.assertEqual(got.returncode, -signal.SIGINT)

    def test_tempfile_follows_tmpdir(self):
        tmpdir = self.work / "tmpdir"
        tmpdir.mkdir(exist_ok=True)
        got = self.compare([self.script("tmp.py", "import tempfile\nprint(tempfile.gettempdir())\n")], env={"TMPDIR": str(tmpdir)})
        self.assertEqual(got.stdout.split(b"\n")[1], str(tmpdir).encode())

    def test_a_worker_starts_without_the_modules_real_python3_does_not_load(self):
        # Real python3 has not loaded these at start, and session-cost, kgate-split and run-and-wake probe sys.modules for them.
        probe = ("import sys\nprint([m for m in ('tempfile', 'tomllib', 'urllib.request', 'logging', 'unittest.mock', 'traceback')"
                 " if m in sys.modules])\n")
        self.compare([self.script("startup.py", probe)])

    def test_a_signal_the_client_ignores_stays_ignored_in_the_worker_and_one_it_does_not_is_default(self):
        # Real python3 inherits an ignored SIGHUP; the worker gets the client's dispositions through the call's mask.
        probe = self.script("ignored.py", "import signal\nprint('SIGHUP ignored', signal.getsignal(signal.SIGHUP) is signal.SIG_IGN)\n")
        ignore_hup = lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN)
        default_hup = lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL)
        ignored = subprocess.run([str(self.shim), probe], env=self.env(), cwd=self.work, stdin=subprocess.DEVNULL, capture_output=True,
                                 timeout=60, preexec_fn=ignore_hup)
        self.assertEqual(first_line(ignored.stdout), f"ppid {self.server.pid}", "the call was not served")
        self.assertIn(b"SIGHUP ignored True\n", ignored.stdout)
        plain = subprocess.run([str(self.shim), probe], env=self.env(), cwd=self.work, stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=60, preexec_fn=default_hup)
        self.assertEqual(first_line(plain.stdout), f"ppid {self.server.pid}", "the plain call was not served")
        self.assertIn(b"SIGHUP ignored False\n", plain.stdout)

    def test_calls_do_not_leak_into_each_other(self):
        leak = self.script("leak_a.py", "import atexit, os, sys\nos.environ['LEAK_A'] = '1'\nsys.path.insert(0, '/nonexistent-pyfork-leak')\n"
                                        "sys.argv.append('leaked')\natexit.register(print, 'A atexit')\n")
        check = self.script("leak_b.py", "import os, sys\nprint('env', os.environ.get('LEAK_A'))\n"
                                         "print('path', '/nonexistent-pyfork-leak' in sys.path)\nprint('argv', sys.argv)\n")
        a = self.shim_run([leak])
        self.assertEqual(a.returncode, 0)
        self.assertEqual(a.stdout.count(b"A atexit"), 1)   # the first call's atexit ran, once, in its own exit
        b = self.compare([check])
        self.assertNotIn(b"A atexit", b.stdout)
        self.assertNotIn(b"'leaked'", b.stdout)
        self.assertIn(b"env None\n", b.stdout)
        self.assertIn(b"path False\n", b.stdout)
        rnd = self.script("rnd.py", "import random\nprint('rnd', random.random())\n")
        self.assertNotEqual(rest(self.shim_run([rnd]).stdout), rest(self.shim_run([rnd]).stdout))   # each worker reseeds

    def test_u_flag_delivers_output_before_exit(self):
        path = self.script("early.py", "import sys\nprint('early')\nsys.stdin.read()\n")   # blocks until a stdin that never closes
        for label, cmd in (("shim", [str(self.shim), "-u", path]), ("real", [REAL, "-u", path])):
            with self.subTest(label=label):
                env = self.env() if label == "shim" else dict(BASE)
                proc = subprocess.Popen(cmd, env=env, cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                lines = Lines(proc.stdout.fileno())
                try:
                    parent = first_line(lines.line())
                    self.assertEqual(parent, f"ppid {self.server.pid if label == 'shim' else os.getpid()}")
                    self.assertEqual(lines.line(), b"early\n")   # arrives while the process still runs
                    proc.send_signal(signal.SIGTERM)
                    self.assertEqual(proc.wait(timeout=20), -signal.SIGTERM)
                finally:
                    proc.kill()
                    for f in (proc.stdin, proc.stdout, proc.stderr):
                        f.close()

    def test_sigterm_reaches_the_worker_and_the_worker_ends(self):
        path = self.script("block.py", "import os, sys\nprint('started', os.getpid(), flush=True)\nsys.stdin.read()\n")
        proc = subprocess.Popen([str(self.shim), path], env=self.env(), cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        lines = Lines(proc.stdout.fileno())
        try:
            self.assertEqual(first_line(lines.line()), f"ppid {self.server.pid}")
            worker = int(lines.line().split()[1])
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=20), -signal.SIGTERM)
            self.assertTrue(ended(worker))
        finally:
            proc.kill()
            for f in (proc.stdin, proc.stdout, proc.stderr):
                f.close()

    def test_client_killed_takes_its_worker_so_no_pipe_stays_open(self):
        path = self.script("hang.py", "import os, sys\nprint('started', os.getpid(), flush=True)\nsys.stdin.read()\n")
        proc = subprocess.Popen([str(self.shim), path], env=self.env(), cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        lines = Lines(proc.stdout.fileno())
        try:
            lines.line()
            worker = int(lines.line().split()[1])
            proc.kill()
            proc.wait(timeout=20)
            self.assertTrue(ended(worker), "the worker outlived its client: a timeout kill would leave it holding the pipes")
        finally:
            for f in (proc.stdin, proc.stdout, proc.stderr):
                f.close()

    def test_client_killed_takes_its_workers_children_too(self):
        # A served worker that spawns a child holding stdout open must not leave that child alive when the client is killed (e.g. killpg).
        path = self.script("hang_child.py",
                           "import subprocess\n"
                           "subprocess.Popen(['sh', '-c', 'echo child $$; exec cat']).wait()\n")
        proc = subprocess.Popen([str(self.shim), "-u", path], env=self.env(), cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        lines = Lines(proc.stdout.fileno())
        try:
            self.assertEqual(first_line(lines.line()), f"ppid {self.server.pid}")
            child = int(lines.line().split()[1])
            proc.kill()
            proc.wait(timeout=20)
            self.assertTrue(ended(child), "the worker's child outlived the killed client and would hold the pipe open")
        finally:
            proc.kill()
            for f in (proc.stdin, proc.stdout, proc.stderr):
                f.close()

    def test_new_session_falls_back_to_real_python3(self):
        path = self.script("pgrp.py", "import os\nprint(os.getppid())\n")
        r = subprocess.run([str(self.shim), path], env=self.env(), cwd=self.work, capture_output=True, text=True,
                           start_new_session=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotEqual(int(r.stdout.strip().splitlines()[-1]), self.server.pid)

    def test_no_descriptor_leaks_into_a_call(self):
        self.compare([self.script("fds.py", "import os\nprint('fds', sorted(os.listdir('/proc/self/fd')))\n")])

    def test_served_call_has_the_server_as_parent_and_real_sys_executable_by_default(self):
        got = self.shim_run(["-c", "import sys\nprint(sys.executable)\n"])
        self.assertEqual(got.stdout, (REAL + "\n").encode())
        got = self.shim_run(["-c", "import sys\nprint(sys.executable)\n"], env={"CI_PY_FORK_BIN": str(self.shim)})
        self.assertEqual(got.stdout, (str(self.shim) + "\n").encode())

    # Calls the server does not take: real python3 runs them, in this process.

    def test_version_and_module_calls_fall_back(self):
        self.same_output(["--version"])
        self.same_output(["-m", "json.tool"], stdin=b'{"a": 1}')
        (self.work / "ppidprobe.py").write_text(PROBE)
        self.compare(["-m", "ppidprobe"], served=False)

    def test_stdin_script_and_no_script_fall_back(self):
        code = PROBE + "print('from stdin')\n"
        self.compare(["-"], stdin=code.encode(), served=False)
        self.compare([], stdin=code.encode(), served=False)

    def test_options_the_server_does_not_take_fall_back(self):
        path = self.script("opt.py", "print('opt')\n")
        for opts in (["-O"], ["-X", "utf8=0"], ["-B"]):
            with self.subTest(opts=opts):
                self.compare([*opts, path], served=False)

    def test_non_allowlisted_python_variable_falls_back(self):
        self.compare([self.script("hs.py", "print('hash')\n")], env={"PYTHONHASHSEED": "0"}, served=False)

    def test_stdout_and_stderr_share_a_pipe_in_the_order_real_python3_writes_them(self):
        # stderr is written as it is made, stdout when it is flushed: with both on one pipe, real python3's order is the one to match.
        body = ("import os, sys\nprint('ppid', os.getppid(), file=sys.stderr)\n"
                "print('o1'); print('e1', file=sys.stderr); print('o2')\n"
                "sys.stderr.write('e2 no newline'); print('o3')\n")
        path = self.work / "merge.py"
        path.write_text(body, encoding="utf-8")
        got = subprocess.run([str(self.shim), str(path)], env=self.env(), cwd=self.work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=60)
        want = subprocess.run([REAL, str(path)], env=BASE, cwd=self.work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=60)
        self.assertEqual(first_line(got.stdout), f"ppid {self.server.pid}", "the merged-pipe call was not served")
        self.assertEqual(got.stdout.split(b"\n", 1)[1], want.stdout.split(b"\n", 1)[1])

    def test_call_the_server_declines_falls_back(self):
        # PYTHONIOENCODING is allowed, but the server's streams were made without it: it declines, and real python3 runs the call.
        path = self.script("enc.py", "print('café')\n")
        got = self.compare([path], env={"PYTHONIOENCODING": "latin-1"}, served=False)
        self.assertIn(b"caf\xe9", got.stdout)
        self.compare(["-I", path], env={"PYTHONIOENCODING": "latin-1"}, served=False)

    # A call under a resource limit the server lacks (a shell's `ulimit -f`), or with a terminal on its stdio, runs real python3. The probe
    # prints whether json is loaded: the server preloads it into every worker, and real python3 does not load it at start.

    def test_a_call_under_a_limit_the_server_lacks_runs_real_python3(self):
        code = ("import resource, sys\nprint('fsize', resource.getrlimit(resource.RLIMIT_FSIZE)[0])\n"
                "print('json loaded', 'json' in sys.modules)\n")
        args = ["-c", code]

        def limit():
            resource.setrlimit(resource.RLIMIT_FSIZE, (16, 16))
        got = subprocess.run([str(self.shim), *args], env=self.env(), cwd=self.work, capture_output=True, timeout=60, preexec_fn=limit)
        want = subprocess.run([REAL, *args], env=BASE, cwd=self.work, capture_output=True, timeout=60, preexec_fn=limit)
        self.assertEqual((got.returncode, got.stdout, got.stderr), (want.returncode, want.stdout, want.stderr))
        self.assertIn(b"fsize 16\n", got.stdout, "the call has the caller's limit")
        self.assertIn(b"json loaded False", got.stdout, "the call ran in real python3")
        served = self.shim_run(args).stdout
        self.assertIn(b"json loaded True", served, "without the limit the call is served")
        self.assertNotIn(b"fsize 16\n", served)

    def test_a_call_with_a_terminal_on_its_stdio_runs_real_python3(self):
        args = ["-c", "import sys\nprint('json loaded', 'json' in sys.modules)\n"]
        self.assertIn(b"json loaded True", self.shim_run(args).stdout, "without a terminal the call is served")
        self.assertIn(b"json loaded False", self.under_a_terminal(args), "with a terminal it runs real python3")

    def under_a_terminal(self, args):
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execve(str(self.shim), [str(self.shim), *args], self.env())
            finally:
                os._exit(127)
        chunks = []
        while select.select([fd], [], [], 30)[0]:
            try:
                data = os.read(fd, 4096)
            except OSError:   # the terminal closes when the child ends
                break
            if not data:
                break
            chunks.append(data)
        os.waitpid(pid, 0)
        os.close(fd)
        return b"".join(chunks).replace(b"\r", b"")

    def test_descriptor_above_2_falls_back_and_stays_open(self):
        path = self.script("fdpass.py", "import os\nprint('fds', sorted(os.listdir('/proc/self/fd')))\n")
        r, w = os.pipe()
        try:
            got = subprocess.run([str(self.shim), path], env=self.env(), cwd=self.work, capture_output=True, pass_fds=(w,), timeout=60)
        finally:
            os.close(r)
            os.close(w)
        self.assertEqual(first_line(got.stdout), f"ppid {os.getpid()}")
        self.assertIn(f"'{w}'".encode(), got.stdout)

    def test_fallback_runs_real_python3_by_its_real_path(self):
        # No CI_PY_FORK_SOCK: the shim execs real python3 under its real path, so sys.executable is that path, not the shim's.
        env = dict(BASE, PATH=f"{self.shim.parent}{os.pathsep}{BASE['PATH']}", CI_PY_FORK_REAL_PYTHON=REAL)
        got = subprocess.run(["python3", "-c", "import sys; print(sys.executable)"], env=env, cwd=self.work, capture_output=True, timeout=60)
        self.assertEqual(got.stdout, (REAL + "\n").encode(), got.stderr)


class ShimScrubbedEnvCall(unittest.TestCase):
    """The CI shape: the shim is first on PATH, and the call's environment has no CI_PY_FORK_* (a suite can scrub its environment). The shim
    is built with real python3 baked in, as ci-linux.sh builds it, so the call runs real python3 and exits 0."""

    def test_a_scrubbed_environment_call_runs_real_python3(self):
        with tempfile.TemporaryDirectory(prefix="pf-scrub-", dir="/tmp") as d:
            shim = Path(d) / "python3"
            cc = subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", f'-DCI_PY_FORK_REAL_DEFAULT="{REAL}"', "-o", str(shim), str(CLIENT)],
                                capture_output=True, text=True)
            self.assertEqual(cc.returncode, 0, cc.stderr)
            env = {"PATH": f"{d}{os.pathsep}{BASE['PATH']}"}
            got = subprocess.run(["python3", "-c", "import sys; print('scrubbed ok', sys.version_info[0])"], env=env, cwd=d,
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual((got.returncode, got.stdout, got.stderr), (0, "scrubbed ok 3\n", ""))


# Not discovered by unittest (the names start with bench, not test): no test, and so no skip, is recorded for them. --bench runs them.
class PyforkBench(ServerCase):
    def bench_200_starts_real_and_pyfork(self):
        code = "import json, pathlib, argparse; print(1)"
        for label, cmd, env in (("real", [REAL, "-c", code], BASE), ("pyfork", [str(self.shim), "-c", code], self.env())):
            with self.subTest(label=label):
                start_wall, start_cpu = time.perf_counter(), pod_cpu_seconds()
                for _ in range(200):   # a fixed count of starts, not a wait: the job's own time limit bounds a hang
                    got = subprocess.run(cmd, env=env, cwd=self.work, capture_output=True)
                    self.assertEqual(got.stdout, b"1\n")
                print(f"bench 200 starts {label}: wall {time.perf_counter() - start_wall:.2f} s, "
                      f"cpu {pod_cpu_seconds() - start_cpu:.2f} s", file=sys.stderr)

    def bench_routing_reaches_the_server(self):
        # Proof that the wiring works, not a timing: a suite that ci-par-suites.py runs with the shim on PATH and CI_PY_FORK_BIN set has the shim as
        # sys.executable, and its python3 call is answered by the server (the call's parent is the server). The "off" arm has neither.
        suite = self.work / "probe"
        suite.mkdir()
        out = self.work / "routing.out"
        (suite / "test_probe.py").write_text(
            "import os, subprocess, sys, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_probe(self):\n"
            "        got = subprocess.run(['python3', '-c', 'import os; print(os.getppid())'], capture_output=True, text=True, check=True)\n"
            f"        open({str(out)!r}, 'w').write(sys.executable + ' ' + got.stdout.strip() + '\\n')\n")
        for arm, env in (("off", SUITE_ENV), ("on", self.on_env())):
            with self.subTest(arm=arm):
                if out.exists():
                    out.unlink()
                got = subprocess.run([REAL, str(ROOT / "scripts" / "ci-par-suites.py"), "1", str(suite)], env=env, cwd=ROOT, capture_output=True,
                                     text=True, timeout=600)
                self.assertEqual(got.returncode, 0, got.stdout[-2000:])
                exe, ppid = out.read_text().split()
                if arm == "on":
                    self.assertEqual((exe, ppid), (str(self.shim), str(self.server.pid)))
                else:
                    self.assertEqual((exe, ppid == str(self.server.pid)), (REAL, False))

    def on_env(self):
        # what ci-linux.sh exports: the variables only. Each suite's child puts the shim first on its PATH (scripts/ci_pyfork.py).
        return dict(SUITE_ENV, CI_PY_FORK_SOCK=str(self.sock), CI_PY_FORK_REAL_PYTHON=REAL, CI_PY_FORK_BIN=str(self.shim))

    def bench_real_suites_shim_off_and_on(self):
        # Each suite runs through scripts/ci-par-suites.py, as ci-linux.sh runs it. The "on" arm has what ci-linux.sh sets (see on_env); "off" has
        # none of it. The arms alternate, and each arm's CPU is the pod's counter (cgroup usage_usec), which counts the server's workers too: the
        # per-child rusage that ci-par-suites.py reports leaves the server's work out, so it is not used here.
        sys.path.insert(0, str(ROOT / "scripts"))
        import ci_pyfork
        off_env, on_env = dict(SUITE_ENV), self.on_env()
        for suite in ("tests/auditing-obligations", "tests/untested-hunks-check"):
            ran = set()
            for arm, env in (("off", off_env), ("on", on_env), ("off", off_env), ("on", on_env)):
                self.assertEqual(ci_pyfork.plan(suite, env)["mode"], "pyfork" if arm == "on" else "off", f"the {arm} arm's routing")
                start_wall, start_cpu = time.perf_counter(), pod_cpu_seconds()
                got = subprocess.run([REAL, str(ROOT / "scripts" / "ci-par-suites.py"), "2", suite], env=env, cwd=ROOT, capture_output=True,
                                     text=True, timeout=3600)
                wall, cpu = time.perf_counter() - start_wall, pod_cpu_seconds() - start_cpu
                self.assertEqual(got.returncode, 0, got.stderr[-3000:])
                (result,) = json.loads(got.stdout)
                self.assertEqual(result["rc"], 0, result["out"][-3000:])
                count = re.search(r"Ran (\d+) tests?", result["out"])
                ran.add(count.group(1) if count else None)
                print(f"bench {suite} {arm}: wall {wall:.1f} s, cpu {cpu:.1f} s, ran {count and count.group(1)}", file=sys.stderr)
            self.assertEqual(len(ran), 1, f"the shim changed how many tests ran in {suite}: {ran}")


if __name__ == "__main__":
    if "--bench" in sys.argv:
        sys.argv.remove("--bench")
        loader = unittest.TestLoader()
        loader.testMethodPrefix = "bench"
        result = unittest.TextTestRunner(verbosity=2).run(loader.loadTestsFromTestCase(PyforkBench))
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main()
