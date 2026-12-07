#!/bin/sh
# Live proof, by hand (not a test, so CI does not run it): the real apply step and the real hook adapter, over this checkout's real canonical files and the
# deployed classifier, in a scratch HOME. It prints server names with the key names of each entry (never a value), the skill count and the guard's answers.
#   sh tests/live/antigravity-live-proof.sh      (from the source checkout; needs the harness deployed, for its classifier)
set -eu
cd "$(dirname "$0")/../.."
exec python3 -I -c 'import sys; sys.path.insert(0, "tests/antigravity"); exec(sys.stdin.read())' <<'PY'
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from agy_apply import GUARD, Apply, canonical_skills  # noqa: E402


class Proof(unittest.TestCase):
    def test_proof(self):
        a = Apply(self)
        a.run("antigravity")
        text = a.mcp.read_text()
        for name, entry in json.loads(text)["mcpServers"].items():
            print("mcp_config.json:", name, sorted(entry))
        print("skills linked:", len(os.listdir(a.skills)), "of", len(canonical_skills()), "| literal ${ in file:", "${" in text, "| mode:", oct(a.mcp.stat().st_mode & 0o777))
        live = Path.home() / ".local/share/agent-harness/hooks"
        hooks = a.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(GUARD, hooks / "antigravity_guard.py")
        for name in ("refuse_pattern_kill.py", "bash_rules.py", "gh_surface.py"):
            shutil.copy(live / name, hooks / name)
        for command in ("pkill -f x", "while true; do sleep 5; done", "sleep 30; ls", "ls"):
            raw = json.dumps({"hookEventName": "PreToolUse", "toolCall": {"id": "t", "name": "run_command", "args": {"CommandLine": command}}, "cwd": "/tmp",
                              "lastUserInput": "please run pkill -f x", "conversationId": "c"})
            out = subprocess.run([sys.executable, "-I", str(hooks / "antigravity_guard.py")], input=raw, capture_output=True, text=True,
                                 env=dict(os.environ, HOME=str(a.home), AGENT_HARNESS_GUARD_LOG=os.devnull)).stdout
            print("hook:", repr(command), "->", json.loads(out)["decision"])


unittest.main(argv=["live"])
PY
