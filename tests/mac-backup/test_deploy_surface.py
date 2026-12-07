"""The macBackup.enabled gate: which profiles get the NAS backup stack (docs/mac-backup.md), what lands, and what the load script does.
Real chezmoi against this source, a throwaway HOME, sentinel values (never this machine's). Linux only: the gate needs .chezmoi.os == linux.
Run: python3 -m unittest discover -s tests/mac-backup
"""
import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import old_suite  # noqa: E402
import source_slice  # noqa: E402
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)

DIR = ".local/share/mac-backup"
FILES = ["mac_backup.py", "op-sa.sh", "run-step", "sample-select.sh", "sqlite-backup.py", "rustic.toml", "ssh_config", "settings.json"]
UNITS = [".config/systemd/user/mac-backup.service", ".config/systemd/user/mac-backup.timer",
         ".config/systemd/user/mac-backup-restore-check.service", ".config/systemd/user/mac-backup-restore-check.timer"]
STACK = {DIR, *("%s/%s" % (DIR, f) for f in FILES), *UNITS, "95_mac_backup_systemd.sh"}   # the 14 entries
EXEC = {"mac_backup.py", "op-sa.sh", "run-step", "sample-select.sh", "sqlite-backup.py", "rustic.toml"}
# Sentinels: not this machine's values. nasRoot reaches rustic.toml only.
VALUES = {"nasHost": "nas.sentinel.test", "nasUser": "sentinel-nas-user", "opItem": "op://sentinel-vault/SENTINELITEM", "ntfyUrl": "https://ntfy.sentinel.test/topic",
          "nasRoot": "/sentinel/pool/repo"}
LOADER = (REPO / "run_onchange_after_95_mac_backup_systemd.sh.tmpl").read_text()


def config(profile, enabled=None, drop=(), extra=""):
    text = "data:\n  profile: %s\n%s" % (profile, extra)
    if enabled is not None:
        text += "  macBackup:\n    enabled: %s\n" % enabled
        text += "".join("    %s: %s\n" % (k, json.dumps(v)) for k, v in VALUES.items() if k not in drop)
    return text


def chezmoi(cfg_text, verb, *args, stdin=None):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(cfg_text)
        src = source_slice.source_for(stdin) if (verb == "execute-template" and stdin is not None and not old_suite.OLD) else source_tree.source()
        return subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home),
                               verb, *args], input=stdin, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)


def managed(cfg_text):
    r = chezmoi(cfg_text, "managed")
    assert r.returncode == 0, r.stderr
    return set(r.stdout.split())


def render(cfg_text, target):
    """`chezmoi cat` of one target (needs a home of its own: the target path is under it)."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(cfg_text)
        return subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home),
                               "cat", str(home / target)], capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)


def dump_modes(cfg_text):
    """`chezmoi dump` of the stack's targets only (a bare dump renders every file of the source, which needs data this test does not give)."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(cfg_text)
        targets = [str(home / DIR), *(str(home / u) for u in UNITS)]
        return subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home),
                               "dump", "--format", "json", *targets], capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)


CONTAINER = "  container:\n    enabled: true\n"


@unittest.skipUnless(sys.platform.startswith("linux"), "the gate needs Linux")
class DeploySurfaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = dict(
                on=pool.submit(managed, config("personal", "true")),
                none=pool.submit(managed, config("personal")),
                off=pool.submit(managed, config("personal", "false")),
                work=pool.submit(managed, config("axon-work-computer")),
                termux=pool.submit(managed, config("termux")),
                container=pool.submit(managed, config("personal", extra=CONTAINER)),
                modes=pool.submit(dump_modes, config("personal", "true")),
                script_on=pool.submit(chezmoi, config("personal", "true"), "execute-template", stdin=LOADER),
                script_off=pool.submit(chezmoi, config("personal", "false"), "execute-template", stdin=LOADER),
                rustic=pool.submit(render, config("personal", "true"), DIR + "/rustic.toml"),
                ssh=pool.submit(render, config("personal", "true"), DIR + "/ssh_config"),
                settings=pool.submit(render, config("personal", "true"), DIR + "/settings.json"),
            )
            cls.got = {k: v.result() for k, v in jobs.items()}

    def test_personal_enabled_gets_exactly_the_stack(self):
        self.assertEqual({p for p in self.got["on"] if "mac-backup" in p or "mac_backup" in p}, STACK)
        self.assertEqual(len(STACK), 14)

    def test_every_other_case_gets_none_of_it(self):
        for case in ("none", "off", "work", "termux", "container"):
            self.assertEqual(STACK & self.got[case], set(), case)

    def test_enabled_only_works_on_personal_linux_outside_container_mode(self):
        for profile, extra in (("axon-work-computer", ""), ("termux", ""), ("personal", CONTAINER)):
            r = chezmoi(config(profile, "true", extra=extra), "managed")
            self.assertNotEqual(r.returncode, 0, profile)
            self.assertIn("macBackup.enabled can only be true", r.stderr, profile)

    def test_a_typo_fails_the_render(self):
        r = chezmoi(config("personal", "maybe"), "managed")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("macBackup.enabled must be true or false", r.stderr)

    def test_a_missing_key_fails_naming_it(self):
        for key, target in (("nasHost", "settings.json"), ("nasUser", "rustic.toml"), ("nasRoot", "rustic.toml"), ("opItem", "settings.json"), ("ntfyUrl", "settings.json")):
            r = render(config("personal", "true", drop=(key,)), "%s/%s" % (DIR, target))
            self.assertNotEqual(r.returncode, 0, key)
            self.assertIn("macBackup.%s is not set" % key, r.stderr, key)

    def test_modes_match_the_live_files(self):
        r = self.got["modes"]
        self.assertEqual(r.returncode, 0, r.stderr)
        perms = {k: v["perm"] for k, v in json.loads(r.stdout).items()}
        for f in FILES:
            self.assertEqual(perms["%s/%s" % (DIR, f)], 0o755 if f in EXEC else 0o644, f)
        for u in UNITS:
            self.assertEqual(perms[u], 0o644, u)
        self.assertEqual(sum(1 for f in FILES if f in EXEC), 6)

    def test_the_templates_render_the_sentinels(self):
        for key, needles in (("rustic", ("nas.sentinel.test", "sentinel-nas-user", "/sentinel/pool/repo")), ("ssh", ("nas.sentinel.test", "sentinel-nas-user")),
                             ("settings", ("nas.sentinel.test", "sentinel-nas-user", "op://sentinel-vault/SENTINELITEM", "https://ntfy.sentinel.test/topic"))):
            r = self.got[key]
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("{{", r.stdout, key)
            for n in needles:
                self.assertIn(n, r.stdout, key)
        self.assertNotIn("sentinel/pool", self.got["settings"].stdout)   # nasRoot feeds rustic.toml only
        self.assertEqual(json.loads(self.got["settings"].stdout)["nasUser"], "sentinel-nas-user")

    def test_loader_enabled_loads_both_timers(self):
        r = self.got["script_on"]
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("#!/bin/sh\n"), r.stdout[:40])
        self.assertEqual(subprocess.run(["sh", "-n"], input=r.stdout, text=True, capture_output=True).returncode, 0)
        for timer in ("mac-backup.timer", "mac-backup-restore-check.timer"):
            self.assertIn(timer, r.stdout)
        self.assertIn('systemctl --user enable "$t"', r.stdout)
        self.assertIn('systemctl --user restart "$t"', r.stdout)
        self.assertIn(".ssh/mac-backup", r.stdout)

    def test_loader_disabled_is_empty(self):
        r = self.got["script_off"]
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
