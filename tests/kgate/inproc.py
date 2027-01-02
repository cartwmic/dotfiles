"""Run the kgate client and the fake cluster inside the test process.

A test used to start the client as a process, and the client started the fake `ssh` (a Python script) once for every kubectl call, so one test paid for a
Python start per call. Here the client's `main` is called in this process, and a client call of `ssh` is answered by running the same fake-ssh source in this
process: same text, same environment, same answers. The one call that streams (`exec -i`, the pod side) still starts the fake as a process.

The clock is injected too: `Clock.sleep` moves the clock forward and returns at once, so a wait the client does for a timer (the 20 s queue settle, a 2 s poll)
costs nothing. A test that has another actor (a second client, a thread that changes a file at a given time) must not use it: that actor moves in real time. Such
a test runs the client as a process (`Black.kgate` does so when the test has started a second client, or its class says `INPROC = False`).
"""
import contextlib
import fcntl
import importlib.machinery
import io
import os
import re
import signal
import subprocess
import sys
import threading
import time as real_time
import types
import warnings
from pathlib import Path

_LOAD = re.compile(r"import importlib\.machinery, importlib\.util, sys\nloader = .*?\nK = .*?\nloader\.exec_module\(K\)\n", re.S)


class Clock:
    """The `time` the client sees: the real clock plus every second `sleep` was asked to wait. Nothing sleeps. `at` runs a function when the clock reaches a time,
    for what a test used to do on a timer thread (lift a hold after 5 s): it happens when the client's clock gets there, not when the wall clock does."""

    def __init__(self):
        self.skipped = 0.0
        self.events = []

    def time(self):
        self.fire()
        return real_time.time() + self.skipped

    def monotonic(self):
        self.fire()
        return real_time.monotonic() + self.skipped

    def sleep(self, seconds):
        if seconds > 0:
            self.skipped += seconds
        self.fire()

    advance = sleep   # a test's own move of the virtual clock: nothing waits, the clock is the test's

    def at(self, seconds, function):
        self.events.append((real_time.time() + self.skipped + seconds, function))

    def fire(self):
        if self.events:
            now = real_time.time() + self.skipped
            due = [e for e in self.events if e[0] <= now]
            self.events = [e for e in self.events if e[0] > now]
            for _, function in due:
                function()

    def __getattr__(self, name):
        return getattr(real_time, name)


class Stopped(BaseException):
    """Raised in a client thread that is still waiting when its test ends."""


class Sched(Clock):
    """A virtual clock that several threads share: a thread that sleeps waits for the clock to reach its wake time, and the clock jumps ahead when every thread that
    is registered (the test's own thread, each client thread and the threads they start) is asleep or waiting on a `wait_for`. Real work (a pipe read, a lock, a child
    process) is not asleep: time stands still until it is done. A thread that nothing registered (the client's own sampler) just waits for the clock to pass."""

    STUCK_S = 0.3   # real seconds a thread has waited with another one in real work (a pipe the fake fills after a sleep, say) before the clock jumps anyway
    # A test that has no such pipe sets `stuck_s = None`: then the clock moves only when every registered thread is asleep or waiting, so real work that is slow
    # (a busy host) never moves it, and what the test checks cannot depend on how long the work took.

    def __init__(self):
        super().__init__()
        self.cond = threading.Condition()
        self.running = 1   # the test's thread
        self.sleepers = []
        self.waiters = []
        self.local = threading.local()
        self.local.registered = True
        self.stopped = False
        self.last_jump = real_time.monotonic()
        self.stuck_s = self.STUCK_S

    def registered(self):
        return getattr(self.local, "registered", False)

    def now(self):
        return real_time.time() + self.skipped

    def _can_jump(self):
        return self.running <= 0 and (self.sleepers or self.waiters) and not any(predicate() for predicate in self.waiters)

    def _jump(self):
        """Every registered thread is waiting: move the clock to the earliest wake time."""
        if self.sleepers:
            ahead = min(self.sleepers) - self.now()
            if ahead > 0:
                self.skipped += ahead
        self.last_jump = real_time.monotonic()
        self.cond.notify_all()

    def sleep(self, seconds):
        if seconds <= 0:
            self.fire()
            return
        with self.cond:
            wake = self.now() + seconds
            registered = self.registered()
            self.sleepers.append(wake)
            if registered:
                self.running -= 1
                self.cond.notify_all()
            quiet = real_time.monotonic()
            try:
                # safety-deadline: A stopped virtual clock must interrupt blocked clients.
                while self.now() < wake:
                    if self.stopped:
                        raise Stopped()
                    if registered and self._can_jump():
                        self._jump()
                        self.cond.wait(0.001)   # let the threads that were woken take the lock
                        continue
                    if registered and self.running > 0 and self.stuck_s is not None and real_time.monotonic() - max(quiet, self.last_jump) > self.stuck_s:
                        self._jump()   # stuck: a registered thread has been in real work for stuck_s while all others waited
                        self.cond.wait(0.001)
                        continue
                    self.cond.wait(min(max(wake - self.now(), 0.001), 0.05))
            finally:
                self.sleepers.remove(wake)
                if registered:
                    self.running += 1
        self.fire()

    advance = sleep

    def wait_for(self, predicate, what="the client", real_timeout=120):
        """Block the calling (registered) thread until predicate() is true, letting the clock jump meanwhile."""
        end = real_time.monotonic() + real_timeout
        with self.cond:
            if predicate():
                return
            self.running -= 1
            self.waiters.append(predicate)
            self.cond.notify_all()
            try:
                # safety-deadline: A missing client event fails with its name.
                while not predicate():
                    if self.stopped:
                        raise Stopped()
                    if self._can_jump():
                        self._jump()
                        self.cond.wait(0.001)
                        continue
                    if real_time.monotonic() > end:
                        raise AssertionError("stuck waiting for %s" % what)
                    self.cond.wait(0.05)
            finally:
                self.waiters.remove(predicate)
                self.running += 1

    def changed(self):
        with self.cond:
            self.cond.notify_all()

    def spawn(self, target, daemon=True):
        """A thread the clock knows about: it counts as running from the moment it is made, and no longer once it ends."""
        with self.cond:
            self.running += 1

        def main():
            self.local.registered = True
            try:
                target()
            except Stopped:
                pass
            finally:
                with self.cond:
                    self.running -= 1
                    self.cond.notify_all()
        thread = threading.Thread(target=main, daemon=daemon)
        thread.start()
        return thread

    def join(self, thread):
        self.wait_for(lambda: not thread.is_alive(), "a thread")

    def stop(self):
        with self.cond:
            self.stopped = True
            self.cond.notify_all()


class Text:
    """A text stream over a binary one, as `sys.stdout` and `sys.stdin` are to the fake: `.buffer` is the binary side."""

    def __init__(self, buffer):
        self.buffer = buffer

    def write(self, text):
        self.buffer.write(text.encode())
        return len(text)

    def read(self):
        return self.buffer.read().decode()

    def flush(self):
        self.buffer.flush()


class PathWith:
    """`os.path` where `~` is the HOME of this environment (expanduser reads the real one)."""

    def __init__(self, environ):
        self.environ = environ

    def expanduser(self, path):
        home = self.environ.get("HOME")
        if home is not None and isinstance(path, str) and (path == "~" or path.startswith("~/")):
            return home.rstrip("/") + path[1:] if path != "~" else home
        return os.path.expanduser(path)

    def __getattr__(self, name):
        return getattr(os.path, name)


class OsWith:
    """`os` with another environment: the one the pod's exec would have had."""

    def __init__(self, environ, cwd=None):
        self.environ = environ
        self.cwd = cwd
        self.path = PathWith(environ)

    def getcwd(self):
        return self.cwd if self.cwd is not None else os.getcwd()

    def statvfs(self, path):
        """The space at `path`: in blocks of 4096, the size and the use that the file FAKE_SPACE names holds, when a test sets it (CMD can rewrite the file); FAKE_DOCKER_SPACE is the same for the space of Docker's data.
        When FAKE_SPACE names a folder, the space is the real one that folder is on."""
        fake = self.environ.get("FAKE_DOCKER_SPACE" if path == self.environ.get("KGATE_DOCKER_DATA") else "FAKE_SPACE")
        if not fake or os.path.isdir(fake):
            return os.statvfs(fake or path)
        with open(fake) as f:
            words = f.read().split()
        size, used = (int(w) for w in words) if len(words) == 2 else (1, 0)   # read while CMD was writing it: an empty space
        return types.SimpleNamespace(f_blocks=size, f_bfree=size - used, f_frsize=4096)

    def __getattr__(self, name):
        return getattr(os, name)


class Pod:
    """The pod side (`kgate --pod JOB`) of a fake `exec -i`, run on a thread of this process: a fresh load of the client with its own `sys` (stdout is the exec
    stream), its own environment, and CMD's output going into the same stream. Quacks like the `Popen` the fake started: stdout, kill, wait."""

    def __init__(self, script, jobfile, env):
        self.script, self.jobfile, self.env = script, jobfile, env
        read, write = os.pipe()
        self.stdout = os.fdopen(read, "rb")
        self.write = os.fdopen(write, "wb", buffering=0)
        self.code = None
        self.sessions = []   # CMD's process, each in a session of its own: what a delete of the pod ends (end())
        self.thread = threading.Thread(target=self.main, daemon=True)
        self.thread.start()

    def main(self):
        mod = fresh_client(self.script, real_time, [])
        mod.sys = types.SimpleNamespace(stdout=Text(self.write), stderr=Text(self.write), stdin=None, argv=["kgate"], executable=sys.executable, exit=sys.exit)
        mod.os = OsWith(self.env)
        fds = []
        held = mod.hold_cache
        mod.hold_cache = lambda *args: fds.append(held(*args)) or fds[-1]

        class Sub:
            def __getattr__(_self, name):
                return getattr(subprocess, name)

            def call(_self, argv, **kw):   # CMD writes where the pod's stdout and stderr go: the exec stream
                with subprocess.Popen(argv, stdout=self.write, stderr=self.write, start_new_session=True, **kw) as cmd:
                    self.sessions.append(cmd.pid)
                    return cmd.wait()
        mod.subprocess = Sub()
        try:
            self.code = mod.pod_main(self.jobfile)
        except BaseException:
            import traceback
            self.write.write(traceback.format_exc().encode())
            self.code = 1
        finally:
            for fd in fds:
                if fd is not None:   # no cache folder: nothing held
                    with contextlib.suppress(OSError):
                        os.close(fd)
            self.write.close()

    def kill(self):
        pass

    def end(self):
        """What deleting the pod does to what CMD left running there (a `( sleep 40 ) &` that holds the stream): its session ends, by its own id."""
        for sid in self.sessions:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(sid, signal.SIGKILL)

    def wait(self):
        self.thread.join()
        return self.code


class FakeSsh:
    """The text of a fake `ssh` (or `kubectl`) script, run in this process for each call of it: `run` for a call that answers and ends, `popen` for the
    streaming `exec -i`."""

    def __init__(self, source, clock, script, program="ssh"):
        self.clock, self.script, self.program = clock, script, program
        self.started = []   # every `popen` stream, for settle()
        self.pods = []   # every pod side the streams ran, for settle()
        # real-clock: This rewrites fixture source to use the injected clock.
        source = source.replace("time.sleep(", "_sleep(").replace("signal.pause()", "_sleep(10 ** 9)").replace("subprocess.call(", "_call(")   # a call that never answers lasts to the caller's timeout
        imports = {"ssh": "import json, os, sys, time", "kubectl": "import json, os, shutil, sys, time"}[program]
        assert imports in source, "the fake no longer imports what this expects"
        source = source.replace(imports, imports.replace(" sys,", "").replace(" os,", "").replace(", time", ""))
        pod = 'proc = subprocess.Popen([sys.executable, "%s/tmp/%s/kgate.py" % (jobroot, job), "--pod", "%s/tmp/%s/job.json" % (jobroot, job)], env=env, stdout=subprocess.PIPE, start_new_session=bool(os.environ.get("FAKE_DIE")))'
        if program == "ssh":   # the pod side of the homelab fake is the client itself: it runs here too (class Pod)
            assert pod in source, "the fake ssh no longer starts the pod side this way"
            source = source.replace(pod, 'proc = _pod("%s/tmp/%s/job.json" % (jobroot, job), env)')
        key = program + source
        if key not in _FAKES:   # one compile for all the tests that use the same fake text
            _FAKES[key] = compile(source, "fake-" + program, "exec")
        self.code = _FAKES[key]

    def namespace(self, argv, stdin, stdout, stderr, timeout, direct=False, env=None):
        left = [timeout]

        def sleep(seconds):   # a fake that takes longer than the caller waits is cut off at the caller's timeout, as the process was
            if left[0] is not None and seconds > left[0]:
                # real-clock: Advance the injected clock to the client deadline.
                self.clock.sleep(left[0])
                raise subprocess.TimeoutExpired(argv, timeout)
            # real-clock: Advance the injected clock by the requested duration.
            self.clock.sleep(seconds)
            if left[0] is not None:
                left[0] -= seconds

        def call(command, **kw):   # a child that writes to the fake's stdout (tar of /out): what it writes goes where the fake's own output goes
            if direct:   # the stream of an exec: the child writes into it, and a process it leaves behind keeps it open, as with a real pipe
                return subprocess.call(command, stdout=stdout.buffer, stderr=stderr.buffer, **kw)
            done = subprocess.run(command, stdout=subprocess.PIPE, **kw)
            stdout.buffer.write(done.stdout)
            return done.returncode
        shim = types.SimpleNamespace(argv=[self.program, *argv[1:]], stdin=stdin, stdout=stdout, stderr=stderr, executable=sys.executable, exit=sys.exit)

        def print_(*args, **kw):
            kw.setdefault("file", stdout)
            print(*args, **kw)
        return {"__name__": "__main__", "sys": shim, "os": OsWith(os.environ if env is None else env), "time": self.clock, "print": print_, "_sleep": sleep, "_call": call,
                "_pod": lambda jobfile, env: self.pods.append(Pod(self.script, jobfile, env)) or self.pods[-1]}

    def execute(self, namespace):
        try:
            exec(self.code, namespace)
            return 0
        except SystemExit as e:
            return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):   # KeyboardInterrupt: a stop of the client that runs this fake in its own process, not a failure of the fake
            raise
        except BaseException:
            import traceback
            namespace["sys"].stderr.write(traceback.format_exc())
            return 1

    def run(self, argv, stdin, timeout, env=None):
        """What `subprocess.run(["ssh", ...], input=stdin, timeout=timeout, stdout=PIPE, stderr=PIPE)` gives."""
        out, err = io.BytesIO(), io.BytesIO()
        code = self.execute(self.namespace(argv, Text(io.BytesIO(stdin or b"")), Text(out), Text(err), timeout, env=env))
        return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())

    def streams(self, argv):
        """Is this the streaming exec, which `popen` can run here? (A test that kills the fake mid-stream, FAKE_DIE, wants the process.)"""
        words = argv[-1].split() if self.program == "ssh" else argv
        return "exec" in words and "-i" in words[words.index("exec"):] and not os.environ.get("FAKE_DIE")

    def popen(self, argv, stdout, env=None):
        """What `subprocess.Popen(["ssh", ...], stdin=PIPE, stdout=fd, stderr=STDOUT)` gives: the fake runs on a thread, reading what is written to .stdin."""
        read, write = os.pipe()
        into = os.fdopen(os.dup(stdout), "wb", buffering=0)
        proc = types.SimpleNamespace(stdin=os.fdopen(write, "wb"), returncode=None, pid=0)

        def main():
            with os.fdopen(read, "rb") as source:
                proc.returncode = self.execute(self.namespace(argv, Text(source), Text(into), Text(into), None, direct=True, env=env))
            into.close()
        spawn = getattr(self.clock, "spawn", None)
        proc.thread = spawn(main) if spawn else threading.Thread(target=main, daemon=True)
        if not spawn:
            proc.thread.start()
        self.started.append(proc)
        proc.poll = lambda: proc.returncode
        proc.stopped = False

        def terminate():   # the process was cut off: what is still running on its thread is left to end by itself, as a process the signal does not wait for
            proc.stopped = True

        def wait():
            if proc.stopped and proc.thread.is_alive():
                return -signal.SIGTERM
            if hasattr(self.clock, "join"):
                self.clock.join(proc.thread)
            else:
                proc.thread.join()
            return proc.returncode
        proc.terminate = proc.kill = terminate
        proc.wait = wait
        return proc


def settle(fakes, real_timeout=120):
    """End what each pod side's CMD left running, as the pod's delete does, then wait until every stream the fakes ran has ended. A stream the client cut off
    (terminate) goes on until its pod side's command is over and then writes into the test's folder (cmd-ended); a test that ends first removes that folder
    under it, and the error the thread then raises lands in whatever stderr a later test is capturing. A test calls this before its folder goes; a stream
    still running after `real_timeout` real seconds fails the test that left it."""
    for fake in fakes:
        for pod in fake.pods:
            pod.end()
    for fake in fakes:
        for proc in fake.started:
            if not proc.thread.is_alive():
                continue
            if hasattr(fake.clock, "join"):
                fake.clock.join(proc.thread)
            else:
                proc.thread.join(real_timeout)
            if proc.thread.is_alive():
                raise AssertionError("a fake %s stream was still running %d s after its test ended" % (fake.program, real_timeout))


class Subprocess:
    """`subprocess` as the client sees it: a call of `ssh` that this process can answer is answered here, everything else is the real thing."""

    def __init__(self, fakes, env=None, cwd=None):
        self.fakes = {fake.program: fake for fake in fakes}
        self.env, self.cwd = env, cwd   # a client on a thread has its own: a child it starts gets them, not the test process's

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def fake_for(self, argv):
        return self.fakes.get(argv[0]) if isinstance(argv, list) and argv else None

    def run(self, argv, *args, **kw):
        fake = self.fake_for(argv)
        if fake is not None:
            return fake.run(argv, kw.get("input"), kw.get("timeout"), env=kw.get("env", self.env))
        self.defaults(kw)
        return subprocess.run(argv, *args, **kw)

    def defaults(self, kw):
        if self.env is not None:
            kw.setdefault("env", self.env)
        if self.cwd is not None:
            kw.setdefault("cwd", self.cwd)

    def Popen(self, argv, *args, **kw):
        fake = self.fake_for(argv)
        if fake is not None and fake.streams(argv) and isinstance(kw.get("stdout"), int):
            return fake.popen(argv, kw["stdout"], env=kw.get("env", self.env))
        self.defaults(kw)
        return subprocess.Popen(argv, *args, **kw)


class RealClock:
    """The real `time` for fakes run inside a client that is a process of its own: a sleep waits, as the fake's process did."""

    def sleep(self, seconds):
        if seconds > 0:
            # real-clock: Separate clients must remain live for concurrent starts and external signals.
            real_time.sleep(seconds)

    def __getattr__(self, name):
        return getattr(real_time, name)


def fakes_in_process(client, script, digests):
    """In a client started as a process of its own (a test that signals it, races two of them, or kills it): answer its `ssh` and `kubectl` calls in that process,
    as a client on a thread has them answered, instead of a Python start of the fake for each call. Only a program whose file on PATH is the fake's own text
    (`digests`: program -> sha256 of that text) is answered here; any other file, and a stream the fake must die in (FAKE_DIE), is still started."""
    import hashlib
    import shutil
    fakes = []
    for program, digest in digests.items():
        path = shutil.which(program)
        if not path:
            continue
        try:
            text = Path(path).read_text()
        except (OSError, UnicodeDecodeError):
            continue  # a real program (an ELF binary), not the fake's text: it is started, not answered here
        if hashlib.sha256(text.encode()).hexdigest() == digest:
            fakes.append(FakeSsh(text, RealClock(), script, program))
    if fakes:
        client.subprocess = Subprocess(fakes)


_FAKES = {}
_CODE = {}


def share_code(script, code):
    """The compiled code of `script`, for the clients that `fresh_client` makes: a process that has compiled the script already (the test module loads it once) does not compile it again."""
    _CODE[script] = code


def fresh_client(script, clock, fakes):
    """The client as a new module (module-level state and the env it reads at import are the ones of this call), with the injected clock and fake."""
    if script not in _CODE:   # the loader's own code, which a process that may write bytecode reads from (and leaves in) the cache the script's folder or PYTHONPYCACHEPREFIX names
        _CODE[script] = importlib.machinery.SourceFileLoader("kgate_inproc", str(script)).get_code("kgate_inproc")
    mod = types.ModuleType("kgate_inproc")
    mod.__file__ = str(script)
    exec(_CODE[script], mod.__dict__)
    mod.time = clock
    mod.DOCKER_SETTLE_CLOCK = clock
    mod.subprocess = Subprocess(fakes)
    mod.alive_fds = fds = []
    held = mod.hold_alive_lock

    def hold_alive_lock(*args):   # held until the process ends: here, until the call ends (release_locks)
        fds.append(held(*args))
        return fds[-1]
    mod.hold_alive_lock = hold_alive_lock
    return mod


def run_client(script, stub, args, cwd, env, fakes, clock, split=False):
    """`python <stub or script> <args>` in this process, with env and cwd, and the output (stdout and stderr in the order written) and exit code it gives.
    `stub` is the text of a launcher that loads the script as K, changes some constants and calls K.main, or None. `split` keeps stderr apart from stdout."""
    out, err = io.BytesIO(), io.BytesIO()
    text = io.TextIOWrapper(out, write_through=True)
    errtext = io.TextIOWrapper(err, write_through=True) if split else text
    clock.skipped += 1   # a client's job id is its start second and its pid: each call is a new process, so each starts a second later
    client = None
    filters = warnings.filters[:]
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    saved = sys.argv, sys.stdout, sys.stderr, os.getcwd(), fcntl.flock
    code = 0
    with unittest_patch_env(env):
        sys.stdout, sys.stderr = text, errtext
        warnings.simplefilter("ignore", ResourceWarning)   # the client leaves a file to the process end; the capture would show the warning as output
        os.chdir(cwd)
        try:
            client = fresh_client(script, clock, fakes)
            if stub is None:
                code = client.main(list(args))
            else:
                body = _LOAD.sub("", stub)
                assert body != stub, "launcher stub has an unexpected shape"
                sys.argv = ["stub", str(script), *args]
                try:
                    exec(body, {"__name__": "__main__", "sys": sys, "K": client})
                except SystemExit as e:
                    code = e.code
        except SystemExit as e:
            code = e.code
        except BaseException:
            import traceback
            traceback.print_exc()
            code = 1
        finally:
            text.flush(), errtext.flush()
            for fd in getattr(client, "alive_fds", ()):   # the locks a process drops when it ends
                with contextlib.suppress(OSError):
                    os.close(fd)
            sys.argv, sys.stdout, sys.stderr, here, fcntl.flock = saved
            os.chdir(here)
            warnings.filters[:] = filters
            for s, h in handlers.items():
                signal.signal(s, h)
    code = 0 if code is None else code if isinstance(code, int) else 1
    return subprocess.CompletedProcess([str(script), *args], code, out.getvalue().decode(errors="replace"), err.getvalue().decode(errors="replace") if split else None)


@contextlib.contextmanager
def unittest_patch_env(env):
    """os.environ with `env` laid over it for the call, put back after."""
    before = dict(os.environ)
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def base_environ():
    """A copy of os.environ as the test process has it. A client on a thread lays its own environment over os.environ while it loads (and empties and
    refills it to put it back), all under _START: a read that does not wait for that sees a half-made environment (no PATH at all, or another client's
    variables). The test thread that builds the next client's environment reads it here.
    KGATE_PACKAGE_DIR is cleared to "" so an exported override in the caller's shell does not leak into tests (including in-process unittest_patch_env)."""
    with _START:
        env = dict(os.environ)
    env["KGATE_PACKAGE_DIR"] = ""
    return env


class Out:
    """What a client on a thread writes to as stdout and stderr: lines the test reads in the order they were written."""

    def __init__(self, sched):
        self.sched, self.text, self.read = sched, "", 0
        self.buffer = self

    def write(self, data):
        if isinstance(data, bytes):
            data = data.decode(errors="replace")
        with self.sched.cond:
            self.text += data
            self.sched.cond.notify_all()
        return len(data)

    def flush(self):
        pass

    def isatty(self):
        return False

    def lines(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        """The next whole line, waiting for it (the way a pipe read does); at the end of the output, StopIteration."""
        def ready():
            return "\n" in self.text[self.read:] or self.done
        self.sched.wait_for(ready, "a line of the client's output")
        rest = self.text[self.read:]
        if "\n" in rest:
            line = rest[:rest.index("\n") + 1]
        elif rest:
            line = rest
        else:
            raise StopIteration
        self.read += len(line)
        return line

    done = False


class Sys:
    """`sys` for a client on a thread: its own argv and streams, the rest is the real one."""

    def __init__(self, out, argv):
        self.stdout = self.stderr = out
        self.stdin = None
        self.argv = argv

    def __getattr__(self, name):
        return getattr(sys, name)


class Signals:
    """`signal` for a client on a thread: handlers can only be set on the main thread, so setting one does nothing here (a test that sends the client a signal
    runs it as a process)."""

    def signal(self, number, handler):
        return signal.SIG_DFL

    def __getattr__(self, name):
        return getattr(signal, name)


_START = threading.Lock()
_FIRST = threading.Lock()


class ThreadClient:
    """`subprocess.Popen([... stub or script, *args], stdout=PIPE, stderr=STDOUT, text=True)` for a client that runs on a thread of this process, on the shared `Sched`
    clock: stdout (read by line), poll, communicate and returncode."""

    def __init__(self, script, stub, args, cwd, env, fakes, sched):
        warnings.simplefilter("ignore", ResourceWarning)   # a client leaves its log open until its process ends: here, until the test does
        self.stdout = Out(sched)
        self.sched, self.returncode, self.pid = sched, None, os.getpid()
        self.thread = sched.spawn(lambda: self.main(script, stub, list(args), cwd, dict(env), fakes))

    def main(self, script, stub, args, cwd, env, fakes):
        code = 0
        client = None
        _FIRST.acquire()
        released = []

        def made():
            if not released:
                released.append(1)
                _FIRST.release()
        try:
            self.sched.skipped += 1   # a client's job id is its start second and its pid: each starts a second after the one before, as each call of run_client does
            with _START, unittest_patch_env(env):   # the script reads some of its environment as it loads
                client = fresh_client(script, self.sched, [])
            held = client.hold_alive_lock
            client.hold_alive_lock = lambda *a: (made(), held(*a))[1]   # the job id is made before this lock is taken, and is what it is named for
            client.subprocess = Subprocess(fakes, env=env, cwd=cwd)
            cwd = str(cwd)
            client.subprocess.cwd = cwd
            client.os = OsWith(env, cwd)
            client.sys = Sys(self.stdout, ["kgate", *args])
            client.signal = Signals()
            if stub is None:
                code = client.main(list(args))
            else:
                body = _LOAD.sub("", stub)
                assert body != stub, "launcher stub has an unexpected shape"
                client.sys.argv = ["stub", str(script), *args]
                try:
                    exec(body, {"__name__": "__main__", "sys": client.sys, "K": client})
                except SystemExit as e:
                    code = e.code
        except Stopped:
            code = -signal.SIGKILL
        except SystemExit as e:
            code = e.code
        except BaseException:
            import traceback
            self.stdout.write(traceback.format_exc())
            code = 1
        finally:
            made()
            for fd in getattr(client, "alive_fds", ()):
                with contextlib.suppress(OSError):
                    os.close(fd)
            with self.sched.cond:
                self.returncode = 0 if code is None else code if isinstance(code, int) else 1
                self.stdout.done = True
                self.sched.cond.notify_all()

    def poll(self):
        return self.returncode

    def communicate(self, timeout=None):
        self.sched.wait_for(lambda: self.returncode is not None, "the client to end")
        rest = self.stdout.text[self.stdout.read:]
        self.stdout.read = len(self.stdout.text)
        return rest, None

    def kill(self):
        pass
