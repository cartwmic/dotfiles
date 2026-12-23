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

    def record(self, name, big=BIG):
        """Run the script once on a fresh scratch home, as the work-mac tests do, and return the folder with its record."""
        base, capture = self.tmp / name / "base", self.tmp / name / "capture"
        home = base / "home"
        (home / "source").mkdir(parents=True)
        capture.mkdir()
        for rel, text in {"source/big.txt": big, "source/small.txt": "small\n", "source/same.txt": "small\n", "changed.txt": "before\n",
                          "removed.txt": "old\n", "mode.sh": "true\n"}.items():
            (home / rel).write_text(text)
            (home / rel).chmod(0o644)
        (home / "link").symlink_to("changed.txt")
        script = base / "work-mac-instances.sh"
        script.write_text(SCRIPT)
        golden_effects.DIR = str(capture)
        golden_effects._seen.clear()
        done = golden_effects._run(["sh", str(script)], capture_output=True, text=True, env=dict(os.environ, HOME=str(home)))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return capture

    def compare(self, command, capture, golden):
        return subprocess.run([sys.executable, str(COMPARE), command, str(capture), str(golden)], capture_output=True, text=True)

    def rows(self, folder):
        (file,) = folder.glob("*.jsonl")
        (line,) = file.read_text().splitlines()
        return {path: (mode, body) for path, mode, body in json.loads(line)["files"]}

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


if __name__ == "__main__":
    unittest.main()
