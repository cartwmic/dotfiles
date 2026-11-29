"""check_design.py as a caller meets it: it reads delivered pages and says which ones are one self-contained file.

Run: python3 -m unittest discover -s tests/running-a-design-trial -p 'test_check_design.py'
"""
import support  # first: keeps the run out of the real logs
import unittest

NOTICE = "<p>Mock-up: the items are real as of 10:00; the page does not update.</p>"


def page(body="", head="", notice=NOTICE):
    return f"<!doctype html><html><head>{head}</head><body>{notice}{body}</body></html>"


CASES = [
    ("a page with inline style, script, svg namespace and plain links passes",
     page('<a href="https://example.com/question">q</a><svg xmlns="http://www.w3.org/2000/svg"></svg>',
          "<style>body{background:url(data:image/png;base64,AAAA)}</style><script>var link='https://example.com/x';</script>"), None),
    ("a notice a script fills in passes", page(notice="<script>t='Mock-up: the items are real as of '+d</script>"), None),
    ("a script loaded from a CDN fails", page(head='<script src="https://cdn.example.com/lib.js"></script>'), "<script src> loads https://cdn.example.com/lib.js"),
    ("a script file beside the page fails", page(head='<script src="app.js"></script>'), "<script src> loads app.js"),
    ("a stylesheet fails", page(head='<link rel="stylesheet" href="//fonts.example.com/css">'), "<link href> loads //fonts.example.com/css"),
    ("a remote image fails", page('<img src="https://img.example.com/a.png">'), "<img src> loads https://img.example.com/a.png"),
    ("a remote image in a srcset fails", page('<img srcset="data:image/png;base64,AA 1x, https://img.example.com/b.png 2x">'), "<img srcset> loads https://img.example.com/b.png"),
    ("a CSS import fails", page(head="<style>@import url('https://fonts.example.com/f.css');</style>"), "CSS @import loads https://fonts.example.com/f.css"),
    ("a CSS url() in a style attribute fails", page('<div style="background:url(https://img.example.com/c.png)"></div>'), "CSS url() loads https://img.example.com/c.png"),
    ("a fetch of an outside address fails", page("<script>fetch('https://api.example.com/items')</script>"), "fetch loads https://api.example.com/items"),
    ("a socket to an outside address fails", page("<script>new WebSocket('wss://live.example.com')</script>"), "WebSocket loads wss://live.example.com"),
    ("a page with no mock-up notice fails", page(notice=""), "mock-up notice 'Mock-up:' not found"),
    ("an empty file fails", "", "file is empty"),
]


class CheckDesignTest(unittest.TestCase):
    def check(self, html, *flags):
        folder = support.scratch_dir()
        path = folder / "design.html"
        path.write_text(html, encoding="utf-8")
        return support.run("check_design.py", path, *flags), path

    def test_each_page_passes_or_fails_with_the_reason_named(self):
        for case, html, reason in CASES:
            with self.subTest(case):
                r, path = self.check(html)
                if reason is None:
                    self.assertEqual(r.returncode, 0, r.stdout)
                    self.assertIn(f"PASS {path} bytes={len(html.encode())}", r.stdout)
                else:
                    self.assertEqual(r.returncode, 1, r.stdout)
                    self.assertIn(f"FAIL {path} bytes={len(html.encode())}: ", r.stdout)
                    self.assertIn(reason, r.stdout)

    def test_the_notice_text_can_be_changed_or_skipped(self):
        r, _ = self.check(page(notice="<p>Prototype</p>"), "--notice", "Prototype")
        self.assertEqual(r.returncode, 0, r.stdout)
        r, _ = self.check(page(notice=""), "--no-notice")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_several_files_are_judged_one_by_one_and_one_failure_fails_the_run(self):
        folder = support.scratch_dir()
        good, bad = folder / "good.html", folder / "bad.html"
        good.write_text(page(), encoding="utf-8")
        bad.write_text(page(head='<script src="https://cdn.example.com/x.js"></script>'), encoding="utf-8")
        r = support.run("check_design.py", good, bad, folder / "missing.html")
        self.assertEqual(r.returncode, 1)
        lines = r.stdout.splitlines()
        self.assertTrue(lines[0].startswith(f"PASS {good}"), lines)
        self.assertTrue(lines[1].startswith(f"FAIL {bad}"), lines)
        self.assertTrue(lines[2].startswith(f"FAIL {folder / 'missing.html'} bytes=0: cannot read"), lines)
        self.assertEqual(lines[3], "check-design: 1 of 3 pass")

    def test_the_run_leaves_a_log_line_with_the_counts(self):
        before = len(support.log_lines())
        self.check(page())
        self.check(page(notice=""))
        new = support.log_lines()[before:]
        self.assertEqual([(l["action"], l["outcome"], l["designs"], l["passed"]) for l in new], [("check-design", "ok", 1, 1), ("check-design", "failed", 1, 0)])


if __name__ == "__main__":
    unittest.main()
