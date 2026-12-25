"""No personal machine lists Loop Engine or its companions, and no mise file switches a program off by name when a program we still want comes from the same source.

`loop-engine`, `lean-change`, `policy-document` and `bookends-check` share one `[tool_alias]` source. mise 2026.11.0 leaves out only the name in `disable_tools`; mise
2026.11.8 leaves out every tool with that source, without an error. Personal machines therefore leave the four out of `[tools]`; the work computer keeps them.

The real chezmoi renders each machine's mise files into a scratch home. The rule is checked on the files, so it needs no particular mise; where mise is
installed, it is asked too. Nothing is installed.

    python3 tests/mise/test_shared_source.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

MISE = shutil.which("mise")
LITERAL = "dot_config/mise/config.toml"
LOOP_ENGINE = {"loop-engine", "lean-change", "policy-document", "bookends-check"}
PERSONAL = {"personal linux": ("personal", {"chezmoi": {"os": "linux"}}), "personal darwin": ("personal", {"chezmoi": {"os": "darwin"}}),
            "pod": ("personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}})}
WORK = {"work darwin": ("axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}})}


def switched_off_with(files):
    """{tool still wanted: the switched-off name that shares its source}, over the texts of one machine's mise files. As in mise, one file's `disable_tools` replaces another's."""
    tools, sources, disabled = set(), {}, []
    for name in sorted(files):
        data = tomllib.loads(files[name])
        tools |= set(data.get("tools", {}))
        sources.update(data.get("tool_alias", {}))
        disabled = data.get("settings", {}).get("disable_tools", disabled)
    off = {sources[name]: name for name in disabled if name in sources}
    return {tool: off[sources[tool]] for tool in tools - set(disabled) if sources.get(tool) in off}


def render(profile, data):
    """{path under ~/.config/mise: text} of the mise files chezmoi deploys on that machine."""
    cm = source_tree.ScratchChezmoi(profile)
    override = ("--override-data", json.dumps(data))
    prefix = ".config/mise/"
    if os.environ.get("CI_OLD_SUITE") == "1":
        listed = cm.run("managed", *override, "--include=files", "--path-style=relative", text=True, check=True).stdout.split()
        return {f.removeprefix(prefix): cm.run("cat", *override, cm.home / f, text=True, check=True).stdout for f in listed if f.startswith(prefix)}
    mise_dir = cm.home / ".config/mise"
    mise_dir.parent.mkdir(parents=True, exist_ok=True)
    cm.run("apply", *override, "--force", "--exclude=scripts,externals", "--no-tty", mise_dir, text=True, check=True)
    if not mise_dir.is_dir():
        return {}
    return {p.relative_to(mise_dir).as_posix(): p.read_text() for p in sorted(mise_dir.rglob("*")) if p.is_file()}


class Rule(unittest.TestCase):
    TOOLS = '[tool_alias]\na = "github:x/one"\nb = "github:x/one"\nc = "github:x/two"\n[tools]\na = "1"\nb = "1"\nc = "1"\n'

    def off(self, names):
        return "[settings]\ndisable_tools = %s\n" % json.dumps(names)

    def test_a_wanted_tool_with_the_source_of_a_switched_off_one_is_found(self):
        self.assertEqual(switched_off_with({"config.toml": self.TOOLS, "conf.d/x.toml": self.off(["b"])}), {"a": "b"})

    def test_a_switched_off_tool_that_shares_no_source_is_fine(self):
        self.assertEqual(switched_off_with({"config.toml": self.TOOLS, "conf.d/x.toml": self.off(["c", "rust"])}), {})

    def test_a_later_list_replaces_an_earlier_one(self):
        first, last = self.off(["b"]), self.off(["c"])
        self.assertEqual(switched_off_with({"config.toml": self.TOOLS, "conf.d/x.toml": first, "conf.d/y.toml": last}), {})
        self.assertEqual(switched_off_with({"config.toml": self.TOOLS, "conf.d/x.toml": last, "conf.d/y.toml": first}), {"a": "b"})


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class Machines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = {name: render(*machine) for name, machine in {**PERSONAL, **WORK}.items()}

    def tools(self, machine, table="tools"):
        return {tool for text in self.files[machine].values() for tool in tomllib.loads(text).get(table, {})}

    def current(self, machine):
        """The tools the installed mise says it uses with that machine's files, in a scratch home."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, text in self.files[machine].items():
                (root / "config" / name).parent.mkdir(parents=True, exist_ok=True)
                (root / "config" / name).write_text(text)
            env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "MISE_OFFLINE": "1", "MISE_CONFIG_DIR": str(root / "config"),
                   **{"MISE_%s_DIR" % name: str(root / name) for name in ("DATA", "CACHE", "STATE", "SYSTEM")}}
            done = subprocess.run([MISE, "ls", "--current"], env=env, cwd="/", capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            return {line.split()[0] for line in done.stdout.splitlines() if line.strip()}

    def test_no_personal_machine_lists_a_loop_engine_program_and_each_keeps_its_other_tools(self):
        shared = tomllib.loads((REPO / LITERAL).read_text())["tools"]
        for machine in PERSONAL:
            with self.subTest(machine=machine):
                self.assertFalse(LOOP_ENGINE & (self.tools(machine) | self.tools(machine, "tool_alias")))
                self.assertLessEqual({"node", "python", "gh", "jq", "chezmoi"} if machine == "pod" else set(shared) - LOOP_ENGINE, self.tools(machine))
                self.assertEqual(switched_off_with(self.files[machine]), {})
                if MISE:
                    current = self.current(machine)
                    self.assertFalse(LOOP_ENGINE & current)
                    self.assertIn("chezmoi", current)

    def test_the_work_computer_keeps_the_shared_file_byte_for_byte_with_all_four_programs(self):
        files = self.files["work darwin"]
        self.assertEqual(files["config.toml"], (REPO / LITERAL).read_text())
        self.assertLessEqual(LOOP_ENGINE, self.tools("work darwin"))
        self.assertFalse([name for name, text in files.items() if "disable_tools" in tomllib.loads(text).get("settings", {})])
        self.assertFalse({"conf.d/00-personal.toml", "conf.d/agent-kit.toml"} & set(files))

    def test_a_work_computer_with_the_kit_on_keeps_lean_change_switched_off_and_a_personal_one_loses_that_file(self):
        with_kit = render("axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}, "agentKit": {"enabled": True}})
        self.assertEqual({**self.files["work darwin"], "conf.d/agent-kit.toml": with_kit["conf.d/agent-kit.toml"]}, with_kit)
        self.assertEqual(tomllib.loads(with_kit["conf.d/agent-kit.toml"]), {"settings": {"disable_tools": ["lean-change"]}})
        personal = source_tree.ScratchChezmoi("personal")
        old = personal.home / ".config/mise/conf.d/agent-kit.toml"
        old.parent.mkdir(parents=True)
        old.write_text(with_kit["conf.d/agent-kit.toml"])
        done = personal.run("apply", "--force", old, text=True)
        self.assertEqual((done.returncode, old.exists()), (0, False), done.stderr)


if __name__ == "__main__":
    unittest.main()
