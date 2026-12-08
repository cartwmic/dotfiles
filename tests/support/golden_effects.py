"""Golden effects of the two work-profile scripts: docs/work-mac/work-mac-instances.sh and the work mode of
dot_t3/private_userdata/modify_settings.json.tmpl.

With GOLDEN_EFFECTS_DIR set, every run of one of them that a test makes is recorded, one JSON line per run: the test id, the run's
place in that test, its arguments and stdin, exit code, stdout and stderr, every git command it ran (argv, through a logging shim
first on PATH), and every file under the run's scratch root afterwards (path, mode, content; the work-mac stubs already log the
chezmoi and launchctl calls there). Paths, clock times and commit ids are normalised, so two runs of the same tree record the same
bytes. scripts/golden-effects.py compares a capture with the locked golden: a change that makes either script cheaper must leave
every record byte for byte as it was. Without GOLDEN_EFFECTS_DIR nothing changes.
"""
import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DIR = os.environ.get("GOLDEN_EFFECTS_DIR")
_real_run = subprocess.run
REPO = str(Path(__file__).resolve().parents[2])
TMPROOTS = {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}
_seen = {}
_installed = False
WORK_MODE_MARK = "# Work mode (axon-work-computer)"


_DEV_GIT = []


def exec_git(real_git):
    """The git binary the logging shim should exec. On macOS /usr/bin/git is Apple's launcher, which looks up the developer directory and then execs
    the git inside it, on every call; the shim runs it directly (found once per process). Anything else, or a git that cannot be found there: as given."""
    if sys.platform != "darwin" or real_git != "/usr/bin/git":
        return real_git
    if not _DEV_GIT:
        found = real_git
        try:
            dev = os.environ.get("DEVELOPER_DIR") or _real_run(["/usr/bin/xcode-select", "-p"], capture_output=True, text=True, timeout=30).stdout.strip()
            cand = os.path.join(dev, "usr/bin/git")
            if dev and os.access(cand, os.X_OK) and not os.path.islink(cand):
                found = cand
        except (OSError, subprocess.SubprocessError):
            pass
        _DEV_GIT.append(found)
    return _DEV_GIT[0]


def family(argv):
    """work-mac or work-mode for a run of one of the two scripts, else None."""
    if not isinstance(argv, (list, tuple)) or len(argv) < 2 or argv[0] != "sh":
        return None
    if argv[1] == "-c" and len(argv) > 2 and WORK_MODE_MARK in str(argv[2]):
        return "work-mode"
    if str(argv[1]).endswith("work-mac-instances.sh"):
        return "work-mac"
    return None


def _test_id():
    for f in inspect.stack(0):
        obj = f.frame.f_locals.get("self")
        if isinstance(obj, unittest.TestCase):
            return obj.id()
    return "?"


SHA = re.compile(r"\b[0-9a-f]{7,40}\b")  # commit ids, full or short: a short id can be all digits or all letters a-f


def _norm(text, roots, ids=None):
    for r in sorted(roots, key=len, reverse=True):
        text = text.replace(r, "<ROOT>")
    text = text.replace(REPO, "<REPO>")
    text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "<UTC>", text)
    text = re.sub(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?( [+-]\d{4})?", "<TIME>", text)  # diff -u headers
    text = re.sub(r"\d{8}-\d{6}", "<STAMP>", text)
    text = re.sub(r"work-mac-instances\.[A-Za-z0-9]{6}", "work-mac-instances.<TMP>", text)
    text = re.sub(r"wmi-(new|restore)\.\d+", r"wmi-\1.<PID>", text)
    text = re.sub(r"\b[0-9a-f]{64}\b", "<SHA256>", text)  # sha256 of a file that holds a scratch path (the reconcile's unit-sha)
    # each distinct id gets its own number, in order of first appearance in the record: swapped or wrong commits still show
    if ids is None:
        ids = {}
    text = SHA.sub(lambda m: "<SHA%d>" % ids.setdefault(m.group(0), len(ids) + 1), text)
    return text


def _text(b):
    if b is None:
        return None
    if isinstance(b, bytes):
        try:
            return b.decode()
        except UnicodeDecodeError:
            return "<bytes sha256 %s>" % hashlib.sha256(b).hexdigest()
    return b


def _files(root, roots, ids):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != ".git" and not d.endswith(".git") and d != "golden-shim")
        for name in sorted(filenames) + sorted(d for d in os.listdir(dirpath) if os.path.islink(os.path.join(dirpath, d)) and os.path.isdir(os.path.join(dirpath, d))):
            p = os.path.join(dirpath, name)
            rel = _norm(os.path.relpath(p, root), roots, ids)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out.append([rel, "link", _norm(os.readlink(p), roots, ids)])
                continue
            if name == "chezmoistate.boltdb":  # chezmoi's own state (binary, holds times): its presence and mode only
                out.append([rel, oct(st.st_mode & 0o777), "<chezmoi state>"])
                continue
            data = Path(p).read_bytes()
            body = _text(data)
            body = _norm(body, roots, ids)
            if len(body) > 256:  # a big file is kept as the hash of its normalised text
                body = "<sha256 %s>" % hashlib.sha256(body.encode()).hexdigest()
            out.append([rel, oct(st.st_mode & 0o777), body])
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git" and not d.endswith(".git") and d != "golden-shim"]
        for d in dirnames:
            p = os.path.join(dirpath, d)
            if not os.listdir(p):
                out.append([_norm(os.path.relpath(p, root), roots, ids) + "/", "dir", ""])
    return sorted(out)


def _run(*a, **kw):
    argv = a[0] if a else kw.get("args")
    fam = family(argv)
    if not fam:
        return _real_run(*a, **kw)
    env = dict(kw.get("env") or os.environ)
    home = Path(env["HOME"])
    root = home.parent if fam == "work-mac" else home
    shim = Path(tempfile.mkdtemp(prefix="golden-shim."))
    log = shim / "log"
    real_git = exec_git(shutil.which("git", path=env.get("PATH", "")))
    if real_git:
        (shim / "git").write_text("#!/bin/sh\n{ printf git; for a in \"$@\"; do printf '\\037%%s' \"$a\"; done; printf '\\n'; } >> '%s'\nexec '%s' \"$@\"\n" % (log, real_git))
        (shim / "git").chmod(0o755)
        env["PATH"] = "%s:%s" % (shim, env.get("PATH", ""))
    kw["env"] = env
    r = _real_run(*a, **kw)
    roots = {str(root), os.path.realpath(root), str(shim), os.path.realpath(shim)}
    tid = _test_id()
    ids = {}  # commit ids numbered per record
    n = _seen.get(tid, 0)
    _seen[tid] = n + 1
    stdin = kw.get("input")
    rec = {
        "family": fam, "test": tid, "n": n,
        "argv": [_norm(str(x), roots, ids) for x in argv[1:]] if fam == "work-mac" else ["sh", "-c", "<the work-mode script>"],
        "env": {k: _norm(env[k], roots, ids) for k in sorted(env) if k.startswith(("CHEZMOI_", "STUB_", "COORDINATOR_DIR", "INSTANCES_"))},
        "stdin": _norm(_text(stdin), roots, ids) if stdin is not None else None,
        "rc": r.returncode,
        "stdout": _norm(_text(r.stdout) or "", roots, ids),
        "stderr": _norm(_text(r.stderr) or "", roots, ids),
        "git": [_norm(line, roots, ids).split("\x1f") for line in (log.read_text().splitlines() if log.exists() else [])],
        # only a scratch root is listed (a run with the real HOME lists nothing)
        "files": _files(root, roots, ids) if root.exists() and any(os.path.realpath(root).startswith(os.path.realpath(t) + os.sep) for t in TMPROOTS) else None,
    }
    shutil.rmtree(shim, ignore_errors=True)
    with open(os.path.join(DIR, "%s.%d.jsonl" % (fam, os.getpid())), "a") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")
    return r



def _probe():
    import time
    def cost(argv, n=40):
        cpu = wall = 0.0
        for _ in range(n):
            t = time.perf_counter()
            pid = os.posix_spawn(argv[0], argv, os.environ, file_actions=[(os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0), (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0)])
            _, st, ru = os.wait4(pid, 0)
            wall += time.perf_counter() - t
            cpu += ru.ru_utime + ru.ru_stime
        return "cpu %.1f ms wall %.1f ms" % (cpu / n * 1000, wall / n * 1000)
    direct = exec_git("/usr/bin/git")
    out = ["PROBE sys.platform=%s direct=%s" % (sys.platform, direct)]
    for rnd in range(2):
        out.append("round %d: /usr/bin/git --version: %s" % (rnd, cost(["/usr/bin/git", "--version"])))
        out.append("round %d: direct   git --version: %s" % (rnd, cost([direct, "--version"])))
        out.append("round %d: /bin/sh -c true: %s" % (rnd, cost(["/bin/sh", "-c", "true"])))
        out.append("round %d: /usr/bin/git -C . rev-parse: %s" % (rnd, cost(["/usr/bin/git", "-C", ".", "rev-parse", "--is-inside-work-tree"])))
        out.append("round %d: direct   git -C . rev-parse: %s" % (rnd, cost([direct, "-C", ".", "rev-parse", "--is-inside-work-tree"])))
    return "\n".join(out)

def install():
    """Called by the two test modules at import. Records only with GOLDEN_EFFECTS_DIR set."""
    global _installed
    if DIR and not _installed:
        if sys.platform == "darwin":
            raise RuntimeError(_probe())
        os.makedirs(DIR, exist_ok=True)
        subprocess.run = _run
        _installed = True
