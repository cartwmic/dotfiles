"""The agent-harness hooks folder as a profile renders it, for tests that import or copy the hook scripts.

`bash_rules.py` is a template (`bash_rules.py.tmpl`): the personal profile's render leaves out the dead bash-engine rule and every other profile keeps it.
A test cannot import the template, so `hooks_dir()` copies the source folder to a temp folder, renders the template there and returns the folder.
`chezmoi execute-template` reads no `.chezmoiexternal.toml`, so it makes no network call.

The default profile is the work one, which holds the whole file (the personal render is a strict subset), so a test of any rule imports the most of it.
Test the personal render with `hooks_dir("personal")`.
"""
import atexit
import shutil
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / "dot_local/share/agent-harness/hooks"
TEMPLATE = "bash_rules.py.tmpl"
_made = {}


def render(profile):
    """The text of bash_rules.py for a profile (a chezmoi `.profile` value)."""
    r = subprocess.run(["chezmoi", "execute-template", "--override-data", '{"profile": "%s"}' % profile],
                       input=(SOURCE / TEMPLATE).read_text(), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def hooks_dir(profile="axon-work-computer"):
    """A copy of the source hooks folder with bash_rules.py rendered for `profile`, made once per process and removed when it ends."""
    if profile not in _made:
        root = Path(tempfile.mkdtemp(prefix="hooks-render-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        out = root / "hooks"
        shutil.copytree(SOURCE, out, ignore=shutil.ignore_patterns("__pycache__", TEMPLATE))
        (out / "bash_rules.py").write_text(render(profile))
        _made[profile] = out
    return _made[profile]
