"""Shared by the tests of catching-up-the-owner. Import it first: it points HOME and XDG_STATE_HOME at a scratch folder, so no run touches the real logs.

Everything here is made up: the session record, the ledger rows and the pages hold no real text.
"""
import atexit
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

SCRATCH = tempfile.mkdtemp(prefix="catch-up-skill-test-")
STATE = os.path.join(SCRATCH, "state")
os.environ["HOME"] = SCRATCH
os.environ["XDG_STATE_HOME"] = STATE
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True
atexit.register(shutil.rmtree, SCRATCH, True)

SKILLS = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills"
SKILL = SKILLS / "catching-up-the-owner"
SCRIPTS = SKILL / "scripts"
AUDIT_SCRIPTS = SKILLS / "auditing-dropped-asks" / "scripts"
LOG = Path(STATE) / "catching-up-the-owner" / "log.jsonl"


def run(script, *args, env=None, cwd=None, scripts=SCRIPTS):
    return subprocess.run([sys.executable, "-I", str(scripts / script), *map(str, args)], capture_output=True, text=True, env={**os.environ, **(env or {})}, cwd=cwd)


def log_lines():
    return [json.loads(l) for l in LOG.read_text().splitlines()] if LOG.exists() else []


def scratch_dir():
    return Path(tempfile.mkdtemp(dir=SCRATCH))


def turn(kind, t, content, **extra):
    return json.dumps({"type": kind, "timestamp": t, "sessionId": "s", "message": {"role": kind, "content": content}, **extra})


def said(s):
    return [{"type": "text", "text": s}]


def record(path, lines):
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def fake_executable(path, body):
    Path(path).write_text("#!/bin/sh\n" + body, encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path
