"""Antigravity lands on the personal profile only, and chezmoi data antigravity.enabled false turns it off; the pin is exact and is the key Omarchy's system mise file uses.

    python3 tests/antigravity/test_gate.py -v
"""
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402

PATHS = (".gemini/GEMINI.md", ".gemini/config/hooks.json", ".config/mise/conf.d/antigravity.toml", ".local/share/agent-harness/hooks/antigravity_guard.py",
         ".local/share/agent-harness/canonical/mcp/antigravity-exclude.txt", ".local/user_scripts/antigravity_bridge.py", ".config/antigravity-bridge/config.json",
         ".local/bin/agy", ".local/share/agy-shim/bin/agy")


def managed(profile, extra=""):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n%s" % (profile, extra))
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home), "managed"],
                           capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
    assert r.returncode == 0, r.stderr
    return set(r.stdout.split())


def leaked(got):
    return sorted(p for p in got if ("antigravity" in p or p.startswith(".gemini")) and "/skills/" not in p)  # a canonical skill's own reader file is not this harness


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class Gate(unittest.TestCase):
    def test_personal_gets_every_path(self):
        self.assertEqual(sorted(set(PATHS) - managed("personal")), [])

    def test_the_agent_host_pod_gets_the_hooks_the_bridge_and_the_launch_shim(self):
        # the pod never runs run_after_22 (container mode keeps only eleven run scripts), so the shim is what bridges a new instance there
        got = managed("personal", "  container:\n    enabled: true\n")
        wanted = {".gemini/config/hooks.json", ".local/user_scripts/antigravity_bridge.py", ".config/antigravity-bridge/config.json", ".local/bin/agy",
                  ".local/share/agy-shim/bin/agy", ".local/share/agent-harness/hooks/antigravity_guard.py"}
        self.assertEqual(sorted(wanted - got), [])
        self.assertNotIn("22_antigravity_bridge.sh", got)

    def test_work_gets_none(self):
        got = managed("axon-work-computer")
        self.assertEqual(leaked(got), [])

    def test_enabled_false_leaves_all_of_it_out_on_personal(self):
        got = managed("personal", "  antigravity:\n    enabled: false\n")
        self.assertEqual(leaked(got), [])


class Pin(unittest.TestCase):
    def test_the_tool_follows_latest_and_uses_the_key_omarchy_uses(self):
        tools = tomllib.loads((ROOT / "dot_config/mise/conf.d/antigravity.toml").read_text())["tools"]
        self.assertEqual(tools, {"antigravity-cli": {"version": "latest", "auto_update": "4h", "minimum_release_age": "0s"}})

    @unittest.skipUnless(shutil.which("mise"), "mise needed")
    def test_the_key_is_the_registrys_alias_for_the_aqua_backend(self):
        r = subprocess.run(["mise", "registry", "antigravity-cli"], capture_output=True, text=True, timeout=60)
        self.assertIn("aqua:google-antigravity/antigravity-cli", r.stdout)


if __name__ == "__main__":
    unittest.main()
