#!/usr/bin/env python3
"""Inverted-pyramid tier labels on the standing rules: the parser, the checker and the lag report.

Every rule in the seat playbooks (dot_local/share/agent-harness/seats/*.md) and in the canonical instructions (canonical/instructions/AGENTS.md and
profile-personal.md) carries two tiers: `actual`, the layer that refuses a breach today, and `should_be`, the layer it ought to be at. Tiers are the pyramid in AGENTS.md:
1 codebase (API design, architecture), 2 static analysis (lints, types, tests, CI), 3 verification (a runtime hook, formal checks, System One), 4 prose (rules,
skills, AGENTS.md; a model reading it), 5 human review. A lower number is a stronger layer. `actual` is what refuses today, not what was meant to: a rule that only a model
reads is 4 however firmly it is worded. A rule tagged 1-3 names its enforcer, `path:line` in this repo, and the check fails when the path or line is not there. The gap
(`actual` worse than `should_be`) is the lag; `max_lag` in the sidecar is the number the check holds it under, and it is lowered by hand when rules improve.

What a unit is (one parser, `units()`, for every file): a block of text between blank lines or headings is split into
  - its intro lines (a paragraph, or the lines before a list), one unit;
  - each top-level list item (`- `, `1. `) with its indented continuation lines, one unit each;
  - each data row of a table, one unit each (the header and the separator row are not rules).
The `**Model:**` line and the Role paragraph of a seat are paragraphs, so they are units like any other.

Where the label lives (D3):
  - an inline tag at the end of the unit, `[tier: actual=4 should=3 id=S-LEAD-02 audit=L23 enf=path:line]` (audit and enf optional), in the seat files and in
    profile-personal.md, which are personal only and so change no work render;
  - the sidecar `seats/rule-tiers.json`, with the unit's whitespace-normalised full-text sha256, for AGENTS.md (it renders verbatim on the work profile, so an inline
    tag would change the work render and every harness's text) and for table rows (the table is read by tests that pin its text). Editing a sidecar rule's text anywhere
    changes its hash, so the entry is orphaned and the unit untagged: the check fails until someone re-labels it.

The check fails on: an untagged unit; an orphan sidecar entry; a duplicate or malformed id; a tier outside 1-5; `should_be` worse than `actual`; a tier 1-3 with no enforcer, or an
enforcer whose path or line is not there; an inline tag in a sidecar file; a note for an id nobody has; a required audit id (R16, L22, L23) missing from the unit that holds its
phrase; and a lag above `max_lag`.

    python3 tests/vouch/rule_tiers.py check            exit 1 and the problems when the check fails
    python3 tests/vouch/rule_tiers.py report [--log]   the matrix of actual by should_be, the lag and each lagging rule; --log appends one JSON line to the log below
Log: ${RULE_TIERS_LOG:-~/.local/state/agent-harness/rule-tiers.jsonl}, one line per `report --log`: {ts, total, lag, matrix}.
"""
import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BASE = "dot_local/share/agent-harness"
SIDECAR = "seats/rule-tiers.json"
INLINE_FILES = ("seats/builder.md", "seats/computer.md", "seats/coordinator.md", "seats/lead.md", "seats/planner.md", "seats/reviewer.md", "seats/scout.md",
                "canonical/instructions/profile-personal.md")
SIDECAR_FILES = ("canonical/instructions/AGENTS.md",)
REQUIRED_AUDITS = {"R16": ("Gemini 4 Hydrogen", "Swarm synthesis"), "L22": ("harness's question tool",), "L23": ("about 120 words",)}
TIERS = (1, 2, 3, 4, 5)
TAG = re.compile(r"\s*\[tier: ([^\]]*)\]\s*$")
ID = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+")
ITEM = re.compile(r"^(?:- |\d+\. )")
ENFORCER = re.compile(r"([^\s:]+):([0-9]+)")
KEYS = {"actual", "should", "id", "audit", "enf"}


class Unit:
    def __init__(self, file, kind, text, line, last):
        self.file, self.kind, self.line, self.last = file, kind, line, last  # line: 1-based first line; last: 0-based index of the last line holding the unit
        tag = TAG.search(text)
        self.tag = tag.group(1) if tag else None
        self.text = text[:tag.start()] if tag else text

    @property
    def sha(self):
        return hashlib.sha256(" ".join(self.text.split()).encode("utf-8")).hexdigest()

    def label(self):
        return "%s:%d %r" % (self.file, self.line, " ".join(self.text.split())[:60])


def units(file, text):
    """Every rule unit of one file's text (see the module docstring)."""
    lines = text.split("\n")
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.startswith("#"):
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j].strip() and not lines[j].startswith("#"):
            j += 1
        block = lines[i:j]
        if block[0].lstrip().startswith("|"):
            for k, row in enumerate(block):
                cells = [c.strip() for c in row.strip().strip("|").split("|")]
                if k == 0 or all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                    continue  # the header and the separator
                out.append(Unit(file, "table-row", row, i + k + 1, i + k))
        else:
            k = 0
            while k < len(block):
                start = k
                if ITEM.match(block[k]):
                    k += 1
                    while k < len(block) and not ITEM.match(block[k]) and block[k][:1] in (" ", "\t"):
                        k += 1
                    kind = "item"
                else:
                    while k < len(block) and not ITEM.match(block[k]):
                        k += 1
                    kind = "paragraph"
                out.append(Unit(file, kind, "\n".join(block[start:k]), i + start + 1, i + k - 1))
        i = j
    return out


def parse_tag(unit):
    """({key: value}, problem or None) for an inline tag."""
    found, problem = {}, None
    for token in unit.tag.split():
        key, _, value = token.partition("=")
        if key not in KEYS or not value or key in found:
            problem = "%s: tag token %r is not one of %s once" % (unit.label(), token, ", ".join(sorted(KEYS)))
        else:
            found[key] = value
    return found, problem


def load(repo):
    base = Path(repo) / BASE
    found = {}
    for name in INLINE_FILES + SIDECAR_FILES:
        found[name] = units(name, (base / name).read_text(encoding="utf-8"))
    sidecar = json.loads((base / SIDECAR).read_text(encoding="utf-8"))
    return found, sidecar


def records(repo):
    """([(id, file, label, actual, should, enforcer, audit)], [problems], sidecar) for every unit."""
    parsed, sidecar = load(repo)
    problems, rows = [], []
    entries = {}
    for entry in sidecar.get("rules", []):
        key = (entry.get("file"), entry.get("text_sha256"))
        if key in entries:
            problems.append("sidecar has two entries for the same text in %s (%s and %s)" % (key[0], entries[key].get("id"), entry.get("id")))
        entries[key] = entry
    used = set()
    for name, file_units in parsed.items():
        for unit in file_units:
            carried_by_sidecar = name in SIDECAR_FILES or unit.kind == "table-row"
            if carried_by_sidecar:
                if unit.tag:
                    problems.append("%s: an inline tag in a file the work profile renders verbatim or on a table row; it belongs in the sidecar" % unit.label())
                entry = entries.get((name, unit.sha))
                if entry is None:
                    problems.append("%s: no label (add a rule with text_sha256 %s to %s)" % (unit.label(), unit.sha, SIDECAR))
                    continue
                used.add((name, unit.sha))
                rows.append(dict(id=entry.get("id"), file=name, label=unit.label(), actual=entry.get("actual"), should=entry.get("should_be"),
                                 enforcer=entry.get("enforcer"), audit=entry.get("audit_id"), text=unit.text))
            else:
                if not unit.tag:
                    problems.append("%s: no tier tag (end the unit with [tier: actual=N should=N id=X-Y])" % unit.label())
                    continue
                fields, bad = parse_tag(unit)
                if bad:
                    problems.append(bad)
                try:
                    actual, should = int(fields.get("actual", "x")), int(fields.get("should", "x"))
                except ValueError:
                    problems.append("%s: actual and should must be numbers" % unit.label())
                    continue
                rows.append(dict(id=fields.get("id"), file=name, label=unit.label(), actual=actual, should=should, enforcer=fields.get("enf"),
                                 audit=fields.get("audit"), text=unit.text))
    for key, entry in entries.items():
        if key not in used:
            problems.append("sidecar rule %s is orphaned: no unit in %s has that text any more (it was edited or removed)" % (entry.get("id"), key[0]))
    return rows, problems, sidecar


def check_rows(repo, rows, sidecar):
    problems, seen = [], Counter()
    for row in rows:
        name = row["label"]
        seen[row["id"]] += 1
        if not isinstance(row["id"], str) or not ID.fullmatch(row["id"]):
            problems.append("%s: id %r must look like S-LEAD-02" % (name, row["id"]))
        if row["actual"] not in TIERS or row["should"] not in TIERS:
            problems.append("%s: tiers must be 1-5 (actual=%r should=%r)" % (name, row["actual"], row["should"]))
            continue
        if row["should"] > row["actual"]:
            problems.append("%s: the target (should=%d) is worse than today (actual=%d)" % (name, row["should"], row["actual"]))
        if row["actual"] <= 3:
            where = ENFORCER.fullmatch(row["enforcer"] or "")
            path = Path(repo) / where.group(1) if where else None
            if not where:
                problems.append("%s: actual=%d needs an enforcer, enf=path:line (a rule nothing refuses is tier 4)" % (name, row["actual"]))
            elif not path.is_file():
                problems.append("%s: enforcer %s: no such file" % (name, row["enforcer"]))
            elif not 1 <= int(where.group(2)) <= len(path.read_text(encoding="utf-8", errors="replace").split("\n")):
                problems.append("%s: enforcer %s: the file has no such line" % (name, row["enforcer"]))
    problems += ["id %s is used %d times" % (i, n) for i, n in seen.items() if n > 1]
    ids = set(seen)
    problems += ["a note names %s, which no rule has" % i for i in sorted(set(sidecar.get("notes", {})) - ids)]
    for audit, phrases in REQUIRED_AUDITS.items():
        for phrase in phrases:
            hits = [r for r in rows if phrase in r["text"]]
            if not hits:
                problems.append("audit %s: no unit holds %r any more (move the label with the text)" % (audit, phrase))
            for r in hits:
                if r["audit"] != audit:
                    problems.append("%s: holds %r, so it carries audit=%s" % (r["label"], phrase, audit))
    lag = lagging(rows)
    if len(lag) > sidecar.get("max_lag", 0):
        problems.append("lag is %d, above max_lag %d in %s: a rule's target moved away from its tier (or a new rule starts below its target)" % (len(lag), sidecar.get("max_lag", 0), SIDECAR))
    return problems


def lagging(rows):
    return [r for r in rows if r["actual"] in TIERS and r["should"] in TIERS and r["actual"] > r["should"]]


def check(repo=REPO):
    """The list of problems (empty when the labels are whole)."""
    rows, problems, sidecar = records(repo)
    return problems + check_rows(repo, rows, sidecar)


def matrix(rows):
    count = Counter((r["actual"], r["should"]) for r in rows)
    return {"%d>%d" % k: v for k, v in sorted(count.items())}


def report(repo=REPO, log=False):
    rows, problems, sidecar = records(repo)
    lag = lagging(rows)
    lines = ["rules: %d   lag (actual worse than should_be): %d   max_lag: %s" % (len(rows), len(lag), sidecar.get("max_lag"))]
    lines.append("actual>should_be: " + ", ".join("%s x%d" % kv for kv in matrix(rows).items()))
    lines += ["  lag  %s  actual=%d should=%d  %s" % (r["id"], r["actual"], r["should"], r["label"]) for r in lag]
    if lag and len(lag) < sidecar.get("max_lag", 0):
        lines.append("lag is below max_lag: lower max_lag in %s to %d" % (SIDECAR, len(lag)))
    if log:
        path = Path(os.environ.get("RULE_TIERS_LOG") or Path.home() / ".local/state/agent-harness/rule-tiers.jsonl")
        record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "total": len(rows), "lag": len(lag), "matrix": matrix(rows)}
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
    return "\n".join(lines)


def main(argv):
    if len(argv) >= 2 and argv[1] == "check":
        problems = check()
        print("\n".join(problems) if problems else "rule-tiers: every rule is labelled")
        return 1 if problems else 0
    if len(argv) >= 2 and argv[1] == "report":
        print(report(log="--log" in argv))
        return 0
    print(__doc__.split("\n\n")[-1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
