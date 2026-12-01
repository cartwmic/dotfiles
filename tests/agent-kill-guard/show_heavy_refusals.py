#!/usr/bin/env python3
"""Feeds the real hook script (refuse_pattern_kill.py) one Bash tool call per command, in the agent host pod, and prints the exit code, the command and the start of the refusal.

Run from the repository root: python3 tests/agent-kill-guard/show_heavy_refusals.py

Each shape the heavy rule refuses is shown refused once (exit 2, naming `run-and-wake -- kgate -- <cmd>`), then the single tests and the kgate runs it lets through (exit 0).
Exits 1 when any exit is not the one expected, or a refusal does not name kgate. The rule's own cases are in test_bash_rules.py; this shows them through the real script.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import hooks_render  # noqa: E402

HOOK = hooks_render.hooks_dir() / "refuse_pattern_kill.py"  # bash_rules.py is a template: the hooks folder as the work profile renders it
KGATE = "Run it on kgate: `run-and-wake -- kgate -- <cmd>`"
REFUSED = [
    "python3 -m unittest discover -s tests/t3-hub",
    "python3 -m unittest discover -s tests/agent-browser -p test_login_unit.py",
    "python3 -m unittest -v",
    "python3 -m unittest tests.test_hub",
    "pytest tests/t3-hub",
    "python3 -m pytest",
    "scripts/ci-linux.sh",
    "python3 scripts/ci-par.py tests/t3-hub",
    "scripts/test-changed",
    "python3 tools/linux_check.py --jobs 6",
    "python3 tools/x.py --jobs 6 tests/t3-hub",
    "make -j4 test",
]
ALLOWED = [
    "python3 tests/agent-browser/test_login_unit.py",
    "python3 tests/x/test_y.py Class.test_m",
    "python3 -m unittest pkg.module.Class.test_name",
    "pytest -k expr",
    "run-and-wake -- kgate -- python3 tools/linux_check.py --jobs 6",
]


def feed(command):
    payload = json.dumps({"tool_name": "Bash", "cwd": os.getcwd(), "tool_input": {"command": command}})
    env = {**os.environ, "AGENT_HARNESS_CONTAINER": "true", "AGENT_HARNESS_GUARD_LOG": os.devnull}
    run = subprocess.run([sys.executable, "-I", str(HOOK)], input=payload, capture_output=True, text=True, env=env)
    return run.returncode, run.stderr


bad = 0
for want, commands in ((2, REFUSED), (0, ALLOWED)):
    for command in commands:
        code, err = feed(command)
        names_kgate = KGATE in err
        if code == 2:
            print("exit 2 | %s | %s" % (command, err.split(":")[0] + ("; names kgate" if names_kgate else "; DOES NOT NAME KGATE")))
        else:
            print("exit %d | %s | allowed" % (code, command))
        bad |= code != want or (want == 2 and not names_kgate)
sys.exit(bad)
