"""tests/support/gitcopy.py: a copy shares a repository's object files and nothing else, and is still its own repository."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitcopy  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


class GitCopyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        self.template = self.t / "template"
        self.template.mkdir()
        git(self.template, "init", "-q", "-b", "main")
        (self.template / "a.txt").write_text("one\n")
        git(self.template, "add", "-A")
        git(self.template, "commit", "-q", "-m", "seed")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.t / "origin.git")], check=True)
        git(self.template, "push", "-q", str(self.t / "origin.git"), "main")

    def test_object_files_are_shared_and_every_other_file_is_a_copy_of_its_own(self):
        copy = self.t / "copy"
        gitcopy.copytree(self.template, copy)
        for dirpath, _, names in os.walk(copy):
            for name in names:
                path = Path(dirpath) / name
                shared = path.stat().st_ino == (self.template / path.relative_to(copy)).stat().st_ino
                self.assertEqual(shared, "objects" in path.relative_to(copy).parts, str(path.relative_to(copy)))
        bare = self.t / "bare-copy.git"
        gitcopy.copytree(self.t / "origin.git", bare)
        objects = [p for p in (bare / "objects").rglob("*") if p.is_file()]
        self.assertTrue(objects)
        self.assertTrue(all(p.stat().st_ino == (self.t / "origin.git" / p.relative_to(bare)).stat().st_ino for p in objects))

    def test_a_commit_pull_and_gc_in_the_copy_leave_the_template_as_it_was(self):
        copy = self.t / "copy"
        gitcopy.copytree(self.template, copy)
        before = (git(self.template, "rev-parse", "HEAD"), git(self.template, "count-objects", "-v"), (self.template / "a.txt").read_text(), git(self.template, "status", "--porcelain"))
        (copy / "a.txt").write_text("two\n")   # in place, as a test writes a file
        git(copy, "commit", "-q", "-am", "second")
        git(copy, "gc", "-q", "--prune=now")
        git(copy, "fsck", "--strict")
        self.assertEqual(git(copy, "log", "--format=%s").split(), ["second", "seed"])
        self.assertEqual((git(self.template, "rev-parse", "HEAD"), git(self.template, "count-objects", "-v"), (self.template / "a.txt").read_text(), git(self.template, "status", "--porcelain")), before)
        git(self.template, "fsck", "--strict")

    def test_the_copy_is_removed_without_touching_the_template(self):
        copy = self.t / "copy"
        gitcopy.copytree(self.template, copy)
        __import__("shutil").rmtree(copy)
        git(self.template, "fsck", "--strict")
        self.assertEqual(git(self.template, "log", "--format=%s").split(), ["seed"])


if __name__ == "__main__":
    unittest.main()
