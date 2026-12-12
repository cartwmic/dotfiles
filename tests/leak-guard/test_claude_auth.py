"""The layer-2 call's sign-in, from the user's Claude settings file (claude_auth_settings), as a process: a fake `claude` that signs in only when the sign-in
fields arrive by --settings. Every term and value here is invented ("fooco" is the pretend employer; "made-up-token" and "made-up-helper" are the pretend keys).
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_gh_wrapper as gw
from test_leak_guard import Base, ZERO, load_guard

HELPER = "/made/up/helper --print-key"
TOKEN = "made-up-token"
FULL_HOME_SETTINGS = {
    "apiKeyHelper": HELPER,
    "model": "made-up-model",
    "outputStyle": "made-up-style",
    "enabledPlugins": {"made-up-plugin@made-up": True},
    "permissions": {"allow": ["Bash(made-up)"]},
    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo made-up"}]}]},
    "env": {"ANTHROPIC_MODEL": "made-up-model", "CLAUDE_CODE_OAUTH_TOKEN": TOKEN, "MADE_UP_UNRELATED": "made-up"},
}
PI_MARKER = "pi-called"


class SignIn(Base):
    REMOTE = "local"

    def setUp(self):
        super().setUp()
        self.write_home(FULL_HOME_SETTINGS)
        self.git("checkout", "-q", "-b", "feature")

    def write_home(self, settings):
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude" / "settings.json").write_text(json.dumps(settings))

    def push(self, env=None):
        self.stage("notes.txt", "a quiet sentence\n")
        self.git("commit", "-q", "-m", "change")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        line = "refs/heads/feature %s refs/heads/feature %s\n" % (tip, ZERO)
        return self.guard("pre-push", "origin", str(self.remote), stdin=line, env={"FAKE_CLAUDE": "auth", **(env or {})})

    def snapshots(self):
        return sorted(self.fake.glob("claude-settings-*.json"))

    def remote_refs(self):
        return subprocess.run(["git", "-C", str(self.remote), "for-each-ref", "--format=%(refname)"], capture_output=True, text=True, check=True).stdout

    def test_the_sign_in_fields_reach_the_call_and_the_judge_passes(self):
        done = self.push()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.snapshots()), 1, "one layer-2 call, and it carried a settings file")
        carried = json.loads(self.snapshots()[0].read_text())
        self.assertEqual(carried, {"apiKeyHelper": HELPER, "env": {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}},
                         "only the sign-in fields: no model, hooks, plugins, permissions, output style, ANTHROPIC_MODEL or unrelated env")
        self.assertEqual(self.fake.joinpath("claude-settings-1.mode").read_text(), str(stat.S_IRUSR | stat.S_IWUSR), "the file is mode 0600")
        self.assertEqual(self.log()[-1]["verdict"], "pass")

    def test_a_token_alone_signs_in_without_an_api_key_helper(self):
        self.write_home({"env": {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}})
        done = self.push()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(self.snapshots()[0].read_text()), {"env": {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}})

    def test_no_sign_in_field_at_all_still_blocks_naming_layer_2_and_never_falls_back(self):
        self.write_home({"model": "made-up-model", "hooks": {}})
        (self.bin / "pi").write_text("#!/bin/sh\ntouch \"$FAKE/%s\"\nexit 0\n" % PI_MARKER)
        (self.bin / "pi").chmod(0o755)
        done = self.push()
        self.assertFailsSigningIn(done)

    def test_a_wrong_api_key_helper_still_blocks_naming_layer_2_and_never_falls_back(self):
        self.write_home({"apiKeyHelper": HELPER})   # no token here: the token branch must not sign it in
        (self.bin / "pi").write_text("#!/bin/sh\ntouch \"$FAKE/%s\"\nexit 0\n" % PI_MARKER)
        (self.bin / "pi").chmod(0o755)
        done = self.push(env={"FAKE_AUTH_KEY": "/made/up/other-helper"})
        self.assertFailsSigningIn(done)

    def assertFailsSigningIn(self, done):
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("layer 2", done.stderr)
        self.assertIn("claude exited 1", done.stderr)
        self.assertNotIn("refs/heads/feature", self.remote_refs(), "nothing reached the remote")
        self.assertEqual(self.log()[-1]["verdict"], "block")
        self.assertEqual(self.log()[-1]["layer"], 2)
        self.assertFalse((self.fake / PI_MARKER).exists(), "a 401 is never routed into the spend-limit pi fallback")


class HostConfigIsNeverRead(Base):
    """The guard's calls drop CLAUDE_CONFIG_DIR (Base.guard), so a host's own config folder never reaches a test or a judge. The host folder here holds a
    sentinel helper that must appear in no settings snapshot."""
    REMOTE = "local"
    SENTINEL = "/made/up/sentinel-helper"

    def setUp(self):
        super().setUp()
        host = self.tmp / "host-claude"
        host.mkdir()
        (host / "settings.json").write_text(json.dumps({"apiKeyHelper": self.SENTINEL}))
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"apiKeyHelper": HELPER}))
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(host)})
        patch.start()
        self.addCleanup(patch.stop)
        self.git("checkout", "-q", "-b", "feature")

    def test_a_push_through_the_guard_signs_in_from_home_and_never_reads_the_host_folder(self):
        self.stage("notes.txt", "a quiet sentence\n")
        self.git("commit", "-q", "-m", "change")
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        done = self.guard("pre-push", "origin", str(self.remote), stdin="refs/heads/feature %s refs/heads/feature %s\n" % (tip, ZERO), env={"FAKE_CLAUDE": "auth"})
        self.assertEqual(done.returncode, 0, done.stderr)
        snapshots = list(self.fake.glob("claude-settings-*.json"))
        self.assertEqual(len(snapshots), 1)
        self.assertNotIn(self.SENTINEL, snapshots[0].read_text())


class HostConfigIsNeverReadByTheWrapper(gw.WrapperBase):
    """WrapperBase.env() drops CLAUDE_CONFIG_DIR, so `leak-guard text` run through the wrapper's env signs in from the fake HOME and never reads the
    host folder's sentinel helper."""
    SENTINEL = "/made/up/sentinel-helper"

    def test_leak_guard_text_through_the_wrapper_env_never_reads_the_host_folder(self):
        host = self.tmp / "host-claude"
        host.mkdir()
        (host / "settings.json").write_text(json.dumps({"apiKeyHelper": self.SENTINEL}))
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"apiKeyHelper": HELPER}))
        text = self.tmp / "text.txt"
        text.write_text("a quiet sentence\n")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(host)}):
            env = self.env({"FAKE_CLAUDE": "auth"})
        done = subprocess.run([str(self.tmp / "leak-guard"), "text", str(text)], env=env, cwd=str(self.guarded_cwd), capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        snapshots = sorted(self.fake.glob("claude-settings-*.json"))
        self.assertEqual(len(snapshots), 1, "one layer-2 call, and it carried a settings file")
        self.assertEqual(json.loads(snapshots[0].read_text()), {"apiKeyHelper": HELPER})
        self.assertNotIn(self.SENTINEL, snapshots[0].read_text(), "the host folder's sentinel is in no settings snapshot")


class ShapeCases(unittest.TestCase):
    """claude_auth_settings in process: the shapes the settings file can take, and where it is read from."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load_guard()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lg-auth-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def settings(self, text):
        (self.home / ".claude" / "settings.json").write_text(text)

    def carried(self):
        path = self.mod.claude_auth_settings(str(self.out))
        return None if path is None else json.loads(Path(path).read_text())

    def test_a_root_that_is_not_an_object_gives_no_file(self):
        self.settings("[]")
        self.assertIsNone(self.carried())

    def test_env_null_keeps_the_top_level_helper_and_no_env_key(self):
        self.settings(json.dumps({"apiKeyHelper": HELPER, "env": None}))
        self.assertEqual(self.carried(), {"apiKeyHelper": HELPER})

    def test_env_holding_a_number_keeps_the_helper_and_drops_env(self):
        self.settings(json.dumps({"apiKeyHelper": HELPER, "env": 5}))
        self.assertEqual(self.carried(), {"apiKeyHelper": HELPER})

    def test_a_non_string_value_is_dropped_and_an_all_dropped_file_gives_none(self):
        self.settings(json.dumps({"apiKeyHelper": 5, "env": {"CLAUDE_CODE_OAUTH_TOKEN": ["made-up"]}}))
        self.assertIsNone(self.carried())

    def test_non_json_gives_no_file(self):
        self.settings("{ not json")
        self.assertIsNone(self.carried())

    def test_a_missing_file_gives_no_file(self):
        self.assertIsNone(self.carried())

    def test_claude_config_dir_is_read_instead_of_home(self):
        other = self.tmp / "other-config"
        other.mkdir()
        (other / "settings.json").write_text(json.dumps({"apiKeyHelper": "/made/up/other-dir-helper"}))
        self.settings(json.dumps({"apiKeyHelper": HELPER}))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(other)}):
            self.assertEqual(self.carried(), {"apiKeyHelper": "/made/up/other-dir-helper"})

    def test_the_file_is_mode_0600_and_the_only_thing_in_its_folder(self):
        self.settings(json.dumps({"apiKeyHelper": HELPER}))
        path = self.mod.claude_auth_settings(str(self.out))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(os.listdir(self.out), ["settings.json"])


if __name__ == "__main__":
    unittest.main()
