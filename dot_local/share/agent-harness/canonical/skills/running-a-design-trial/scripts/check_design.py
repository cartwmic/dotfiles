#!/usr/bin/env python3
"""Check that a delivered design is one self-contained HTML file. Reads the file; runs nothing in it.

Usage: check_design.py DESIGN.html [DESIGN.html ...] [--notice TEXT | --no-notice]
Fails a design when it:
  - is not a readable file, or is empty, or has no <html> or <!doctype> tag;
  - loads anything from outside the file: a <script>, <link>, <img>, <source>, <video>, <audio>, <iframe>, <embed>, <object>,
    <track>, <input type=image> or an SVG <image>, <use> or <feImage> whose src, href, xlink:href, data or srcset is not a `data:` URL
    (a `#fragment` is inside the file and passes); a <base href>; a CSS @import or url() (in a <style> block or a style attribute) that
    is not a `data:` URL or a `#fragment`; a fetch(), XMLHttpRequest .open(), WebSocket, EventSource, sendBeacon(), import(),
    importScripts(), a static `import "x"` or `import a from "x"` / `export ... from "x"`, a `.src`, `.srcset` or `.poster` assignment, a
    setAttribute("src" | "srcset" | "poster" | "data", ...), markup written in script (`<img src="...">`), a url() in script, or an
    attribute holding url() (an SVG `fill`), whose string is not a `data:` or `blob:` URL and not a bare `#fragment`; script in an
    `on...` attribute is read as script. Plain <a href> links are navigation, not loads, and pass;
  - lacks the mock-up notice: the file must contain TEXT somewhere (default `Mock-up:`, matched as written, anywhere in the file, so a
    notice that a script fills in passes). `--no-notice` skips this check, for a design that is not a mock-up.
The check is static. A URL built at run time (`"https:" + "//host"`) is not seen; `shoot.py` reports every outside request the page makes
while it renders (up to two frames after the page loads; a load a timer or a click starts later is not seen), which catches what runs. Say what you checked when you report. Prints one line per design,
`PASS path bytes=N` or `FAIL path bytes=N: reason; reason`, and a summary line. The log line names each failing design and its reasons.
Exit codes: 0 every design passes; 1 at least one fails; 2 bad input (no file given, or an option that does not parse).
"""
import argparse
import os
import re
import sys
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

DEFAULT_NOTICE = "Mock-up:"
LOADING_ATTRS = {
    "script": ("src", "href", "xlink:href"), "link": ("href",), "img": ("src", "srcset"), "source": ("src", "srcset"), "video": ("src", "poster"),
    "audio": ("src",), "iframe": ("src",), "embed": ("src",), "object": ("data",), "track": ("src",), "base": ("href",),
    "image": ("href", "xlink:href"), "use": ("href", "xlink:href"), "feimage": ("href", "xlink:href"),
}
CSS_URL = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.I | re.S)
CSS_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?['"]?([^'")\s;]+)""", re.I)
JS_CALLS = [
    ("fetch", re.compile(r"""\bfetch\s*\(\s*(['"`])(.*?)\1""", re.S)),
    ("XMLHttpRequest", re.compile(r"""\.open\s*\(\s*['"`]\w+['"`]\s*,\s*(['"`])(.*?)\1""", re.S)),
    ("WebSocket", re.compile(r"""\bnew\s+WebSocket\s*\(\s*(['"`])(.*?)\1""", re.S)),
    ("EventSource", re.compile(r"""\bnew\s+EventSource\s*\(\s*(['"`])(.*?)\1""", re.S)),
    ("sendBeacon", re.compile(r"""\bsendBeacon\s*\(\s*(['"`])(.*?)\1""", re.S)),
    ("import()", re.compile(r"""\bimport\s*\(\s*(['"`])(.*?)\1""", re.S)),
    ("importScripts", re.compile(r"""\bimportScripts\s*\(\s*(['"`])(.*?)\1""", re.S)),
    ("import", re.compile(r"""(?:^|[;{}\n])\s*import\s*(['"`])(.*?)\1""", re.S)),
    ("import", re.compile(r"""(?:^|[;{}\n])\s*(?:import|export)\b[^;"'`]*?\bfrom\s*(['"`])(.*?)\1""", re.S)),
    ("url() in script", re.compile(r"""\burl\(\s*(['"]?)((?:https?:)?//[^'")\s]*)""")),
    ("markup in script", re.compile(r"""<(?:img|script|source|video|audio|iframe|embed|object|track|image|use|input|link)\b[^>]*?\s(?:src|srcset|poster|data|href|xlink:href)\s*=\s*\\?(['"])(.*?)\1""", re.S | re.I)),
    ("assigned src", re.compile(r"""\.(?:src|srcset|poster)\s*=\s*(['"`])(.*?)\1""", re.S)),
    ("setAttribute", re.compile(r"""\.setAttribute\s*\(\s*['"](?:src|srcset|poster|data)['"]\s*,\s*(['"`])(.*?)\1""", re.S)),
]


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
        self.js = []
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
            if name.startswith("on"):
                self.js.append(value)
            elif name == "style" or "url(" in value.lower():
                self.css.append(value)
        if tag in ("style", "script"):
            self._in = tag

    def handle_endtag(self, tag):
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in == "style":
            self.css.append(data)
        elif self._in == "script":
            self.js.append(data)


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
    for js in finder.js:
        for label, pattern in JS_CALLS:
            for m in pattern.finditer(js):
                if m.group(2).strip() and not m.group(2).strip().startswith("${") and not inline_ok(m.group(2)):
                    out.append(f"{label} loads {m.group(2).strip()[:60]}")
    if notice and notice not in text:
        out.append(f"mock-up notice {notice!r} not found")
    return list(dict.fromkeys(out))


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="check_design.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("designs", nargs="+")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--notice", default=DEFAULT_NOTICE)
    group.add_argument("--no-notice", action="store_true")
    a = ap.parse_args(argv)
    notice = None if a.no_notice else a.notice
    failed = 0
    for path in a.designs:
        try:
            raw = open(path, "rb").read()
            text = raw.decode("utf-8", errors="replace")
            found = problems(text, notice)
            size = len(raw)
        except OSError as e:
            found, size = [f"cannot read: {e.strerror}"], 0
        failed += bool(found)
        if found:
            stats.setdefault("failures", []).append({"design": path, "why": found})
        print(f"{'FAIL' if found else 'PASS'} {path} bytes={size}" + (": " + "; ".join(found) if found else ""))
    stats.update(designs=len(a.designs), passed=len(a.designs) - failed, failed=failed)
    print(f"check-design: {len(a.designs) - failed} of {len(a.designs)} pass")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(logged("check_design.py", "check-design", cli, sys.argv[1:]))
