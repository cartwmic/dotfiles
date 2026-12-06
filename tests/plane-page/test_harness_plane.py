#!/usr/bin/env python3
"""The `plane` MCP server reaches every personal harness and no work, termux or container one (owner decision, Phase 3 Slice 2: the three scoped fleet seats stay as they are).

`plane` is a server KEY here, never a substring: a comment or `airplane` must not count. The files are the real ones: chezmoi renders the canonical
server list (`servers.json.tmpl`) and the fleet files, and the real `apply_harness_config.sh` writes Codex's config.toml, Cursor's mcp.json and
Antigravity's mcp_config.json in a scratch HOME with a fake `op`.

    python3 tests/plane-page/test_harness_plane.py -v
"""
from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/cursor"))
sys.path.insert(0, str(ROOT / "tests/antigravity"))
sys.path.insert(0, str(ROOT / "tests/support"))
import agy_apply  # noqa: E402
import cursor_apply  # noqa: E402
import source_slice  # noqa: E402
import source_tree  # noqa: E402

access = cursor_apply.access
FLEET = ROOT / "dot_claude/fleet"
WORK_DATA = access.WORK_DATA


@functools.cache
def _render_cached(tmpl, profile, os_name, container):
    text = Path(tmpl).read_text()
    data = {"profile": profile}
    if profile == "axon-work-computer":
        data.update(WORK_DATA)
    if container:
        data["container"] = {"enabled": True}
    args = ["execute-template"]
    if os_name:
        args += ["--override-data", json.dumps({"chezmoi": {"os": os_name}})]
    source = source_slice.source_for(text)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": data}))  # JSON is YAML
        done = subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml",
                               "--destination", str(home), *args], input=text, capture_output=True, text=True,
                              env=source_tree.chezmoi_env(home), timeout=120)
    if done.returncode:
        raise AssertionError("chezmoi execute-template %s (%s) failed: %s" % (tmpl, profile, done.stderr))
    return done.stdout


def render(tmpl, profile, *, os_name=None, container=False):
    """execute-template of `tmpl` (a repo path) for `profile`, optionally on another OS and in container mode."""
    if os.environ.get("CI_OLD_SUITE") != "1":
        return _render_cached(str(tmpl), profile, os_name, container)
    data = {"profile": profile}
    if profile == "axon-work-computer":
        data.update(WORK_DATA)
    if container:
        data["container"] = {"enabled": True}
    args = ["execute-template"]
    if os_name:
        args += ["--override-data", json.dumps({"chezmoi": {"os": os_name}})]
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": data}))  # JSON is YAML
        done = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml",
                               "--destination", str(home), *args], input=Path(tmpl).read_text(), capture_output=True, text=True,
                              env=source_tree.chezmoi_env(home), timeout=120)
    if done.returncode:
        raise AssertionError("chezmoi execute-template %s (%s) failed: %s" % (tmpl, profile, done.stderr))
    return done.stdout


def server_keys(tmpl, profile, **kw):
    return set(json.loads(render(tmpl, profile, **kw))["mcpServers"])


CANONICAL = cursor_apply.CANONICAL


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class PlaneOnPersonalOnly(unittest.TestCase):
    def test_canonical_servers_have_plane_on_personal_linux_and_darwin_only(self):
        for os_name in ("linux", "darwin"):
            self.assertIn("plane", server_keys(CANONICAL, "personal", os_name=os_name), os_name)
            self.assertNotIn("plane", server_keys(CANONICAL, "axon-work-computer", os_name=os_name), os_name)
        self.assertNotIn("plane", server_keys(CANONICAL, "termux"))
        self.assertNotIn("plane", server_keys(CANONICAL, "personal", container=True), "container mode")

    def test_codex_config_toml_has_plane_as_a_server_on_personal_and_not_on_work(self):
        for profile, want in (("personal", True), ("axon-work-computer", False)):
            with self.subTest(profile=profile):
                apply = cursor_apply.Apply(self, profile)
                apply.run("codex")
                config = tomllib.loads((apply.home / ".codex/config.toml").read_text())
                self.assertEqual("plane" in config["mcp_servers"], want)
                if want:
                    self.assertTrue(config["mcp_servers"]["plane"]["command"].endswith("/.local/bin/plane-mcp"))

    def test_cursor_mcp_json_has_plane_as_a_server_on_personal_and_not_on_work(self):
        for profile, want in (("personal", True), ("axon-work-computer", False)):
            with self.subTest(profile=profile):
                apply = cursor_apply.Apply(self, profile)
                apply.run("cursor")
                self.assertEqual("plane" in apply.servers(), want)
                if want:
                    self.assertTrue(apply.servers()["plane"]["command"].endswith("/.local/bin/plane-mcp"))

    def test_antigravity_mcp_config_has_plane_as_a_server_on_personal(self):
        apply = agy_apply.Apply(self, "personal")
        apply.run("antigravity")
        self.assertIn("plane", apply.servers())
        self.assertTrue(apply.servers()["plane"]["command"].endswith("/.local/bin/plane-mcp"))

    def test_the_default_fleet_mcp_file_has_plane_on_personal_and_nowhere_else(self):
        tmpl = FLEET / "mcp.json.tmpl"
        self.assertEqual(server_keys(tmpl, "personal"), {"hindsight", "shartifacts", "plane"})
        self.assertEqual(server_keys(tmpl, "axon-work-computer"), {"hindsight", "shartifacts"})
        self.assertEqual(server_keys(tmpl, "termux"), {"hindsight", "shartifacts"})
        self.assertNotIn("plane", server_keys(tmpl, "personal", container=True))

    def test_the_three_scoped_fleet_files_stay_exactly_as_decided_and_never_carry_plane(self):
        expected = {"mcp-computer.json.tmpl": {"hindsight", "shartifacts", "browse"}, "mcp-homelab-chat.json.tmpl": {"hindsight"}, "mcp-scout.json.tmpl": set()}
        for name, want in expected.items():
            for profile in ("personal", "axon-work-computer"):
                with self.subTest(file=name, profile=profile):
                    keys = server_keys(FLEET / name, profile, os_name="linux")
                    self.assertEqual(keys, want)
                    self.assertNotIn("plane", keys)


if __name__ == "__main__":
    unittest.main()
