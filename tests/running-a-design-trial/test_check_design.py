"""check_design.py as a caller meets it: it reads delivered pages, opens each in a headless browser, and gives one verdict per page.

Part 1 (structure) is tested with --structural-only, which can never pass a page. Part 2 (what the page asks for when it runs) is tested with a
stand-in browser, and with a real one when the machine has one: the real-browser pages are the findings three review rounds raised, and the valid
pages the earlier fixes wrongly failed.
Run: python3 tests/running-a-design-trial/test_check_design.py
"""
import support  # first: keeps the run out of the real logs
import unittest
from concurrent.futures import ThreadPoolExecutor

from test_shoot import setup
from real_path import real_path  # tests/support is on sys.path once support is imported above

NOTICE = "<p>Mock-up: the items are real as of 10:00; the page does not update.</p>"


def page(body="", head="", notice=NOTICE):
    return f"<!doctype html><html><head>{head}</head><body>{notice}{body}</body></html>"


STRUCTURE = [
    ("a page with inline style, script, svg namespace and plain links passes",
     page('<a href="https://example.com/question">q</a><svg xmlns="http://www.w3.org/2000/svg"></svg>',
          "<style>body{background:url(data:image/png;base64,AAAA)}</style><script>var link='https://example.com/x';</script>"), None),
    ("a notice a script fills in passes", page(notice="<script>t='Mock-up: the items are real as of '+d</script>"), None),
    ("a script loaded from a CDN fails", page(head='<script src="https://cdn.example.com/lib.js"></script>'), "<script src> loads https://cdn.example.com/lib.js"),
    ("a script file beside the page fails", page(head='<script src="app.js"></script>'), "<script src> loads app.js"),
    ("a stylesheet fails", page(head='<link rel="stylesheet" href="//fonts.example.com/css">'), "<link href> loads //fonts.example.com/css"),
    ("a remote image fails", page('<img src="https://img.example.com/a.png">'), "<img src> loads https://img.example.com/a.png"),
    ("a remote image in a srcset fails", page('<img srcset="data:image/png;base64,AA 1x, https://img.example.com/b.png 2x">'), "<img srcset> loads https://img.example.com/b.png"),
    ("a data: image with a comma in a srcset passes", page('<img srcset="data:image/png;base64,AAAA 1x, data:image/png;base64,BBBB 2x">'), None),
    ("a CSS import fails", page(head="<style>@import url('https://fonts.example.com/f.css');</style>"), "CSS @import loads https://fonts.example.com/f.css"),
    ("a CSS url() in a style attribute fails", page('<div style="background:url(https://img.example.com/c.png)"></div>'), "CSS url() loads https://img.example.com/c.png"),
    ("a remote SVG image fails", page('<svg><image href="https://img.example.com/b.png" width="10" height="10"/></svg>'), "<image href> loads https://img.example.com/b.png"),
    ("a remote SVG image by xlink:href fails", page('<svg><image xlink:href="https://img.example.com/c.png"/></svg>'), "<image xlink:href> loads https://img.example.com/c.png"),
    ("a remote SVG use fails", page('<svg><use href="https://icons.example.com/s.svg#i"/></svg>'), "<use href> loads https://icons.example.com/s.svg#i"),
    ("a remote SVG use by xlink:href fails", page('<svg><use xlink:href="//icons.example.com/s.svg#i"/></svg>'), "<use xlink:href> loads //icons.example.com/s.svg#i"),
    ("an SVG use that points inside the page passes", page('<svg><symbol id="i"></symbol><use href="#i"/></svg>'), None),
    ("an SVG fill that points outside fails", page('<svg><rect fill="url(https://img.example.com/h.svg#p)"/></svg>'), "CSS url() loads https://img.example.com/h.svg#p"),
    ("an SVG fill that points inside the page passes", page('<svg><defs><linearGradient id="g"/></defs><rect fill="url(#g)"/></svg>'), None),
    ("an SVG script with an outside href fails", page('<svg><script href="https://cdn.example.com/s.js"/></svg>'), "<script href> loads https://cdn.example.com/s.js"),
    ("a page with no mock-up notice fails", page(notice=""), "mock-up notice 'Mock-up:' not found"),
    ("an empty file fails", "", "file is empty"),
]

# What a script builds is not read as text. These pages load from outside only when they run; hosts end in .invalid so no real site is asked.
RUNS_AND_LOADS = {
    "static import from a CDN": '<script type="module">import confetti from "https://esm.invalid/canvas-confetti";</script>',
    "import with no space": '<script type="module">import x from"https://esm.invalid/x";</script>',
    "side-effect import": '<script type="module">import "https://esm.invalid/y.js";</script>',
    "SVG image": '<svg><image href="https://img.invalid/b.png" width="10" height="10"/></svg>',
    "SVG use": '<svg><use href="https://icons.invalid/s.svg#i"/></svg>',
    "new Image src": "<script>var i = new Image(); i.src = 'https://img.invalid/a.png'; document.body.append(i);</script>",
    "image written by innerHTML": "<script>document.body.innerHTML += '<img src=\"https://img.invalid/e.png\">';</script>",
    "stylesheet link written by script": "<script>var l = document.createElement('link'); l.rel = 'stylesheet'; l.href = 'https://fonts.invalid/css'; document.head.append(l);</script>",
    "url() set from script": "<script>document.body.style.backgroundImage = 'url(https://img.invalid/f.png)';</script>",
    "onerror handler": "<img src=\"data:image/png;base64,AAAA\" onerror=\"this.onerror=null;this.src='https://img.invalid/g.png'\">",
    "SVG fill": '<svg width="10" height="10"><rect width="10" height="10" fill="url(https://img.invalid/h.svg#p)"/></svg>',
    "address built at run time": "<script>var i = new Image(); i.src = 'https://' + 'assets.invalid/a.png'; document.body.append(i);</script>",
    "fetch": "<script>fetch('https://api.invalid/items').catch(function(){});</script>",
    "WebSocket": "<script>try { new WebSocket('wss://live.invalid/s'); } catch (e) {}</script>",
    "request from a Web Worker": "<script>new Worker(URL.createObjectURL(new Blob([\"fetch('https://worker.invalid/w').catch(function(){})\"])));</script>",
    "frame written by script": "<script>var f = document.createElement('iframe'); f.src = 'https://frame.invalid/f'; document.body.append(f);</script>",
    "beacon as the page is left (beforeunload)": "<script>addEventListener('beforeunload', function () { navigator.sendBeacon('https://leave.invalid/b', 'x'); });</script>",
    "navigation away": "<script>location.href = 'https://away.invalid/a';</script>",
}
VALID_WHEN_RUN = {
    "the word import in strings": "<script>switch (mode) { case 'import': show('x'); break; } var t = 'Pick a file to import';</script>",
    "a src filled from the page's own data": "<script>var rows = [{avatar: 'data:image/png;base64,AAAA'}]; document.body.innerHTML += rows.map(function(p){ return `<img src=\"${p.avatar}\">`; }).join('');</script>",
    "Array.from, a variable src and a data: src": "<script>var a = Array.from([1]); var el = new Image(); var next = 'data:image/png;base64,AAAA'; el.src = next; import('data:text/javascript,1');</script>",
    "a function named url": "<script>function url(u){return u} var s = url(1);</script>",
    "a link to another site": '<a href="https://example.com/question">q</a>',
    "an SVG use inside the page": '<svg><symbol id="i"></symbol><use href="#i"/></svg>',
    "a page that asks for nothing": "<p>Plain.</p>",
    "a paint worklet": "<script>if (window.CSS && CSS.paintWorklet) CSS.paintWorklet.addModule(URL.createObjectURL(new Blob(['registerPaint(\"x\", class { paint() {} })'], {type: 'text/javascript'})));</script>",
}

# A load that only one view asks for: (page, the sizes whose run must fail it). A script asks, so the structure check passes the page.
LOADS_IN_ONE_VIEW = {
    "only in a narrow window": ("<script>if (innerWidth < 500) fetch('https://narrow.invalid/x').catch(function(){});</script>", ["390x844"]),
    "only in a wide window": ("<script>if (innerWidth > 500) fetch('https://wide.invalid/x').catch(function(){});</script>", ["1000x900"]),
    "only in light": ("<script>if (matchMedia('(prefers-color-scheme: light)').matches) fetch('https://light.invalid/x').catch(function(){});</script>", ["390x844", "1000x900"]),
    "only in dark": ("<script>if (matchMedia('(prefers-color-scheme: dark)').matches) fetch('https://dark.invalid/x').catch(function(){});</script>", ["390x844", "1000x900"]),
}
SIZES = ["390x844", "1000x900"]   # the checker's own default sizes, one browser run each


def views(calls):
    """Each (width, height, colour scheme) a stand-in browser opened a page in, in order."""
    metrics = [(c["params"]["width"], c["params"]["height"]) for c in calls if c.get("method") == "Emulation.setDeviceMetricsOverride"]
    schemes = [c["params"]["features"][0]["value"] for c in calls if c.get("method") == "Emulation.setEmulatedMedia"]
    return [(*size, scheme) for size, scheme in zip(metrics, schemes, strict=True)]


class CheckDesignTest(unittest.TestCase):
    def open_in_every_size(self, bodies):
        """Open every page in a real browser, one check_design.py run per size, all at the same time: most of a run is waiting, so a size costs little beside another.
        Each run opens every page, in light and in dark. Returns ({name: path}, {size: {path: verdict line}})."""
        folder = support.scratch_dir()
        paths = {}
        for n, (name, body) in enumerate(bodies.items()):
            paths[name] = folder / f"page-{n}.html"
            paths[name].write_text(page(body), encoding="utf-8")

        def one(size):
            r = support.run("check_design.py", *paths.values(), "--size", size, "--idle-ms", "150", env={"HOME": support.REAL_HOME}, fresh=True)
            return {line.split()[1]: line for line in r.stdout.splitlines() if line.startswith(("PASS", "FAIL", "UNCHECKED"))}

        with ThreadPoolExecutor(len(SIZES)) as pool:
            runs = dict(zip(SIZES, pool.map(one, SIZES)))
        for size, lines in runs.items():
            self.assertEqual(sorted(lines), sorted(map(str, paths.values())), f"the {size} run must give every page a verdict")
        return paths, runs

    def sizes_without(self, verdict, path, runs):
        """The sizes whose run gave this page another verdict."""
        return [size for size, lines in runs.items() if not lines[str(path)].startswith(verdict)]

    def write(self, html, name="design.html"):
        folder = support.scratch_dir()
        path = folder / name
        path.write_text(html, encoding="utf-8")
        return path

    def test_structure_alone_names_each_declared_load_and_can_never_pass_a_page(self):
        for case, html, reason in STRUCTURE:
            with self.subTest(case):
                path = self.write(html)
                r = support.run("check_design.py", path, "--structural-only")
                if reason is None:
                    self.assertEqual(r.returncode, 3, r.stdout)
                    self.assertIn(f"UNCHECKED {path} bytes={len(html.encode())}: structure passes; not checked at run time", r.stdout)
                    self.assertNotIn("PASS", r.stdout)
                else:
                    self.assertEqual(r.returncode, 1, r.stdout)
                    self.assertIn(f"FAIL {path} bytes={len(html.encode())}: ", r.stdout)
                    self.assertIn(reason, r.stdout)

    def test_the_notice_text_can_be_changed_or_skipped(self):
        r = support.run("check_design.py", self.write(page(notice="<p>Prototype</p>")), "--notice", "Prototype", "--structural-only")
        self.assertEqual(r.returncode, 3, r.stdout)
        r = support.run("check_design.py", self.write(page(notice="")), "--no-notice", "--structural-only")
        self.assertEqual(r.returncode, 3, r.stdout)

    def test_a_page_that_passes_structure_and_asks_for_nothing_else_passes(self):
        folder, _, browser, env, _ = setup()
        path = self.write(page())
        r = support.run("check_design.py", path, "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"PASS {path} bytes=", r.stdout)
        self.assertIn("check-design: 1 of 1 pass", r.stdout)

    def test_a_page_that_passes_structure_but_asks_for_something_outside_when_it_runs_fails_and_names_it(self):
        folder, _, browser, env, _ = setup(FAKE_REQUESTS="https://fonts.invalid/css,wss://live.invalid/s")
        path = self.write(page())
        r = support.run("check_design.py", path, "--browser", browser, env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("FAIL", r.stdout)
        self.assertIn("asks for https://fonts.invalid/css when it runs", r.stdout)
        self.assertIn("asks for wss://live.invalid/s when it runs", r.stdout)

    def test_a_request_from_a_worker_the_page_started_fails_the_page(self):
        folder, _, browser, env, _ = setup(FAKE_WORKER_REQUESTS="https://worker.invalid/w")
        r = support.run("check_design.py", self.write(page()), "--browser", browser, env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("asks for https://worker.invalid/w when it runs", r.stdout)

    def test_a_page_that_hangs_is_unchecked_by_itself_and_the_next_design_gets_a_fresh_browser(self):
        folder, _, browser, env, calls = setup()
        hang, good = self.write(page(), "hang.html"), self.write(page(), "good.html")
        r = support.run("check_design.py", hang, good, "--browser", browser, "--load-seconds", "1", env=env)
        self.assertEqual(r.returncode, 3, r.stdout)
        lines = r.stdout.splitlines()
        self.assertTrue(lines[0].startswith(f"UNCHECKED {hang}"), lines)
        self.assertIn("did not finish loading in 1 seconds", lines[0])
        self.assertTrue(lines[1].startswith(f"PASS {good}"), lines)
        self.assertEqual(len([c for c in support.fake_calls(calls) if "argv" in c]), 2, "one browser per design after a hang")

    def test_a_page_that_hangs_after_asking_for_something_outside_still_fails_and_says_so(self):
        folder, _, browser, env, _ = setup(FAKE_HANG_REQUESTS="https://x.invalid/a")
        r = support.run("check_design.py", self.write(page(), "hang.html"), "--browser", browser, "--load-seconds", "1", env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("asks for https://x.invalid/a when it runs", r.stdout)
        self.assertIn("watching stopped", r.stdout)

    def test_a_target_that_cannot_be_followed_does_not_stop_the_watch(self):
        folder, _, browser, env, _ = setup(FAKE_WORKLET="1")
        r = support.run("check_design.py", self.write(page()), "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("PASS", r.stdout)

    def test_a_request_the_last_design_makes_as_it_is_left_is_not_blamed_on_the_next_one(self):
        folder, _, browser, env, _ = setup(FAKE_LATE="https://late.invalid/x")
        r = support.run("check_design.py", self.write(page(), "a.html"), self.write(page(), "b.html"), "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertNotIn("late.invalid", r.stdout)

    def test_a_request_a_page_makes_as_it_is_left_counts_against_that_page(self):
        folder, _, browser, env, _ = setup(FAKE_LEAVE="https://leave.invalid/b")
        a, b = self.write(page(), "a.html"), self.write(page(), "b.html")
        r = support.run("check_design.py", a, b, "--browser", browser, env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        lines = r.stdout.splitlines()
        self.assertIn("asks for https://leave.invalid/b when it runs", lines[0])
        self.assertIn("asks for https://leave.invalid/b when it runs", lines[1])

    def test_the_sizes_come_from_the_caller(self):
        folder, _, browser, env, calls = setup()
        r = support.run("check_design.py", self.write(page()), "--browser", browser, "--size", "441x328", "--size", "1440x900", env=env)
        self.assertEqual(r.returncode, 0, r.stdout)
        widths = [c["params"]["width"] for c in support.fake_calls(calls) if c.get("method") == "Emulation.setDeviceMetricsOverride"]
        self.assertEqual(widths, [441, 441, 1440, 1440])
        r = support.run("check_design.py", self.write(page()), "--size", "wide", env=env)
        self.assertEqual(r.returncode, 2, r.stdout)

    def test_with_no_browser_the_verdict_is_not_checked_and_never_a_pass(self):
        folder = support.scratch_dir()
        path = self.write(page())
        r = support.run("check_design.py", path, env={"PATH": str(folder), "HOME": str(folder), "SHOOT_BROWSER": ""})
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn(f"UNCHECKED {path} bytes=", r.stdout)
        self.assertIn("no headless browser found", r.stdout)
        self.assertNotIn("PASS", r.stdout)
        self.assertIn("1 not checked at run time", r.stdout)

    def test_a_browser_that_dies_makes_the_page_not_checked_with_the_browsers_own_message(self):
        folder = support.scratch_dir()
        dead = folder / "dead-browser"
        dead.write_text("#!/bin/sh\necho 'cannot start: no display' >&2\nexit 3\n", encoding="utf-8")
        dead.chmod(0o755)
        r = support.run("check_design.py", self.write(page()), "--browser", dead)
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("UNCHECKED", r.stdout)
        self.assertIn("cannot start: no display", r.stdout)

    def test_a_failure_in_structure_is_not_run_in_the_browser_and_one_failure_fails_the_run(self):
        folder, _, browser, env, calls = setup()
        good, bad = self.write(page(), "good.html"), self.write(page(head='<script src="https://cdn.example.com/x.js"></script>'), "bad.html")
        r = support.run("check_design.py", good, bad, folder / "missing.html", "--browser", browser, env=env)
        self.assertEqual(r.returncode, 1)
        lines = r.stdout.splitlines()
        self.assertTrue(lines[0].startswith(f"PASS {good}"), lines)
        self.assertTrue(lines[1].startswith(f"FAIL {bad}"), lines)
        self.assertTrue(lines[2].startswith(f"FAIL {folder / 'missing.html'} bytes=0: cannot read"), lines)
        self.assertEqual(lines[3], "check-design: 1 of 3 pass")
        navigations = [c for c in support.fake_calls(calls) if c.get("method") == "Page.navigate" and c["params"]["url"].startswith("file:")]
        self.assertEqual(len(navigations), 4, "only the good page is opened, in four views")

    def test_a_failing_run_logs_which_design_failed_and_why(self):
        folder = support.scratch_dir()
        good, bad = self.write(page(), "good.html"), self.write(page(head='<script src="https://cdn.example.com/x.js"></script>'), "bad.html")
        before = len(support.log_lines())
        support.run("check_design.py", good, bad, folder / "nope.html", "--structural-only")
        line = support.log_lines()[before:][0]
        self.assertEqual(line["outcome"], "failed")
        named = {f["design"]: f["why"] for f in line["failures"]}
        self.assertEqual(sorted(named), sorted([str(bad), str(folder / "nope.html")]))
        self.assertIn("<script src> loads https://cdn.example.com/x.js", named[str(bad)])
        self.assertTrue(named[str(folder / "nope.html")][0].startswith("cannot read"))
        self.assertEqual((line["passed"], line["failed"], line["unchecked"]), (0, 2, 1))

    def test_a_run_that_could_not_check_at_run_time_logs_why(self):
        before = len(support.log_lines())
        support.run("check_design.py", self.write(page()), "--structural-only")
        line = support.log_lines()[before:][0]
        self.assertEqual((line["outcome"], line["unchecked"], line["exit"]), ("failed", 1, 3))
        self.assertIn("--structural-only", line["unchecked_why"])
        self.assertEqual(line["unchecked_designs"][0]["why"], line["unchecked_why"])

    @real_path
    def test_with_a_real_browser_every_load_found_in_review_fails_and_every_valid_page_passes(self):
        support.require_browser(self)
        paths, runs = self.open_in_every_size({**RUNS_AND_LOADS, **VALID_WHEN_RUN})
        for name in RUNS_AND_LOADS:
            with self.subTest(f"fails: {name}"):
                self.assertEqual(self.sizes_without("FAIL", paths[name], runs), [], runs)
        for name in VALID_WHEN_RUN:
            with self.subTest(f"passes: {name}"):
                self.assertEqual(self.sizes_without("PASS", paths[name], runs), [], runs)

    @real_path
    def test_with_a_real_browser_a_load_in_only_one_view_fails_the_page_in_the_runs_that_open_that_view(self):
        support.require_browser(self)
        paths, runs = self.open_in_every_size({name: body for name, (body, _) in LOADS_IN_ONE_VIEW.items()})
        for name, (_, sizes) in LOADS_IN_ONE_VIEW.items():
            with self.subTest(name):
                self.assertEqual(self.sizes_without("PASS", paths[name], runs), sizes, runs)

    def test_the_runs_by_size_open_the_views_a_run_with_no_size_opens(self):
        opened = []
        for sizes in ([], *(["--size", size] for size in SIZES)):
            _, _, browser, env, calls = setup()
            r = support.run("check_design.py", self.write(page()), "--browser", browser, *sizes, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            opened.append(views(support.fake_calls(calls)))
        self.assertEqual(opened[1] + opened[2], opened[0])

    @real_path
    def test_with_a_real_browser_a_folder_with_a_hash_and_a_question_mark_in_its_name_is_still_read(self):
        real = {"HOME": support.REAL_HOME}
        support.require_browser(self)
        folder = support.scratch_dir() / "trial #1 what?"
        folder.mkdir()
        good = folder / "design.html"
        good.write_text(page(), encoding="utf-8")
        r = support.run("check_design.py", good, "--idle-ms", "150", env=real)
        self.assertEqual(r.returncode, 0, r.stdout)
        shot = support.run("shoot.py", good, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", env=real)
        self.assertNotIn("outside request", shot.stdout)

    @real_path
    def test_with_a_real_browser_a_page_that_never_finishes_does_not_spoil_the_next_design(self):
        real = {"HOME": support.REAL_HOME}
        support.require_browser(self)
        hang = self.write(page("<script>while (true) {}</script>"), "hang.html")
        asks = self.write(page("<script>var i = new Image(); i.src = 'http://192.0.2.1/a.png'; document.body.append(i);</script>"), "asks.html")
        good = self.write(page(), "good.html")
        r = support.run("check_design.py", hang, asks, good, "--load-seconds", "3", "--idle-ms", "150", env=real)
        lines = {line.split()[1]: line for line in r.stdout.splitlines() if line.startswith(("PASS", "FAIL", "UNCHECKED"))}
        self.assertTrue(lines[str(hang)].startswith("UNCHECKED"), lines[str(hang)])
        self.assertTrue(lines[str(asks)].startswith("FAIL"), lines[str(asks)])
        self.assertIn("192.0.2.1/a.png", lines[str(asks)])
        self.assertTrue(lines[str(good)].startswith("PASS"), lines[str(good)])


if __name__ == "__main__":
    unittest.main()
