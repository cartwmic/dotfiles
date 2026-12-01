"""Runs the real `apply_harness_config.sh antigravity` step in the probe's scratch HOME, for `log-probe` (design-principles.md section 14):

    log-probe -- python3 -I tests/antigravity/apply_probe.py

The step must leave a JSON line (a server written, left out or pruned) in ~/.local/state/antigravity-bridge/log.jsonl; log-probe prints PASS when it does."""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_apply  # noqa: E402


class T:
    def addCleanup(self, *a):
        pass


a = agy_apply.Apply(T())
env = dict(a.env)
home = os.environ["HOME"]
env["HOME"] = home  # everything the step writes goes under the probe's HOME
env["AGENT_HARNESS_GENERATED_ROOT"] = os.path.join(home, "generated")
os.makedirs(os.path.join(home, ".gemini/config"), exist_ok=True)
r = subprocess.run(["sh", str(agy_apply.APPLY), "antigravity"], env=env)
print("apply exit", r.returncode, "mcp exists", os.path.exists(os.path.join(home, ".gemini/config/mcp_config.json")))
sys.exit(r.returncode)
