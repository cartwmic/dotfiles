#!/usr/bin/env python3
"""render-bar-table.py [--check] [--bars FILE] [--target FILE]: render the bar table in profile-personal.md from seats/bars.json.

seats/bars.json is the one bar table. The markdown table under `## Bar table` is a copy for people and agents to read; this script rewrites that
table block (the contiguous `|` rows) from the data and touches nothing else, so the text of every row stays what the rule-tier sidecar hashes.
With --check it changes nothing and exits 1 when the table has drifted from the data (CI runs it through tests/t3-workflows/test_bars.py).

The remote normalisation and first-match lookup here are the Python twin of dot_local/share/agent-harness/seats/load-bars.ts; test_bars.py runs one
fixture of remotes through both and fails when they disagree.

Exit 0 clean (or rewritten), 1 drifted (--check), 2 bad input.
"""
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_BARS = REPO / "dot_local/share/agent-harness/seats/bars.json"
DEFAULT_TARGET = REPO / "dot_local/share/agent-harness/canonical/instructions/profile-personal.md"
HEADING = "## Bar table"


def normalize_remote(remote):
    """One spelling for every way git writes a remote (the same steps, in the same order, as normalizeRemote in load-bars.ts)."""
    r = str(remote).strip()
    scheme = re.match(r"(?i)(https?|ssh)://", r) is not None
    r = re.sub(r"(?i)^(https?|ssh)://", "", r)
    r = re.sub(r"^[^/@]+@", "", r)
    if scheme:
        r = re.sub(r"^([^/:]+):\d+(?=/|$)", r"\1", r)
    else:
        r = re.sub(r"^([^/:]+):([^/].*)$", r"\1/\2", r)
    r = re.sub(r"/+$", "", r)
    r = re.sub(r"\.git$", "", r)
    r = re.sub(r"/+$", "", r)
    host, slash, rest = r.partition("/")
    return host.lower() + slash + rest


def _glob(pattern):
    return re.compile("^" + ".*".join(re.escape(p) for p in pattern.split("*")) + "$")


def resolve_bar(rows, remote):
    """First match wins; `*` matches anything, `/` included. None when no row matches."""
    norm = normalize_remote(remote)
    if not norm:
        return None
    for row in rows:
        for pattern in row["remotes"]:
            if _glob(normalize_remote(pattern)).match(norm):
                return row["bar"]
    return None


def repo_slug(remote):
    parts = [p for p in normalize_remote(remote).split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 3 else "/".join(parts[1:]) or "/".join(parts)


def load_bars(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit("render-bar-table: cannot read %s: %s" % (path, exc))
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SystemExit("render-bar-table: %s needs a non-empty rows list" % path)
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not row.get("remotes") or row.get("bar") not in ("personal", "shared"):
            raise SystemExit("render-bar-table: rows[%d] needs remotes and a bar of personal or shared" % i)
    return rows


def table_lines(rows):
    out = ["| Remote | Bar |", "|---|---|"]
    for row in rows:
        out.append("| %s | %s |" % (", ".join("`%s`" % r for r in row["remotes"]), row["bar"]))
    return out


def render(text, rows):
    """`text` with the table block under the Bar table heading replaced. Raises ValueError when the heading or the table is missing."""
    lines = text.split("\n")
    try:
        head = next(i for i, l in enumerate(lines) if l.strip() == HEADING)
    except StopIteration:
        raise ValueError("no `%s` heading" % HEADING)
    start = next((i for i in range(head + 1, len(lines)) if lines[i].lstrip().startswith("|")), None)
    if start is None:
        raise ValueError("no table under `%s`" % HEADING)
    end = start
    while end < len(lines) and lines[end].lstrip().startswith("|"):
        end += 1
    return "\n".join(lines[:start] + table_lines(rows) + lines[end:])


def main(argv):
    check = "--check" in argv
    args = [a for a in argv if a != "--check"]
    bars, target = DEFAULT_BARS, DEFAULT_TARGET
    while args:
        flag = args.pop(0)
        if flag in ("--bars", "--target") and args:
            value = Path(args.pop(0))
            bars, target = (value, target) if flag == "--bars" else (bars, value)
        else:
            print(__doc__, file=sys.stderr)
            return 2
    rows = load_bars(bars)
    try:
        text = target.read_text(encoding="utf-8")
        rendered = render(text, rows)
    except (OSError, ValueError) as exc:
        print("render-bar-table: %s: %s" % (target, exc), file=sys.stderr)
        return 2
    if rendered == text:
        print("render-bar-table: %s matches %s" % (target.name, bars.name))
        return 0
    if check:
        print("render-bar-table: the bar table in %s has drifted from %s; run python3 scripts/render-bar-table.py" % (target, bars), file=sys.stderr)
        return 1
    target.write_text(rendered, encoding="utf-8")
    print("render-bar-table: rewrote the table in %s" % target)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
