#!/usr/bin/env python3
"""Check that a delivered design is one self-contained HTML file. Two parts, one verdict per design.

Usage: check_design.py DESIGN.html [DESIGN.html ...] [--notice TEXT | --no-notice] [--browser PATH] [--structural-only] [--size WxH ...] [--idle-ms N] [--load-seconds N]
1. STRUCTURE, read from the file (nothing in it runs). A design fails when it:
  - is not a readable file, or is empty, or has no <html> or <!doctype> tag;
  - DECLARES something from outside the file: a <script>, <link>, <img>, <source>, <video>, <audio>, <iframe>, <embed>, <object>,
    <track>, <input type=image> or an SVG <image>, <use> or <feImage> whose src, href, xlink:href, data or srcset is not a `data:` or
    `blob:` URL (a `#fragment` is inside the file and passes); a <base href>; a CSS @import or url() (in a <style> block, a style
    attribute or any other attribute, such as an SVG `fill`) that is not a `data:` URL or a `#fragment`. A relative path fails: the
    viewer has no folder. Plain <a href> links are navigation, not loads, and pass;
  - lacks the mock-up notice: the file must contain TEXT somewhere (default `Mock-up:`, matched as written, anywhere in the file, so a
    notice that a script fills in passes). `--no-notice` skips this check, for a design that is not a mock-up.
  This part does NOT read script text. A load a script builds (a fetch, an import, an image or link it writes, a url() it sets) is not
  seen here: part 2 sees it.
2. RUN TIME. Each design that passes part 1 is opened in a headless browser (found as `shoot.py` finds one), in light and dark, at
  390x844 and 1000x900 (`--size WxH`, repeatable, replaces them: give the sizes the trial asks for), and watched for 1.5 seconds after
  it loads (`--idle-ms N` changes the 1500). Every request the page, a worker it starts or a frame it opens makes that is not the file
  itself, a `data:`, `blob:` or `about:` address fails the design and is named, and so does a WebSocket. A design that hangs, does not
  finish loading in 15 seconds (`--load-seconds N` changes the 15) or navigates away stops its own watch only: what it had asked for before is still reported (and fails it),
  otherwise it is UNCHECKED with that reason, and the next design gets a fresh browser. NOT seen: a load that a timer later than the
  watch, a click, a scroll or a window size you did not give starts; a load only a print, hover or high-resolution (device scale above 1) rule asks
  for, since only screen media at device scale 1 are tried; a request sent only from a pagehide handler as the page is torn down; a connection that is not a request (preconnect, WebRTC). Say so
  when you report.
Prints one line per design: `PASS path bytes=N`; `FAIL path bytes=N: reason; reason`; or `UNCHECKED path bytes=N: structure passes; not
checked at run time: WHY` when no browser could be used (or with --structural-only). UNCHECKED is not a pass. A summary line follows.
The log line names each failing design and its reasons.
Exit codes: 0 every design passes both parts; 1 at least one design fails; 2 bad input (no file given, or an option that does not parse);
3 no design failed, but at least one was not checked at run time.
"""
import argparse
import os
import re
import sys
import tempfile
import shutil
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = not sys.pycache_prefix
from logged import logged  # noqa: E402
from refuse import ReasonParser  # noqa: E402
import shoot  # noqa: E402

DEFAULT_NOTICE = "Mock-up:"
DEFAULT_SIZES = [(390, 844), (1000, 900)]
LOADING_ATTRS = {
    "script": ("src", "href", "xlink:href"), "link": ("href",), "img": ("src", "srcset"), "source": ("src", "srcset"), "video": ("src", "poster"),
    "audio": ("src",), "iframe": ("src",), "embed": ("src",), "object": ("data",), "track": ("src",), "base": ("href",),
    "image": ("href", "xlink:href"), "use": ("href", "xlink:href"), "feimage": ("href", "xlink:href"),
}
CSS_URL = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.I | re.S)
CSS_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?['"]?([^'")\s;]+)""", re.I)


def inline_ok(url):
    url = url.strip().lower()
    return url.startswith(("data:", "blob:", "#"))


def srcset_urls(value):
    return re.findall(r"""(?:^|,)\s*(data:\S*|[^\s,]+)""", value)


class Finder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.loads = []
        self.css = []
        self.tags = set()
        self._in = None

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        a = {k: (v or "") for k, v in attrs}
        for name in LOADING_ATTRS.get(tag, ()):
            if name in a:
                for url in srcset_urls(a[name]) if name == "srcset" else [a[name]]:
                    if url.strip() and not inline_ok(url):
                        self.loads.append(f"<{tag} {name}> loads {url.strip()[:60]}")
        if tag == "input" and a.get("type", "").lower() == "image" and a.get("src", "").strip() and not inline_ok(a["src"]):
            self.loads.append(f"<input src> loads {a['src'].strip()[:60]}")
        for name, value in a.items():
            if name == "style" or "url(" in value.lower():
                self.css.append(value)
        if tag == "style":
            self._in = tag

    def handle_endtag(self, tag):
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in == "style":
            self.css.append(data)


def problems(text, notice):
    finder = Finder()
    finder.feed(text)
    finder.close()
    out = []
    if not text.strip():
        return ["file is empty"]
    if "html" not in finder.tags and not re.search(r"<!doctype", text, re.I):
        out.append("no <html> or <!doctype> tag")
    out.extend(finder.loads)
    for css in finder.css:
        for m in CSS_IMPORT.finditer(css):
            if not inline_ok(m.group(1)):
                out.append(f"CSS @import loads {m.group(1)[:60]}")
        for m in CSS_URL.finditer(css):
            if m.group(2).strip() and not inline_ok(m.group(2)):
                out.append(f"CSS url() loads {m.group(2).strip()[:60]}")
    if notice and notice not in text:
        out.append(f"mock-up notice {notice!r} not found")
    return list(dict.fromkeys(out))


class Watcher:
    """One headless browser at a time, started when a design needs it and started again after a design that left it unusable (hung or gone).

    `why` is set only when no design can be run at all (no browser, or --structural-only)."""

    def __init__(self, browser, structural_only, idle_ms, views, step_s, no_browser_why=None):
        self.browser, self.cdp, self.session, self.idle_ms, self.views, self.step_s = browser, None, None, idle_ms, views, step_s
        self.scratch = None
        self.why = None
        if structural_only:
            self.why = "--structural-only was given"
        elif not browser:
            self.why = no_browser_why or "no headless browser found (pass --browser PATH)"

    def requests(self, page):
        """Return (the outside requests, why this design could not be fully watched or None). Never raises."""
        if self.why:
            return [], self.why
        try:
            if not self.cdp:
                self.scratch = tempfile.mkdtemp(prefix="check-design-")
                self.cdp, self.session = shoot.open_session(self.browser, os.path.join(self.scratch, "profile"), os.path.join(self.scratch, "browser.log"))
        except (RuntimeError, OSError) as e:
            self.why = ((str(e) or type(e).__name__).splitlines() or [type(e).__name__])[0][:200]
            self.close()
            return [], self.why
        try:
            asked, why = shoot.watch_page(self.cdp, self.session, page, self.views, self.idle_ms, self.step_s)
        except (OSError, KeyError) as e:
            asked, why = [], type(e).__name__
        if why:
            self.close()
        return asked, why

    def close(self):
        if self.cdp:
            self.cdp.close()
        if self.scratch:
            shutil.rmtree(self.scratch, ignore_errors=True)
        self.cdp, self.session, self.scratch = None, None, None


def cli(argv, stats):
    ap = ReasonParser(stats, prog="check_design.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("designs", nargs="+")
    ap.add_argument("--browser")
    ap.add_argument("--structural-only", action="store_true")
    ap.add_argument("--size", action="append")
    ap.add_argument("--load-seconds", type=int, default=shoot.WATCH_STEP_S)
    ap.add_argument("--idle-ms", type=int, default=shoot.WATCH_IDLE_MS)
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--notice", default=DEFAULT_NOTICE)
    group.add_argument("--no-notice", action="store_true")
    a = ap.parse_args(argv)
    notice = None if a.no_notice else a.notice
    browser, looked = shoot.find_browser(a.browser)
    cause = shoot.why_none(looked)
    try:
        sizes = [shoot.parse_size(t) for t in a.size] if a.size else DEFAULT_SIZES
    except ValueError as e:
        ap.error(str(e))
    watcher = Watcher(browser, a.structural_only, a.idle_ms, [(sz, scheme) for sz in sizes for scheme in ('light', 'dark')], a.load_seconds,
                      no_browser_why=("no usable headless browser: " + cause) if cause else None)
    failed = unchecked = 0
    try:
        for path in a.designs:
            try:
                raw = open(path, "rb").read()
                found = problems(raw.decode("utf-8", errors="replace"), notice)
                size = len(raw)
            except OSError as e:
                found, size = [f"cannot read: {e.strerror}"], 0
            if not found:
                asked, why = watcher.requests(path)
                if asked:
                    found = [f"asks for {u[:100]} when it runs" for u in asked] + ([f"watching stopped: {why}"] if why else [])
                elif why:
                    unchecked += 1
                    stats.setdefault("unchecked_why", why)
                    stats.setdefault("unchecked_designs", []).append({"design": path, "why": why})
                    print(f"UNCHECKED {path} bytes={size}: structure passes; not checked at run time: {why}")
                    continue
            failed += bool(found)
            if found:
                stats.setdefault("failures", []).append({"design": path, "why": found})
            print(f"{'FAIL' if found else 'PASS'} {path} bytes={size}" + (": " + "; ".join(found) if found else ""))
    finally:
        watcher.close()
    passed = len(a.designs) - failed - unchecked
    stats.update(designs=len(a.designs), passed=passed, failed=failed, unchecked=unchecked)
    print(f"check-design: {passed} of {len(a.designs)} pass" + (f"; {unchecked} not checked at run time" if unchecked else ""))
    return 1 if failed else 3 if unchecked else 0


if __name__ == "__main__":
    sys.exit(logged("check_design.py", "check-design", cli, sys.argv[1:]))
