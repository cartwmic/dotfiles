"""What dotfiles-undo decides for one path, from plain values: the owner's files stay, the setup's come back, and what cannot come back is named."""
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_dotfiles-undo"
loader = importlib.machinery.SourceFileLoader("dotfiles_undo", str(SCRIPT))
rules = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(rules)

SOURCES = ("/h/setup/skills/",)
SKILL = ".claude/skills/x"
ABSENT, OLD, NEW, FOLDER, LINK = ["absent"], ["file", 0o600, "old"], ["file", 0o600, "new"], ["folder", 0o700], ["link", "a"]
OURS, MINE, BEHIND, ODD = ["link", "/h/setup/skills/x"], ["link", "/h/mine"], ["behind", "/h/l"], ["unreadable"]


class Decide(unittest.TestCase):
    def test_every_pair_of_what_the_copy_has_and_what_is_there(self):
        for path, want, now, does in (
                # a file that chezmoi manages
                ("f", OLD, OLD, "same"), ("f", OLD, NEW, "put"), ("f", OLD, ["file", 0o644, "old"], "put"), ("f", OLD, ABSENT, "put"), ("f", ABSENT, NEW, "move"),
                ("f", OLD, LINK, "stuck"), ("f", OLD, FOLDER, "stuck"), ("f", OLD, ODD, "stuck"), ("f", OLD, BEHIND, "stuck"),
                # the owner put something else where it was, and the copy had nothing: not the setup's
                ("f", ABSENT, LINK, "left"), ("f", ABSENT, FOLDER, "left"), ("f", ABSENT, ODD, "left"), ("f", ABSENT, BEHIND, "left"),
                # a link that chezmoi manages
                ("l", ["link", "b"], LINK, "put"), ("l", ABSENT, LINK, "move"), ("l", ABSENT, NEW, "left"), ("l", LINK, NEW, "stuck"),
                # the setup itself made a link of a file, or a file of a link: what is there is its own
                ("l", OLD, LINK, "put"), ("f", LINK, NEW, "put"), ("l", FOLDER, LINK, "stuck"),
                # a folder is made and gets its mode back, and is never removed
                ("d", FOLDER, ABSENT, "put"), ("d", FOLDER, ["folder", 0o755], "put"), ("d", ABSENT, FOLDER, "left"),
                # what only a setup script writes
                ("s", OLD, NEW, "put"), ("s", OLD, ABSENT, "put"), ("s", ABSENT, NEW, "left"), ("s", ABSENT, LINK, "left"),
                (".claude.json", ["key", "a"], ["key", "b"], "put"), (".claude.json", ["key", "a"], ABSENT, "put"), (".claude.json", ABSENT, ["key", "b"], "put"), (".claude.json", ["key", "a"], ODD, "stuck"),
                # a link in a skill folder is the setup's when it leads into the setup's own skills
                (SKILL, ABSENT, OURS, "move"), (SKILL, ABSENT, MINE, "left"), (SKILL, OURS, MINE, "put"), (SKILL, OURS, ABSENT, "put"), (SKILL, OURS, NEW, "stuck"),
                # the copy does not say what was there
                ("f", ["unknown"], NEW, "left"), ("f", ODD, NEW, "left"), ("f", BEHIND, NEW, "left"), ("f", BEHIND, BEHIND, "left"),
                # the owner's: a create_ file that is there, and always the keys that open this machine
                ("mine", OLD, NEW, "left"), ("mine", ABSENT, NEW, "left"), ("mine", OLD, ABSENT, "put"),
                (".ssh/authorized_keys", OLD, NEW, "left"), (".ssh/authorized_keys", OLD, ABSENT, "left"), (".ssh/authorized_keys", ABSENT, NEW, "left"), (".ssh/authorized_keys", OLD, OLD, "same")):
            with self.subTest(path=path, want=want, now=now):
                what, why = rules.decide(path, want, now, {"mine"}, {"f", "l", "d", "mine", ".ssh/authorized_keys"}, {"l"}, SOURCES)
                self.assertEqual(does, what)
                self.assertEqual(what in ("left", "stuck"), bool(why), "what is not put back is named with its reason, and nothing else is")


if __name__ == "__main__":
    unittest.main()
