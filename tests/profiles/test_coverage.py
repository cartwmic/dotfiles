"""Every path that lands on one desktop profile only has a row in docs/profiles.md, and every row is still one-profile.

Runs `chezmoi managed` against the real source for personal and axon-work-computer with a minimal config
(no read-source-state hook, no secrets) and a throwaway HOME, on the network-free copy of the source from source_tree.py. Gates that also need darwin only show up on macOS;
rows marked "(macOS)" or "(Linux)" are skipped on the other OS, rows marked "(Mac mini)" or "(omarchy)" (gated on the hostname) are always skipped, and rows marked "(Windows)" are always skipped here:
chezmoi never deploys them (they are source files for a Windows install script), so no managed set can show them.
tests/profiles/test_windows_rows.py checks those rows.
"""
import functools
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs/profiles.md"
PROFILES = ("personal", "axon-work-computer")
NEEDED = "reason needed (owner)"
DARWIN = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")


def managed(profile):
    return set(_managed(profile))   # a copy: a caller that edits its set changes only its own


@functools.cache
def _managed(profile):
    """What `chezmoi managed` lists for a profile on an empty home, from one call per profile in a process: four test modules ask for the same few profiles."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile)
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "managed"],
                           capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
    if r.returncode:
        raise AssertionError("chezmoi managed (%s) failed: %s" % (profile, r.stderr))
    return frozenset(r.stdout.split())


def rows():
    """(paths, profile, os_flag, reason) for each coverage table row in docs/profiles.md (the table ends at "## Local data keys")."""
    out = []
    for line in DOC.read_text().split("\n## Local data keys")[0].splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("|") or len(cells) != 3 or not cells[0].startswith("`"):
            continue
        profile = cells[1].split()[0]
        if profile not in PROFILES:
            raise AssertionError("row %r: profile must be one of %s" % (line, PROFILES))
        flags = {"(macOS)": DARWIN, "(Linux)": LINUX, "(Windows)": False, "(Mac mini)": False, "(omarchy)": False}   # a host gate depends on the hostname this runs on
        runs_here = all(here for flag, here in flags.items() if flag in cells[1])   # a gate that also needs another OS cannot be checked here
        out.append((re.findall(r"`([^`]+)`", cells[0]), profile, runs_here, cells[2]))
    return out


def covers(row_path, path):
    return path == row_path or path.startswith(row_path + "/")


class CoverageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        m = {p: managed(p) for p in PROFILES}
        cls.only = {"personal": m["personal"] - m["axon-work-computer"],
                    "axon-work-computer": m["axon-work-computer"] - m["personal"]}
        cls.rows = rows()

    def test_table_parses(self):
        self.assertTrue(self.rows, "no rows found in %s" % DOC)
        for paths, _, _, reason in self.rows:
            self.assertTrue(paths and reason, paths)

    def test_every_one_profile_path_has_a_row(self):
        missing = sorted("%s: %s" % (profile, p) for profile, paths in self.only.items() for p in paths
                         if not any(rp == profile and any(covers(x, p) for x in xs) for xs, rp, _, _ in self.rows))
        self.assertEqual(missing, [], "one-profile paths with no row in docs/profiles.md (add a row with the reason)")

    def test_every_row_is_still_one_profile(self):
        stale, skipped = [], 0
        for paths, profile, runs_here, _ in self.rows:
            if not runs_here:
                skipped += 1
                continue
            stale += ["%s: %s" % (profile, x) for x in paths if not any(covers(x, p) for p in self.only[profile])]
        if skipped:
            print("\nprofiles: skipped %d (macOS, Linux or Windows) rows that this OS cannot check" % skipped, file=sys.stderr)
        self.assertEqual(stale, [], "rows in docs/profiles.md whose path is gone or no longer one-profile")

    def test_reasons_needed_are_counted(self):
        n = sum(1 for *_, reason in self.rows if reason == NEEDED)
        print("\nprofiles: %d of %d rows say %r" % (n, len(self.rows), NEEDED), file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
