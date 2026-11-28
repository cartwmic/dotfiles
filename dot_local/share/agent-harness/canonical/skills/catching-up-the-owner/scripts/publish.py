#!/usr/bin/env python3
"""Publish a page on the owner's page service (shartifacts) once, and print the link to it.

Usage: publish.py PAGE.md --title TITLE [--kind markdown] [--base URL]
Sends one request to `BASE/api/artifacts` with only the kind, title and text of the page (no share option, so the page stays private to the service), then
reads `BASE/view/<id>` once to confirm the page is there. It needs no sign-in and holds no secret. `--base` defaults to the page service's address; a test gives
the address of a fake one. Prints the link `BASE/view/<id>` on success and nothing else. It never retries: a second run would publish a second page.
Exit codes: 0 published and readable, link printed; 1 the service refused, could not be reached, or did not show the page (nothing is claimed, no link is printed);
2 bad input (unreadable page).
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402

BASE = "https://shartifacts.internal.cartwmic.com"


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="publish.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("page")
    ap.add_argument("--title", required=True)
    ap.add_argument("--kind", default="markdown")
    ap.add_argument("--base", default=BASE)
    a = ap.parse_args(argv)
    stats["folder"] = os.path.dirname(os.path.abspath(a.page))
    try:
        content = open(a.page, encoding="utf-8").read()
    except OSError as e:
        stats["reason"] = "unreadable page"
        print(f"publish.py: {e}", file=sys.stderr)
        return 2
    base = a.base.rstrip("/")
    body = json.dumps({"kind": a.kind, "title": a.title, "content": content}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(base + "/api/artifacts", data=body, headers={"Content-Type": "application/json"}, method="POST"), timeout=30) as r:
            page_id = json.load(r)["id"]
        with urllib.request.urlopen(f"{base}/view/{page_id}", timeout=30):
            pass
    except (OSError, ValueError, KeyError, urllib.error.URLError) as e:
        stats["why"] = type(e).__name__
        print(f"publish.py: not published: {e}", file=sys.stderr)
        return 1
    stats.update(bytes=len(body), page=page_id)
    print(f"{base}/view/{page_id}")
    return 0


if __name__ == "__main__":
    sys.exit(logged("publish.py", "publish", cli, sys.argv[1:]))
