"""The private words of a machine, from its chezmoi data to a refusal (run_onchange_after_48_public_text_terms.sh.tmpl). A real chezmoi applies the real script into a throwaway home.

Every word here is made up.
    python3 tests/public-text-check/test_private_words.py
"""
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import public_text_table  # noqa: E402
import source_tree  # noqa: E402  (chezmoi_env: nothing of this machine)
SCRIPT = "run_onchange_after_48_public_text_terms.sh.tmpl"
WORDS = ["Pat Example", "host name\tzebra-host", "it's $HOME `id` \"x\" \\n"]


class PrivateWords(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="private-words-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home, self.source, self.config = self.root / "home", self.root / "source", self.root / "config/chezmoi.json"
        for folder in (self.home, self.source, self.config.parent):
            folder.mkdir()
        shutil.copy(ROOT / SCRIPT, self.source / SCRIPT)
        self.terms = self.home / ".config/public-text-check/terms"

    def chezmoi(self, *args, profile="personal", **data):
        self.config.write_text(json.dumps({"data": {"profile": profile, **data}}))
        return subprocess.run(["chezmoi", "--source", str(self.source), "--config", str(self.config), "--destination", str(self.home), "--no-tty", *args],
                              capture_output=True, text=True, env=source_tree.chezmoi_env(self.home), timeout=60)

    def apply(self, *args, **data):
        done = self.chezmoi("apply", *args, **data)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def by_hand(self):
        self.terms.parent.mkdir(parents=True, exist_ok=True)
        self.terms.write_text("made by hand\n")

    def test_the_words_reach_the_file_with_mode_600_and_a_text_with_one_is_refused(self):
        self.by_hand()
        self.terms.chmod(0o644)
        self.apply(publicTextTerms=WORDS)
        self.assertEqual(self.terms.read_text(), "".join(word + "\n" for word in WORDS))
        self.assertEqual(stat.S_IMODE(self.terms.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.terms.parent.iterdir()], ["terms"])
        gh = self.root / "bin/gh"
        gh.parent.mkdir()
        gh.write_text("#!/bin/sh\necho false\n")  # every repository is public
        gh.chmod(0o755)
        table = self.root / "classes.json"
        table.write_text(public_text_table.render())
        env = source_tree.chezmoi_env(self.home, PUBLIC_TEXT_CLASSES_FILE=str(table))
        env.pop("PUBLIC_TEXT_TERMS_FILE", None)
        env["PATH"] = "%s:%s" % (gh.parent, env["PATH"])
        for text, want in (("It ran on zebra-host.", (1, "title:1: host name")), ("It ran on a cluster machine.", (0, ""))):
            done = subprocess.run([sys.executable, str(ROOT / "dot_local/bin/executable_public-text-check"), "--repo", "o/r", "--title", text], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(done.returncode, want[0], done.stderr)
            self.assertIn(want[1], done.stderr)

    def test_a_changed_list_replaces_the_file(self):
        for words in (["first"], ["second", "third"]):
            self.apply(publicTextTerms=words)
            self.assertEqual(self.terms.read_text().split("\n"), words + [""])

    def test_without_words_or_on_another_profile_the_file_is_not_touched(self):
        for name, data in (("no key", {}), ("an empty list", {"publicTextTerms": []}), ("work", {"publicTextTerms": WORDS, "profile": "axon-work-computer"}),
                           ("phone", {"publicTextTerms": WORDS, "profile": "termux"})):
            with self.subTest(name):
                shutil.rmtree(self.home / ".config", ignore_errors=True)
                self.apply(**data)
                self.assertFalse(self.terms.exists())
                self.by_hand()
                self.apply(**data)
                self.assertEqual(self.terms.read_text(), "made by hand\n")

    def test_no_output_shows_a_word(self):
        for args in (("diff",), ("apply", "--dry-run", "--verbose"), ("apply", "--verbose"), ("status",)):
            done = self.chezmoi(*args, publicTextTerms=WORDS)
            self.assertEqual(done.returncode, 0, done.stderr)
            for word in ("Pat", "Example", "zebra"):
                self.assertNotIn(word, done.stdout + done.stderr, args)

    def test_anything_but_a_list_of_strings_fails_and_names_the_key_only(self):
        for value in ("zebra-host", {"zebra-host": 1}, ["zebra-host", 7], ["zebra-host", None], [["zebra-host"]], None, 7):
            with self.subTest(value=value):
                done = self.chezmoi("apply", publicTextTerms=value)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("publicTextTerms must", done.stderr)
                self.assertNotIn("zebra", done.stdout + done.stderr)
                self.assertFalse(self.terms.exists())


if __name__ == "__main__":
    unittest.main()
