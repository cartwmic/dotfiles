"""shoot.py as a caller meets it: it finds a headless browser, renders a page at the sizes asked in light and dark, and says clearly when it cannot.

The browser is a stand-in that speaks the DevTools pipe and records what it was told. One test starts a real browser when the machine has one.
Run: python3 tests/running-a-design-trial/test_shoot.py
"""
import support  # first: keeps the run out of the real logs
import json
import os
import struct
import sys
import unittest
from pathlib import Path

PAGE = "<!doctype html><title>t</title><p>Mock-up: x</p>"


def setup(**env):
    folder = support.scratch_dir()
    page = folder / "design.html"
    page.write_text(PAGE, encoding="utf-8")
    browser = support.fake_browser(folder)
    log = folder / "calls.jsonl"
    return folder, page, browser, {"FAKE_LOG": str(log), **env}, log


def png_size(path):
    data = Path(path).read_bytes()
    return struct.unpack(">II", data[16:24])


class ShootTest(unittest.TestCase):
    def test_each_size_is_rendered_in_light_and_dark_with_that_window_and_that_colour_scheme(self):
        folder, page, browser, env, log = setup()
        out = folder / "pics"
        r = support.run("shoot.py", page, "--out", out, "--size", "390x844", "--size", "441x328", "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        names = sorted(p.name for p in out.iterdir())
        self.assertEqual(names, ["design-390x844-dark.png", "design-390x844-light.png", "design-441x328-dark.png", "design-441x328-light.png"])
        calls = support.fake_calls(log)
        metrics = [c["params"] for c in calls if c.get("method") == "Emulation.setDeviceMetricsOverride"]
        schemes = [c["params"]["features"][0]["value"] for c in calls if c.get("method") == "Emulation.setEmulatedMedia"]
        self.assertEqual([(m["width"], m["height"]) for m in metrics], [(390, 844), (390, 844), (441, 328), (441, 328)])
        self.assertEqual(schemes, ["light", "dark", "light", "dark"])
        self.assertEqual(len([l for l in r.stdout.splitlines() if l.startswith("ok ")]), 4)

    def test_one_scheme_and_the_default_sizes_when_none_are_given(self):
        folder, page, browser, env, _ = setup()
        out = folder / "pics"
        r = support.run("shoot.py", page, "--out", out, "--scheme", "dark", "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["design-1000x900-dark.png", "design-1440x900-dark.png", "design-390x844-dark.png"])

    def test_a_page_wider_than_its_window_is_reported(self):
        folder, page, browser, env, _ = setup(FAKE_SCROLL_WIDTH="500")
        r = support.run("shoot.py", page, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("390x844 light sideways scroll", r.stdout)

    def test_a_browser_that_will_not_start_with_its_sandbox_is_started_again_without_it_and_that_is_said(self):
        folder, page, browser, env, _ = setup(FAKE_NEEDS_NO_SANDBOX="1")
        r = support.run("shoot.py", page, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--no-sandbox", r.stderr)
        self.assertEqual(len(list((folder / "pics").iterdir())), 1)

    def test_a_browser_that_dies_at_start_fails_the_run_and_the_log_line_says_why(self):
        folder, page, _, _, _ = setup()
        dead = folder / "dead-browser"
        dead.write_text("#!/bin/sh\necho 'cannot start: no display' >&2\nexit 3\n", encoding="utf-8")
        dead.chmod(0o755)
        before = len(support.log_lines())
        r = support.run("shoot.py", page, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", "--browser", dead)
        self.assertEqual(r.returncode, 1, r.stderr)
        line = support.log_lines()[before:][0]
        self.assertEqual((line["outcome"], line["shots"]), ("failed", 0))
        self.assertIn("cannot start: no display", line["cause"])
        self.assertIn(line["cause"], r.stderr)

    def test_a_write_to_a_browser_that_has_already_exited_is_the_browser_exited_error_not_a_broken_pipe(self):
        sys.path.insert(0, str(support.SCRIPTS))
        import shoot
        folder, _, _, _, _ = setup()
        dead = folder / "dead-browser"
        dead.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        dead.chmod(0o755)
        log = open(folder / "browser.log", "w+b")
        cdp = shoot.Cdp(str(dead), str(folder / "profile"), False, log)
        cdp.proc.wait()
        with self.assertRaises(shoot.BrowserGone):
            cdp.call("Target.createTarget", {"url": "about:blank"})
        cdp.close()
        log.close()

    def test_a_request_to_anything_but_the_page_itself_is_reported_and_counted(self):
        folder, page, browser, env, _ = setup(FAKE_REQUESTS="https://fonts.example.com/css,file:///elsewhere/app.js")
        before = len(support.log_lines())
        r = support.run("shoot.py", page, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", "--browser", browser, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("outside request https://fonts.example.com/css", r.stdout)
        self.assertIn("outside request file:///elsewhere/app.js", r.stdout)
        self.assertNotIn("data:text", r.stdout)
        self.assertEqual(r.stdout.count("outside request"), 2)
        self.assertEqual(support.log_lines()[before:][0]["outside"], 2)

    def test_a_page_that_asks_for_nothing_else_has_no_outside_request(self):
        folder, page, browser, env, _ = setup()
        r = support.run("shoot.py", page, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", "--browser", browser, env=env)
        self.assertNotIn("outside request", r.stdout)

    def test_with_no_browser_it_refuses_and_lists_where_it_looked(self):
        folder, page, _, _, _ = setup()
        r = support.run("shoot.py", page, "--out", folder / "pics", env={"PATH": str(folder), "HOME": str(folder), "SHOOT_BROWSER": ""})
        self.assertEqual(r.returncode, 2)
        self.assertIn("no headless browser found", r.stderr)
        self.assertIn("chromium", r.stderr)
        self.assertIn("ms-playwright", r.stderr)
        self.assertFalse((folder / "pics").exists())

    def test_the_browser_is_found_on_the_path_then_in_a_download_folder_and_an_explicit_choice_wins(self):
        folder, _, browser, _, _ = setup()
        home = folder / "home"
        download = home / ".cache" / "tool" / "ms-playwright" / "chromium-9" / "chrome-linux64"
        download.mkdir(parents=True)
        in_cache = download / "chrome"
        in_cache.write_bytes(browser.read_bytes())
        os.chmod(in_cache, 0o755)
        path_dir = folder / "bin"
        path_dir.mkdir()
        on_path = path_dir / "chromium"
        on_path.write_bytes(browser.read_bytes())
        os.chmod(on_path, 0o755)
        empty = {"PATH": str(folder / "none"), "HOME": str(home), "SHOOT_BROWSER": ""}
        cases = [
            ("a download folder", empty, [], str(in_cache)),
            ("the path before the download folder", {**empty, "PATH": str(path_dir)}, [], str(on_path)),
            ("the SHOOT_BROWSER variable before the path", {**empty, "PATH": str(path_dir), "SHOOT_BROWSER": str(browser)}, [], str(browser)),
            ("--browser before the variable", {**empty, "SHOOT_BROWSER": str(on_path)}, ["--browser", str(browser)], str(browser)),
        ]
        for name, env, flags, want in cases:
            with self.subTest(name):
                r = support.run("shoot.py", "--find", *flags, env=env)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip(), want)

    def test_a_browser_that_cannot_load_its_libraries_is_not_found_and_the_next_one_is(self):
        folder, page, browser, _, _ = setup()
        loader_error = "#!/bin/sh\necho \"$0: error while loading shared libraries: libnspr4.so: cannot open shared object file\" >&2\nexit 127\n"
        path_dir = folder / "bin"
        path_dir.mkdir()
        broken = path_dir / "chromium"  # the path is searched before the download folder
        broken.write_text(loader_error)
        os.chmod(broken, 0o755)
        download = folder / "home" / ".cache" / "ms-playwright" / "chromium-9" / "chrome-linux64"
        download.mkdir(parents=True)
        good = download / "chrome"
        good.write_bytes(browser.read_bytes())
        os.chmod(good, 0o755)
        env = {"PATH": str(path_dir), "HOME": str(folder / "home"), "SHOOT_BROWSER": ""}
        with self.subTest("a broken browser early in the search does not hide a working one after it"):
            r = support.run("shoot.py", "--find", env=env)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, str(good)))
        with self.subTest("an older download that works is tried when the newest cannot start"):
            newer = download.parent.parent / "chromium-99" / "chrome-linux64"  # sorts after chromium-9, so it is tried first
            newer.mkdir(parents=True)
            (newer / "chrome").write_text(loader_error)
            os.chmod(newer / "chrome", 0o755)
            r = support.run("shoot.py", "--find", env={**env, "PATH": str(folder / "none")})
            self.assertEqual((r.returncode, r.stdout.strip()), (0, str(good)))
        broken_only = {**env, "HOME": str(folder / "nohome")}
        with self.subTest("alone, it is refused, the reason is shown and the log carries it"):
            before = len(support.log_lines())
            r = support.run("shoot.py", page, "--out", folder / "pics", env=broken_only)
            self.assertEqual(r.returncode, 2)
            self.assertIn("cannot start: error while loading shared libraries: libnspr4.so", r.stderr)
            self.assertNotIn(str(broken) + ": error", r.stderr)
            self.assertIn("libnspr4.so", json.dumps(support.log_lines()[before:]))
        with self.subTest("a browser named by hand that cannot start is refused, not run"):
            r = support.run("shoot.py", "--find", "--browser", str(broken), env=env)
            self.assertEqual(r.returncode, 2)
            self.assertIn("libnspr4.so", r.stderr)

    def test_bad_input_is_refused_with_exit_2_and_no_pictures(self):
        folder, page, browser, env, _ = setup()
        cases = [("a size that does not parse", [page, "--out", folder / "p", "--size", "wide", "--browser", browser]),
                 ("a page that is not there", [folder / "none.html", "--out", folder / "p", "--browser", browser]),
                 ("no page", ["--out", folder / "p", "--browser", browser])]
        for name, args in cases:
            with self.subTest(name):
                r = support.run("shoot.py", *args, env=env)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertFalse((folder / "p").exists())

    def test_a_real_browser_reports_a_load_that_a_script_makes_at_run_time(self):
        real = {"HOME": support.REAL_HOME}
        if support.run("shoot.py", "--find", env=real).returncode != 0:
            self.skipTest("no headless browser on this machine")
        folder = support.scratch_dir()
        page = folder / "design.html"
        page.write_text("<!doctype html><p>x</p><script>var i = new Image(); i.src = 'https://' + 'assets.invalid/a.png'; document.body.append(i);</script>", encoding="utf-8")
        r = support.run("shoot.py", page, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", env=real)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("outside request https://assets.invalid/a.png", r.stdout)
        plain = folder / "plain.html"
        plain.write_text("<!doctype html><p>x</p>", encoding="utf-8")
        r = support.run("shoot.py", plain, "--out", folder / "pics", "--size", "390x844", "--scheme", "light", env=real)
        self.assertNotIn("outside request", r.stdout)

    def test_a_real_browser_makes_pictures_of_the_asked_size_and_the_dark_one_differs(self):
        real = {"HOME": support.REAL_HOME}
        found = support.run("shoot.py", "--find", env=real)
        if found.returncode != 0:
            self.skipTest("no headless browser on this machine")
        folder = support.scratch_dir()
        page = folder / "design.html"
        page.write_text("<!doctype html><style>body{background:#fff}@media (prefers-color-scheme:dark){body{background:#123}}</style><p>x</p>", encoding="utf-8")
        r = support.run("shoot.py", page, "--out", folder / "pics", "--size", "441x328", env=real)
        self.assertEqual(r.returncode, 0, r.stderr)
        light, dark = folder / "pics" / "design-441x328-light.png", folder / "pics" / "design-441x328-dark.png"
        self.assertEqual((png_size(light), png_size(dark)), ((441, 328), (441, 328)))
        self.assertNotEqual(light.read_bytes(), dark.read_bytes())


if __name__ == "__main__":
    unittest.main()
