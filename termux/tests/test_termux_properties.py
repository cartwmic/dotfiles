"""Phone extra-key toolbar config and work-profile isolation for Herdr removal.

Proves both approved examples:
1. The phone toolbar config (`dot_termux/termux.properties`) has no Herdr command-palette or close-pane
   swipe-up macros, and keeps its tap keys and Ctrl+O, Ctrl+P, and Shift+Tab swipe-ups.
2. None of the files modified to remove Herdr leftovers deploy to the work computer profile.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402
from work_data import PROFILES, data_for  # noqa: E402

PROPERTIES = REPO / "dot_termux/termux.properties"
README = REPO / "termux/README.md"


def parse_extra_keys(text):
    """Parse Termux's JSON-like extra-keys value into Python lists/dicts."""
    match = re.search(r"^extra-keys\s*=\s*(.+)$", text, re.M)
    if not match:
        raise AssertionError("extra-keys line missing from dot_termux/termux.properties")
    raw = match.group(1).strip()
    # Termux properties allow single-quoted strings and unquoted object keys; normalize to strict JSON.
    normalized = re.sub(r"([{,]\s*)([A-Za-z_]\w*)(\s*:)", r'\1"\2"\3', raw).replace("'", '"')
    return json.loads(normalized)


class TermuxToolbarTest(unittest.TestCase):
    def test_phone_toolbar_drops_herdr_macros_and_keeps_tap_keys_and_other_swipe_ups(self):
        """Example 1: no Herdr command-palette or close-pane swipe-up macros; tap keys and Ctrl+O/Ctrl+P/Shift+Tab stay."""
        text = PROPERTIES.read_text(encoding="utf-8")
        self.assertNotIn("herdr", text.lower())
        self.assertNotIn("CTRL b SPACE", text)
        self.assertNotIn("CTRL b x", text)
        self.assertNotIn("palette", text)
        self.assertNotIn("close pane", text)

        rows = parse_extra_keys(text)
        self.assertEqual(len(rows), 2)
        row1, row2 = rows
        self.assertEqual(row1[0], "ESC")
        self.assertEqual(row1[1], "CTRL")
        self.assertEqual(row1[2]["key"], "ALT")
        self.assertEqual(row1[2]["popup"]["macro"], "CTRL o")
        self.assertEqual(row1[3:], ["UP", "KEYBOARD", "ENTER"])

        self.assertEqual(row2[0]["key"], "SHIFT")
        self.assertEqual(row2[0]["popup"]["macro"], "CTRL p")
        self.assertEqual(row2[1]["key"], "TAB")
        self.assertEqual(row2[1]["popup"]["macro"], "SHIFT TAB")
        self.assertEqual(row2[2:5], ["LEFT", "DOWN", "RIGHT"])
        self.assertEqual(row2[5]["macro"], "CTRL ]")
        self.assertNotIn("popup", row2[5])

        readme_text = README.read_text(encoding="utf-8")
        self.assertNotIn("herdr", readme_text.lower())
        self.assertNotIn("CTRL b SPACE", readme_text)
        self.assertNotIn("CTRL b x", readme_text)

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is required")
    def test_work_profile_receives_none_of_the_herdr_cleanup_targets(self):
        """Example 2: the phone toolbar and non-work test files touched by Herdr cleanup never deploy to the work computer."""
        work_profile = PROFILES[1]
        with tempfile.TemporaryDirectory(prefix="herdr-work-check-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            config = Path(tmp) / "chezmoi.yaml"
            config.write_text(json.dumps({"data": {"profile": work_profile, **data_for(work_profile)}}) + "\n", encoding="utf-8")
            r = subprocess.run(
                [
                    "chezmoi",
                    "--source", str(source_tree.source()),
                    "--config", str(config),
                    "--config-format", "yaml",
                    "--destination", str(home),
                    "--persistent-state", str(Path(tmp) / "state.boltdb"),
                    "--override-data", json.dumps({"chezmoi": {"os": "darwin"}}),
                    "--no-tty",
                    "managed",
                    "--path-style", "relative",
                ],
                capture_output=True,
                text=True,
                env=source_tree.chezmoi_env(home),
                timeout=120,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            managed = set(r.stdout.splitlines())
            for path in (
                ".termux/termux.properties",
                ".local/share/passage-review/test_passage_review.py",
                ".local/share/session-recap/test_session_recap.py",
            ):
                self.assertNotIn(path, managed, f"work profile unexpectedly manages {path}")


if __name__ == "__main__":
    unittest.main()
