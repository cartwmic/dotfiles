"""The source tree the tests in this folder run chezmoi on, with no network.

chezmoi downloads every archive in .chezmoiexternal.toml whenever it reads the source (`managed`, `cat`, `apply`, `status`, ... for any
target; only `execute-template` and `data` do not). No flag turns that off: `--exclude=externals` and `--refresh-externals=never` still
download on an empty cache. A GitHub 503 on one of those archives once failed the whole profile-coverage step (the CI run of dotfiles#907).
These tests check what the source declares, not what an upstream archive holds, so they read a copy of the source in which each archive
URL points at a small archive generated here (`file://`), shaped by that external's own `include` pattern. Everything else in the copy is
the real file, so the real chezmoi still reads the real externals table, and templates that read `.chezmoiexternal.toml` (the seat files)
still can.

When DOTFILES_TEST_SOURCE_DIR names a folder (scripts/ci-linux.sh makes one per run), the full copy, the stand-in archives and
tests/support/source_slice.py's slices are built there once for every process of the run, not once per process: the first process that
needs one builds it under a file lock and renames it into place, and the folder is the script's to remove. With the variable unset, each
process builds and removes its own, as before.

`chezmoi_env()` also points HTTPS_PROXY at a closed port, so a test that reaches the network anyway fails on every run, with the address
in the message, instead of once in a while when GitHub is slow.

It also puts a stub `op` first on PATH that refuses, so a template or run script that calls the 1Password CLI during a test cannot reach the real one
(or a shim for it) on the machine that runs the tests.
"""
import atexit
import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXTERNALS = ".chezmoiexternal.toml"
# A `url = "....tar.gz"` line and the first `include = ["..."]` after it in the same table.
ARCHIVE = re.compile(r'url = "(https://[^"\n]+\.tar\.gz)"\n(?:(?!\n\[)[^\n]*\n)*?\s*include = \["([^"\n]+)"\]')
SHARED_ENV = "DOTFILES_TEST_SOURCE_DIR"
MACHINE_ENV = ("STEWARD_HOSTNAME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME")
_source = None


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:  # another filesystem
        shutil.copy2(src, dst)


_clonefile = None


def _get_clonefile():
    global _clonefile
    if _clonefile is None:
        if sys.platform == "darwin":
            try:
                fn = ctypes.CDLL("/usr/lib/libSystem.B.dylib").clonefile
                fn.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
                fn.restype = ctypes.c_int
                _clonefile = fn
            except (OSError, AttributeError):
                _clonefile = False
        else:
            _clonefile = False
    return _clonefile or None


def clone_tree(src, dst):
    """Copy directory tree `src` to new path `dst` (preserving symlinks): O(1) copy-on-write via APFS clonefile on macOS, else shutil.copytree."""
    src_p, dst_p = Path(src), Path(dst)
    if os.environ.get("CI_OLD_SUITE") != "1":
        fn = _get_clonefile()
        if fn is not None and fn(os.fsencode(src_p), os.fsencode(dst_p), 0) == 0:
            return dst_p
    shutil.copytree(src_p, dst_p, symlinks=True)
    return dst_p


_managed_cache = {}


def managed(profile, os_name=None, extra_yaml=""):
    """`chezmoi managed` on the no-network source for `(profile, os_name, extra_yaml)` in an empty home, shared across processes via DOTFILES_TEST_SOURCE_DIR."""
    key = (profile, os_name, extra_yaml)
    use_cache = os.environ.get("CI_OLD_SUITE") != "1"
    if use_cache:
        with _lock:
            if key in _managed_cache:
                return _managed_cache[key]

    def _run():
        with tempfile.TemporaryDirectory(prefix="dotfiles-managed-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("data:\n  profile: %s\n%s" % (profile, extra_yaml))
            cmd = ["chezmoi", "--source", str(source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home), "managed"]
            if os_name:
                cmd += ["--override-data", json.dumps({"chezmoi": {"os": os_name}})]
            r = subprocess.run(cmd, capture_output=True, text=True, env=chezmoi_env(home), timeout=120)
        if r.returncode:
            raise AssertionError("chezmoi managed (%s) failed: %s" % (profile, r.stderr))
        return r.stdout

    shared = shared_root() if use_cache else None
    if shared is not None:
        digest = hashlib.sha256(json.dumps([profile, os_name, extra_yaml], sort_keys=True).encode()).hexdigest()[:16]
        folder = build_once(shared / ("managed-" + digest), lambda part, _final: (part / "out.txt").write_text(_run()))
        out = tuple((folder / "out.txt").read_text().split())
    else:
        out = tuple(_run().split())
    if use_cache:
        with _lock:
            _managed_cache[key] = out
    return out


def _stand_in_archive(include):
    """A .tar.gz with files that `include` (for example `*/skills/review-map/**`) matches, under one top folder like a GitHub archive."""
    if not (include.startswith("*/") and include.endswith("/**")):
        raise AssertionError("tests/support/source_tree.py cannot build an archive for include %r: teach _stand_in_archive its shape" % include)
    # SKILL.md is the name tests/profiles/test_formal_verification.py looks for in the statechart external: change both together.
    members = ["SKILL.md"]
    if include == "*/skills/blood/**":
        members.extend(["examples/hello.blood", "references/errors.md"])
    data = b"stand-in for the pinned archive; see tests/support/source_tree.py\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for member in members:
            info = tarfile.TarInfo("top/" + include[2:-2] + member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


_root = None
_externals = None
_lock = threading.RLock()  # tests that start chezmoi from several threads (setUpClass pools) share one copy, made once


def shared_root():
    """The run's shared folder (DOTFILES_TEST_SOURCE_DIR), or None when this process keeps its own copies."""
    folder = os.environ.get(SHARED_ENV)
    return Path(folder) if folder and Path(folder).is_dir() else None


def build_once(path, fill):
    """`path`, built by fill(folder, path) the first time any process asks: `folder` is where to write now, `path` is where it ends up. Others wait on a lock,
    then find it. The folder is filled under another name and renamed, so a reader never sees half a copy. Only for the shared folder."""
    import fcntl
    if not path.exists():
        with open(str(path) + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not path.exists():
                part = Path("%s.part%d" % (path, os.getpid()))
                shutil.rmtree(part, ignore_errors=True)
                part.mkdir()
                fill(part, path)
                os.rename(part, path)
    return path


def _scratch_root():
    global _root
    with _lock:
        if _root is None:
            _root = shared_root()
            if _root is None:
                _root = Path(tempfile.mkdtemp(prefix="dotfiles-source-"))
                atexit.register(shutil.rmtree, _root, ignore_errors=True)
    return _root


def _stand_in_name(url, include):
    """A stand-in archive's file name, from its URL and include: the same external has the same name in every source this run builds, so
    a checkout with the same externals file gets the same externals text (the rendered `include ".chezmoiexternal.toml" | sha256sum` line agrees)."""
    return "stand-in-%s.tar.gz" % hashlib.sha256(("%s\n%s" % (url, include)).encode()).hexdigest()[:20]


def _write_atomic(path, data):
    part = path.with_name("%s.part%d" % (path.name, os.getpid()))
    part.write_bytes(data)
    os.replace(part, path)


def _make_externals(root, final=None, tree=REPO):
    """The stand-in archives and the externals file that points at them, written into `root` (which `final`, when given, is renamed to).
    `tree` is the source whose .chezmoiexternal.toml is read (the repo, or another checkout for source_for)."""
    final = final or root
    text = _offline_archives((tree / EXTERNALS).read_text(), root, final)
    (root / "externals.toml").write_text(text)


def _offline_archives(text, root, final):
    for url, include in ARCHIVE.findall(text):
        name = _stand_in_name(url, include)
        if not (root / name).exists():
            _write_atomic(root / name, _stand_in_archive(include))
        text = text.replace(url, (final / name).as_uri())
    if re.search(r'url\s*=\s*"https?://', text):
        raise AssertionError("%s still has an https URL after the stand-ins: a test would download it" % EXTERNALS)
    return text


def offline_skills(copy, archives):
    """A nested external lives alongside the skills it installs. Break the hard link before replacing URLs."""
    path = copy / "dot_local/share/agent-harness/external-skills" / EXTERNALS
    if path.is_file():
        _write_atomic(path, _offline_archives(path.read_text(), archives, archives).encode())


def _dir_id(path):
    """(st_dev, st_ino) of an existing path, or None when it, or a part of it, does not exist."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (st.st_dev, st.st_ino)


def _refuse_copy_into_tree(tree, copy):
    """Raise before a copy whose destination is `tree` or inside it: copytree(dirs_exist_ok=True) would copy the copy into itself without end."""
    src, dst = Path(tree).resolve(), Path(copy).resolve()   # strict=False: follows symlinks in the part that exists, folds `..`, makes relative paths absolute
    src_id = _dir_id(src)
    same_name = dst == src or src in dst.parents
    # Path parts can differ while naming the same folder (a case-insensitive Mac volume: `Repo` and `repo/tmp`),
    # so also compare filesystem identity with the destination and every ancestor that exists. Missing parts are skipped.
    same_dir = src_id is not None and any(_dir_id(p) == src_id for p in (dst, *dst.parents))
    if same_name or same_dir:
        raise ValueError("tests/support/source_tree.py refuses to copy %s into %s: the destination is inside the tree it copies (a temp folder under the checkout?)" % (src, dst))


def _make_source(copy, externals, tree=REPO):
    _refuse_copy_into_tree(tree, copy)
    # __pycache__ is left out: git ignores it, so it is not the tracked tree, and a Python that runs without PYTHONPYCACHEPREFIX (a test
    # that clears the environment) writes one into the checkout mid-run, so two copies taken seconds apart could differ by it.
    shutil.copytree(tree, copy, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__"), copy_function=_link_or_copy, dirs_exist_ok=True)
    (copy / EXTERNALS).unlink(missing_ok=True)  # a hard link to the tree's file, so write a new one
    (copy / EXTERNALS).write_text(externals.read_text())
    offline_skills(copy, externals.parent)


def externals_file():
    """The path of .chezmoiexternal.toml with each archive URL pointed at a stand-in `file://` archive; made once per process (once per run in the shared folder).
    Every source this process hands to chezmoi (the full copy, tests/support/source_slice.py's slices) carries this file, never the real one."""
    global _externals
    with _lock:
        if _externals is None:
            root = _scratch_root()
            if shared_root() is None:
                _make_externals(root)
            else:   # archives and file are one unit: the file names the archives, so they go in together and the file's folder is the unit
                build_once(root / "externals", _make_externals)
                root = root / "externals"
            _externals = root / "externals.toml"
    return _externals


def source():
    """The path of the copy, made once per process (once per run in the shared folder) and removed when the process (the run) ends."""
    global _source
    with _lock:
        if _source is None:
            if shared_root() is None:
                copy = _scratch_root() / "source"
                _make_source(copy, externals_file())
            else:
                externals = externals_file()
                copy = build_once(shared_root() / "source", lambda part, final: _make_source(part, externals))
            _source = copy
    return _source


_trees = {}


def source_for(tree):
    """The no-network copy of another checkout `tree` (a baseline, say origin/main in a worktree), made once per process for each tree and removed
    when the process ends. Its archive URLs name the same stand-in files as the repo's copy (the run's folder, externals_file().parent), so an
    externals file that is the same in both gives the same text. The repo itself gives source()."""
    tree = Path(tree).resolve()
    if tree == REPO.resolve():
        return source()
    with _lock:
        if tree not in _trees:
            final = externals_file().parent
            text = _offline_archives((tree / EXTERNALS).read_text(), final, final)
            root = Path(tempfile.mkdtemp(prefix="dotfiles-tree-"))
            atexit.register(shutil.rmtree, root, ignore_errors=True)
            (root / "externals.toml").write_text(text)
            _make_source(root / "source", root / "externals.toml", tree=tree)
            _trees[tree] = root / "source"
    return _trees[tree]


_no_op = None


def no_op_dir():
    """A folder holding an `op` that refuses; made once per process and removed when it ends."""
    global _no_op
    if _no_op is None:
        _no_op = Path(tempfile.mkdtemp(prefix="no-op-"))
        atexit.register(shutil.rmtree, _no_op, ignore_errors=True)
        stub = _no_op / "op"
        stub.write_text("#!/bin/sh\necho 'op: refused: a test must not reach 1Password' >&2\nexit 1\n")
        stub.chmod(0o755)
    return _no_op


def chezmoi_env(home, **extra):
    """The environment for a chezmoi subprocess: HOME set, no proxy exemptions, a proxy that refuses every connection, and an `op` that refuses.
    It also drops STEWARD_HOSTNAME and the XDG_{STATE,CONFIG,DATA,CACHE}_HOME folders of the machine that runs the tests (XDG_RUNTIME_DIR stays): a run script that writes
    under `${XDG_STATE_HOME:-$HOME/.local/state}`, or a template that reads STEWARD_HOSTNAME, then sees the throwaway HOME and no host name, not the machine's. A test that wants
    one passes it: `chezmoi_env(home, STEWARD_HOSTNAME="agent-host")`."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("NO_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY") + MACHINE_ENV}
    env.update(HOME=str(home), HTTPS_PROXY="http://127.0.0.1:1", HTTP_PROXY="http://127.0.0.1:1", **extra)
    env["PATH"] = "%s%s%s" % (no_op_dir(), os.pathsep, env.get("PATH", ""))
    return env


class ScratchChezmoi:
    """chezmoi that reads nothing of this machine: the copy of the source, a config of its own that names only the profile (so no
    `hooks.read-source-state` and none of the machine's data), an empty destination, and `chezmoi_env()` with HOME set to it.
    A test run on a machine this repo manages therefore sees what a bare CI runner sees.

    No template can reach 1Password from here: `chezmoi_env()` puts an `op` that refuses first on PATH (`no_op_dir()`), and
    the `op` shim in .chezmoitemplates runs the first `op` on PATH that is not itself. (Under `personal` no template calls `op` at
    all; the one that does, dot_pi/private_agent/private_models.json.tmpl, renders only under the work profile. This holds for any
    profile a test names.)"""

    def __init__(self, profile="personal"):
        self.root = Path(tempfile.mkdtemp(prefix="dotfiles-chezmoi-"))
        atexit.register(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "chezmoi.yaml"
        self.config.write_text("data:\n  profile: %s\n" % profile)

    def run(self, *args, **options):
        """chezmoi ARGS as subprocess.run runs it: stdin closed, stdout and stderr captured, 180 seconds, OPTIONS (text=True, ...) added."""
        options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "timeout": 180, **options}
        return subprocess.run(["chezmoi", "--source", str(source()), "--config", str(self.config), "--config-format", "yaml", "--destination", str(self.home),
                               *[str(a) for a in args]], env=chezmoi_env(self.home), **options)


def main(argv):
    """For a test that is not Python: `python3 tests/support/source_tree.py CHEZMOI-ARGS...` runs chezmoi with `{source}` in the arguments replaced
    by the copy, in `chezmoi_env()` with a throwaway HOME (so an empty cache), and passes its output and exit code through."""
    with tempfile.TemporaryDirectory(prefix="dotfiles-home-") as home:
        args = [a.replace("{source}", str(source())) for a in argv]
        return subprocess.run(["chezmoi", *args], env=chezmoi_env(home)).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
