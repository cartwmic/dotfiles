"""Runs the status page in two headless browsers over one shared storage (page_drive.mjs; skips where there is no Node 22 or no Chromium),
and publish-views.py against a stand-in `page` command."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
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


PUBLISH = os.path.join(HERE, "../../dot_local/share/agent-harness/canonical/skills/status-page/scripts/publish-views.py")
# A stand-in for `page publish`: records its arguments; a new page prints its address last, as the real one does.
STUB = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "page": open(sys.argv[2]).read()}) + "\\n")
if "--fail" in os.environ.get("STUB_MODE", ""):
    print("refused: https://example.invalid/a/0123456789abcdef0123 is not a page", file=sys.stderr); sys.exit(1)
print("published")
print("https://example.invalid/a/" + ("0123456789abcdef0123" if "--title" in sys.argv else sys.argv[sys.argv.index("--artifact") + 1]))
"""


class PublishViewsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="publish-views-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub = os.path.join(self.tmp, "page")
        with open(self.stub, "w") as f:
            f.write(STUB)
        os.chmod(self.stub, 0o755)
        self.views = os.path.join(self.tmp, "views.json")
        with open(self.views, "w") as f:
            json.dump({"views": [
                {"id": "ledger", "title": "Ledger", "argv": ["ledger"], "back": "off ledger"},
                {"id": "workflows", "title": "Workflows", "argv": ["wf"], "back": "off wf", "pending": True},
                {"id": "board", "title": "Board <b>", "argv": ["board"], "back": "off board"},
            ]}, f)
        self.settings = os.path.join(self.tmp, "settings.json")
        with open(self.settings, "w") as f:
            json.dump({"base": "https://example.invalid", "page": "mainpage", "views": {"board": "fedcba9876543210fedc"}}, f)
        self.log = os.path.join(self.tmp, "calls.jsonl")

    def run_it(self, *args, mode=""):
        env = {**os.environ, "PAGE_BIN": self.stub, "STUB_LOG": self.log, "STUB_MODE": mode, "XDG_STATE_HOME": os.path.join(self.tmp, "state")}
        return subprocess.run([sys.executable, "-I", PUBLISH, "--views", self.views, "--settings", self.settings, *args],
                              capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL)

    def runlog(self):
        path = os.path.join(self.tmp, "state", "status-page", "log.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f]

    def calls(self):
        with open(self.log) as f:
            return [json.loads(x) for x in f]

    def test_creates_updates_and_skips_without_printing_ids(self):
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout + r.stderr
        self.assertNotIn("0123456789abcdef0123", out)
        self.assertNotIn("fedcba9876543210fedc", out)
        self.assertIn("ledger: created", out)
        self.assertIn("workflows: skipped, pending", out)
        self.assertIn("board: updated", out)
        self.assertEqual(len(self.calls()), 2)
        created, updated = self.calls()
        self.assertEqual(created["argv"][-2:], ["--title", "Status: Ledger"])
        self.assertIn('<meta name="status-view" content="ledger">', created["page"])
        self.assertEqual(updated["argv"][-2:], ["--artifact", "fedcba9876543210fedc"])
        self.assertIn("<title>Status: Board &lt;b&gt;</title>", updated["page"])
        with open(self.settings) as f:
            saved = json.load(f)
        self.assertEqual(saved["views"], {"board": "fedcba9876543210fedc", "ledger": "0123456789abcdef0123"})
        self.assertEqual(saved["page"], "mainpage")
        self.assertEqual(os.stat(self.settings).st_mode & 0o777, 0o600)
        # A second run updates both and creates nothing.
        r = self.run_it()
        self.assertIn("ledger: updated", r.stdout)
        self.assertEqual(self.calls()[-2]["argv"][-2:], ["--artifact", "0123456789abcdef0123"])

    def test_a_failed_publish_says_so_without_ids(self):
        r = self.run_it("--only", "board", mode="--fail")
        self.assertEqual(r.returncode, 1)
        self.assertIn("board: failed (exit 1): refused: <address> is not a page", r.stdout)
        self.assertNotIn("0123456789abcdef0123", r.stdout + r.stderr)

    def test_render_bakes_in_the_view(self):
        r = self.run_it("--render", "ledger")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('<meta name="status-view" content="ledger">', r.stdout)
        self.assertIn("<title>Status: Ledger</title>", r.stdout)
        self.assertFalse(os.path.exists(self.log))
        self.assertEqual(self.run_it("--render", "nope").returncode, 2)

    def test_every_run_view_and_render_leaves_a_record(self):
        # Seeded fault: the stand-in page command refuses the board view. The log alone says which view, and the exit.
        r = self.run_it(mode="--fail")
        self.assertEqual(r.returncode, 1)
        views = {x["view"]: x for x in self.runlog() if x["action"] == "publish_view"}
        self.assertEqual({k: (v["result"], v["outcome"], v["exit"]) for k, v in views.items()},
                         {"ledger": ("failed", "failed", 1), "workflows": ("skipped", "ok", 0), "board": ("failed", "failed", 1)})
        self.assertEqual(views["board"]["publish_exit"], 1)
        self.assertNotIn("0123456789abcdef0123", json.dumps(self.runlog()))
        self.assertNotIn("fedcba9876543210fedc", json.dumps(self.runlog()))
        self.assertEqual([x["outcome"] for x in self.runlog() if x["action"] == "publish"], ["failed"])
        # A good run: created and updated, each with its view.
        self.run_it("--only", "ledger", "board")
        ok = [x for x in self.runlog() if x["action"] == "publish_view"][-2:]
        self.assertEqual(sorted((x["view"], x["result"]) for x in ok), [("board", "updated"), ("ledger", "created")])

    def test_render_leaves_a_record_for_success_and_for_refusal(self):
        self.assertEqual(self.run_it("--render", "ledger").returncode, 0)
        self.assertEqual(self.run_it("--render", "nope").returncode, 2)
        renders = [(x["view"], x["outcome"], x["exit"]) for x in self.runlog() if x["action"] == "render"]
        self.assertEqual(renders, [("ledger", "ok", 0), ("nope", "refused", 2)])

    def test_a_settings_file_that_is_not_json_is_refused_cleanly(self):
        with open(self.settings, "w") as f:
            f.write("{not json")
        r = self.run_it()
        self.assertEqual(r.returncode, 2)
        self.assertIn("cannot read the settings file", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(self.log), "no page was published")
        self.assertEqual([(x["action"], x["outcome"], x["reason"]) for x in self.runlog()], [("publish", "refused", "settings file")])


if __name__ == "__main__":
    unittest.main()
