"""The rules of dotfiles-undo by themselves: which version is good, what is put back and what is left alone. No chezmoi, no home folder, no files."""
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_dotfiles-undo"
loader = importlib.machinery.SourceFileLoader("dotfiles_undo", str(SCRIPT))
loader.set_data = lambda *args, **options: None   # leave no compiled file beside the source
undo = importlib.util.module_from_spec(importlib.util.spec_from_loader("dotfiles_undo", loader))
loader.exec_module(undo)

NO, OLD, NEW, MINE, FOLDER = undo.ABSENT, ["file", 0o600, "old"], ["file", 0o600, "new"], ["file", 0o600, "mine"], ["dir", 0o755]
SOURCES = ("/home/x/.local/share/agent-harness/canonical/skills/",)
SETUP_LINK, OWN_LINK = ["link", SOURCES[0] + "a"], ["link", "/somewhere/mine"]
GIT, SKILL, INSIDE = ".gitconfig", ".claude/skills/a", ".local/share/gh-wrapper/x"


class Decide(unittest.TestCase):
    def test_a_path_that_differs_is_put_back_and_the_same_one_is_not(self):
        wanted, now = {"a": OLD, "b": OLD, "c": NO, "d": OLD}, {"a": NEW, "b": OLD, "c": NEW, "d": NO}
        self.assertEqual((["a", "c", "d"], {}), undo.decide(wanted, now, set(), {}))

    def test_an_authorized_keys_that_is_there_is_left_and_a_missing_one_is_put_back(self):
        for now, todo in ((NEW, []), (NO, [undo.KEYS_FILE])):
            put, left = undo.decide({undo.KEYS_FILE: OLD}, {undo.KEYS_FILE: now}, set(), {})
            self.assertEqual((todo, not todo), (put, undo.KEYS_FILE in left))

    def test_a_create_file_that_is_there_is_left_and_a_missing_one_is_put_back(self):
        self.assertEqual((["b"], ["a"]), (lambda put, left: (put, list(left)))(*undo.decide({"a": OLD, "b": OLD}, {"a": MINE, "b": NO}, {"a", "b"}, {})))

    def test_what_is_not_ours_is_left_with_its_reason(self):
        self.assertEqual((["b"], {"a": "why"}), undo.decide({"a": NO, "b": NO}, {"a": MINE, "b": NEW}, set(), {"a": "why"}))
        self.assertEqual(([], {}), undo.decide({"a": OLD}, {"a": OLD}, set(), {"a": "why"}))


class ChangedSince(unittest.TestCase):
    def test_only_content_that_is_there_and_is_not_what_the_install_left_is_named(self):
        now = {"same": NEW, "edited": MINE, "made": MINE, "gone": NO, "folder": FOLDER, "link": OWN_LINK, "key": ["key", "mine"]}
        installed = {"same": NEW, "edited": NEW, "gone": NEW, "folder": ["dir", 0o700], "link": SETUP_LINK, "key": ["key", "new"]}
        self.assertEqual(["edited", "made", "link", "key"], undo.changed_since(list(now), now, installed))


class NotOurs(unittest.TestCase):
    def since(self, path, now, finished, whole=True):
        return undo.made_since({path}, {path: now}, {path: finished}, whole, SOURCES)

    def why(self, path, now, wanted, since=(), already=()):
        return undo.not_ours({path: wanted}, {path: now}, {path}, set(since), set(already), SOURCES)

    def test_a_file_is_made_since_when_it_was_not_there_as_the_install_finished(self):
        for now, finished, want in ((MINE, NO, {GIT}), (MINE, NEW, set()), (NO, NO, set()), (NO, NEW, set())):
            self.assertEqual(want, self.since(GIT, now, finished))

    def test_after_an_install_that_did_not_finish_the_setups_own_folders_and_links_are_its_own(self):
        for path, now, whole, want in ((INSIDE, NEW, True, {INSIDE}), (INSIDE, NEW, False, set()), (".local/share/gh-wrapper", FOLDER, False, set()),
                                       (SKILL, SETUP_LINK, True, {SKILL}), (SKILL, SETUP_LINK, False, set()), (SKILL, OWN_LINK, False, {SKILL}), (GIT, NEW, False, {GIT})):
            self.assertEqual(want, self.since(path, now, NO, whole), (path, whole))

    def test_a_file_made_since_is_left_whatever_the_old_version_had(self):
        for wanted in (NO, OLD):
            self.assertIn(GIT, self.why(GIT, MINE, wanted, since={GIT}))
        self.assertEqual({}, self.why(GIT, NEW, OLD))
        self.assertEqual({}, self.why(GIT, NO, OLD, since={GIT}))   # not there: put back

    def test_a_file_an_earlier_install_found_is_never_removed_but_follows_the_setups_changes(self):
        self.assertIn(GIT, self.why(GIT, MINE, NO, already={GIT}))
        self.assertEqual({}, self.why(GIT, MINE, OLD, already={GIT}))

    def test_a_skill_link_that_points_elsewhere_is_the_owners(self):
        for now, left in ((OWN_LINK, True), (FOLDER, True), (SETUP_LINK, False), (NO, False)):
            self.assertEqual(left, SKILL in self.why(SKILL, now, OLD), now)

    def test_which_paths_only_scripts_write(self):
        for path, want in ((GIT, True), (INSIDE, True), (".local/share/gh-wrapper", True), (SKILL, True), (".claude/skills/a/b", False), (".claude/skills", False),
                           (".local/share/gh-wrapper-mine", False), (".zshrc", False), (".config/kgate/clusters/a.toml", True)):
            self.assertEqual(want, undo.written_by_script(path, (".config/kgate/clusters/a.toml",)), path)


class LastGood(unittest.TestCase):
    def test_the_newest_that_finished(self):
        for finished, want in (({"a", "b", "c"}, "c"), ({"a", "b"}, "b"), ({"a"}, "a"), (set(), None)):
            self.assertEqual(want, undo.last_good(["a", "b", "c"], finished.__contains__))
        self.assertIsNone(undo.last_good([], {}.get))


class FromChezmoi(unittest.TestCase):
    def test_what_is_there_is_chezmois_when_it_is_what_chezmoi_says_it_wrote(self):
        link = {"type": "symlink", "contentsSHA256": "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"}   # of "x"
        file, folder = {"type": "file", "mode": 0o600, "contentsSHA256": "new"}, {"type": "dir", "mode": (1 << 31) + 0o755}
        for want, entry, at in ((True, NEW, file), (False, MINE, file), (False, ["file", 0o644, "new"], file), (False, NO, file), (True, FOLDER, folder), (False, FOLDER, file),
                                (True, ["link", "x"], link), (False, ["link", "y"], link), (False, ["link", "x"], file), (True, NO, {"type": "remove"}), (False, MINE, {"type": "remove"})):
            with self.subTest(entry=entry, at=at):
                self.assertIs(want, undo.from_chezmoi(entry, at))


if __name__ == "__main__":
    unittest.main()
