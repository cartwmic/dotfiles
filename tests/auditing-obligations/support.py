"""Shared by the tests of auditing-obligations. Import it first: it points HOME and XDG_STATE_HOME at a scratch folder, so no run touches the real log.

Everything here is made up: the session record, the register and the inputs hold no real text.
"""
import atexit
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import inproc  # noqa: E402

SCRATCH = tempfile.mkdtemp(prefix="audit-skill-test-")
STATE = os.path.join(SCRATCH, "state")
os.environ["HOME"] = SCRATCH
os.environ["XDG_STATE_HOME"] = STATE
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True
atexit.register(shutil.rmtree, SCRATCH, True)

SKILL = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills/auditing-obligations"
# The scripts under the names they are installed with. standing.py is a template, and these are its personal copy: its only markers are
# `{{ if eq .profile "personal" }}`, `{{ else }}` and `{{ end }}`, never one inside another.
SCRIPTS = Path(shutil.copytree(SKILL / "scripts", os.path.join(SCRATCH, SKILL.name, "scripts"), ignore=shutil.ignore_patterns("__pycache__")))
for _path in SCRIPTS.glob("*.tmpl"):
    _text = re.sub(r'\{\{ if eq \.profile "personal" \}\}(.*?)(?:\{\{ else \}\}.*?)?\{\{ end \}\}', r"\1", _path.read_text(), flags=re.S)
    _path.with_suffix("").write_text(_text)
    shutil.copymode(_path, _path.with_suffix(""))
    _path.unlink()


def source(name):
    """A skill file as the repo holds it: one whose text differs by profile is a template."""
    path = SKILL / name
    return path if path.is_file() else SKILL / (name + ".tmpl")


LOG = Path(STATE) / "auditing-obligations" / "log.jsonl"


_started = set()


def run(script, *args, env=None, cwd=None):
    """A skill script as `python -I` runs it. Each script is started for real the first time a run uses it; later runs of it call the same file in this process (tests/support/inproc.py)."""
    e = {**os.environ, **(env or {})}
    if script not in _started:
        _started.add(script)
        return subprocess.run([sys.executable, "-I", str(SCRIPTS / script), *map(str, args)], capture_output=True, text=True, env=e, cwd=cwd, stdin=subprocess.DEVNULL)
    return inproc.run_script(SCRIPTS / script, *args, env=e, cwd=cwd)


def log_lines():
    return [json.loads(l) for l in LOG.read_text().splitlines()] if LOG.exists() else []


def turn(kind, t, content, **extra):
    return json.dumps({"type": kind, "timestamp": t, "sessionId": "s", "message": {"role": kind, "content": content}, **extra})


def text(s):
    return [{"type": "text", "text": s}]


def tool(name, **inp):
    return [{"type": "tool_use", "name": name, "input": inp}]


OWNER_LONG = "Please make the nightly export run before the report job starts and tell me when it is done"
OWNER_SHORT = "yes do that"


def session_record(path):
    """A made-up record. Window 2030-01-01T10:00Z to 12:00Z; line numbers are the keys the tests use."""
    lines = [
        turn("user", "2030-01-01T09:59:59.999Z", "Before the window: this must not be cut"),
        turn("user", "2030-01-01T10:00:00.000Z", OWNER_LONG),
        turn("assistant", "2030-01-01T10:05:00.000Z", text("I will move the export before the report job and tell you when it is done.")),
        turn("assistant", "2030-01-01T10:06:00.000Z", tool("mcp__x__t3_thread_send", threadId="thread-1", message="Please move the export job first.") + tool("mcp__x__t3_thread_launch", title="export child", message="Child brief: move the export first.") + tool("SendMessage", to="helper-1", message="Helper note: keep the export first.")),
        turn("assistant", "2030-01-01T10:07:00.000Z", tool("Bash", command='ledger decide "export order" --door two-way --why because')),
        turn("assistant", "2030-01-01T10:07:30.000Z", tool("Bash", command="ls -la")),
        turn("user", "2030-01-01T10:08:00.000Z", "injected skill text", isMeta=True),
        turn("user", "2030-01-01T10:09:00.000Z", "<system-reminder>The date is today.</system-reminder>"),
        turn("user", "2030-01-01T10:10:00.000Z", "Delegated task node:1 finished: the export now runs first."),
        turn("user", "2030-01-01T10:11:00.000Z", OWNER_SHORT),
        turn("user", "2030-01-01T10:12:00.000Z", "A background helper finished.", origin={"kind": "task-notification"}),
        turn("user", "2030-01-01T10:13:00.000Z", [{"type": "text", "text": "First point about the dashboard colours, which should stay muted"}, {"type": "tool_result", "content": "ignored"}, {"type": "text", "text": "Second point: keep the reports short"}]),
        turn("user", "2030-01-01T10:14:00.000Z", "Reviewer note: this report was written by a reviewer agent."),
        turn("assistant", "2030-01-01T12:00:00.000Z", text("Exactly at the end: this must not be cut")),
    ]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def fake_executable(path, body):
    Path(path).write_text("#!/bin/sh\n" + body, encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path
