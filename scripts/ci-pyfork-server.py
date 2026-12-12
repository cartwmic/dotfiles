#!/usr/bin/env python3
"""CI's warm python3: a server that answers each `python3` call by forking a worker from one process that already has the stdlib imported.

usage: ci-pyfork-server.py --socket PATH --real-python PATH

Start it once per CI run, with the real python3 (not the shim). It imports the stdlib modules that CI's python3 calls use, takes its own
folder off sys.path, listens on the Unix socket PATH (the socket file appears only once it listens), and prints `ready` on stdout.
ci-pyfork-client.c, the `python3` shim, sends each call: its stdin, stdout and stderr (SCM_RIGHTS), its working directory, argv and
environment. The server forks a worker that runs the call as real python3 would and exits with its status; the client exits with that status.

Wire format. Client to server: a native u32 payload length, then the payload: native u32 argc, u32 envc, u32 ignored (bit 1 SIGTERM, bit 2
SIGHUP, bit 4 SIGINT: set when the client ignores that signal), the client's soft limits for LIMITS as native u64 each, then NUL-terminated
items: the working directory, argc argv items, envc "NAME=value" items. Server to client: a native i32 (the worker's pid, or -1 when the server declines
the call and the client runs real python3 itself), then, when the worker has ended, its raw wait status as a native i32.

The server never imports a repo or user module, and never starts a thread (a fork in a threaded process can deadlock). A call it cannot
reproduce exactly is declined. A client that closes its connection while its worker runs has its worker killed.
"""
import argparse
import array
import atexit
import contextlib
import fcntl
import importlib
import io
import linecache
import os
import resource
import select
import signal
import site
import socket
import struct
import sys
import types

# The stdlib a CI python3 call uses, imported once here so that a worker has it without importing it. ci-par-suites.py's list, plus json.
# Not here: tempfile, tomllib, urllib.request, logging, unittest.mock. A real python3 has not loaded them at start, and suites probe sys.modules
# for them (session-cost, kgate-split, run-and-wake); a worker that inherited them would fail those probes. logging and unittest.mock also
# load traceback. A call that needs any of them imports it itself.
PREIMPORT = (
    "argparse", "base64", "contextlib", "csv", "dataclasses", "datetime", "email", "fnmatch", "functools", "glob", "gzip",
    "hashlib", "http.server", "importlib.machinery", "importlib.util", "inspect", "io", "json", "pathlib", "re",
    "shutil", "signal", "site", "socket", "sqlite3", "stat", "subprocess", "sysconfig", "tarfile", "textwrap",
    "threading", "xml.etree.ElementTree", "zipfile",
)
# Environment that changes what a worker's standard streams are. A call is declined unless the client's values equal the server's.
ENV_MATCH = ("LANG", "LC_ALL", "LC_CTYPE", "PYTHONIOENCODING", "PYTHONUTF8")
# Resource limits a worker does not inherit from the client (a shell's `ulimit -f` is set in the client, not in the server). A call is
# declined unless the client's soft limit for each equals the server's. The order matches the client's LIMITS (ci-pyfork-client.c).
LIMITS = (resource.RLIMIT_CPU, resource.RLIMIT_FSIZE, resource.RLIMIT_CORE, resource.RLIMIT_NOFILE, resource.RLIMIT_AS, resource.RLIMIT_NPROC)
U64 = (1 << 64) - 1   # resource reports RLIM_INFINITY as -1 and the client sends it as 2**64 - 1
FLAGS = ("-I", "-s", "-P", "-u")
CALL_TIMEOUT = 10   # seconds a client may take to send its call
MAX_PAYLOAD = 1 << 24
FD_SIZE = array.array("i").itemsize
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
_KEEP = []   # the server's standard streams, in a worker: closing them would close descriptors 0-2, which are the client's now


def main(argv):
    opts = argparse.ArgumentParser(prog="ci-pyfork-server.py")
    opts.add_argument("--socket", required=True)
    opts.add_argument("--real-python", required=True)
    args = opts.parse_args(argv)
    # Real python3 puts PYTHONPATH's entries right after sys.path[0]; the server's own base path has none of them.
    pp = os.environ.get("PYTHONPATH", "")
    if sys.path and sys.path[0] == SCRIPT_DIR:
        del sys.path[0]
    del sys.path[:len(pp.split(os.pathsep)) if pp else 0]
    for name in PREIMPORT:
        importlib.import_module(name)
    stdio = {}
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:
            raise SystemExit(f"ci-pyfork-server: start it with {name} open")
        stdio[name] = (stream.encoding, stream.errors)
    cfg = types.SimpleNamespace(real=args.real_python, base=list(sys.path), stdio=stdio,
                                snap={k: os.environ.get(k) or "" for k in ENV_MATCH})
    serve(args.socket, cfg)


def serve(path, cfg):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    tmp = f"{path}.{os.getpid()}.tmp"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    listener.bind(tmp)
    listener.listen(64)
    os.replace(tmp, path)   # the socket file appears only now, when it listens
    sys.stdout.write("ready\n")
    sys.stdout.flush()
    children = {}   # worker pid -> [client connection or None, pidfd]
    signal.signal(signal.SIGTERM, _stop)
    try:
        while True:
            _step(listener, children, cfg)
    finally:
        for pid in children:
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.unlink(path)


def _stop(signum, frame):
    raise SystemExit(128 + signum)


def _step(listener, children, cfg):
    """Wait for one event: a new call, a worker's exit, or a client that has gone."""
    poller = select.poll()
    owner = {}
    lfd = listener.fileno()
    poller.register(lfd, select.POLLIN)
    owner[lfd] = ("accept", None)
    for pid, (conn, pidfd) in children.items():
        poller.register(pidfd, select.POLLIN)
        owner[pidfd] = ("exit", pid)
        if conn is not None:
            poller.register(conn.fileno(), select.POLLIN)
            owner[conn.fileno()] = ("hangup", pid)
    for fd, _ in poller.poll():
        kind, pid = owner[fd]
        if kind == "accept":
            _accept(listener, children, cfg)
        elif pid in children:
            if kind == "hangup":
                _hangup(pid, children)
            else:
                _exit(pid, children)


def _accept(listener, children, cfg):
    try:
        conn, _ = listener.accept()
    except OSError:
        return
    conn.settimeout(CALL_TIMEOUT)
    try:
        fds, call = _receive(conn)
    except (OSError, ValueError):   # a client that hung up or sent junk gets no answer, so it runs real python3
        conn.close()
        return
    plan = _plan(call, cfg) if len(fds) == 3 else None
    if plan is None:
        _close(fds)
        _send(conn, -1)
        conn.close()
        return
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        pid = os.fork()
    except OSError:
        _close(fds)
        _send(conn, -1)
        conn.close()
        return
    if pid == 0:
        sockets = [listener, conn] + [c for c, _ in children.values() if c is not None]
        _worker(fds, call, plan, cfg, sockets)
        os._exit(70)   # _worker never returns
    _close(fds)
    children[pid] = [conn, os.pidfd_open(pid)]
    if not _send(conn, pid):
        _hangup(pid, children)


def _hangup(pid, children):
    """The client sends nothing after its call, so a readable connection means it has gone: its worker (and its process group) goes too."""
    conn, _ = children[pid]
    conn.close()
    children[pid][0] = None
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def _exit(pid, children):
    conn, pidfd = children.pop(pid)
    _, status = os.waitpid(pid, 0)
    os.close(pidfd)
    if conn is not None:
        _send(conn, status)
        conn.close()


def _send(conn, value):
    try:
        conn.sendall(struct.pack("=i", value))
        return True
    except OSError:
        return False


def _receive(conn):
    """The client's three descriptors and its call. On a bad message the descriptors are closed and the error is raised."""
    fds = []
    try:
        data, ancillary, flags, _ = conn.recvmsg(65536, socket.CMSG_SPACE(3 * FD_SIZE), socket.MSG_CMSG_CLOEXEC)
        for level, kind, chunk in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                got = array.array("i")
                got.frombytes(chunk[:len(chunk) - len(chunk) % FD_SIZE])
                fds.extend(got)
        if flags & socket.MSG_CTRUNC:
            raise ValueError("descriptors cut short")
        buf = _fill(conn, data, 4)
        (size,) = struct.unpack("=I", buf[:4])
        if size > MAX_PAYLOAD:
            raise ValueError("call too large")
        buf = _fill(conn, buf, 4 + size)
        return fds, _parse_call(buf[4:4 + size])
    except BaseException:
        _close(fds)
        raise


def _fill(conn, buf, n):
    while len(buf) < n:
        chunk = conn.recv(min(65536, n - len(buf)))
        if not chunk:
            raise ValueError("the client hung up in the middle of a call")
        buf += chunk
    return buf


def _parse_call(payload):
    head = 12 + 8 * len(LIMITS)
    if len(payload) < head:
        raise ValueError("short call")
    argc, envc, ignored = struct.unpack_from("=III", payload, 0)
    limits = struct.unpack_from("=%dQ" % len(LIMITS), payload, 12)
    parts = payload[head:].split(b"\0")
    if len(parts) != argc + envc + 2 or parts[-1]:
        raise ValueError("bad call")
    env = {}
    for item in parts[1 + argc:1 + argc + envc]:
        name, eq, value = item.partition(b"=")
        if not eq or not name:
            raise ValueError("bad environment item")
        env[os.fsdecode(name)] = os.fsdecode(value)
    return {"cwd": os.fsdecode(parts[0]), "argv": [os.fsdecode(p) for p in parts[1:1 + argc]], "env": env, "ignored": ignored,
            "limits": limits}


_SITE_HOOKS = ("sitecustomize.py", os.path.join("sitecustomize", "__init__.py"),
               "usercustomize.py", os.path.join("usercustomize", "__init__.py"))


def _plain_pythonpath(pp, base):
    """True when real python3 puts PYTHONPATH's entries in sys.path exactly as they are: each one absolute and clean, none repeated, none
    already on the base path, and none carrying sitecustomize/usercustomize (the server already ran site.main() before forking, so a worker
    would not execute a caller's startup hook)."""
    entries = pp.split(os.pathsep) if pp else []
    return (len(set(entries)) == len(entries)
            and all(os.path.isabs(e) and os.path.normpath(e) == e and e not in base
                    and not any(os.path.isfile(os.path.join(e, h)) for h in _SITE_HOOKS) for e in entries))


def _plan(call, cfg):
    """What the worker runs for this call, or None when real python3 must run it instead."""
    argv, cwd, env, snap = call["argv"], call["cwd"], call["env"], cfg.snap
    flags = set()
    i = 1
    while i < len(argv) and argv[i] in FLAGS:
        flags.add(argv[i])
        i += 1
    if i < len(argv) and argv[i] == "-c" and i + 1 < len(argv):
        plan = {"code": argv[i + 1], "args": argv[i + 2:]}
    elif i < len(argv) and not argv[i].startswith("-") and os.path.isfile(os.path.join(cwd, argv[i])):
        plan = {"script": argv[i], "args": argv[i + 1:]}
    else:
        return None   # no script or command (stdin is the script), or another option: real python3 runs it
    if any((env.get(k) or "") != snap[k] for k in ENV_MATCH):
        return None
    if any(resource.getrlimit(r)[0] & U64 != v for r, v in zip(LIMITS, call["limits"])):
        return None   # e.g. `ulimit -f` in the caller: the worker would not have it, so real python3 runs the call
    if "-I" in flags and any(env.get(k) or snap[k] for k in ("PYTHONIOENCODING", "PYTHONUTF8")):
        return None   # -I ignores these; the server's streams were made with them
    if "-I" not in flags and not _plain_pythonpath(env.get("PYTHONPATH", ""), cfg.base):
        return None   # real python3 would rewrite this PYTHONPATH (see _plain_pythonpath)
    plan["flags"] = flags
    return plan


def _worker(fds, call, plan, cfg, sockets):
    """In the forked child: become the call and run it. Never returns."""
    try:
        _become(fds, call, plan, cfg, sockets)
        source, filename, main_mod = _main_module(plan)
        rc, interrupted = _run(source, filename, main_mod)
        _finish(rc, interrupted)
    except BaseException:
        with contextlib.suppress(BaseException):
            import traceback   # imported here: a worker must not have traceback loaded unless the call needs it
            traceback.print_exc()
        os._exit(70)


def _become(fds, call, plan, cfg, sockets):
    with contextlib.suppress(OSError):
        os.setpgid(0, 0)   # worker and any grandchildren it spawns share pgid == worker pid, so _hangup kills the whole tree
    for s in sockets:
        s.detach()   # a closed socket object must not close a descriptor number that a later call has reused
    keep = [fcntl.fcntl(fd, fcntl.F_DUPFD, 100) for fd in fds]
    _close_all_but(keep)
    for i, fd in enumerate(keep):
        os.dup2(fd, i)
        os.close(fd)
    # A signal the client ignored (its bit in the call's mask) stays ignored, as real python3 inherits it; the others get python's handlers.
    for sig, bit, handler in ((signal.SIGTERM, 1, signal.SIG_DFL), (signal.SIGHUP, 2, signal.SIG_DFL),
                              (signal.SIGINT, 4, signal.default_int_handler)):
        signal.signal(sig, signal.SIG_IGN if call["ignored"] & bit else handler)
    os.chdir(call["cwd"])
    env = call["env"]
    os.environ.clear()
    os.environ.update(env)
    flags = plan["flags"]
    isolated = "-I" in flags
    unbuffered = "-u" in flags or (not isolated and bool(env.get("PYTHONUNBUFFERED")))
    _KEEP.extend([sys.stdin, sys.stdout, sys.stderr, sys.__stdin__, sys.__stdout__, sys.__stderr__])
    sys.stdin = sys.__stdin__ = _std(0, "stdin", cfg.stdio, unbuffered)
    sys.stdout = sys.__stdout__ = _std(1, "stdout", cfg.stdio, unbuffered)
    sys.stderr = sys.__stderr__ = _std(2, "stderr", cfg.stdio, unbuffered)
    sys.dont_write_bytecode = not isolated and bool(env.get("PYTHONDONTWRITEBYTECODE"))
    sys.pycache_prefix = None if isolated else (env.get("PYTHONPYCACHEPREFIX") or None)
    sys.executable = env.get("CI_PY_FORK_BIN") or cfg.real
    sys.orig_argv = call["argv"]
    if "script" in plan:
        script = os.path.abspath(plan["script"])
        sys.argv = [plan["script"], *plan["args"]]
        head = [os.path.dirname(os.path.realpath(script))]   # real python3 uses the script's real folder
    else:
        sys.argv = ["-c", *plan["args"]]
        head = [""]
    if isolated or "-P" in flags:
        head = []
    pp_raw = "" if isolated else env.get("PYTHONPATH", "")
    pp = pp_raw.split(os.pathsep) if pp_raw else []   # _plan serves only the entries real python3 keeps as they are
    user_site = site.USER_SITE if (isolated or "-s" in flags) else None
    sys.path[:] = head + pp + [p for p in cfg.base if p != user_site]


def _main_module(plan):
    """The source to run, its file name, and the __main__ module it runs in (sys.modules['__main__'] is that module, as for real python3)."""
    main_mod = types.ModuleType("__main__")
    if "script" in plan:
        filename = os.path.abspath(plan["script"])
        with open(filename, "rb") as f:
            source = f.read()
        main_mod.__file__ = filename
        main_mod.__cached__ = None
    else:
        source = plan["code"]
        filename = "<string>"
        linecache.cache[filename] = (len(source), None, source.splitlines(True), filename)   # real python3 shows the -c line in a traceback
    sys.modules["__main__"] = main_mod
    return source, filename, main_mod


def _run(source, filename, main_mod):
    """Run the source as the script. Returns (exit status, whether it ended by KeyboardInterrupt)."""
    try:
        code = compile(source, filename, "exec", dont_inherit=True)
        exec(code, main_mod.__dict__)
    except SystemExit as e:
        return _status(e.code), False
    except KeyboardInterrupt as e:
        _report(e)
        return 1, True
    except BaseException as e:
        _report(e)
        return 1, False
    return 0, False


def _status(code):
    """What real python3 does with sys.exit(code)."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code & 0xFF
    print(code, file=sys.stderr)
    return 1


def _report(exc):
    """Print the exception as real python3 does: its traceback starts at the script's first line, not at this module. The default
    excepthook prints exc.__traceback__ and ignores its third argument, so the traceback is cut on the exception itself."""
    tb = exc.__traceback__
    exc.__traceback__ = tb.tb_next if tb is not None else None
    sys.excepthook(type(exc), exc, exc.__traceback__)


def _finish(rc, interrupted):
    """Finalization: wait for non-daemon threads, run atexit, flush the standard streams, leave."""
    threading = sys.modules.get("threading")
    if threading is not None:
        threading._shutdown()
    atexit._run_exitfuncs()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except BaseException:
            rc = 120
    if interrupted:   # real python3 ends an uncaught KeyboardInterrupt by SIGINT itself
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)
        os._exit(130)
    os._exit(rc)


def _std(fd, name, stdio, unbuffered):
    """A standard stream on descriptor fd, made as real python3 makes it: the encoding the server's stream has (equal to the client's, or the
    call was declined), line-buffered on a terminal and on stderr, stderr written through at once, and unbuffered under -u or PYTHONUNBUFFERED."""
    enc, errors = stdio[name]
    writing = name != "stdin"
    raw = io.FileIO(fd, "w" if writing else "r", closefd=False)
    through = writing and (unbuffered or name == "stderr")   # real python3's stderr has no binary buffer: each write reaches the descriptor
    if through:
        buf = raw
    else:
        buf = io.BufferedWriter(raw) if writing else io.BufferedReader(raw)
    line = name == "stderr" or (writing and os.isatty(fd))
    return io.TextIOWrapper(buf, encoding=enc, errors=errors, line_buffering=line, write_through=through)


def _close_all_but(keep):
    for name in os.listdir("/proc/self/fd"):
        fd = int(name)
        if fd not in keep:
            with contextlib.suppress(OSError):
                os.close(fd)


def _close(fds):
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


if __name__ == "__main__":
    main(sys.argv[1:])
