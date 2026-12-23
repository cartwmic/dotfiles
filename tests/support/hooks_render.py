"""The agent-harness hooks folder as a profile renders it, for tests that import or copy the hook scripts.

`bash_rules.py` is a template (`bash_rules.py.tmpl`): the personal profile's render leaves out the dead bash-engine rule and every other profile keeps it.
So is `guard_deadline.py`: only the personal render notes a check that was slow.
A test cannot import a template, so `hooks_dir()` copies the source folder to a temp folder, renders the templates there and returns the folder.
`chezmoi execute-template` reads no `.chezmoiexternal.toml`, so it makes no network call.

The default profile is the work one, which holds the whole of bash_rules.py (the personal render is a strict subset), so a test of any rule imports the most of it.
Test the personal render with `hooks_dir("personal")`.
"""
import atexit
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / "dot_local/share/agent-harness/hooks"
RULES = "bash_rules.py"
TEMPLATES = (RULES, "guard_deadline.py")
_made = {}
_rendered = {}


def render(profile, name=RULES):
    """The text of bash_rules.py, or another of TEMPLATES, for a profile (a chezmoi `.profile` value)."""
    if (profile, name) not in _rendered:
        r = subprocess.run(["chezmoi", "execute-template", "--override-data", '{"profile": "%s"}' % profile],
                           input=(SOURCE / (name + ".tmpl")).read_text(), capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        _rendered[profile, name] = r.stdout
    return _rendered[profile, name]


def hooks_dir(profile=None):
    """A copy of the source hooks folder with its templates rendered for `profile`, made once per process and removed when it ends.

    With no `profile` it is the one in $HOOKS_RENDER_PROFILE, else the work one. A test of a rule that is on both profiles runs unchanged on the personal render with HOOKS_RENDER_PROFILE=personal.
    """
    profile = profile or os.environ.get("HOOKS_RENDER_PROFILE") or "axon-work-computer"
    if profile not in _made:
        root = Path(tempfile.mkdtemp(prefix="hooks-render-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        out = root / "hooks"
        shutil.copytree(SOURCE, out, ignore=shutil.ignore_patterns("__pycache__", *(name + ".tmpl" for name in TEMPLATES)))
        for name in TEMPLATES:
            (out / name).write_text(render(profile, name))
        _made[profile] = out
    return _made[profile]
