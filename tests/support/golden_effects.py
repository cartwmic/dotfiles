"""Golden effects of the two work-profile scripts: docs/work-mac/work-mac-instances.sh and the work mode of
dot_t3/private_userdata/modify_private_settings.json.tmpl.

With GOLDEN_EFFECTS_DIR set, every run of one of them that a test makes is recorded, one JSON line per run: the test id, the run's
place in that test, its arguments and stdin, exit code, stdout and stderr, every git command it ran (argv, through a logging shim
first on PATH), and every file under the run's scratch root that the run itself added, changed or removed (path, mode, content; the
work-mac stubs already log the chezmoi and launchctl calls there). A file that a test only put in place before the run is not listed, so
an edit to a file that the tests copy changes no record unless it changes a result. Paths, clock times and commit ids are normalised, so
two runs of the same tree record the same bytes. scripts/golden-effects.py compares a capture with the locked golden: a change that makes either script cheaper must leave
every record byte for byte as it was. Without GOLDEN_EFFECTS_DIR nothing changes.
"""
import atexit
import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DIR = os.environ.get("GOLDEN_EFFECTS_DIR")
_real_run = subprocess.run
REPO = str(Path(__file__).resolve().parents[2])
TMPROOTS = {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}
_seen = {}
_installed = False
_SHIM_DIR = None
_LOG_SEQ = 0
WORK_MODE_MARK = "# Work mode (axon-work-computer)"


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


def _state(root):
    """{path under root: (mode, bytes)} of every file, link and empty directory. Git's own folders and the logging shim are left out."""
    out = {}
    root_s = str(root)
    prefix_len = len(root_s) + 1

    def walk(dirpath):
        has_entry = False
        with os.scandir(dirpath) as it:
            for entry in it:
                has_entry = True
                name = entry.name
                p = entry.path
                if entry.is_symlink():
                    out[p[prefix_len:]] = ("link", os.readlink(p).encode())
                elif entry.is_dir(follow_symlinks=False):
                    if name == ".git" or name.endswith(".git") or name == "golden-shim":
                        continue
                    walk(p)
                else:
                    st = entry.stat(follow_symlinks=False)
                    with open(p, "rb") as f:
                        out[p[prefix_len:]] = (oct(st.st_mode & 0o777), f.read())
        if not has_entry and dirpath != root_s:
            out[dirpath[prefix_len:] + "/"] = ("dir", b"")

    walk(root_s)
    return out


def _changes(before, after, roots, ids):
    """What the run did to the files, as sorted [path, mode, content] rows: added and changed ones as they are now, gone ones as "removed"."""
    held = {}
    for path in sorted(before, reverse=True):
        held[before[path][1]] = path
    out = []
    for path in sorted(after):
        if after[path] == before.get(path):
            continue
        mode, data = after[path]
        rel = _norm(path, roots, ids)
        body = _norm(_text(data), roots, ids)
        if path.endswith("chezmoistate.boltdb"):  # chezmoi's own state (binary, holds times): its presence and mode only
            body = "<chezmoi state>"
        elif len(body) > 256:  # a big file is kept as the name of the file it is a copy of, else as the hash of its normalised text
            copied = held.get(data)
            body = "<copy of %s>" % _norm(copied, roots, ids) if copied else "<sha256 %s>" % hashlib.sha256(body.encode()).hexdigest()
        out.append([rel, mode, body])
    for path in sorted(set(before) - set(after)):
        if path.endswith("/") and any(p.startswith(path) for p in after):
            continue  # an empty directory that now holds something: its files are listed
        out.append([_norm(path, roots, ids), "removed", ""])
    return sorted(out)


def _git_shim():
    """One per-process logging git wrapper reused across runs (reads GOLDEN_GIT_LOG and GOLDEN_REAL_GIT from env)."""
    global _SHIM_DIR
    if _SHIM_DIR is None:
        d = Path(tempfile.mkdtemp(prefix="golden-shim."))
        atexit.register(shutil.rmtree, d, True)
        wrapper = d / "git"
        wrapper.write_text('#!/bin/sh\n{ printf git; for a in "$@"; do printf \'\\037%s\' "$a"; done; printf \'\\n\'; } >> "$GOLDEN_GIT_LOG"\nexec "$GOLDEN_REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        _SHIM_DIR = d
    return _SHIM_DIR


def _run(*a, **kw):
    global _LOG_SEQ
    argv = a[0] if a else kw.get("args")
    fam = family(argv)
    if not fam:
        return _real_run(*a, **kw)
    env = dict(kw.get("env") or os.environ)
    home = Path(env["HOME"])
    root = home.parent if fam == "work-mac" else home
    shim = _git_shim()
    _LOG_SEQ += 1
    log = shim / ("log.%d" % _LOG_SEQ)
    real_git = shutil.which("git", path=env.get("PATH", ""))
    if real_git:
        env["GOLDEN_GIT_LOG"] = str(log)
        env["GOLDEN_REAL_GIT"] = real_git
        env["PATH"] = "%s:%s" % (shim, env.get("PATH", ""))
    kw["env"] = env
    # only a scratch root is listed (a run with the real HOME lists nothing)
    scratch = root.exists() and any(os.path.realpath(root).startswith(os.path.realpath(t) + os.sep) for t in TMPROOTS)
    before = _state(root) if scratch else None
    r = _real_run(*a, **kw)
    roots = {str(root), os.path.realpath(root), str(shim), os.path.realpath(shim)}
    tid = _test_id()
    ids = {}  # commit ids numbered per record
    n = _seen.get(tid, 0)
    _seen[tid] = n + 1
    stdin = kw.get("input")
    git_lines = log.read_text().splitlines() if log.exists() else []
    try:
        log.unlink()
    except FileNotFoundError:
        pass
    rec = {
        "family": fam, "test": tid, "n": n,
        "argv": [_norm(str(x), roots, ids) for x in argv[1:]] if fam == "work-mac" else ["sh", "-c", "<the work-mode script>"],
        "env": {k: _norm(env[k], roots, ids) for k in sorted(env) if k.startswith(("CHEZMOI_", "STUB_", "COORDINATOR_DIR", "INSTANCES_"))},
        "stdin": _norm(_text(stdin), roots, ids) if stdin is not None else None,
        "rc": r.returncode,
        "stdout": _norm(_text(r.stdout) or "", roots, ids),
        "stderr": _norm(_text(r.stderr) or "", roots, ids),
        "git": [_norm(line, roots, ids).split("\x1f") for line in git_lines],
        "files": _changes(before, _state(root), roots, ids) if scratch else None,
    }
    with open(os.path.join(DIR, "%s.%d.jsonl" % (fam, os.getpid())), "a") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")
    return r


def install():
    """Called by the two test modules at import. Records only with GOLDEN_EFFECTS_DIR set."""
    global _installed
    if DIR and not _installed:
        os.makedirs(DIR, exist_ok=True)
        subprocess.run = _run
        _installed = True
