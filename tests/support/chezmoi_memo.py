"""Read-only chezmoi calls, memoised within one test process.

`run(cmd, home, **options)` runs the chezmoi argv `cmd` as subprocess.run does, or returns the result of an earlier call in this process
with the same input: the argv, stdin, environment and working directory, the bytes of the --config file, and a digest of the --source tree
(each file's path, size and mtime, taken once per process: the tests treat their source trees as read-only), and what the caller's
scratch home holds (`home`: its --destination and HOME; every path, link target and file's bytes in it, taken at each call). The one
input left out of the key is where that home is, and a result is reused only when neither its stdout nor its stderr names the home or the
config file it was made with. An output that depends on where those are has the path in it, so it is never reused; every other output
is the same bytes chezmoi would print again.

Only subcommands that write nothing are memoised (READS), and only results with exit code 0: a call that fails runs every time, on its
own. Anything else is passed straight to subprocess.run.
"""
import hashlib
import os
import subprocess

READS = {"execute-template", "cat", "managed", "data", "source-path", "target-path"}
_results = {}
_digests = {}
HOME = "\0HOME"


def _digest(source):
    if source not in _digests:
        h = hashlib.sha1()
        for root, dirs, files in os.walk(source, followlinks=True):
            dirs[:] = sorted(d for d in dirs if d != ".git")
            for f in sorted(files):
                p = os.path.join(root, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                h.update(("%s\0%d\0%d\n" % (os.path.relpath(p, source), st.st_size, st.st_mtime_ns)).encode())
        _digests[source] = h.hexdigest()
    return _digests[source]


def _home(home):
    """What the scratch home holds: each entry's relative path, and a file's bytes or a link's target."""
    h = hashlib.sha1()
    for root, dirs, files in os.walk(home):
        dirs.sort()
        for name in sorted(dirs + files):
            p = os.path.join(root, name)
            h.update(os.path.relpath(p, home).encode("utf-8", "surrogateescape") + b"\0")
            if os.path.islink(p):
                h.update(b"L" + os.readlink(p).encode("utf-8", "surrogateescape"))
            elif os.path.isfile(p):
                with open(p, "rb") as f:
                    h.update(b"F" + hashlib.sha1(f.read()).digest())
            h.update(b"\n")
    return h.hexdigest()


def _key(cmd, home, options):
    home = str(home)
    argv, config, prev = [], None, None
    for a in map(str, cmd):
        if prev == "--config":
            config = a
            with open(a, "rb") as f:
                argv.append(("config", hashlib.sha1(f.read()).hexdigest()))
        elif prev == "--source":
            argv.append(("source", a, _digest(a)))
        else:
            argv.append(a.replace(home, HOME))
        prev = a
    env = options.get("env")
    env = tuple(sorted((k, v.replace(home, HOME)) for k, v in (os.environ if env is None else env).items()))
    stdin = options.get("input")
    return (tuple(argv), env, _home(home), stdin, str(options.get("cwd")), options.get("stdin"), bool(options.get("text") or options.get("universal_newlines"))), config


def _names(out, paths):
    if out is None:
        return False
    if isinstance(out, bytes):
        out = out.decode("utf-8", "surrogateescape")
    return any(p and p in out for p in paths)


def run(cmd, home, **options):
    if not any(str(a) in READS for a in cmd):
        return subprocess.run(cmd, **options)
    key, config = _key(cmd, home, options)
    hit = _results.get(key)
    if hit is not None:
        return subprocess.CompletedProcess(list(cmd), hit.returncode, hit.stdout, hit.stderr)
    r = subprocess.run(cmd, **options)
    if r.returncode == 0 and not (_names(r.stdout, (str(home), config)) or _names(r.stderr, (str(home), config))):
        _results[key] = r
    return r
