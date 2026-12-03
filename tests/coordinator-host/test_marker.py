"""The marker the dotfiles render: line 3 of ~/.local/share/agent-harness/coordinator-instance says `host` or `remote`, and the first two lines are what they were.
Real chezmoi against this source, no apply.
"""
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "support"))
import source_tree  # noqa: E402

TEMPLATE = REPO / "dot_local/share/agent-harness/coordinator-instance.tmpl"
HOME = "/home/tester"


def render(data):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        lines = ["data:"] + ["  %s" % l for l in data.strip("\n").splitlines()]
        cfg.write_text("\n".join(lines) + "\n")
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home), "execute-template"],
                           input=TEMPLATE.read_text(), capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
        assert r.returncode == 0, r.stderr
        return r.stdout.splitlines(), str(home)


class Marker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shapes = {
            "laptop": "profile: personal\n",
            "pod": "profile: personal\ncontainer:\n  enabled: true\n",
            "enabled": "profile: personal\ninstances:\n  coordinator:\n    enabled: true\n",
            "enabled_off": "profile: personal\ninstances:\n  coordinator:\n    enabled: false\n",
            "work": "profile: axon-work-computer\n",
        }
        with ThreadPoolExecutor() as pool:
            cls.got = {k: v.result() for k, v in {k: pool.submit(render, d) for k, d in shapes.items()}.items()}

    def line3(self, key):
        return self.got[key][0][2]

    def test_a_personal_computer_with_no_setting_is_remote(self):
        self.assertEqual(self.line3("laptop"), "remote")

    def test_the_agent_host_pod_is_the_host(self):
        self.assertEqual(self.line3("pod"), "host")

    def test_enabling_the_coordinator_instance_makes_a_computer_the_host(self):
        self.assertEqual(self.line3("enabled"), "host")

    def test_disabling_it_explicitly_is_still_remote(self):
        self.assertEqual(self.line3("enabled_off"), "remote")

    def test_the_work_mac_runs_its_own_coordinator(self):
        self.assertEqual(self.line3("work"), "host")

    def test_the_first_two_lines_are_what_they_were(self):
        for key in ("laptop", "pod", "enabled"):
            lines, home = self.got[key]
            self.assertEqual((lines[0], lines[1] if len(lines) > 2 else ""), (home + "/git/coordinator", ""), key)   # before the marker, an empty second line was not printed at all
        lines, home = self.got["work"]
        self.assertEqual(lines[1], home + "/.local/share/coordinator-work")


if __name__ == "__main__":
    unittest.main()
