"""Library (no command line): the "Repairs" items of a vouch reader's report, with their severity tags, line cites and conflicts.

Used by check_verdict.py (the severity gate) and, through its `--items` mode, by the vouch workflow (the repairer's brief, the lineage log).
Stdlib only. The reader tags each item [MATERIAL] or [TRIVIAL]; an item with neither tag is `untagged` and counts as MATERIAL everywhere (fail closed).
  parse_report(text)        -> {"section": bool, "empty": bool, "items": [item, ...]}
  find_conflicts(by_check)  -> [conflict, ...]  two checks asking for different text for one place (only items written as Change "old" to "new")
  summarize(by_check)       -> counts, cells, and `colocated` set on every TRIVIAL item
An item is {"index", "text", "severity" (material|trivial|untagged), "lines" [int], "change" ({"old","new"} or None)}.
"""
import difflib
import os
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


# --- exact changes and own-file cites, for repair_scope.py (the code that applies a reader's `Change "old" to "new"` itself) ---
# Nothing above this line is edited: `_item`, `parse_report`, `find_conflicts` and `summarize` decide what the severity gate and the old repair brief read, so `repair: "agent"` is unchanged.
_OPEN = "\"“`"
_CLOSERS = {'"': '"”', "“": '"”', "`": "`"}
_OWN = {'"': '"“”', "“": '"“”', "`": "`"}
_CHANGE_AT = re.compile(r"\bchange\b\s+([\"“`])", re.I)
_AFTER_NEW = " \t\r\n.,;:)]*"
_NOT_OURS = {"evidence", "source", "sources", "context", "reference", "brief", "diff", "log", "pr", "issue", "thread", "spec", "doc", "document"}
_LABEL = re.compile(r"\b(?:Evidence|Source)s?:", re.I)
_FILELIKE = re.compile(r"\S+\.[A-Za-z0-9]{1,8}")
_OF = re.compile(r"\s*(?:of|in)\s+[`\"'(]*(\S+)", re.I)


def parse_changes(text):
    """Every `Change "old" to "new"` clause of an item, in order: [{"old", "new", "clean", "start"}].
    `change` is matched in any case. Delimiters are matched (`"` or `“` closes with `"` or `”`; a backtick closes with a backtick). `old` runs to the first closing delimiter followed
    by `to` and an opening delimiter; `new` runs to the first closing delimiter followed by white space, the end or one of `. , ; : ) ] *`, and may be empty.
    `clean` is False when `old` or `new` holds its own delimiter, when the rest of the sentence after `new` holds another one (a mis-closed "`a`, `b`"), or when the clause does not close."""
    out = []
    pos = 0
    while True:
        m = _CHANGE_AT.search(text, pos)
        if not m:
            return out
        start = m.start()
        o_open = m.group(1)
        old_from = m.end()
        pair = re.compile("[" + re.escape(_CLOSERS[o_open]) + r"]\s+to\s+([\"“`])", re.I)
        t = pair.search(text, old_from)
        if not t:
            out.append({"old": text[old_from:].split("\n")[0], "new": "", "clean": False, "start": start})
            pos = old_from
            continue
        old = text[old_from : t.start()]
        n_open = t.group(1)
        new_from = t.end()
        closers = _CLOSERS[n_open]
        end = None
        for k in range(new_from, len(text)):
            if text[k] in closers and (k + 1 >= len(text) or text[k + 1] in _AFTER_NEW):
                end = k
                break
        if end is None:
            out.append({"old": old, "new": text[new_from:], "clean": False, "start": start})
            pos = new_from
            continue
        new = text[new_from:end]
        clean = not any(c in old for c in _OWN[o_open]) and not any(c in new for c in _OWN[n_open])
        tail = text[end + 1 :]
        tail = re.split(r"\n|\.\s|\bchange\b\s+[\"“`]", tail, maxsplit=1, flags=re.I)[0]
        if any(c in tail for c in _OWN[n_open]):
            clean = False
        out.append({"old": old, "new": new, "clean": clean, "start": start})
        pos = end + 1


def file_lines(text, own_names):
    """The line cites of an item that name a line of the file being vouched: `_cites` minus the cites of another document.
    Dropped: a cite whose word before it is evidence, source, context, reference, brief, diff, log, PR, issue, thread, spec, doc or document; a cite followed by `of|in <file name>` where the name
    is not one of `own_names`; a cite after an `Evidence:` or `Source:` label on its own physical line (the text before the label is kept). Kept: `report line N`, `page line N`, and `line N of <own name>`."""
    own = {os.path.basename(n) for n in own_names}
    lines = []
    row_start = 0
    for m in CITE.finditer(text):
        row_start = text.rfind("\n", 0, m.start()) + 1
        before = text[: m.start()].split()
        prev = before[-1] if before else ""
        word = re.sub(r"[^a-z]", "", prev.lower())
        bare = prev.strip("`'\"(),:;")
        if bare and (FILEISH.fullmatch(bare) or "/" in bare) and os.path.basename(bare) not in own:
            continue
        if word in _NOT_OURS:
            continue
        of = _OF.match(text, m.end())
        if of:
            token = of.group(1).strip("`'\"),.;:")
            if _FILELIKE.fullmatch(token) and os.path.basename(token) not in own:
                continue
        if _LABEL.search(text[row_start : m.start()]):
            continue
        for s in SPAN.finditer(m.group(1)):
            a = int(s.group(1))
            b = int(s.group(2)) if s.group(2) else a
            if b < a or b - a >= MAX_RANGE:
                b = a if b < a else a + MAX_RANGE - 1
            lines.extend(range(a, b + 1))
    return sorted(set(lines))
