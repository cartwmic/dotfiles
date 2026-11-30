#!/usr/bin/env python3
"""Publishes one read-only page per view of the status page, from the same page file (page/status.html). No model, no prompt, no standard input.

Usage: publish-views.py [--views FILE] [--settings FILE] [--only ID ...]
       publish-views.py --render ID [--views FILE]
  (default)  for each view in views.json that is not `pending`, write the page file with that view's id in
             <meta name="status-view"> and run `page publish`: an update (--artifact) when the settings name a page for
             the view under "views", else a new page, whose id is then written into the settings file under "views".
             Page ids are never printed. Exit 0 all published; 1 one or more failed; 2 refused (no views file, unreadable
             settings file, no `page` command). views.json arrives with the feed change: until it is there, a run with no
             --views refuses with exit 2.
  --render   print that view's page to standard output and publish nothing (the page tests use it).
views.json is the skill's own (next to scripts/). Settings: ~/.config/status-page/settings.json (never committed).
The `page` command: $PAGE_BIN, else `page` on PATH, else $COORDINATOR_STATE_DIR/pane-bin/page. One log line per run and one per view (action `publish_view`: view id, result, exit), and one per `--render`, in the feed's log.
"""
import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from runlog import log_run  # noqa: E402

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(SKILL, "page", "status.html")
VIEW_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
META = '<meta name="status-view" content="">'
TITLE = "<title>Status</title>"
ADDRESS = re.compile(r"/a/([A-Za-z0-9_-]+)\s*$")
PUBLISH_SECONDS = 120


def default_settings():
    return os.path.join(os.path.expanduser("~"), ".config", "status-page", "settings.json")


def load_views(path):
    with open(path, encoding="utf-8") as f:
        views = json.load(f)["views"]
    for v in views:
        if not VIEW_ID.match(str(v.get("id", ""))):
            raise ValueError(f"view id {v.get('id')!r} is not lowercase letters, digits, - or _")
    return views


def render(view):
    """The page file with the view's id baked in. The page reads the id from the meta tag; nothing else changes."""
    with open(TEMPLATE, encoding="utf-8") as f:
        page = f.read()
    if page.count(META) != 1 or page.count(TITLE) != 1:
        raise ValueError("page/status.html has lost its status-view meta tag or its <title>")
    title = str(view.get("title") or view["id"])
    page = page.replace(META, f'<meta name="status-view" content="{html.escape(view["id"])}">')
    return page.replace(TITLE, f"<title>Status: {html.escape(title)}</title>")


def page_bin():
    if os.environ.get("PAGE_BIN"):
        return os.environ["PAGE_BIN"]
    found = shutil.which("page")
    if found:
        return found
    state = os.environ.get("COORDINATOR_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".local", "share", "coordinator")
    path = os.path.join(state, "pane-bin", "page")
    return path if os.access(path, os.X_OK) else None


def read_settings(path):
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(saved, dict):
        raise ValueError("the settings file is not a JSON object")
    return saved


def write_settings(path, saved):
    """Atomic, owner-only: the file holds page ids."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".settings-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(saved, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def hide_ids(text):
    """Output of `page publish` with page addresses and ids taken out, for an error message."""
    text = re.sub(r"https?://\S+", "<address>", text)
    return re.sub(r"\b[0-9a-f]{16,}\b", "<id>", text)


def log_view(vid, result, code, **more):
    """One record per view for a publish run: which view, what happened, the exit it caused. Never a page id."""
    log_run("publish-views.py", "publish_view", "failed" if result == "failed" else "ok", view=vid, result=result, exit=code, **more)


def publish(views, settings_path, only):
    pb = page_bin()
    if not pb:
        print("publish-views: no `page` command (set PAGE_BIN)", file=sys.stderr)
        return 2, {"outcome": "refused", "reason": "no page command"}
    saved = read_settings(settings_path)
    counts = {"created": 0, "updated": 0, "failed": 0, "skipped": 0}
    with tempfile.TemporaryDirectory(prefix="status-views-") as tmp:
        for v in views:
            vid = v["id"]
            if only and vid not in only:
                continue
            if v.get("pending"):
                print(f"{vid}: skipped, pending (its command does not exist yet)")
                counts["skipped"] += 1
                log_view(vid, "skipped", 0, reason="pending")
                continue
            path = os.path.join(tmp, f"{vid}.html")
            with open(path, "w", encoding="utf-8") as f:
                f.write(render(v))
            known = (saved.get("views") or {}).get(vid)
            argv = [pb, "publish", path, "--artifact", known] if known else [pb, "publish", path, "--title", f"Status: {v.get('title') or vid}"]
            try:
                r = subprocess.run(argv, capture_output=True, text=True, timeout=PUBLISH_SECONDS, stdin=subprocess.DEVNULL)
                code, out = r.returncode, (r.stdout or "") + (r.stderr or "")
            except (OSError, subprocess.TimeoutExpired) as e:
                code, out = 1, str(e)
            if code != 0:
                tail = hide_ids(out.strip().splitlines()[-1] if out.strip() else "no output")
                print(f"{vid}: failed (exit {code}): {tail}")
                counts["failed"] += 1
                log_view(vid, "failed", 1, reason="page publish", publish_exit=code)
                continue
            if known:
                print(f"{vid}: updated")
                counts["updated"] += 1
                log_view(vid, "updated", 0)
                continue
            lines = (r.stdout or "").strip().splitlines()
            m = ADDRESS.search(lines[-1]) if lines else None
            if not m:
                print(f"{vid}: published, but its page id could not be read from `page publish`; add it to the settings under \"views\" by hand")
                counts["failed"] += 1
                log_view(vid, "failed", 1, reason="no page id in the output")
                continue
            saved = read_settings(settings_path)  # read again: another writer may have changed it meanwhile
            saved.setdefault("views", {})[vid] = m.group(1)
            write_settings(settings_path, saved)
            print(f'{vid}: created; its page id is now in the settings file under "views" (not shown)')
            counts["created"] += 1
            log_view(vid, "created", 0)
    return (1 if counts["failed"] else 0), {"outcome": "failed" if counts["failed"] else "ok", **counts}


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--views", default=os.path.join(SKILL, "views.json"))
    ap.add_argument("--settings", default=default_settings())
    ap.add_argument("--only", nargs="+")
    ap.add_argument("--render", metavar="ID")
    a = ap.parse_args(argv)
    try:
        views = load_views(a.views)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"publish-views: cannot read the views file: {e}", file=sys.stderr)
        log_run("publish-views.py", "render" if a.render else "publish", "refused", exit=2, reason="views file")
        return 2
    if a.render:
        view = next((v for v in views if v["id"] == a.render), None)
        if not view:
            print(f"publish-views: no view {a.render!r} in the views file", file=sys.stderr)
            log_run("publish-views.py", "render", "refused", view=a.render, exit=2, reason="no such view")
            return 2
        sys.stdout.write(render(view))
        log_run("publish-views.py", "render", "ok", view=a.render, exit=0)
        return 0
    try:
        read_settings(a.settings)
    except (ValueError, OSError) as e:
        print(f"publish-views: cannot read the settings file: {e}", file=sys.stderr)
        log_run("publish-views.py", "publish", "refused", exit=2, reason="settings file")
        return 2
    code, numbers = publish(views, a.settings, set(a.only or ()))
    log_run("publish-views.py", "publish", numbers.pop("outcome"), exit=code, views=len(views), **numbers)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
