"""The T3 bridge (dot_local/user_scripts/executable_antigravity_bridge.py), run for real over a fake T3 profile tree in a scratch HOME.

    python3 tests/antigravity/test_bridge.py -v
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_apply import BRIDGE  # noqa: E402
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

TOKEN_TEXT = "SECRET-TOKEN-TEXT-DO-NOT-LOG"


def digest(instance_id):
    return hashlib.sha256(instance_id.encode()).hexdigest()


class Bridge(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.gemini = self.home / ".gemini"
        (self.gemini / "config").mkdir(parents=True)
        (self.gemini / "config/mcp_config.json").write_text('{"mcpServers": {"a": {"command": "x"}}}')
        (self.gemini / "config/hooks.json").write_text("{}")
        self.root = self.home / ".t3/userdata/providers/antigravity"
        self.cfg = self.home / ".config/antigravity-bridge/config.json"
        self.cfg.parent.mkdir(parents=True)
        self.set_config(True)
        self.log = self.home / ".local/state/antigravity-bridge/log.jsonl"

    def set_config(self, share):
        self.cfg.write_text(json.dumps({"shareLogin": share, "loginSourceInstance": "antigravity"}))

    def profile(self, instance_id, mcp=None, hooks=None, token=None):
        p = self.root / digest(instance_id)
        (p / "config").mkdir(parents=True)
        if mcp is not None:
            (p / "config/mcp_config.json").write_text(mcp)
        if hooks is not None:
            (p / "config/hooks.json").write_text(hooks)
        if token is not None:
            (p / "antigravity-acp").mkdir()
            t = p / "antigravity-acp/antigravity-oauth-token"
            t.write_text(token)
            t.chmod(0o600)
        return p

    def run_bridge(self):
        r = subprocess.run([sys.executable, "-I", str(BRIDGE)], capture_output=True, text=True, timeout=30, env={"HOME": str(self.home), "PATH": os.environ["PATH"]})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(TOKEN_TEXT, r.stdout + r.stderr)
        return r

    def entries(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_the_instance_id_digest_is_the_one_t3_uses(self):
        self.assertEqual(digest("antigravity"), "ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32")

    def test_a_missing_and_an_empty_file_become_links_to_the_gemini_files(self):
        a = self.profile("a", mcp="")
        b = self.profile("b", mcp="{}")
        c = self.profile("c", mcp='{"mcpServers": {}}')
        self.run_bridge()
        for p in (a, b, c):
            self.assertEqual(os.readlink(p / "config/mcp_config.json"), str(self.gemini / "config/mcp_config.json"), p.name)
            self.assertEqual(os.readlink(p / "config/hooks.json"), str(self.gemini / "config/hooks.json"), p.name)

    def test_a_file_with_content_and_a_foreign_link_are_kept_and_warned_about(self):
        mine = self.profile("a", mcp='{"mcpServers": {"mine": {"command": "y"}}}')
        other = self.profile("b", hooks="")
        (other / "config/hooks.json").unlink()
        (other / "config/hooks.json").symlink_to(self.home / "elsewhere.json")
        self.run_bridge()
        self.assertFalse((mine / "config/mcp_config.json").is_symlink())
        self.assertIn("mine", (mine / "config/mcp_config.json").read_text())
        self.assertEqual(os.readlink(other / "config/hooks.json"), str(self.home / "elsewhere.json"))
        warned = {(e["profile"], e["path"]) for e in self.entries() if e["action"] == "warn-kept"}
        self.assertEqual(warned, {(digest("a")[:12], "config/mcp_config.json"), (digest("b")[:12], "config/hooks.json")})

    def test_a_second_run_changes_and_logs_nothing(self):
        self.profile("a", mcp="")
        self.run_bridge()
        before = self.log.read_text()
        self.run_bridge()
        self.assertEqual(self.log.read_text(), before)

    def test_no_link_is_made_while_its_source_does_not_exist(self):
        (self.gemini / "config/hooks.json").unlink()
        p = self.profile("a", mcp="")
        self.run_bridge()
        self.assertFalse(os.path.lexists(p / "config/hooks.json"))
        self.assertTrue((p / "config/mcp_config.json").is_symlink())
        self.assertIn("skip-source-missing", [e["action"] for e in self.entries()])

    def test_the_login_is_linked_only_where_a_profile_has_none_and_never_read(self):
        owner = self.profile("antigravity", token=TOKEN_TEXT)
        bare = self.profile("bare")
        own = self.profile("own", token="their-own-login")
        self.run_bridge()
        link = bare / "antigravity-acp/antigravity-oauth-token"
        self.assertEqual(os.readlink(link), str(owner / "antigravity-acp/antigravity-oauth-token"))
        self.assertEqual(link.read_text(), TOKEN_TEXT)  # through the link only: the bridge itself never read it
        self.assertFalse((own / "antigravity-acp/antigravity-oauth-token").is_symlink())
        self.assertEqual((own / "antigravity-acp/antigravity-oauth-token").read_text(), "their-own-login")
        self.assertFalse((owner / "antigravity-acp/antigravity-oauth-token").is_symlink())
        self.assertNotIn(TOKEN_TEXT, self.log.read_text())
        self.assertEqual([e for e in self.entries() if e["path"].endswith("oauth-token") and e["profile"] != digest("bare")[:12]], [], "a profile with a login was touched or warned about")

    def test_no_login_link_is_made_when_the_source_profile_has_no_token(self):
        self.profile("antigravity")
        bare = self.profile("bare")
        self.run_bridge()
        self.assertFalse(os.path.lexists(bare / "antigravity-acp/antigravity-oauth-token"))

    def test_with_sharing_off_no_link_is_made_and_ours_are_removed_but_a_real_token_stays(self):
        owner = self.profile("antigravity", token=TOKEN_TEXT)
        bare = self.profile("bare")
        own = self.profile("own", token="their-own-login")
        self.run_bridge()
        self.assertTrue((bare / "antigravity-acp/antigravity-oauth-token").is_symlink())
        self.set_config(False)
        self.run_bridge()
        self.assertFalse(os.path.lexists(bare / "antigravity-acp/antigravity-oauth-token"))
        self.assertEqual((own / "antigravity-acp/antigravity-oauth-token").read_text(), "their-own-login")
        self.assertEqual((owner / "antigravity-acp/antigravity-oauth-token").read_text(), TOKEN_TEXT)

    def test_a_tree_that_does_not_exist_is_fine(self):
        self.run_bridge()
        self.assertEqual(self.entries(), [])


if __name__ == "__main__":
    unittest.main()
