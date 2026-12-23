"""A command that is a template (in dot_local/bin, or in FOLDER), as a profile renders it, for tests that run the command.

    script = bin_render.script("issue-open", "personal")   # a runnable file, made once per process and removed when it ends

`source_slice` gives chezmoi a source without the externals file, so a render makes no network call.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_slice  # noqa: E402
import source_tree  # noqa: E402

BIN = Path(__file__).resolve().parents[2] / "dot_local/bin"
HARNESS_BIN = BIN.parent / "share/agent-harness/bin"
WORK, PERSONAL = "axon-work-computer", "personal"
_made = {}


def text(name, profile, folder=BIN):
    """The text of the command NAME on that profile. Empty: chezmoi does not install the command there."""
    template = (folder / ("executable_%s.tmpl" % name)).read_text(encoding="utf-8")
    done = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(template)), "--config", os.devnull, "--config-format", "yaml", "execute-template",
                           "--override-data", json.dumps({"profile": profile})],
                          input=template, capture_output=True, text=True, timeout=60, env=source_tree.chezmoi_env(Path(tempfile.gettempdir())))
    assert done.returncode == 0, done.stderr
    return done.stdout


def script(name, profile, folder=BIN):
    if (name, profile) not in _made:
        out = Path(tempfile.mkdtemp(prefix="bin-render-"))
        atexit.register(shutil.rmtree, out, True)
        path = out / name
        path.write_text(text(name, profile, folder), encoding="utf-8")
        path.chmod(0o755)
        _made[name, profile] = path
    return _made[name, profile]
