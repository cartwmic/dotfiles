"""Shared helper for the seat-guard tests: a throwaway HOME holding the deployed seat files, and the scout hook command as chezmoi renders it.

make_home copies the source seats/ and hooks/ folders to <home>/.local/share/agent-harness/ (the deployed layout; REPO is None there). Most
cases use that copy, so a seeded change in one case cannot reach another.
apply_home is the real deploy path: `chezmoi apply --exclude=scripts,externals` of the personal profile into a scratch HOME, with
XDG_STATE_HOME in a scratch folder. The seat-guard proof checks the files it writes (test_seat_guard.py, applied_check).
render_scout_command renders the real fleet_seat template with a scratch chezmoi config (personal profile) and a scratch home, so the
command the tests run is the one the seat file holds.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SEATS = os.path.join(REPO, "dot_local", "share", "agent-harness", "seats")
HOOKS = os.path.join(REPO, "dot_local", "share", "agent-harness", "hooks")
sys.path.insert(0, os.path.join(REPO, "tests", "support"))
import source_tree  # noqa: E402  (the repo's source with stand-in archives: chezmoi reads the externals table even with --exclude)
import work_data  # noqa: E402


def apply_home(parent):
    """A scratch HOME that `chezmoi apply --exclude=scripts,externals` wrote for the personal profile (placeholder local data), with
    XDG_STATE_HOME in <parent>/state. Returns the home. Raises RuntimeError when the apply fails."""
    home = os.path.join(parent, "home")
    os.makedirs(home)
    state = os.path.join(parent, "state")
    os.makedirs(state)
    cfg = os.path.join(parent, "chezmoi.yaml")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write("data: " + json.dumps({"profile": "personal", **work_data.data_for("personal")}) + "\n")
    env = source_tree.chezmoi_env(home, XDG_STATE_HOME=state)
    targets = [os.path.join(home, ".local", "share", "agent-harness", d) for d in ("seats", "hooks")]
    for t in targets:
        os.makedirs(t)  # chezmoi apply of a target needs the folder to exist
    out = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", cfg, "--config-format", "yaml", "--destination", home,
                          "apply", "--exclude=scripts,externals"] + targets, capture_output=True, text=True, env=env, timeout=300)
    if out.returncode != 0:
        raise RuntimeError("chezmoi apply into the scratch HOME failed (exit %d): %s" % (out.returncode, out.stderr[-800:]))
    return home


_APPLIED_SOURCE = []


def make_home(parent):
    """A HOME that holds the deployed seats and hooks. They come from one real `chezmoi apply` (apply_home, made once per run), copied into each
    case's own HOME, so a case that edits its copy never touches the applied tree. The cases that test the checkout's files take their own copies."""
    if not _APPLIED_SOURCE:
        _APPLIED_SOURCE.append(apply_home(tempfile.mkdtemp(prefix="seat-guard-applied-src-")))
    applied = os.path.join(_APPLIED_SOURCE[0], ".local", "share", "agent-harness")
    home = os.path.join(parent, "home")
    deployed = os.path.join(home, ".local", "share", "agent-harness")
    os.makedirs(deployed)
    shutil.copytree(os.path.join(applied, "seats"), os.path.join(deployed, "seats"), ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(os.path.join(applied, "hooks"), os.path.join(deployed, "hooks"), ignore=shutil.ignore_patterns("__pycache__"))
    return home


def render_scout_command(parent):
    """The PreToolUse command of the rendered scout seat file (personal profile), through chezmoi and a scratch home."""
    cfg_dir = os.path.join(parent, "cfg")
    os.makedirs(cfg_dir)
    cfg = os.path.join(cfg_dir, "chezmoi.yaml")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write("data:\n  profile: personal\n")
    env = dict(os.environ, HOME=os.path.join(parent, "render-home"))
    os.makedirs(env["HOME"], exist_ok=True)
    out = subprocess.run(["chezmoi", "--source", REPO, "--config", cfg, "--config-format", "yaml", "--destination", env["HOME"],
                          "execute-template", '{{ includeTemplate "fleet_seat" (dict "seat" "scout" "ctx" .) }}'],
                         capture_output=True, text=True, env=env, timeout=120)
    if out.returncode != 0:
        raise RuntimeError("chezmoi execute-template failed: %s" % out.stderr[-400:])
    seat = json.loads(out.stdout)
    hooks = seat.get("hooks", {}).get("PreToolUse")
    if not hooks:
        raise RuntimeError("the scout seat file has no PreToolUse hook")
    return hooks[0]["hooks"][0]["command"]


def tmpdir():
    return tempfile.mkdtemp(prefix="seat-guard-")
