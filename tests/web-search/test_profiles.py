"""Run the extension tests on the actual TypeScript each profile installs."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from proof import SOURCE, render


class SearchProfiles(unittest.TestCase):
    def test_rendered_search(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as directory:
                target = Path(directory)
                (target / "config.ts").write_bytes((SOURCE / "config.ts").read_bytes())
                for name in ("codex.ts", "codex.test.ts", "config.test.ts"):
                    (target / name).write_text(render(profile, name))
                subprocess.run(["node", "--experimental-strip-types", "--test",
                                "codex.test.ts", "config.test.ts"], cwd=target, check=True)
