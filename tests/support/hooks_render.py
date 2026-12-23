"""The agent-harness hooks folder as a profile renders it, for tests that import or copy the hook scripts.

`bash_rules.py` is a template (`bash_rules.py.tmpl`): the personal profile's render leaves out the dead bash-engine rule and every other profile keeps it.
So is `guard_deadline.py`: only the personal render notes a check that was slow. And `browse_only.py`: the personal render refuses fewer wildcard paths.
A test cannot import a template, so `hooks_dir()` copies the source folder to a temp folder, renders the templates there and returns the folder.
`chezmoi execute-template` reads no `.chezmoiexternal.toml`, so it makes no network call.

The default profile is the work one, which holds the whole of bash_rules.py (the personal render is a strict subset), so a test of any rule imports the most of it.
Test the personal render with `hooks_dir("personal")`.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_slice  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / "dot_local/share/agent-harness/hooks"
TEMPLATE = "bash_rules.py.tmpl"
LIST = "check_files.json.tmpl"   # the files of the checks
DEADLINE = "guard_deadline.py.tmpl"   # the time limit of the checks
CLASSIFIER = "refuse_pattern_kill.py.tmpl"   # what the programs run: only the personal render moves a big test run to the cluster
BROWSE_ONLY = "browse_only.py.tmpl"   # the rules of the browse-only check
TEMPLATES = (TEMPLATE, LIST, DEADLINE, CLASSIFIER, BROWSE_ONLY)
_made = {}
_rendered = {}


def render(profile, template=TEMPLATE):
    """The text a template of the hooks folder (bash_rules.py unless named) renders to for a profile (a chezmoi `.profile` value)."""
    key = (profile, template)
    if key not in _rendered:
        text = (SOURCE / template).read_text()
        r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "execute-template", "--override-data", '{"profile": "%s"}' % profile],
                           input=text, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        _rendered[key] = r.stdout
    return _rendered[key]


def hooks_dir(profile=None):
    """A copy of the source hooks folder with its templates rendered for `profile`, made once per process and removed when it ends.

    With no `profile` it is the one in $HOOKS_RENDER_PROFILE, else the work one. A test of a rule that is on both profiles runs unchanged on the personal render with HOOKS_RENDER_PROFILE=personal.
    """
    profile = profile or os.environ.get("HOOKS_RENDER_PROFILE") or "axon-work-computer"
    if profile not in _made:
        root = Path(tempfile.mkdtemp(prefix="hooks-render-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        out = root / "hooks"
        shutil.copytree(SOURCE, out, ignore=shutil.ignore_patterns("__pycache__", *TEMPLATES))
        for template in TEMPLATES:
            (out / template[:-len(".tmpl")]).write_text(render(profile, template))
        _made[profile] = out
    return _made[profile]
