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
import io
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


def _stand_in_archive(include):
    """A .tar.gz with one file that `include` (for example `*/skills/review-map/**`) matches, under one top folder like a GitHub archive."""
    if not (include.startswith("*/") and include.endswith("/**")):
        raise AssertionError("tests/support/source_tree.py cannot build an archive for include %r: teach _stand_in_archive its shape" % include)
    # SKILL.md is the name tests/profiles/test_formal_verification.py looks for in the statechart external: change both together.
    member = "top/" + include[2:-2] + "/SKILL.md"
    data = b"stand-in for the pinned archive; see tests/support/source_tree.py\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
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


def _make_externals(root, final=None):
    """The stand-in archives and the externals file that points at them, written into `root` (which `final`, when given, is renamed to)."""
    final = final or root
    text = (REPO / EXTERNALS).read_text()
    for n, (url, include) in enumerate(ARCHIVE.findall(text)):
        stand_in = root / ("archive-%d.tar.gz" % n)
        stand_in.write_bytes(_stand_in_archive(include))
        text = text.replace(url, (final / stand_in.name).as_uri())
    if re.search(r'url\s*=\s*"https?://', text):
        raise AssertionError("%s still has an https URL after the stand-ins: a test would download it" % EXTERNALS)
    (root / "externals.toml").write_text(text)


def _make_source(copy, externals):
    # __pycache__ is left out: git ignores it, so it is not the tracked tree, and a Python that runs without PYTHONPYCACHEPREFIX (a test
    # that clears the environment) writes one into the checkout mid-run, so two copies taken seconds apart could differ by it.
    shutil.copytree(REPO, copy, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__"), copy_function=_link_or_copy, dirs_exist_ok=True)
    (copy / EXTERNALS).unlink()  # a hard link to the repo's file, so write a new one
    (copy / EXTERNALS).write_text(externals.read_text())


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
