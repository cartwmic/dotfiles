"""The bar table's first-match lookup, over the rendered profiles.

Renders the Pi harness template for the personal and work profiles the way test_instructions_profile.py does (real chezmoi, scratch
config, placeholder work data), parses the rendered bar table, and runs a first-match lookup over remote URLs: scheme and .git removed,
glob rows, first match wins. Proves github.com/cartwmic/dotfiles resolves to shared on both profiles and that the personal wildcard
still catches every other cartwmic repo.

    python3 -m unittest discover -s tests/instructions-profile -v
"""

import importlib.util
import re
import shutil
import sys
import unittest
from fnmatch import fnmatch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_instructions_profile import TEMPLATES, render  # noqa: E402


def parse_row(line):
    """One bar-table row: (patterns, bar), or None for any other line (header, separator, prose)."""
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    if len(cells) != 2 or cells[1] not in ("personal", "shared"):
        return None
    patterns = re.findall(r"`([^`]+)`", cells[0])
    return (patterns, cells[1]) if patterns else None


def bar_rows(text):
    return [row for line in text.splitlines() if (row := parse_row(line))]


def _normalize_remote():
    """The one remote normaliser, from scripts/render-bar-table.py (the Python twin of normalizeRemote in seats/load-bars.ts)."""
    spec = importlib.util.spec_from_file_location("render_bar_table", Path(__file__).resolve().parents[2] / "scripts" / "render-bar-table.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.normalize_remote


def lookup(rows, remote):
    """First match wins: the remote is normalised (scheme, user@, :port, SCP form, trailing .git and /, host lowercased), then glob rows in order."""
    remote = _normalize_remote()(remote)
    for patterns, bar in rows:
        for pattern in patterns:
            if fnmatch(remote, pattern):
                return bar
    return None


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class BarLookup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tables = {profile: bar_rows(render(TEMPLATES["pi"], profile)) for profile in ("personal", "axon-work-computer")}

    def test_a_table_was_parsed_from_each_render(self):
        for profile, rows in self.tables.items():
            self.assertTrue(rows, "no bar rows parsed from the %s render" % profile)
            self.assertIn("github.com/cartwmic/dotfiles", [p for patterns, _ in rows for p in patterns])

    def test_dotfiles_is_shared_before_the_personal_wildcard(self):
        rows = self.tables["personal"]
        self.assertEqual(lookup(rows, "github.com/cartwmic/dotfiles"), "shared")
        self.assertEqual(lookup(rows, "https://github.com/cartwmic/dotfiles.git"), "shared")
        self.assertEqual(lookup(rows, "github.com/cartwmic/other"), "personal")

    def test_work_profile_dotfiles_is_shared_and_the_template_row_still_matches_first(self):
        rows = self.tables["axon-work-computer"]
        self.assertEqual(lookup(rows, "github.com/cartwmic/dotfiles"), "shared")
        self.assertEqual(lookup(rows, "git.example.test/acme/app"), "shared")

    def test_pi_response_visibility_is_shared_on_both_profiles(self):
        for profile, rows in self.tables.items():
            self.assertEqual(lookup(rows, "github.com/cartwmic/pi-response-visibility"), "shared", profile)
            self.assertEqual(lookup(rows, "https://github.com/cartwmic/pi-response-visibility.git"), "shared", profile)

    def test_an_unmatched_remote_has_no_bar(self):
        self.assertIsNone(lookup(self.tables["personal"], "gitlab.com/some/one"))
        self.assertIsNone(lookup(self.tables["axon-work-computer"], "github.com/cartwmic/other"))


if __name__ == "__main__":
    unittest.main()

