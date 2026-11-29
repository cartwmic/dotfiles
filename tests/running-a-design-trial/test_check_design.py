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
    ("a module script that imports from a CDN fails", page(head='<script type="module">import confetti from "https://esm.sh/canvas-confetti";</script>'), "import loads https://esm.sh/canvas-confetti"),
    ("a module script with a side-effect import fails", page(head='<script type="module">import "https://esm.sh/x.js";</script>'), "import loads https://esm.sh/x.js"),
    ("a re-export from a CDN fails", page(head='<script type="module">export { a } from "https://esm.sh/a";</script>'), "import loads https://esm.sh/a"),
    ("a remote SVG image fails", page('<svg><image href="https://img.example.com/b.png" width="10" height="10"/></svg>'), "<image href> loads https://img.example.com/b.png"),
    ("a remote SVG image by xlink:href fails", page('<svg><image xlink:href="https://img.example.com/c.png"/></svg>'), "<image xlink:href> loads https://img.example.com/c.png"),
    ("a remote SVG use fails", page('<svg><use href="https://icons.example.com/s.svg#i"/></svg>'), "<use href> loads https://icons.example.com/s.svg#i"),
    ("a remote SVG use by xlink:href fails", page('<svg><use xlink:href="//icons.example.com/s.svg#i"/></svg>'), "<use xlink:href> loads //icons.example.com/s.svg#i"),
    ("an image object given an outside address fails", page("<script>var i = new Image(); i.src = 'https://img.example.com/a.png';</script>"), "assigned src loads https://img.example.com/a.png"),
    ("setAttribute of an outside src fails", page("<script>el.setAttribute('src', 'https://img.example.com/d.png')</script>"), "setAttribute loads https://img.example.com/d.png"),
    ("an import with no space before the address fails", page(head='<script type="module">import x from"https://esm.sh/x";</script>'), "import loads https://esm.sh/x"),
    ("an image written into the page by script fails", page("<script>list.innerHTML = `<img src=\"https://img.example.com/e.png\">`;</script>"), "markup in script loads https://img.example.com/e.png"),
    ("a stylesheet link written by script fails", page("<script>document.head.innerHTML += '<link rel=stylesheet href=\"https://fonts.example.com/css\">';</script>"), "markup in script loads https://fonts.example.com/css"),
    ("a url() set from script fails", page("<script>el.style.backgroundImage = 'url(https://img.example.com/f.png)';</script>"), "url() in script loads https://img.example.com/f.png"),
    ("script in an event attribute is read", page('<img src="data:image/png;base64,AAAA" onerror="this.src=\'https://img.example.com/g.png\'">'), "assigned src loads https://img.example.com/g.png"),
    ("an SVG fill that points outside fails", page('<svg><rect fill="url(https://img.example.com/h.svg#p)"/></svg>'), "CSS url() loads https://img.example.com/h.svg#p"),
    ("an SVG fill that points inside the page passes", page('<svg><defs><linearGradient id="g"/></defs><rect fill="url(#g)"/></svg>'), None),
    ("an SVG script with an outside href fails", page('<svg><script href="https://cdn.example.com/s.js"/></svg>'), "<script href> loads https://cdn.example.com/s.js"),
    ("a data: image with a comma in a srcset passes", page('<img srcset="data:image/png;base64,AAAA 1x, data:image/png;base64,BBBB 2x">'), None),
    ("a function named url and a link_url variable in script pass", page("<script>function url(u){return u} var s = url(x) + it.link_url(y);</script>"), None),
    ("a script that uses the word import in a string passes", page("<script>switch (mode) { case 'import': show('x'); break; } var t = 'Pick a file to import'; var u = 'a' + 'import';</script>"), None),
    ("a template that fills a src from its own data passes", page("<script>list.innerHTML = rows.map(p => `<img src=\"${p.avatar}\">`).join('');</script>"), None),
    ("a template src that starts with an outside address still fails", page("<script>list.innerHTML = `<img src=\"https://img.example.com/${p.id}.png\">`;</script>"), "markup in script loads https://img.example.com/${p.id}.png"),
    ("a side-effect import after other statements still fails", page(head='<script type="module">var a = 1;\nimport "https://esm.sh/late.js";</script>'), "import loads https://esm.sh/late.js"),
    ("a multi-line named import from outside still fails", page(head='<script type="module">import {\n a,\n b\n} from "https://esm.sh/m";</script>'), "import loads https://esm.sh/m"),
    ("an <a> link written by script passes", page("<script>list.innerHTML = '<a href=\"https://example.com/q\">q</a>';</script>"), None),
    ("an SVG use that points inside the page passes", page('<svg><symbol id="i"></symbol><use href="#i"/></svg>'), None),
    ("Array.from, a src taken from a variable and a data: src pass",
     page("<script>var a = Array.from(rows); el.src = next; img.src = 'data:image/png;base64,AAAA'; import('data:text/javascript,1');</script>"), None),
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


    def test_a_failing_run_logs_which_design_failed_and_why(self):
        folder = support.scratch_dir()
        good, bad = folder / "good.html", folder / "bad.html"
        good.write_text(page(), encoding="utf-8")
        bad.write_text(page(head='<script src="https://cdn.example.com/x.js"></script>'), encoding="utf-8")
        before = len(support.log_lines())
        support.run("check_design.py", good, bad, folder / "nope.html")
        line = support.log_lines()[before:][0]
        self.assertEqual(line["outcome"], "failed")
        named = {f["design"]: f["why"] for f in line["failures"]}
        self.assertEqual(sorted(named), sorted([str(bad), str(folder / "nope.html")]))
        self.assertIn("<script src> loads https://cdn.example.com/x.js", named[str(bad)])
        self.assertTrue(named[str(folder / "nope.html")][0].startswith("cannot read"))
        self.assertNotIn(str(good), named)


if __name__ == "__main__":
    unittest.main()
