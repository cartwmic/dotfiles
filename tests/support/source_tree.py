"""The source tree the tests in this folder run chezmoi on, with no network.

chezmoi downloads every archive in .chezmoiexternal.toml whenever it reads the source (`managed`, `cat`, `apply`, `status`, ... for any
target; only `execute-template` and `data` do not). No flag turns that off: `--exclude=externals` and `--refresh-externals=never` still
download on an empty cache. A GitHub 503 on one of those archives once failed the whole profile-coverage step (the CI run of dotfiles#907).
These tests check what the source declares, not what an upstream archive holds, so they read a copy of the source in which each archive
URL points at a small archive generated here (`file://`), shaped by that external's own `include` pattern. Everything else in the copy is
the real file, so the real chezmoi still reads the real externals table, and templates that read `.chezmoiexternal.toml` (the seat files)
still can.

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
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXTERNALS = ".chezmoiexternal.toml"
# A `url = "....tar.gz"` line and the first `include = ["..."]` after it in the same table.
ARCHIVE = re.compile(r'url = "(https://[^"\n]+\.tar\.gz)"\n(?:(?!\n\[)[^\n]*\n)*?\s*include = \["([^"\n]+)"\]')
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


def source():
    """The path of the copy, made once per process and removed when the process ends."""
    global _source
    if _source is None:
        root = Path(tempfile.mkdtemp(prefix="dotfiles-source-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        copy = root / "source"
        shutil.copytree(REPO, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"), copy_function=_link_or_copy)
        text = (REPO / EXTERNALS).read_text()
        for n, (url, include) in enumerate(ARCHIVE.findall(text)):
            stand_in = root / ("archive-%d.tar.gz" % n)
            stand_in.write_bytes(_stand_in_archive(include))
            text = text.replace(url, stand_in.as_uri())
        if re.search(r'url\s*=\s*"https?://', text):
            raise AssertionError("%s still has an https URL after the stand-ins: a test would download it" % EXTERNALS)
        (copy / EXTERNALS).unlink()  # a hard link to the repo's file, so write a new one
        (copy / EXTERNALS).write_text(text)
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
    """The environment for a chezmoi subprocess: HOME set, no proxy exemptions, a proxy that refuses every connection, and an `op` that refuses."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("NO_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")}
    env.update(HOME=str(home), HTTPS_PROXY="http://127.0.0.1:1", HTTP_PROXY="http://127.0.0.1:1", **extra)
    env["PATH"] = "%s%s%s" % (no_op_dir(), os.pathsep, env.get("PATH", ""))
    return env


class ScratchChezmoi:
    """chezmoi that reads nothing of this machine: the copy of the source, a config of its own that names only the profile (so no
    `hooks.read-source-state` and none of the machine's data), an empty destination, and `chezmoi_env()` with HOME set to it.
    A test run on a machine this repo manages therefore sees what a bare CI runner sees.

    No template can reach 1Password from here: a fake `op` that exits 99 at once is first on PATH, and the `op` shim in
    .chezmoitemplates runs the first `op` on PATH that is not itself. (Under `personal` no template calls `op` at all; the one that
    does, dot_pi/private_agent/private_models.json.tmpl, renders only under the work profile. This holds for any profile a test names.)"""

    def __init__(self, profile="personal"):
        self.root = Path(tempfile.mkdtemp(prefix="dotfiles-chezmoi-"))
        atexit.register(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "chezmoi.yaml"
        self.config.write_text("data:\n  profile: %s\n" % profile)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        fake_op = self.bin / "op"
        fake_op.write_text("#!/bin/sh\necho 'op: refused: this is the fake op of tests/support/source_tree.py ScratchChezmoi' >&2\nexit 99\n")
        fake_op.chmod(0o755)

    def run(self, *args, **options):
        """chezmoi ARGS as subprocess.run runs it: stdin closed, stdout and stderr captured, 180 seconds, OPTIONS (text=True, ...) added."""
        options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "timeout": 180, **options}
        return subprocess.run(["chezmoi", "--source", str(source()), "--config", str(self.config), "--config-format", "yaml", "--destination", str(self.home),
                               *[str(a) for a in args]], env=chezmoi_env(self.home, PATH=str(self.bin) + os.pathsep + os.environ.get("PATH", "")), **options)


def main(argv):
    """For a test that is not Python: `python3 tests/support/source_tree.py CHEZMOI-ARGS...` runs chezmoi with `{source}` in the arguments replaced
    by the copy, in `chezmoi_env()` with a throwaway HOME (so an empty cache), and passes its output and exit code through."""
    with tempfile.TemporaryDirectory(prefix="dotfiles-home-") as home:
        args = [a.replace("{source}", str(source())) for a in argv]
        return subprocess.run(["chezmoi", *args], env=chezmoi_env(home)).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
