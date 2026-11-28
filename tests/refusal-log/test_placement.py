"""agent-refuse is installed wherever a shim that refuses through it is: on both desktop profiles (real chezmoi `managed` on the source tree).

    python3 -m unittest discover -s tests/refusal-log -p test_placement.py -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "profiles"))
from test_coverage import PROFILES, managed  # noqa: E402

SHIMS = (".local/bin/pr-body-check", ".local/bin/pr-record", ".local/bin/claims", ".local/bin/intent-review-check")


class Placement(unittest.TestCase):
    def test_managed_on_both_desktop_profiles(self):
        for profile in PROFILES:
            files = managed(profile)
            self.assertIn(".local/bin/agent-refuse", files, profile)
            for shim in SHIMS:
                self.assertIn(shim, files, "%s: %s" % (profile, shim))


if __name__ == "__main__":
    unittest.main()
