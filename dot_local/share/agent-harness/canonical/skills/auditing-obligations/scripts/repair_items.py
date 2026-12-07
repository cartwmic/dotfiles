"""Library (no command line): the "Repairs" items of a vouch reader's report, with their severity tags, line cites and conflicts.

Used by check_verdict.py (the severity gate) and, through its `--items` mode, by the vouch workflow (the repairer's brief, the lineage log).
Stdlib only. The reader tags each item [MATERIAL] or [TRIVIAL]; an item with neither tag is `untagged` and counts as MATERIAL everywhere (fail closed).
  parse_report(text)        -> {"section": bool, "empty": bool, "items": [item, ...]}
  find_conflicts(by_check)  -> [conflict, ...]  two checks asking for different text for one place (only items written as Change "old" to "new")
  summarize(by_check)       -> counts, cells, and `colocated` set on every TRIVIAL item
An item is {"index", "text", "severity" (material|trivial|untagged), "lines" [int], "change" ({"old","new"} or None)}.
"""
import difflib
import re

HEADING = re.compile(r"^\s{0,3}(#{1,6}\s*)?\**Repairs\**\s*(\([^)]*\))?\s*(:\**\s*(.*))?$", re.I)
ITEM = re.compile(r"^\s{0,3}\d+[.)]\s")
MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
# Plain-text labels that end the section (what the real reports use after their list). A label cuts only at column 0: an indented "Note:" is an item's own words, and a cut there
# would drop the items after it (fail open). Past a cut, an item tagged [MATERIAL] still counts (see parse_report).
LABEL = re.compile(r"^\**(Non-blocking notes?|Drift|Not repairs|Notes?|Observations?|Summary|Verdict)\**\s*($|[(:])", re.I)
TAG = re.compile(r"\[(MATERIAL|TRIVIAL)\]", re.I)
CITE = re.compile(r"\blines?\s+(\d+(?:\s*[-–—]\s*\d+)?(?:\s*(?:,|and|&)\s*\d+(?:\s*[-–—]\s*\d+)?)*)", re.I)
SPAN = re.compile(r"(\d+)(?:\s*[-–—]\s*(\d+))?")
CHANGE = re.compile(r"Change\s+[\"“`](.+?)[\"”`]\s+to\s+[\"“`](.+?)[\"”`]", re.S)
FILEISH = re.compile(r"\S+\.\w{1,6}")
MAX_RANGE = 20


def _severity(text):
    found = {m.group(1).upper() for m in TAG.finditer(text[:80])}
    if "MATERIAL" in found:
        return "material"
    if "TRIVIAL" in found:
        return "trivial"
    return "untagged"


def _cites(text):
    lines = []
    for m in CITE.finditer(text):
        before = text[: m.start()].split()
        prev = before[-1] if before else ""
        if prev and (FILEISH.fullmatch(prev) or "/" in prev):
            continue  # "ci-par.py line 69": a line of another file
        for s in SPAN.finditer(m.group(1)):
            a = int(s.group(1))
            b = int(s.group(2)) if s.group(2) else a
            if b < a or b - a >= MAX_RANGE:
                b = a if b < a else a + MAX_RANGE - 1
            lines.extend(range(a, b + 1))
    return sorted(set(lines))


def _item(index, text):
    ch = CHANGE.search(text)
    return {
        "index": index,
        "text": text.strip(),
        "severity": _severity(text),
        "lines": _cites(text),
        "change": {"old": ch.group(1), "new": ch.group(2)} if ch else None,
    }


def parse_report(text):
    """The numbered items of the Repairs section. `section` is False when there is no Repairs heading; `empty` when the reader wrote `none`."""
    rows = text.splitlines()
    start = None
    inline = ""
    for i, row in enumerate(rows):
        m = HEADING.match(row)
        if m:
            start = i
            inline = (m.group(4) or "").strip().lstrip("*").strip()
            break
    if start is None:
        return {"section": False, "empty": False, "items": []}
    if inline.lower().startswith("none"):
        return {"section": True, "empty": True, "items": []}
    raw = []
    first = True
    cut = None
    for j, row in enumerate(rows[start + 1 :], start + 1):
        if MD_HEADING.match(row):
            break
        if not ITEM.match(row) and LABEL.match(row):
            cut = j
            break
        if first and row.strip():
            first = False
            if not ITEM.match(row) and row.strip().lower().lstrip("*_ ").startswith("none") and not raw:
                return {"section": True, "empty": True, "items": []}
        if ITEM.match(row):
            raw.append(ITEM.sub("", row, count=1))
        elif raw and row.strip():
            raw[-1] += "\n" + row
    if cut is not None:
        # Fail closed: a numbered item after the label that the reader tagged [MATERIAL] is a repair, not a note.
        tail = []
        for row in rows[cut + 1 :]:
            if MD_HEADING.match(row):
                break
            if ITEM.match(row):
                tail.append(ITEM.sub("", row, count=1))
            elif tail and row.strip():
                tail[-1] += "\n" + row
        raw.extend(t for t in tail if _severity(t) == "material")
    return {"section": True, "empty": False, "items": [_item(n + 1, t) for n, t in enumerate(raw)]}


def _overlap(a, b):
    if a == b or a in b or b in a:
        return True
    shorter = min(len(a), len(b))
    block = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b)).size
    return shorter > 0 and block >= 0.6 * shorter


def _smallness(change):
    return difflib.SequenceMatcher(None, change["old"], change["new"], autojunk=False).ratio()


def find_conflicts(by_check):
    """Two items of different checks, both material or untagged, citing one line, both written as Change "old" to "new", old texts overlapping, new texts different."""
    flat = [(c, it) for c, items in sorted(by_check.items()) for it in items if it["severity"] != "trivial" and it["change"] and it["lines"]]
    out = []
    for i, (ca, a) in enumerate(flat):
        for cb, b in flat[i + 1 :]:
            if ca == cb or a["change"]["new"] == b["change"]["new"] or not _overlap(a["change"]["old"], b["change"]["old"]):
                continue
            shared = sorted(set(a["lines"]) & set(b["lines"]))
            if not shared:
                continue
            smaller_a = _smallness(a["change"]) >= _smallness(b["change"])
            out.append({
                "line": shared[0],
                "a": {"check": ca, "index": a["index"], "old": a["change"]["old"], "new": a["change"]["new"]},
                "b": {"check": cb, "index": b["index"], "old": b["change"]["old"], "new": b["change"]["new"]},
                "smaller": "a" if smaller_a else "b",
            })
    return out


def summarize(by_check):
    """Counts and cells over {check: [item]}; sets `colocated` on every TRIVIAL item (a material or untagged item of any check cites a common line)."""
    hot = set()
    for items in by_check.values():
        for it in items:
            if it["severity"] != "trivial":
                hot.update(it["lines"])
    material = trivial = untagged = 0
    cells = set()
    for items in by_check.values():
        for it in items:
            if it["severity"] == "trivial":
                trivial += 1
                it["colocated"] = bool(set(it["lines"]) & hot)
            else:
                material += 1
                untagged += it["severity"] == "untagged"
                it["colocated"] = False
                cells.update(it["lines"])
    return {"material": material, "trivial": trivial, "untagged": untagged, "cells": sorted(cells), "conflicts": find_conflicts(by_check)}


def one_line(text, limit=160):
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def lines_label(item):
    return ",".join(f"L{n}" for n in item["lines"]) or "-"
