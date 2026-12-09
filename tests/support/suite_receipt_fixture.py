"""A scratch world for the suite-receipt tests: the real helper, the real kgate script (rendered the way chezmoi deploys it), a git repo, and a fake `kgate` runner.

Not a test file. tests/suite-receipt and tests/t3-workflows both use it, so the two cannot drift. It does not import tests/kgate/test_kgate.py (that module
changes os.environ and makes temp folders at import).

  Fixture()         one scratch HOME, XDG_STATE_HOME, bin folder (with the fake `kgate` first on PATH) and git repo, removed when the object is closed
  fixture.run(...)  the helper as a subprocess, `suite-receipt run --suite S -- kgate -- CMD`
  fixture.calls()   how many times the fake kgate ran

The fake kgate takes `[flags] -- CMD...`, counts the call in $FAKE_DIR/calls, writes $FAKE_DIR/started, waits for $FAKE_DIR/release when $FAKE_HOLD is set
(a wait on a file, not on the clock), traps SIGTERM (writes $FAKE_DIR/term, exits 143) and runs CMD in the current folder.
"""
import atexit
import functools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_slice  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
HELPER = REPO / "dot_local/bin/executable_suite-receipt"
KGATE_TEMPLATE = REPO / "dot_local/bin/executable_kgate.tmpl"

# How the helper is started. `-I` (isolated mode) also ignores PYTHONPYCACHEPREFIX, so every start compiled the standard library again (about 0.6 s of CPU per
# start in the kgate pod, which has no .pyc of its own, against 0.13 s with the bytecode folder). `-s -P` keeps the user site and the script's folder off
# sys.path as -I does; `env()` below drops every other PYTHON* variable, which is what -E did.
ISOLATE = ("-s", "-P")

FAKE_KGATE = """#!/bin/sh
echo run >> "$FAKE_DIR/calls"
: > "$FAKE_DIR/started"
trap 'echo term > "$FAKE_DIR/term"; exit 143' TERM
if [ -n "$FAKE_HOLD" ]; then
  until [ -e "$FAKE_DIR/release" ]; do sleep 0.05; done
fi
while [ "$1" != "--" ]; do shift; done
shift
exec "$@"
"""

_rendered = []


@functools.cache
def _render(template_text):
    with tempfile.TemporaryDirectory(prefix="sr-render-") as tmp:
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("data:\n  profile: personal\n")
        r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(template_text)), "--config", str(config), "--config-format", "yaml",
                            "--destination", str(Path(tmp) / "home"), "--persistent-state", str(Path(tmp) / "state.boltdb"), "--no-tty", "execute-template"],
                           input=template_text, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout


def kgate_script():
    """The path of kgate as chezmoi renders it for the personal profile (KGATE_SCRIPT names one already rendered, as tests/kgate does)."""
    given = os.environ.get("KGATE_SCRIPT")
    if given:
        return Path(given)
    if not _rendered:
        d = Path(tempfile.mkdtemp(prefix="sr-kgate-"))
        atexit.register(shutil.rmtree, d, True)
        path = d / "kgate"
        path.write_text(_render(KGATE_TEMPLATE.read_text()))
        path.chmod(0o755)
        _rendered.append(path)
    return _rendered[0]


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}).stdout


class Fixture:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="sr-fixture-")).resolve()
        self.home = self.root / "home"
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        self.fake = self.root / "fake"
        self.repo = self.root / "repo"
        self.procs = []
        for d in (self.home, self.state, self.bin, self.fake, self.repo):
            d.mkdir()
        (self.bin / "kgate").write_text(FAKE_KGATE)
        (self.bin / "kgate").chmod(0o755)
        self.make_repo()

    def make_repo(self):
        """The scratch git repo, in the empty folder self.repo: two tracked files and one ignored name."""
        git(self.repo, "init", "-q", "-b", "main")
        # Git's own background maintenance (auto gc) can write objects/maintenance.lock mid-test and change the object listing.
        git(self.repo, "config", "gc.auto", "0")
        git(self.repo, "config", "maintenance.auto", "false")
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        (self.repo / "a.txt").write_text("a\n")
        (self.repo / "b.txt").write_text("b\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def close(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()
        shutil.rmtree(self.root, True)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KGATE_", "SUITE_RECEIPT_", "T3CODE_", "RUN_AND_WAKE_"))
               and (not k.startswith("PYTHON") or k == "PYTHONPYCACHEPREFIX")}
        env.update({"HOME": str(self.home), "XDG_STATE_HOME": str(self.state), "PATH": "%s:%s" % (self.bin, os.environ["PATH"]),
                    "FAKE_DIR": str(self.fake), "SUITE_RECEIPT_KGATE_MODULE": str(kgate_script()), "PYTHONDONTWRITEBYTECODE": "1"})
        env.update(extra)
        return env

    def cmd(self, suite, command=("true",), flags=(), sub="run", extra=()):
        return [sys.executable, *ISOLATE, str(HELPER), *self.cmd_args(suite, command, flags, sub, extra)]

    def cmd_args(self, suite, command=("true",), flags=(), sub="run", extra=()):
        """The arguments of `cmd` after the helper's path: what an in-process call passes."""
        return [sub, *extra, "--suite", suite, "--", "kgate", *flags, "--", *command]

    def start(self, suite="tests/x", command=("true",), cwd=None, flags=(), extra=(), **env):
        proc = subprocess.Popen(self.cmd(suite, command, flags, extra=extra), cwd=str(cwd or self.repo), env=self.env(**env),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(proc)
        return proc

    def run(self, suite="tests/x", command=("true",), cwd=None, flags=(), extra=(), **env):
        done = subprocess.run(self.cmd(suite, command, flags, extra=extra), cwd=str(cwd or self.repo), env=self.env(**env), capture_output=True, text=True, timeout=120)
        return done

    def helper(self, *args, cwd=None, **env):
        return subprocess.run([sys.executable, *ISOLATE, str(HELPER), *args], cwd=str(cwd or self.repo), env=self.env(**env), capture_output=True, text=True, timeout=120)

    def calls(self):
        path = self.fake / "calls"
        return len(path.read_text().split()) if path.exists() else 0

    def receipts(self):
        folder = self.state / "agent-ops" / "suite-receipts"
        return sorted(p for p in folder.glob("*.json")) if folder.exists() else []

    def log(self):
        import json
        path = self.state / "agent-ops" / "suite-receipts.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
