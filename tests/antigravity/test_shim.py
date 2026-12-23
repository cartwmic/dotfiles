"""The agy launch shim (dot_local/share/agy-shim/bin/executable_agy), run for real in a scratch HOME with a fake agy.

A profile T3 makes after the last chezmoi apply (its first launch) must get the hooks, the MCP servers and the shared login from the shim, before agy starts.

    python3 tests/antigravity/test_shim.py -v
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_apply import BRIDGE, ROOT  # noqa: E402
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

SHIM = ROOT / "dot_local/share/agy-shim/bin/executable_agy"
FAKE_AGY = '#!/bin/sh\necho "agy ran: $* gemini_home=$GEMINI_HOME" >> "$AGY_CALLS"\n'


def digest(name):
    return hashlib.sha256(name.encode()).hexdigest()


class Shim(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        # the layout an apply leaves: the shim, a link to it in ~/.local/bin, the bridge, its config, the harness files in ~/.gemini
        self.shim = self.home / ".local/share/agy-shim/bin/agy"
        self.shim.parent.mkdir(parents=True)
        shutil.copy(SHIM, self.shim)
        self.shim.chmod(0o755)
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/agy").symlink_to(self.shim)
        (self.home / ".local/user_scripts").mkdir(parents=True)
        shutil.copy(BRIDGE, self.home / ".local/user_scripts/antigravity_bridge.py")
        (self.home / ".config/antigravity-bridge").mkdir(parents=True)
        (self.home / ".config/antigravity-bridge/config.json").write_text(json.dumps({"shareLogin": True, "loginSourceInstance": "antigravity"}))
        (self.home / ".gemini/config").mkdir(parents=True)
        (self.home / ".gemini/config/mcp_config.json").write_text('{"mcpServers": {"a": {"command": "x"}}}')
        (self.home / ".gemini/config/hooks.json").write_text('{"hooks": {"g": {}}}')
        self.t3 = self.home / ".t3/userdata/providers/antigravity"
        owner = self.t3 / digest("antigravity") / "antigravity-acp"
        owner.mkdir(parents=True)
        (owner / "antigravity-oauth-token").write_text("TOKEN-BYTES")
        self.real = self.home / "real-bin"
        self.real.mkdir()
        (self.real / "agy").write_text(FAKE_AGY)
        (self.real / "agy").chmod(0o755)
        self.calls = self.home / "calls.txt"
        self.log = self.home / ".local/state/antigravity-bridge/log.jsonl"

    def run_shim(self, profile=None, path=None, *args, seat=None):
        env = {"HOME": str(self.home), "PATH": path or "%s:%s:/usr/bin:/bin" % (self.shim.parent, self.real), "AGY_CALLS": str(self.calls)}
        if profile is not None:
            env["GEMINI_HOME"] = str(profile)
        if seat is not None:
            env["T3_SEAT"] = seat
        return subprocess.run(["sh", str(self.shim), *args], env=env, capture_output=True, text=True, timeout=60)

    def new_profile(self, instance="gemini-seat"):
        """What T3's prepareAntigravityProfile makes at an instance's first start: a folder with an empty config/mcp_config.json and no hooks.json."""
        profile = self.t3 / digest(instance)
        (profile / "config").mkdir(parents=True)
        (profile / "config/mcp_config.json").write_text('{"mcpServers": {}}')
        return profile

    def lines(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_a_profile_made_after_the_apply_gets_hooks_mcp_and_the_login_at_first_launch(self):
        profile = self.new_profile()
        r = self.run_shim(profile, None, "acp", "--flag")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.readlink(profile / "config/hooks.json"), str(self.home / ".gemini/config/hooks.json"))
        self.assertEqual(os.readlink(profile / "config/mcp_config.json"), str(self.home / ".gemini/config/mcp_config.json"))
        self.assertEqual(os.readlink(profile / "antigravity-acp/antigravity-oauth-token"), str(self.t3 / digest("antigravity") / "antigravity-acp/antigravity-oauth-token"))
        self.assertEqual(self.calls.read_text().strip(), "agy ran: acp --flag gemini_home=%s" % profile)
        self.assertEqual({l["via"] for l in self.lines()}, {"shim"})
        self.assertIn("link", {l["action"] for l in self.lines()})

    def test_the_bridge_runs_before_agy_starts(self):
        profile = self.new_profile()
        fake = self.real / "agy"
        fake.write_text('#!/bin/sh\n[ -L "$GEMINI_HOME/config/hooks.json" ] && echo guarded >> "$AGY_CALLS" || echo UNGUARDED >> "$AGY_CALLS"\n')
        self.run_shim(profile)
        self.assertEqual(self.calls.read_text().strip(), "guarded")

    def test_it_fails_open_when_the_bridge_is_missing_and_logs_it(self):
        (self.home / ".local/user_scripts/antigravity_bridge.py").unlink()
        profile = self.new_profile()
        r = self.run_shim(profile)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("agy ran", self.calls.read_text())
        self.assertEqual([l["action"] for l in self.lines()], ["shim-launch", "shim-fault"])
        self.assertEqual({l["profile"] for l in self.lines()}, {digest("gemini-seat")[:12]}, "a fault names the profile it happened in")

    def test_a_planner_seat_refuses_to_start_agy_when_the_bridge_is_missing_and_logs_it(self):
        (self.home / ".local/user_scripts/antigravity_bridge.py").unlink()
        r = self.run_shim(self.new_profile("agy-seat-planner"), seat="planner")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(self.calls.exists(), "the recorder starts zero: agy never ran")
        self.assertEqual([l["action"] for l in self.lines()], ["shim-launch", "shim-fault"])
        self.assertIn("refused", self.lines()[-1]["detail"])
        self.assertEqual({l["profile"] for l in self.lines()}, {digest("agy-seat-planner")[:12]})

    def test_a_main_antigravity_launch_with_the_bridge_missing_still_starts_agy(self):
        (self.home / ".local/user_scripts/antigravity_bridge.py").unlink()
        r = self.run_shim(self.new_profile("antigravity"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1, "one recorder start")
        self.assertEqual([l["action"] for l in self.lines()], ["shim-launch", "shim-fault"])
        self.assertEqual({l["profile"] for l in self.lines()}, {digest("antigravity")[:12]})

    def test_it_fails_open_when_the_bridge_exits_non_zero_and_logs_it(self):
        (self.home / ".local/user_scripts/antigravity_bridge.py").write_text("import sys\nsys.exit(3)\n")
        r = self.run_shim(self.new_profile())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("agy ran", self.calls.read_text())
        self.assertEqual([l["action"] for l in self.lines()], ["shim-launch", "shim-fault"])

    def test_a_planner_seat_refuses_to_start_agy_when_the_bridge_exits_non_zero_and_logs_it(self):
        (self.home / ".local/user_scripts/antigravity_bridge.py").write_text("import sys\nsys.exit(3)\n")
        r = self.run_shim(self.new_profile("agy-seat-planner"), seat="planner")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(self.calls.exists(), "the recorder starts zero: agy never ran")
        self.assertEqual([l["action"] for l in self.lines()], ["shim-launch", "shim-fault"])
        self.assertIn("refused", self.lines()[-1]["detail"])
        self.assertEqual({l["profile"] for l in self.lines()}, {digest("agy-seat-planner")[:12]})

    def test_a_planner_seat_refuses_to_start_agy_when_the_hooks_file_is_missing_and_logs_it(self):
        (self.home / ".gemini/config/hooks.json").unlink()
        r = self.run_shim(self.new_profile("agy-seat-planner"), seat="planner")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(self.calls.exists(), "the recorder starts zero: agy never ran")
        self.assertIn(("skip-source-missing", "config/hooks.json"), {(l["action"], l["path"]) for l in self.lines()})
        self.assertEqual([l["action"] for l in self.lines()].count("shim-fault"), 1)
        self.assertEqual(self.lines()[-1]["action"], "shim-fault")
        self.assertIn("refused", self.lines()[-1]["detail"])
        self.assertEqual(self.lines()[-1]["profile"], digest("agy-seat-planner")[:12])

    def test_a_planner_seat_with_the_hooks_file_present_starts_agy_once(self):
        r = self.run_shim(self.new_profile("agy-seat-planner"), seat="planner")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1, "one start")
        self.assertNotIn("shim-fault", {l["action"] for l in self.lines()})

    def test_an_ordinary_launch_with_the_hooks_file_missing_still_starts_agy_once(self):
        (self.home / ".gemini/config/hooks.json").unlink()
        r = self.run_shim(self.new_profile("antigravity"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1, "one start")
        self.assertIn("skip-source-missing", {l["action"] for l in self.lines()})
        self.assertNotIn("shim-fault", {l["action"] for l in self.lines()})

    def test_a_planner_seat_refuses_when_the_source_exists_but_the_bridge_made_no_link(self):
        profile = self.t3 / digest("agy-seat-planner")
        profile.mkdir(parents=True)  # no config/ folder: the bridge makes no link and exits 0
        r = self.run_shim(profile, seat="planner")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(self.calls.exists(), "the recorder starts zero: agy never ran")
        self.assertFalse((profile / "config/hooks.json").exists())
        self.assertEqual([l["action"] for l in self.lines()].count("shim-fault"), 1)
        self.assertEqual(self.lines()[-1]["action"], "shim-fault")
        self.assertIn("hooks file", self.lines()[-1]["detail"])

    def test_a_planner_seat_with_its_own_hooks_file_and_no_source_starts_agy_once(self):
        (self.home / ".gemini/config/hooks.json").unlink()
        profile = self.new_profile("agy-seat-planner")
        (profile / "config/hooks.json").write_text('{"hooks": {"mine": {}}}')
        r = self.run_shim(profile, seat="planner")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1, "one start")
        self.assertFalse((profile / "config/hooks.json").is_symlink(), "the profile's own file is kept")
        self.assertIn("skip-source-missing", {l["action"] for l in self.lines()})
        self.assertNotIn("shim-fault", {l["action"] for l in self.lines()})

    def test_every_launch_is_one_line_naming_the_profile_so_launches_can_be_counted(self):
        profile = self.new_profile()
        for _ in range(3):
            self.run_shim(profile)
        launches = [l for l in self.lines() if l["action"] == "shim-launch"]
        self.assertEqual(len(launches), 3)
        self.assertEqual({l["profile"] for l in launches}, {digest("gemini-seat")[:12]})

    def test_a_plain_agy_without_gemini_home_logs_nothing(self):
        self.run_shim(None)
        self.assertEqual(self.lines(), [])

    def test_it_never_calls_itself_and_says_so_when_there_is_no_real_agy(self):
        r = self.run_shim(None, "%s:%s/.local/bin:/usr/bin:/bin" % (self.shim.parent, self.home))  # the shim twice (its folder and a link to it), no real agy
        self.assertEqual(r.returncode, 127)
        self.assertIn("real agy is not on PATH", r.stderr)
        self.assertFalse(self.calls.exists())

    def test_the_link_in_local_bin_finds_the_real_agy_past_itself(self):
        path = "%s/.local/bin:%s:/usr/bin:/bin" % (self.home, self.real)
        r = subprocess.run(["sh", str(self.home / ".local/bin/agy"), "x"], env={"HOME": str(self.home), "PATH": path, "AGY_CALLS": str(self.calls)}, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls.read_text().strip(), "agy ran: x gemini_home=")

    def test_a_gemini_home_that_is_not_a_t3_profile_is_left_alone(self):
        own = self.home / "elsewhere"
        (own / "config").mkdir(parents=True)
        (own / "config/mcp_config.json").write_text("{}")
        self.run_shim(own)
        self.assertFalse((own / "config/mcp_config.json").is_symlink())
        self.assertFalse((self.home / ".gemini/config/hooks.json").is_symlink())
        self.assertIn("agy ran", self.calls.read_text())

    def test_a_profile_with_its_own_content_is_kept_and_agy_still_starts(self):
        profile = self.new_profile()
        (profile / "config/hooks.json").write_text('{"hooks": {"mine": {}}}')
        self.run_shim(profile)
        self.assertFalse((profile / "config/hooks.json").is_symlink())
        self.assertIn("warn-kept", {l["action"] for l in self.lines()})
        self.assertIn("agy ran", self.calls.read_text())


    def run_usage_probe(self, home):
        """T3's usage read: `agy usage --json` with HOME set to the instance's usage-home folder and no GEMINI_HOME."""
        (self.real / "agy").write_text('#!/bin/sh\necho "mise data=$MISE_DATA_DIR state=$MISE_STATE_DIR config=$MISE_CONFIG_DIR cache=$MISE_CACHE_DIR sinst=$MISE_SYSTEM_INSTALLS_DIR sshims=$MISE_SYSTEM_SHIMS_DIR" >> "$AGY_CALLS"\n')
        env = {"HOME": str(home), "PATH": "%s:%s:/usr/bin:/bin" % (self.shim.parent, self.real), "AGY_CALLS": str(self.calls)}
        return subprocess.run(["sh", str(self.shim), "usage", "--json"], env=env, capture_output=True, text=True, timeout=60)

    def test_the_usage_read_with_a_private_home_gets_the_real_mise_folders(self):
        # mise reads its trust list and its installs under $HOME, so under T3's usage-home it refused the global config ("not trusted"), exited 1 and agy never ran
        usage_home = self.t3 / digest("antigravity") / "usage-home"
        usage_home.mkdir(parents=True)
        r = self.run_usage_probe(usage_home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls.read_text().strip(), "mise data=%s state=%s config=%s cache=%s sinst=%s sshims=%s" % (
            self.home / ".local/share/mise", self.home / ".local/state/mise", self.home / ".config/mise", self.home / ".cache/mise", self.home / ".local/share/mise/installs", self.home / ".local/share/mise/shims"))
        self.assertEqual([l["action"] for l in self.lines()], ["shim-usage-home"], "each usage read leaves one log line")

    def test_an_ordinary_home_gets_no_mise_folders_set(self):
        r = self.run_usage_probe(self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls.read_text().strip(), "mise data= state= config= cache= sinst= sshims=")

    def test_mise_folders_the_caller_already_set_are_kept(self):
        usage_home = self.t3 / digest("antigravity") / "usage-home"
        usage_home.mkdir(parents=True)
        (self.real / "agy").write_text('#!/bin/sh\necho "$MISE_DATA_DIR" >> "$AGY_CALLS"\n')
        env = {"HOME": str(usage_home), "PATH": "%s:%s:/usr/bin:/bin" % (self.shim.parent, self.real), "AGY_CALLS": str(self.calls), "MISE_DATA_DIR": "/mine"}
        subprocess.run(["sh", str(self.shim), "usage"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(self.calls.read_text().strip(), "/mine")


if __name__ == "__main__":
    unittest.main()
