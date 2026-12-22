"""The stop and repair commands of the README are for the owner's own terminal. Read word for word from the README, so a changed command has to be refused again before it can land."""
import re
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apps  # noqa: E402

README = apps.ROOT / "dot_local/share/agent-harness/README.md.tmpl"


def commands():
    """{what it does: the command} from the section "When a check runs out of time"."""
    section = README.read_text().split("\n### When a check runs out of time\n")[1].split("\n### ")[0]
    repair, stop, put_back = (block.strip() for block in re.findall(r"```sh\n(.*?)```", section, re.S))
    more = re.search(r"On a personal computer add `( [^`]+)`", section).group(1)
    return {"repair": repair, "repair on a personal computer": repair + more, "stop": stop, "put back": put_back}


@unittest.skipUnless(all(map(shutil.which, ("chezmoi", "jq", "node"))), "chezmoi, jq and node needed")
class RepairCommands(unittest.TestCase):
    def test_the_section_holds_the_commands_it_describes(self):
        found = commands()
        self.assertIn(" revert ", found["repair"])
        self.assertTrue(found["stop"].startswith("mv "), found["stop"])
        self.assertTrue(found["put back"].startswith("chezmoi apply --force "), found["put back"])

    def test_every_app_refuses_an_agent_each_command_as_it_is_written(self):
        machine = apps.Machine(self)
        for app in apps.APPS:
            self.assertIsNone(machine.refused(app, "shell", "echo hello"), app)
            for name, command in commands().items():
                with self.subTest(app=app, command=name):
                    said = machine.refused(app, "shell", command)  # asks the guards; never runs it
                    self.assertIsNotNone(said, "an agent can run it")
                    self.assertNotIn("did not finish", said)  # refused for what it is, not by a time-out


if __name__ == "__main__":
    unittest.main()
