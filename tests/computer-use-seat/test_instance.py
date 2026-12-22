"""The computer seat keeps its fleet files on both profiles. Personal T3 removes the retired instance.

The real chezmoi renders the real source into a throwaway HOME. A missing chezmoi fails the test (it does not skip).

    python3 tests/computer-use-seat/test_instance.py -v
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)
SETTINGS = REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl"
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}
KEEP = {"using-computer", "using-browse"}


class Home:
    """A throwaway HOME and a chezmoi config for one profile, optionally in container mode."""

    def __init__(self, profile="personal", container=False, skills=("using-computer", "using-browse", "no-ai-slop", "hill-climb", "omarchy")):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.cfg = Path(self._tmp.name) / "chezmoi.yaml"
        text = "data:\n  profile: %s\n  hub:\n    enabled: false\n" % profile
        if profile != "personal":
            text += "".join("  %s: %s\n" % kv for kv in WORK_DATA.items())
        if container:
            text += "  container:\n    enabled: true\n"
        self.cfg.write_text(text)
        for name in skills:
            (self.home / ".claude/skills" / name).mkdir(parents=True)
            (self.home / ".claude/skills" / name / "SKILL.md").write_text("---\nname: %s\n---\n" % name)

    def chezmoi(self, *args, stdin=None):
        source = source_slice.source_for(stdin) if args[0] == "execute-template" else source_tree.source()
        r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(self.cfg), "--config-format", "yaml", "--destination", str(self.home), *args],
                           input=stdin, capture_output=True, text=True, timeout=120, env=source_tree.chezmoi_env(self.home))
        if r.returncode:
            raise AssertionError("chezmoi %s failed: %s" % (" ".join(args), r.stderr))
        return r.stdout

    def render(self, source, os_name=None):
        extra = ["--override-data", json.dumps({"chezmoi": {"os": os_name}})] if os_name else []
        return self.chezmoi("execute-template", *extra, stdin=(REPO / source).read_text())

    def settings(self, os_name):
        """(WANT, OWNED) as the rendered modify script holds them."""
        script = self.render("dot_t3/private_userdata/modify_private_settings.json.tmpl", os_name)
        want = re.search(r"^WANT='(.*)'$", script, re.M).group(1)
        owned = re.search(r"^OWNED='(.*)'$", script, re.M).group(1)
        return json.loads(want), json.loads(owned)

    def close(self):
        self._tmp.cleanup()


class SeatComputerInstanceTest(unittest.TestCase):
    def test_chezmoi_is_installed(self):
        self.assertIsNotNone(shutil.which("chezmoi"), "chezmoi is needed to render the source")

    def test_personal_desktops_and_container_remove_the_old_instance(self):
        for os_name, container in (("linux", False), ("darwin", False), ("linux", True)):
            with self.subTest(os=os_name, container=container):
                h = Home(container=container)
                try:
                    want, owned = h.settings(os_name)
                    self.assertNotIn("seat-computer", want)
                    self.assertIn("seat-computer", owned)
                finally:
                    h.close()

    def test_the_work_profile_gets_only_the_restricted_t3_settings_file_and_no_instance(self):
        h = Home(profile="axon-work-computer")
        try:
            managed = set(h.chezmoi("managed").split())
            # the restricted work mode (docs/profiles.md): the settings file only, no other .t3 file
            self.assertEqual({p for p in managed if p.startswith(".t3")}, {".t3", ".t3/userdata", ".t3/userdata/settings.json"})
            # the work mode creates no provider instance at all, so the gate keeps seat-computer out of the code that runs
            script = h.render("dot_t3/private_userdata/modify_private_settings.json.tmpl", "darwin")
            self.assertNotIn("seat-computer", script[script.index("\nset -eu\n") + 1:], "seat-computer reached the work mode's code")
        finally:
            h.close()


class SeatComputerFilesTest(unittest.TestCase):
    def test_mcp_file_has_browse_on_both_profiles(self):
        for profile, os_name, browser in (("personal", "linux", "browse"), ("personal", "darwin", "browse"), ("axon-work-computer", "darwin", "browse")):
            h = Home(profile=profile)
            try:
                servers = json.loads(h.render("dot_claude/fleet/mcp-computer.json.tmpl", os_name))["mcpServers"]
                self.assertEqual(set(servers), {"hindsight", "shartifacts", browser}, (profile, os_name))
                shared = json.loads(h.render("dot_claude/fleet/mcp.json.tmpl", os_name))["mcpServers"]
                self.assertEqual(set(shared), {"hindsight", "shartifacts"} | ({"plane"} if profile == "personal" else set()), "the shared MCP file keeps its servers, plus plane on personal")
                for name in ("hindsight", "shartifacts"):
                    self.assertEqual(servers[name], shared[name])
            finally:
                h.close()

    def test_mcp_file_has_no_browser_tool_in_container_mode(self):
        h = Home(container=True)
        try:
            self.assertEqual(set(json.loads(h.render("dot_claude/fleet/mcp-computer.json.tmpl", "linux"))["mcpServers"]), {"hindsight", "shartifacts"})
        finally:
            h.close()

    def test_seat_file_keeps_the_two_skills_and_turns_every_other_off(self):
        for profile in ("personal", "axon-work-computer"):
            h = Home(profile=profile)
            try:
                f = json.loads(h.render("dot_claude/fleet/seat-computer.json.tmpl"))
                off = f["skillOverrides"]
                self.assertEqual(set(off.values()), {"off"}, profile)
                self.assertFalse(KEEP & set(off), profile)
                self.assertTrue({"no-ai-slop", "hill-climb", "omarchy"} <= set(off), profile)
                self.assertEqual(f["permissions"], {"deny": [] if profile == "personal" else ["Artifact", "ListAgents", "ReportFindings", "ScheduleWakeup", "Workflow"]}, profile)
                self.assertEqual(f["claudeMdExcludes"], ["%s/.claude/CLAUDE.md" % h.home], profile)
                hooks = f["hooks"]["SessionStart"]
                self.assertEqual(len(hooks), 1, profile)
                cmd = hooks[0]["hooks"][0]["command"]
                self.assertIn("%s/.local/share/agent-harness/canonical/skills/using-computer/SKILL.md" % h.home, cmd, profile)
                self.assertEqual(set(f["hooks"]), {"SessionStart"}, profile)
            finally:
                h.close()

    def test_both_files_deploy_on_both_profiles(self):
        for profile in ("personal", "axon-work-computer"):
            h = Home(profile=profile)
            try:
                managed = set(h.chezmoi("managed", "--include=files").split())
                self.assertTrue({".claude/fleet/seat-computer.json", ".claude/fleet/mcp-computer.json"} <= managed, profile)
            finally:
                h.close()


if __name__ == "__main__":
    unittest.main()
