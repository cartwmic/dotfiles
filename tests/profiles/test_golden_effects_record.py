"""The test record of the two work-profile scripts lists only the files that a run itself added, changed or removed.

tests/support/golden_effects.py records each run, tests/golden-effects holds the records, and scripts/golden-effects.py compares the two on
macOS. This test runs on every pull request (tests/profiles is in the guard job). It runs a small stand-in script through the real recorder
and the real compare script, so it needs neither macOS nor chezmoi.

Run directly: python3 tests/profiles/test_golden_effects_record.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "tests/support") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests/support"))
import golden_effects  # noqa: E402  (install() is not called: the test calls the recorder itself)

COMPARE = ROOT / "scripts/golden-effects.py"
BIG = "a line of a source file\n" * 30  # over 256 characters: the record never holds this text itself
SCRIPT = """cd "$HOME"
printf 'after\\n' > changed.txt
printf 'new\\n' > added.txt
rm removed.txt
chmod 755 mode.sh
ln -sf added.txt link
cp source/big.txt applied.txt
{ cat source/big.txt; echo more; } > rendered.txt
mkdir empty
cat source/small.txt > source/same.txt
"""


class RecordOfOneRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="golden-record.")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.addCleanup(setattr, golden_effects, "DIR", golden_effects.DIR)

    def record(self, name, big=BIG, unused="unused\n"):
        """Run the script once on a fresh scratch home, as the work-mac tests do, and return the folder with its record."""
        base, capture = self.tmp / name / "base", self.tmp / name / "capture"
        home = base / "home"
        (home / "source").mkdir(parents=True)
        capture.mkdir()
        for rel, text in {"source/big.txt": big, "source/small.txt": "small\n", "source/same.txt": "small\n", "source/unused.txt": unused, "changed.txt": "before\n",
                          "removed.txt": "old\n", "mode.sh": "true\n"}.items():
            (home / rel).write_text(text)
            (home / rel).chmod(0o644)
        (home / "link").symlink_to("changed.txt")
        script = base / "work-mac-instances.sh"
        script.write_text(SCRIPT)
        golden_effects.DIR = str(capture)
        done = golden_effects._run(["sh", str(script)], capture_output=True, text=True, env=dict(os.environ, HOME=str(home)))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return capture

    def compare(self, command, capture, golden):
        return subprocess.run([sys.executable, str(COMPARE), command, str(capture), str(golden)], capture_output=True, text=True)

    def line(self, folder):
        (file,) = folder.glob("*.jsonl")
        (line,) = file.read_text().splitlines()
        return json.loads(line)

    def rows(self, folder):
        return {path: (mode, body) for path, mode, body in self.line(folder)["files"]}

    def test_it_lists_what_the_run_added_changed_and_removed_and_nothing_else(self):
        umask = os.umask(0)
        os.umask(umask)
        new = oct(0o666 & ~umask)
        rows = self.rows(self.record("one"))
        checksum = rows.pop("home/rendered.txt")
        self.assertRegex(checksum[1], "^<sha256 [0-9a-f]{64}>$")
        self.assertEqual(rows, {
            "home/added.txt": (new, "new\n"),
            "home/applied.txt": (new, "<copy of home/source/big.txt>"),
            "home/changed.txt": ("0o644", "after\n"),
            "home/empty/": ("dir", ""),
            "home/link": ("link", "added.txt"),
            "home/mode.sh": ("0o755", "true\n"),
            "home/removed.txt": ("removed", ""),
        })

    def test_an_edit_to_a_copied_file_changes_only_the_result_made_from_it(self):
        one, two = self.rows(self.record("one")), self.rows(self.record("two", big=BIG + "an edit\n"))
        self.assertEqual({path for path in one if one[path] != two[path]}, {"home/rendered.txt"})
        self.assertEqual(set(one), set(two))

    def test_edits_to_files_that_change_no_result_leave_the_whole_record_the_same(self):
        one, two = self.line(self.record("one")), self.line(self.record("two", unused="another text\n" * 40))
        self.assertEqual((one.pop("n"), two.pop("n")), (0, 1))  # the count of runs in this test, the one field that may differ
        self.assertEqual(one, two)

    def test_the_compare_names_the_file_in_a_late_run_too(self):
        """The compare prints the details of the first eight runs that differ. A wrongly listed file is named in every run."""
        capture, golden = self.tmp / "capture", self.tmp / "golden"
        capture.mkdir()
        golden.mkdir()
        runs = [{"test": "t", "n": n, "rc": 0, "files": []} for n in range(10)]
        saved = [dict(run, rc=1) for run in runs[:9]] + [dict(runs[9], files=[["home/late.txt", "0o644", ""]])]
        for folder, records in ((capture, runs), (golden, saved)):
            (folder / "work-mac.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))
        result = self.compare("check", capture, golden)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("The record lists a file this run did not change: home/late.txt. Record it again with `scripts/golden-effects.py`.",
                      result.stdout.splitlines())

    def test_the_compare_fails_and_names_a_listed_file_that_the_run_did_not_change(self):
        capture, golden = self.record("one"), self.tmp / "golden"
        self.assertEqual(self.compare("merge", capture, golden).returncode, 0)
        self.assertEqual(self.compare("check", capture, golden).returncode, 0)
        file = golden / "work-mac.jsonl"
        good = json.loads(file.read_text())
        for listed, message in (
                (good["files"] + [["home/source/small.txt", "0o644", "small\n"]],
                 "The record lists a file this run did not change: home/source/small.txt. Record it again with `scripts/golden-effects.py`."),
                ([row for row in good["files"] if row[0] != "home/removed.txt"],
                 "This run changed a file the record does not list: home/removed.txt.")):
            file.write_text(json.dumps(dict(good, files=sorted(listed)), sort_keys=True) + "\n")
            result = self.compare("check", capture, golden)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(message, result.stdout.splitlines())


class ChangedFiles(unittest.TestCase):
    """The rule on its own: two states in, the changed files out."""
    OLD = {"kept": ("0o644", b"kept"), "edited": ("0o644", b"1"), "mode": ("0o644", b"same"), "gone": ("0o644", b"x"), "filled/": ("dir", b""),
           "big": ("0o644", BIG.encode())}

    def changes(self, before, after):
        return golden_effects._changes(before, after, set(), {})

    def test_each_kind_of_change_is_one_row_and_the_rows_are_in_order(self):
        new = {"kept": ("0o644", b"kept"), "edited": ("0o644", b"2"), "mode": ("0o755", b"same"), "filled/file": ("0o644", b"in"),
               "big": ("0o644", BIG.encode()), "copy": ("0o600", BIG.encode()), "added": ("0o644", b"a")}
        self.assertEqual(self.changes(self.OLD, new), [
            ["added", "0o644", "a"], ["copy", "0o600", "<copy of big>"], ["edited", "0o644", "2"], ["filled/file", "0o644", "in"],
            ["gone", "removed", ""], ["mode", "0o755", "same"]])

    def test_a_file_that_the_run_left_alone_is_in_no_row_whatever_it_holds(self):
        for kept in (b"kept", b"another branch edited this", BIG.encode() * 2):
            old = dict(self.OLD, kept=("0o644", kept))
            self.assertEqual(self.changes(old, old), [])
            self.assertEqual(self.changes(old, dict(old, edited=("0o644", b"2"))), [["edited", "0o644", "2"]])


class SavedRecords(unittest.TestCase):
    def test_golden_file_order_matches_the_capture(self):
        files = sorted((ROOT / "tests/golden-effects").glob("*.jsonl"))
        self.assertEqual([file.stem for file in files], ["work-mac", "work-mode"])
        for file in files:
            for line in file.read_text(encoding="utf-8").splitlines():
                record = json.loads(line)
                paths = [row[0] for row in record["files"] or []]
                self.assertEqual(paths, sorted(paths), (record["test"], record["n"]))


if __name__ == "__main__":
    unittest.main()
