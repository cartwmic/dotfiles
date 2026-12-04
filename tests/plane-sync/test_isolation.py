"""plane-sync stays on the personal desktop: which profile and OS gets the command, its modules, the units and the loader (real chezmoi on this source).

Covers the plane_sync_config and plane_sync_sources templates, the .chezmoiignore blocks and the docs/profiles.md rows. axon-work-computer and termux get nothing;
personal macOS gets the command and modules (run by hand) and no units; personal Linux gets all of it. Linux only for the managed sets (chezmoi reports the host OS).
Run directly: python3 tests/plane-sync/test_isolation.py
"""
import re
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chez  # noqa: E402
from chez import COMMAND, LIB, LOADER, SERVICE, UNITS, chezmoi, managed, render  # noqa: E402

REPO = chez.REPO
LINUX = sys.platform.startswith("linux")


def context(profile, os_name, **planesync):
    plane = ' "planeSync" (dict %s)' % " ".join('"%s" "%s"' % kv for kv in planesync.items()) if planesync else ""
    return '(dict "profile" "%s" "chezmoi" (dict "os" "%s")%s)' % (profile, os_name, plane)


@unittest.skipUnless(LINUX, "the managed sets are read on a Linux host")
class ManagedSetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with ThreadPoolExecutor() as pool:
            jobs = dict(personal=pool.submit(managed, "personal"), work=pool.submit(managed, "axon-work-computer"), termux=pool.submit(managed, "termux"),
                        off=pool.submit(managed, "personal", {"planeSync": {"enabled": "false"}}),
                        disabled_timers=pool.submit(managed, "personal", {"agentHost": {"disableTimers": True}}),
                        work_true=pool.submit(chezmoi, "axon-work-computer", "managed", data={"planeSync": {"enabled": "true"}}),
                        termux_true=pool.submit(chezmoi, "termux", "managed", data={"planeSync": {"enabled": "true"}}),
                        typo=pool.submit(chezmoi, "personal", "managed", data={"planeSync": {"enabled": "maybe"}}))
            cls.got = {k: v.result() for k, v in jobs.items()}

    def test_personal_linux_gets_the_command_the_modules_the_units_and_the_loader(self):
        self.assertLessEqual(COMMAND | LIB | UNITS, self.got["personal"])
        self.assertIn(".local/share/plane-sync/plane_sync_cli.py", self.got["personal"])

    def test_the_work_profile_and_termux_get_nothing_with_plane_sync_in_its_name(self):
        for name in ("work", "termux"):
            self.assertEqual({p for p in self.got[name] if re.search(r"plane[-_]sync", p)}, set(), name)

    def test_switched_off_keeps_the_command_and_modules_and_drops_the_units_and_loader(self):
        self.assertLessEqual(COMMAND | LIB, self.got["off"])
        self.assertEqual(UNITS & self.got["off"], set())

    def test_the_agent_host_cutover_switch_does_not_touch_the_plane_sync_timer(self):
        self.assertLessEqual(UNITS, self.got["disabled_timers"])

    def test_switching_it_on_anywhere_but_personal_linux_fails_the_render(self):
        for name in ("work_true", "termux_true"):
            r = self.got[name]
            self.assertNotEqual(r.returncode, 0, name)
            self.assertIn("planeSync.enabled can only be true on the personal profile on Linux", r.stderr)

    def test_a_typo_fails_the_render(self):
        r = self.got["typo"]
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("planeSync.enabled must be true or false", r.stderr)


class ConfigMatrixTest(unittest.TestCase):
    """plane_sync_config for every profile and OS, including the ones this machine is not (a made-up context)."""

    @classmethod
    def setUpClass(cls):
        cases = [("personal", "linux", {}), ("personal", "darwin", {}), ("axon-work-computer", "darwin", {}), ("axon-work-computer", "linux", {}), ("termux", "linux", {}),
                 ("personal", "linux", {"enabled": "false"}), ("personal", "darwin", {"enabled": "true"}), ("axon-work-computer", "darwin", {"enabled": "true"}),
                 ("termux", "linux", {"enabled": "true"}), ("personal", "linux", {"enabled": "maybe"}), ("personal", "linux", {"enabled": "true"})]
        with ThreadPoolExecutor() as pool:
            cls.out = {(p, o, tuple(sorted(s.items()))): pool.submit(render, "plane_sync_config", context(p, o, **s)) for p, o, s in cases}
        cls.out = {k: v.result() for k, v in cls.out.items()}

    def value(self, profile, os_name, **setting):
        r = self.out[(profile, os_name, tuple(sorted(setting.items())))]
        return r.stdout.strip() if r.returncode == 0 else "FAIL:" + r.stderr

    def test_only_personal_linux_defaults_on(self):
        self.assertEqual(self.value("personal", "linux"), "true")
        for other in (("personal", "darwin"), ("axon-work-computer", "darwin"), ("axon-work-computer", "linux"), ("termux", "linux")):
            self.assertEqual(self.value(*other), "false", other)

    def test_an_explicit_false_turns_it_off_on_personal_linux_and_true_there_is_fine(self):
        self.assertEqual(self.value("personal", "linux", enabled="false"), "false")
        self.assertEqual(self.value("personal", "linux", enabled="true"), "true")

    def test_true_anywhere_else_and_any_other_word_fail_with_a_reason(self):
        for case in (("personal", "darwin"), ("axon-work-computer", "darwin"), ("termux", "linux")):
            self.assertTrue(self.value(*case, enabled="true").startswith("FAIL:"), case)
            self.assertIn("only be true on the personal profile on Linux", self.value(*case, enabled="true"))
        self.assertIn("must be true or false", self.value("personal", "linux", enabled="maybe"))


class IgnoreBlockTest(unittest.TestCase):
    def test_the_command_and_modules_are_in_the_personal_only_plane_block(self):
        ignore = (REPO / ".chezmoiignore").read_text()
        block = ignore[ignore.index("# Plane (the personal project tracker"):]
        block = block[:block.index("{{- end }}")]
        for line in (".local/bin/plane-sync", ".local/share/plane-sync", ".local/share/plane-sync/**"):
            self.assertIn("\n" + line + "\n", block)

    def test_the_units_and_loader_are_ignored_together_when_the_setting_is_off(self):
        ignore = (REPO / ".chezmoiignore").read_text()
        self.assertIn("94_plane_sync_systemd.sh", ignore)
        self.assertIn(".config/systemd/user/plane-sync.timer", ignore)
        self.assertIn('{{- $planeSync := eq (includeTemplate "plane_sync_config" .) "true" }}', ignore)

    def test_the_docs_profiles_page_lists_the_paths_the_timer_and_the_two_keys(self):
        text = (REPO / "docs/profiles.md").read_text()
        for needle in (".local/bin/plane-sync", ".local/share/plane-sync", ".config/systemd/user/plane-sync.service", ".config/systemd/user/plane-sync.timer",
                       "94_plane_sync_systemd.sh", "planeSync.enabled", "planeSync.sources"):
            self.assertIn(needle, text)

    def test_the_container_mode_pod_gets_no_unit_and_no_loader(self):
        ignore = (REPO / ".chezmoiignore").read_text()
        self.assertIn(".config/systemd\n.config/systemd/**", ignore, "the pod leaves out every systemd unit")
        self.assertIn('glob (joinPath .chezmoi.sourceDir "run_*")', ignore, "and every run script not on the keep list")
        self.assertNotIn('"94_plane_sync_systemd.sh"', ignore.split("$keep := list")[1].split("\n")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
