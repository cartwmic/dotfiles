#!/usr/bin/env python3
"""Find a headless Chromium-family browser and render one page at a list of sizes, in light and dark.

Usage: shoot.py PAGE.html --out DIR [--size WxH ...] [--scheme light|dark|both] [--browser PATH]
       shoot.py --find [--browser PATH]
Writes DIR/<page name>-<W>x<H>-<scheme>.png for each size and scheme (default sizes 390x844, 1000x900 and 1440x900; the first `--size`
replaces the defaults; default scheme both). The window is exactly W x H pixels (device metrics are set, so the picture is that size) and
`prefers-color-scheme` is emulated, so a page's dark styles show. It prints one line per picture, `ok PATH WxH scheme`, with `sideways
scroll` added when the page is wider than the window, and ` outside request URL` for each request the page made while it rendered (up to two frames after it loaded; `check_design.py` watches longer, 1.5 seconds; a load a timer or a
click starts later is not seen by either) for anything but itself, a `data:` or `blob:` URL (a page that loads from outside is not self-contained: the request is made even when the network is shut). A page's own script runs: render only a page that `check_design.py` passed.
The browser is the first that exists of: `--browser`, the SHOOT_BROWSER variable, then on PATH chromium, chromium-browser, google-chrome,
google-chrome-stable, chrome, chrome-headless-shell, microsoft-edge; then a Playwright or T3 download in the home folder, then a macOS app.
`--find` prints which one it would use. When there is none it says so, lists where it looked, and exits 2. It drives the browser over its
DevTools pipe (standard library only, no Node, Python 3.8 or newer, Linux or macOS). A browser that refuses to start without a sandbox is
started again once with `--no-sandbox` (a container often needs it); that is said on stderr.
Exit codes: 0 every picture was made; 1 a picture could not be made (the browser started but a step failed); 2 refused: no page given,
page missing, no browser found, or a size that does not parse.
"""
import argparse
import base64
import glob
import json
import os
import pathlib
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = not sys.pycache_prefix
from logged import logged  # noqa: E402
from refuse import ReasonParser  # noqa: E402

DEFAULT_SIZES = ["390x844", "1000x900", "1440x900"]
PATH_NAMES = ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome", "chrome-headless-shell", "microsoft-edge"]
HOME_GLOBS = [
    ".cache/ms-playwright/chromium-*/chrome-linux*/chrome",
    ".cache/*/ms-playwright/chromium-*/chrome-linux*/chrome",
    ".cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell",
    ".cache/*/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell",
    ".t3/tools/chrome-headless-shell/*/*/chrome-headless-shell",
    "Library/Caches/ms-playwright/chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
]
ABSOLUTE_PATHS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]
STEP_TIMEOUT = 60
WATCH_IDLE_MS = 1500
WATCH_STEP_S = 15
LEAVE_SETTLE_MS = 250
BLANK = "data:text/html,"


def missing_library(path):
    """The loader's complaint when `path` cannot start for want of a shared library (a Playwright download on a machine without its system libraries), else None.
    A browser that cannot start is not a browser: reporting it as found made every caller fail later, one design at a time. Only that one complaint counts; any other
    answer (a wrapper, a browser that dislikes --version, a slow start) leaves the browser in play."""
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (r.stderr or "").splitlines():
        if r.returncode != 0 and "error while loading shared libraries" in line:
            return line[line.index("error while loading"):].strip()[:120]
    return None


def why_none(looked):
    """The reason no browser was found, for a person and for the log: the cause of each browser that was found but cannot start, else None."""
    causes = [entry for entry in looked if " cannot start: " in entry]
    return "; ".join(causes) if causes else None


def find_browser(explicit=None, environ=None):
    """Return (path or None, where it looked). A candidate that cannot load its shared libraries is skipped and the reason is added to `where it looked`."""
    environ = os.environ if environ is None else environ
    looked = []

    def usable(path):
        why = missing_library(path)
        if why:
            looked.append(f"{path} cannot start: {why}")
        return why is None

    for label, value in (("--browser", explicit), ("SHOOT_BROWSER", environ.get("SHOOT_BROWSER"))):
        if value:
            looked.append(f"{label}={value}")
            if os.path.isfile(value) and os.access(value, os.X_OK) and usable(value):
                return value, looked
            return None, looked + [f"{label} is not an executable file that starts"]
    looked.append("PATH: " + ", ".join(PATH_NAMES))
    for name in PATH_NAMES:
        found = shutil.which(name, path=environ.get("PATH"))
        if found and usable(found):
            return found, looked
    home = environ.get("HOME") or os.path.expanduser("~")
    for pattern in HOME_GLOBS:
        looked.append(f"~/{pattern}")
        for hit in reversed([h for h in sorted(glob.glob(os.path.join(home, pattern))) if os.access(h, os.X_OK)]):
            if usable(hit):
                return hit, looked
    for path in ABSOLUTE_PATHS:
        looked.append(path)
        if os.access(path, os.X_OK) and usable(path):
            return path, looked
    return None, looked


class BrowserGone(RuntimeError):
    """The browser stopped answering or exited: nothing more can be asked of it."""


class Cdp:
    """The browser's DevTools protocol over a pipe: JSON messages, each ended by a zero byte."""

    def __init__(self, browser, user_dir, no_sandbox, log_file):
        to_browser_r, self._to_browser = os.pipe()
        self._from_browser, from_browser_w = os.pipe()

        def child():
            os.dup2(to_browser_r, 3)
            os.dup2(from_browser_w, 4)

        args = [browser, "--headless", "--disable-gpu", "--hide-scrollbars", "--remote-debugging-pipe", f"--user-data-dir={user_dir}", "about:blank"]
        if no_sandbox:
            args.insert(1, "--no-sandbox")
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log_file, stderr=log_file, preexec_fn=child, pass_fds=(3, 4))
        os.close(to_browser_r)
        os.close(from_browser_w)
        self._buf = b""
        self._next = 0
        self._events = []
        self._replies = {}

    def _read(self, deadline):
        while b"\0" not in self._buf:
            wait = deadline - time.monotonic()
            if wait <= 0 or self.proc.poll() is not None and not select.select([self._from_browser], [], [], 0)[0]:
                raise BrowserGone("the browser did not answer" if wait <= 0 else "the browser exited")
            if select.select([self._from_browser], [], [], min(wait, 1))[0]:
                chunk = os.read(self._from_browser, 1 << 20)
                if not chunk:
                    raise BrowserGone("the browser exited")
                self._buf += chunk
        raw, self._buf = self._buf.split(b"\0", 1)
        return json.loads(raw)

    def _pump(self, deadline):
        """Read one message: keep a reply for its caller, answer a new worker or frame, queue any other event."""
        msg = self._read(deadline)
        if "id" in msg:
            self._replies[msg["id"]] = msg
        elif msg.get("method") == "Target.attachedToTarget":
            self._follow(msg["params"]["sessionId"])
        else:
            self._events.append(msg)

    def _follow(self, session):
        """A worker or frame the page started is paused at its start: watch its network too, then let it run. A target that lacks a method (a worklet) is still let run."""
        for method, params in (("Network.enable", None), ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}),
                               ("Runtime.runIfWaitingForDebugger", None)):
            try:
                self.call(method, params, session=session)
            except BrowserGone:
                raise
            except RuntimeError:
                pass

    def follow_targets(self, session):
        self.call("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}, session=session)

    def call(self, method, params=None, session=None, timeout=STEP_TIMEOUT):
        self._next += 1
        mine = self._next
        msg = {"id": mine, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            os.write(self._to_browser, json.dumps(msg).encode() + b"\0")
        except BrokenPipeError:
            raise BrowserGone("the browser exited") from None
        deadline = time.monotonic() + timeout
        while mine not in self._replies:
            self._pump(deadline)
        reply = self._replies.pop(mine)
        if "error" in reply:
            raise RuntimeError(f"{method}: {reply['error'].get('message')}")
        return reply.get("result", {})

    def wait_event(self, method, session, timeout=STEP_TIMEOUT):
        deadline = time.monotonic() + timeout
        while True:
            for i, e in enumerate(self._events):
                if e.get("method") == method and e.get("sessionId") == session:
                    del self._events[i]
                    return e
            self._pump(deadline)

    def take_events(self, method):
        """Every queued event of this method, from the page and from any worker or frame it started."""
        taken = [e for e in self._events if e.get("method") == method]
        self._events = [e for e in self._events if e not in taken]
        return taken

    def close(self):
        for fd in (self._to_browser, self._from_browser):
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def open_session(browser, user_dir, log_path):
    """Start the browser and attach to one page; retry once with --no-sandbox when it will not start without."""
    for no_sandbox in (False, True):
        log_file = open(log_path, "w+b")
        cdp = None
        try:
            cdp = Cdp(browser, user_dir, no_sandbox, log_file)
            target = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            session = cdp.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
            cdp.call("Page.enable", session=session)
            cdp.call("Network.enable", session=session)
            cdp.follow_targets(session)
            if no_sandbox:
                print("shoot.py: the browser would not start with its sandbox; started again with --no-sandbox", file=sys.stderr)
            return cdp, session
        except RuntimeError as e:
            if cdp:
                cdp.close()
            log_file.seek(0)
            said = log_file.read().decode(errors="replace")
            if no_sandbox or "sandbox" not in said.lower():
                last = [line.strip() for line in said.splitlines() if line.strip()]
                raise RuntimeError(f"{e}: {last[-1]}" if last else str(e)) from None
        finally:
            log_file.close()


def parse_size(text):
    m = re.fullmatch(r"(\d{2,5})x(\d{2,5})", text)
    if not m:
        raise ValueError(f"bad size {text!r}: write it as WIDTHxHEIGHT, for example 390x844")
    return int(m.group(1)), int(m.group(2))


def outside_requests(cdp, url):
    seen = []
    asks = [e.get("params", {}).get("request", {}).get("url", "") for e in cdp.take_events("Network.requestWillBeSent")]
    asks += [e.get("params", {}).get("url", "") for e in cdp.take_events("Network.webSocketCreated")]
    for asked in asks:
        if asked and unquote(asked.split("#")[0]) != unquote(url) and not asked.startswith(("data:", "blob:", "about:")) and asked not in seen:
            seen.append(asked)
    return seen


def leave_page(cdp, session, url, step_s):
    """Go to a blank page and return the outside requests made while the page was being left."""
    cdp.call("Page.navigate", {"url": BLANK}, session, step_s)
    cdp.wait_event("Page.loadEventFired", session, step_s)
    cdp.call("Runtime.evaluate", {"expression": f"new Promise(r => setTimeout(r, {LEAVE_SETTLE_MS}))", "awaitPromise": True, "returnByValue": True}, session, step_s)
    return outside_requests(cdp, url)


def watch_page(cdp, session, page, views, idle_ms=WATCH_IDLE_MS, step_s=WATCH_STEP_S):
    """Open one page in each (size, scheme) view. Return (every outside request it made, in order, why the watch stopped early or None).

    What the page asks for as it is left (a beacon as it unloads) counts for it. The requests seen before a hang, a navigation away or a closed page are kept:
    a page that asked for something outside has failed whatever happened next."""
    url = pathlib.Path(page).resolve().as_uri()
    found, why = [], None
    for number, ((w, h), scheme) in enumerate(views):
        try:
            left = leave_page(cdp, session, url, step_s)
            found += [u for u in left if number and u not in found]
            cdp.call("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False}, session, step_s)
            cdp.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": scheme}]}, session, step_s)
            cdp.call("Page.navigate", {"url": url}, session, step_s)
            try:
                cdp.wait_event("Page.loadEventFired", session, step_s)
            except RuntimeError:
                why = f"the page did not finish loading in {step_s} seconds"
            else:
                cdp.call("Runtime.evaluate", {"expression": f"new Promise(r => setTimeout(r, {idle_ms}))", "awaitPromise": True, "returnByValue": True}, session, step_s + idle_ms / 1000)
        except RuntimeError as e:
            why = (str(e).splitlines() or ["the browser stopped"])[0][:200]
        found += [u for u in outside_requests(cdp, url) if u not in found]
        if why:
            return found, why
    try:
        found += [u for u in leave_page(cdp, session, url, step_s) if u not in found]
    except RuntimeError as e:
        why = (str(e).splitlines() or ["the browser stopped"])[0][:200]
    return found, why


def render(cdp, session, url, shots):
    results = []
    for (w, h), scheme, path in shots:
        cdp.take_events("Network.requestWillBeSent")
        cdp.call("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False}, session)
        cdp.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": scheme}]}, session)
        cdp.call("Page.navigate", {"url": url}, session)
        cdp.wait_event("Page.loadEventFired", session)
        settle = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(document.documentElement.scrollWidth))))"
        scroll_w = cdp.call("Runtime.evaluate", {"expression": settle, "awaitPromise": True, "returnByValue": True}, session)["result"]["value"]
        data = cdp.call("Page.captureScreenshot", {"format": "png"}, session)["data"]
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))
        results.append((path, w, h, scheme, scroll_w > w, outside_requests(cdp, url)))
    return results


def cli(argv, stats):
    ap = ReasonParser(stats, prog="shoot.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("page", nargs="?")
    ap.add_argument("--out")
    ap.add_argument("--size", action="append")
    ap.add_argument("--scheme", choices=["light", "dark", "both"], default="both")
    ap.add_argument("--browser")
    ap.add_argument("--find", action="store_true")
    a = ap.parse_args(argv)

    def refuse(reason, message):
        stats["reason"] = reason
        print("shoot.py: " + message, file=sys.stderr)
        return 2

    browser, looked = find_browser(a.browser)
    if not browser:
        cause = why_none(looked)
        return refuse("no browser" + (": " + cause if cause else ""), "no headless browser found. Looked at:\n  " + "\n  ".join(looked) + "\nInstall one (for example `npx playwright install chromium`) or pass --browser PATH.")
    stats["browser"] = os.path.basename(browser)
    if a.find:
        print(browser)
        return 0
    if not a.page or not a.out:
        return refuse("missing argument", "give PAGE.html and --out DIR (or --find)")
    if not os.path.isfile(a.page):
        return refuse("page missing", f"no such file: {a.page}")
    try:
        sizes = [parse_size(s) for s in (a.size or DEFAULT_SIZES)]
    except ValueError as e:
        return refuse("bad size", str(e))
    schemes = ["light", "dark"] if a.scheme == "both" else [a.scheme]
    os.makedirs(a.out, exist_ok=True)
    stem = os.path.splitext(os.path.basename(a.page))[0]
    shots = [((w, h), s, os.path.join(a.out, f"{stem}-{w}x{h}-{s}.png")) for (w, h) in sizes for s in schemes]
    url = pathlib.Path(a.page).resolve().as_uri()
    scratch = tempfile.mkdtemp(prefix="shoot-")
    stats.update(shots=0, sideways=0)
    try:
        cdp, session = open_session(browser, os.path.join(scratch, "profile"), os.path.join(scratch, "browser.log"))
        try:
            for path, w, h, scheme, sideways, outside in render(cdp, session, url, shots):
                stats["shots"] += 1
                stats["sideways"] += sideways
                stats["outside"] = stats.get("outside", 0) + len(outside)
                print(f"ok {path} {w}x{h} {scheme}" + (" sideways scroll" if sideways else "") + "".join(f" outside request {u[:120]}" for u in outside))
        finally:
            cdp.close()
    except (RuntimeError, OSError, KeyError) as e:
        stats["cause"] = ((str(e) or type(e).__name__).splitlines() or [type(e).__name__])[0][:200]
        print(f"shoot.py: {stats['shots']} of {len(shots)} pictures made; stopped: {e}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(logged("shoot.py", "shoot", cli, sys.argv[1:]))
