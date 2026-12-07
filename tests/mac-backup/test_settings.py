"""mac_backup.py reads this machine's values from settings.json beside it or from MB_* variables, and stops naming the key when one is missing.
The source file is executable_mac_backup.py: each test copies it to a temp folder as mac_backup.py and imports it with `python3 -B` (no __pycache__ lands in
the repo or the real HOME), under a scratch HOME and sentinel values.
Run: python3 -m unittest discover -s tests/mac-backup
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "dot_local/share/mac-backup/executable_mac_backup.py"
SETTINGS = {"nasHost": "nas.sentinel.test", "nasUser": "sentinel-nas-user", "opItem": "op://sentinel-vault/SENTINELITEM", "ntfyUrl": "https://ntfy.sentinel.test/topic"}
DARWIN = {"gitMain": "/sentinel/main", "gitRoots": ["/sentinel/extra1", "/sentinel/extra2"]}
PRINT = ("import json, mac_backup as m; print(json.dumps({'host': m.NAS_HOST, 'user': m.NAS_USER, 'op': m.OP_REF, 'ntfy': m.NTFY_URL, "
         "'main': m.GIT_MAIN, 'roots': m.GIT_ROOTS}))")


class Case:
    def __init__(self, settings=None, env=None, os_name="Linux"):
        self.tmp = Path(tempfile.mkdtemp(prefix="mb-settings-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.code = self.tmp / "code"
        self.code.mkdir()
        shutil.copy(SRC, self.code / "mac_backup.py")
        if settings is not None:
            (self.code / "settings.json").write_text(json.dumps(settings))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("MB_")}
        self.env.update(HOME=str(self.home), MB_OS=os_name, MB_STATE=str(self.tmp / "state"), **(env or {}))

    def run(self, *argv, extra_env=None):
        return subprocess.run([sys.executable, "-B", *argv], cwd=self.code, env={**self.env, **(extra_env or {})}, capture_output=True, text=True, timeout=60)

    def values(self):
        r = self.run("-c", PRINT)
        return r, (json.loads(r.stdout) if r.returncode == 0 else None)

    def log_records(self):
        path = self.tmp / "state" / "log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class SettingsTest(unittest.TestCase):
    def case(self, *a, **kw):
        c = Case(*a, **kw)
        self.addCleanup(c.close)
        return c

    def assert_refusal_logged(self, c, detail_part):
        """Every config refusal leaves one failed/config record in STATE/log.jsonl, so the scheduled tick that hit it can be replayed."""
        records = c.log_records()
        self.assertEqual(len(records), 1, records)
        rec = records[0]
        self.assertEqual((rec["event"], rec["reason"]), ("failed", "config"))
        self.assertTrue(rec["ts"] and rec["run"], rec)
        self.assertIn(detail_part, rec["detail"])

    def test_settings_file_alone(self):
        r, v = self.case(SETTINGS).values()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((v["host"], v["user"], v["ntfy"]), ("nas.sentinel.test", "sentinel-nas-user", "https://ntfy.sentinel.test/topic"))
        self.assertEqual(v["op"], "op://sentinel-vault/SENTINELITEM/repository_password")

    def test_env_overrides_the_file(self):
        c = self.case(SETTINGS, {"MB_NAS_HOST": "other.sentinel.test", "MB_NAS_USER": "other-user", "MB_OP_ITEM": "op://v/I", "MB_NTFY_URL": "https://n.test/x"})
        r, v = c.values()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((v["host"], v["user"], v["op"], v["ntfy"]), ("other.sentinel.test", "other-user", "op://v/I/repository_password", "https://n.test/x"))

    def test_env_alone(self):
        r, v = self.case(None, {"MB_NAS_HOST": "h", "MB_NAS_USER": "u", "MB_OP_ITEM": "op://v/I", "MB_NTFY_URL": "https://n.test/x"}).values()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((v["host"], v["user"]), ("h", "u"))

    def test_a_missing_key_exits_non_zero_naming_it(self):
        for key, name in (("nasHost", "nasHost"), ("nasUser", "nasUser"), ("opItem", "opItem"), ("ntfyUrl", "ntfyUrl")):
            partial = {k: v for k, v in SETTINGS.items() if k != key}
            c = self.case(partial)
            r, _ = c.values()
            self.assertNotEqual(r.returncode, 0, key)
            self.assertIn("mac_backup: %s is not set" % name, r.stderr, key)
            self.assertNotIn("Traceback", r.stderr, key)
            self.assert_refusal_logged(c, "%s is not set" % name)

    def test_no_settings_at_all_names_the_first_key(self):
        c = self.case(None)
        r, _ = c.values()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nasHost is not set", r.stderr)
        self.assert_refusal_logged(c, "nasHost is not set")

    def test_an_unreadable_settings_file_is_named(self):
        c = self.case(None)
        (c.code / "settings.json").write_text("{not json")
        r, _ = c.values()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not valid JSON", r.stderr)
        self.assert_refusal_logged(c, "settings.json is not valid JSON")

    def test_a_settings_file_that_is_not_an_object_is_refused_and_logged(self):
        c = self.case(None)
        (c.code / "settings.json").write_text("[1, 2]")
        r, _ = c.values()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("must hold a JSON object", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assert_refusal_logged(c, "settings.json must hold a JSON object")

    def test_darwin_git_roots_that_is_not_a_list_is_refused_and_logged(self):
        c = self.case({**SETTINGS, "darwin": {"gitMain": "/sentinel/main", "gitRoots": "/sentinel/extra1"}}, os_name="Darwin")
        r, _ = c.values()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("darwin.gitRoots must be a JSON list", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assert_refusal_logged(c, "darwin.gitRoots must be a JSON list")

    def test_a_refusal_with_an_unwritable_state_still_exits_naming_the_key(self):
        c = self.case(None)
        r = c.run("-c", PRINT, extra_env={"MB_STATE": "/proc/mb-unwritable/state"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nasHost is not set", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_successful_load_logs_no_refusal(self):
        c = self.case(SETTINGS)
        r, _ = c.values()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(c.log_records(), [])

    def test_linux_needs_no_darwin_keys_and_keeps_its_roots(self):
        r, v = self.case(SETTINGS).values()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(v["main"].rsplit("/", 1)[-1], "git")
        self.assertEqual(len(v["roots"]), 3)
        self.assertEqual(v["roots"][0], v["main"])

    def test_darwin_from_the_file(self):
        r, v = self.case({**SETTINGS, "darwin": DARWIN}, os_name="Darwin").values()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(v["main"], "/sentinel/main")
        # [gitMain] + extras + the four HOME-relative roots; gitMain is not doubled
        self.assertEqual(v["roots"][:3], ["/sentinel/main", "/sentinel/extra1", "/sentinel/extra2"])
        self.assertEqual(len(v["roots"]), 7)
        self.assertEqual(v["roots"].count("/sentinel/main"), 1)
        self.assertEqual([p.rsplit("/", 1)[-1] for p in v["roots"][3:]], ["chezmoi*", "coordinator-app", "harpoon-zellij", "retro-playbook"])

    def test_darwin_from_env(self):
        r, v = self.case(SETTINGS, {"MB_GIT_MAIN": "/env/main", "MB_GIT_ROOTS": "/env/a:/env/b"}, os_name="Darwin").values()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(v["roots"][:3], ["/env/main", "/env/a", "/env/b"])

    def test_darwin_fails_naming_the_key_when_absent(self):
        c = self.case(SETTINGS, os_name="Darwin")
        r, _ = c.values()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("darwin.gitMain is not set", r.stderr)
        self.assert_refusal_logged(c, "darwin.gitMain is not set")
        c = self.case({**SETTINGS, "darwin": {"gitMain": "/sentinel/main"}}, os_name="Darwin")
        r, _ = c.values()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("darwin.gitRoots is not set", r.stderr)
        self.assert_refusal_logged(c, "darwin.gitRoots is not set")

    def test_status_reads_only_the_state_file(self):
        c = self.case(SETTINGS)
        (c.tmp / "state").mkdir()
        (c.tmp / "state" / "state.json").write_text(json.dumps({"last_success": time.time()}))
        r = c.run("mac_backup.py", "status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("last success", r.stdout)

    def test_the_ssh_master_reaper_kills_only_the_named_users_master(self):
        c = self.case(SETTINGS)
        mine, other = subprocess.Popen(["sleep", "60"]), subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in (mine, other)])
        (c.tmp / "bin").mkdir()
        listing = c.tmp / "ps.txt"
        listing.write_text("%d ssh -S /x/master -M -o ControlPersist=yes -l sentinel-nas-user host\n%d ssh -S /y/master -M -o ControlPersist=yes -l another-user host\n" % (mine.pid, other.pid))
        ps = c.tmp / "bin" / "ps"
        ps.write_text("#!/bin/sh\ncat %s\n" % listing)
        ps.chmod(0o755)
        r = c.run("-c", "import mac_backup; mac_backup.clean_ssh_dirs()", extra_env={"PATH": "%s:%s" % (c.tmp / "bin", os.environ["PATH"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNotNone(self._wait(mine), "the named user's master should have been stopped")
        self.assertIsNone(other.poll(), "another user's master must be left alone")

    @staticmethod
    def _wait(p):
        try:
            return p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return None


if __name__ == "__main__":
    unittest.main()
