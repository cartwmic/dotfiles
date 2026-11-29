"""Runs the status page in two headless browsers over one shared storage (page_drive.mjs). Skips where there is no Node 22 or no Chromium."""
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def node_ok():
    node = shutil.which("node")
    if not node:
        return False
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=20).stdout.strip().lstrip("v")
        return int(out.split(".")[0]) >= 22
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def chrome_ok():
    if os.environ.get("CHROME"):
        return os.path.exists(os.environ["CHROME"])
    home = os.path.expanduser("~")
    for root in (".cache/x-chrome/ms-playwright", ".cache/ms-playwright"):
        base = os.path.join(home, root)
        if os.path.isdir(base) and any(d.startswith("chromium") for d in os.listdir(base)):
            return True
    return False


class PageTest(unittest.TestCase):
    @unittest.skipUnless(node_ok() and chrome_ok(), "needs Node 22 and a Chromium (set CHROME)")
    def test_page_in_two_browsers(self):
        r = subprocess.run(["node", os.path.join(HERE, "page_drive.mjs")], capture_output=True, text=True, timeout=240, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr[-2000:])
        self.assertIn("checks passed", r.stdout)


if __name__ == "__main__":
    unittest.main()
