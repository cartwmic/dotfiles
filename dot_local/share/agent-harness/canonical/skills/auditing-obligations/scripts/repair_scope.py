#!/usr/bin/env python3
"""Repair only what a reader flagged: code applies the readers' exact changes, sends the rest to a repairer, and puts back any edit the repairer made on a line no item cites.

Usage: repair_scope.py plan  --file F --source SRC --reports R [R ...] --failed a,b --lacking c --pre PRE --out PLAN.json
       repair_scope.py scope --file F --pre PRE --plan PLAN.json [--result RESULT.md]
       repair_scope.py confirm --pre ASREAD --post CANDIDATE --list LINES.md
       repair_scope.py confirm --pre ASREAD --post CANDIDATE --file F --plan PLAN.json --verdicts SECOND-READ.md [--brief-in B --brief OUT] [--result-in R --result OUT]
`plan` reads the readers' reports (repair_items.parse_report, one parser) for the failed and lacking checks. A MATERIAL or untagged item of a precision or facts check (and a TRIVIAL one that
shares a line with such an item) written as Change "old" to "new" is applied by code, on its cited line, when the clause is clean, `new` has no newline and `old` occurs exactly once on the
cited lines; a recall item is never applied by code. Everything else that cites a line goes to the repairer as an `agent_item` (a recall item with no line goes there only when it names a heading
of the file); an item with no cite is listed and sent to nobody. A conflict loser named by repair_items.find_conflicts is skipped. SRC is the archived copy of FILE as the readers read it:
all work starts from it, so a second run applies nothing twice. F gets the result and PRE a copy of it (the file as it stands before the repairer). Prints the plan as one JSON line and writes PLAN.json.
`scope` compares F with PRE after the repairer. A change on a line that no agent item cites (an insertion counts only next to a cited line or at a heading anchor of a recall item) is put back
from PRE; `unapplied` names the items whose `new` text is not on their cited lines afterwards. Prints one JSON line and writes RESULT.md when asked. It runs whether or not a repairer ran.
`confirm` is the second read's other half (vouch.ts, `secondRead`, default off). ASREAD is the file as the readers read it; CANDIDATE is the file after `scope` (the repairer's and code's changes together). Every changed line
has a key: `Line N` (N = the as-read line number) for a replaced or deleted line, and `After line N` (0 = the top) for an inserted block, also for the extra lines of a replace that adds lines. `--list` writes those keys, one per line.
A fresh reader writes SECOND-READ.md, one row per key: `Line N: CONFIRMED` or `Line N: WITHDRAW <reason>` (`After line N: ...` for an insert); the row is read as `^\\s*[-*]?\\s*(Line|After line)\\s+(\\d+)\\s*:\\s*(\\S+)`, only `*` and
backticks are stripped around the word, and the reason is never read. It fails closed: a key with no row, any word but CONFIRMED, or one non-CONFIRMED row among duplicates withdraws the change. A replace that adds lines, a delete and a replace of unequal size are
one block: kept only when every key of the block is CONFIRMED, else the whole block goes back to its as-read bytes. Code writes FILE: it calls `rebuild(ASREAD, CANDIDATE, confirmed lines, confirmed inserts, adjacent=False)` (`adjacent=False` is the new
argument: an insert is no longer kept just because a neighbouring line is allowed, so an added block cannot ride in next to a confirmed line), then appends one list at the end of the file: a blank line, then one bullet per withdrawn line, in fixed words by the
check that raised it ("Line N: a reader said part of this line does not stand. The correction did not pass a second read. Not checked." for precision or facts; "... something is missing here. The addition did not pass a second read. Not checked." for recall; a line
cited by both gets the first). N is the line number in the final file (an insert's N is the final number of the line it would have followed; the top is Line 1). `confirm` reads only its inputs, never FILE, so a repeat run gives the same bytes. With --brief-in, every item
that cites a withdrawn line moves out of "Applied by code" and "Sent to the repairer" into a new section "Withdrawn at the second read: not to be applied" (item and final-file line numbers only), written to --brief; with --result-in, the `Unapplied` row loses those
items and a `Withdrawn at the second read` row is added. Prints one JSON line: judged (keys), confirmed, withdrawn (keys), withdrawn_lines (sorted final-file numbers), no_verdict (keys with no row), withdrawn_items, keys. No verdict file, or a brief it cannot parse: exit 2, FILE untouched.
Exit codes: 0 done; 2 bad usage, an unreadable input, or FILE is neither SRC nor the result already computed ("file changed since it was read"). Lines are split on \\n, as the numbered copy counts them.
"""
import argparse
import difflib
import json
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from logged import logged  # noqa: E402
import repair_items  # noqa: E402

APPLY_ORDER = ("precision", "facts")
REPORT = re.compile(r"^(recall|precision|facts)-r\d+\.md$")
HEADING_LINE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
LIVE = re.compile(r"Live state read at\s*:?\**\s*:?\s*(.+)", re.I)
PATHISH = re.compile(r"[\w./~-]*[/.][\w./~-]*\w")
MIN_HEADING = 6


class Refused(Exception):
    pass


def read_bytes(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError as e:
        raise Refused(f"cannot read {path}: {e.strerror or e}")


def split_lines(data):
    return data.decode("utf-8", "surrogateescape").split("\n")


def join_lines(lines):
    return "\n".join(lines).encode("utf-8", "surrogateescape")


def write_replace(path, data):
    """Temp file in the same folder, then os.replace, mode kept."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".repair-scope-", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def names(csv):
    return [x for x in (csv or "").split(",") if x.strip()]


def live_state(lines):
    for row in lines:
        m = LIVE.search(row)
        if m:
            v = m.group(1).strip().strip("*`_ ").strip()
            for cut in (" (", " — ", "; "):
                if cut in v:
                    v = v.split(cut, 1)[0]
            return v.strip()[:80]
    return ""


def headings(lines):
    out = []
    for n, row in enumerate(lines, 1):
        m = HEADING_LINE.match(row)
        if m:
            out.append((n, len(m.group(1)), m.group(2).strip()))
    return out


def anchor_for(text, lines):
    """For a recall item with no line: the one heading of the file (6+ characters, unique) that the item's text holds; its line and the last non-blank line of its section. None when there is none."""
    found = []
    allh = headings(lines)
    low = text.lower()
    for n, level, title in allh:
        if len(title) < MIN_HEADING or low.count(title.lower()) == 0:
            continue
        if sum(1 for _, _, t in allh if t.lower() == title.lower()) != 1:
            continue
        found.append((len(title), n, level))
    if not found:
        return None
    _, n, level = max(found)
    end = len(lines)
    for m, lv, _ in allh:
        if m > n and lv <= level:
            end = m - 1
            break
    last = n
    for k in range(n, end + 1):
        if lines[k - 1].strip():
            last = k
    return {"heading_line": n, "last_line": last}


def sources_of(text):
    got = []
    for row in text.splitlines():
        m = re.search(r"\b(?:Evidence|Sources?):\s*(.+)", row, re.I)
        if m:
            got.append(m.group(0).strip())
    for tok in PATHISH.findall(text):
        if tok not in got and not re.fullmatch(r"[\d.]+", tok):
            got.append(tok)
    return got[:20]


def occurrences(lines, cites, old):
    return sum(lines[n - 1].count(old) for n in cites if 1 <= n <= len(lines))


def replace_once(lines, cites, old, new):
    for n in cites:
        if 1 <= n <= len(lines) and old in lines[n - 1]:
            lines[n - 1] = lines[n - 1].replace(old, new, 1)
            return


def build_plan(a):
    file_data = read_bytes(a.file)
    src_data = read_bytes(a.source)
    src = split_lines(src_data)
    own = {os.path.basename(a.file), os.path.basename(a.file) + ".numbered"}
    failed, lacking = names(a.failed), names(a.lacking)
    live = failed + [c for c in lacking if c not in failed]
    by_check, report_of = {}, {}
    for path in a.reports:
        m = REPORT.match(os.path.basename(path))
        if not m or m.group(1) not in live:
            continue  # a passing check marks no line hot and wins no conflict
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        check = m.group(1)
        by_check[check] = repair_items.parse_report(text)["items"]
        report_of[check] = path
    unscoped = [c for c in failed if not by_check.get(c)]
    summary = repair_items.summarize(by_check)  # sets `colocated`; the conflicts are find_conflicts on today's `lines` and `change`
    losers = set()
    for k in summary["conflicts"]:
        loser = k["b"] if k["smaller"] == "a" else k["a"]
        losers.add((loser["check"], loser["index"]))

    lines = list(src)
    out = {"mechanical_applied": [], "agent_items": [], "allowed_lines": [], "insert_anchors": [], "conflict_skipped": [], "uncited": [], "not_applied_no_anchor": [],
           "already_applied": [], "unscoped_checks": unscoped, "checked": [], "live_state": live_state(src), "pre": a.pre}
    agent_checked = []

    def key(check, it):
        return {"check": check, "index": it["index"]}

    entries = []
    for check in sorted(by_check, key=lambda c: (APPLY_ORDER.index(c) if c in APPLY_ORDER else len(APPLY_ORDER), c)):
        for it in by_check[check]:
            if it["severity"] == "trivial" and not it.get("colocated"):
                continue
            entries.append((check, it))
    for check, it in entries:
        if (check, it["index"]) in losers:
            out["conflict_skipped"].append(key(check, it))
            continue
        clauses = repair_items.parse_changes(it["text"])
        clean = bool(clauses) and all(c["clean"] for c in clauses)
        cites = [n for n in repair_items.file_lines(it["text"], own) if 1 <= n <= len(src)]
        recall = check == "recall"
        anchor = None
        if not cites and not recall and clean:
            spans = []
            for c in clauses:
                if not c["old"]:
                    spans = []
                    break
                hit = [n for n, row in enumerate(src, 1) if c["old"] in row]
                if len(hit) != 1:
                    spans = []
                    break
                spans.append(hit[0])
            cites = sorted(set(spans))
        if not cites and recall:
            anchor = anchor_for(it["text"], src)
            if not anchor:
                out["not_applied_no_anchor"].append({**key(check, it), "text": it["text"]})
                continue
        if not cites and not recall:
            out["uncited"].append({**key(check, it), "text": it["text"]})
            continue
        item = {**key(check, it), "severity": it["severity"], "cites": cites, "text": it["text"], "sources": sources_of(it["text"]), "report": report_of.get(check, "")}
        if anchor:
            item["anchor"] = anchor
        why = "recall item: code never applies it" if recall else "no clean exact change" if not clean else ""
        if not recall and clean:
            ok = all(c["old"] and c["old"] != c["new"] and "\n" not in c["old"] and "\n" not in c["new"] for c in clauses)
            if ok:
                work = list(lines)
                for c in clauses:
                    if occurrences(work, cites, c["old"]) != 1:
                        ok = False
                        break
                    replace_once(work, cites, c["old"], c["new"])
                if ok:
                    lines = work
                    out["mechanical_applied"].append(key(check, it))
                    out["checked"].append({**key(check, it), "by": "code", "cites": cites, "clauses": [{"old": c["old"], "new": c["new"]} for c in clauses]})
                    continue
            why = "old is absent or ambiguous on the cited lines, or the change cannot be applied as written"
            if len(clauses) == 1 and clauses[0]["new"] and clauses[0]["old"] != clauses[0]["new"]:
                c = clauses[0]
                if occurrences(lines, cites, c["old"]) == 0 and occurrences(lines, cites, c["new"]) > 0:
                    out["already_applied"].append(key(check, it))
                    continue
        item["why"] = why
        out["agent_items"].append(item)
        if clean:
            agent_checked.append({**key(check, it), "by": "agent", "cites": cites, "clauses": [{"old": c["old"], "new": c["new"]} for c in clauses]})
    out["checked"].extend(agent_checked)
    allowed = set()
    for item in out["agent_items"]:
        allowed.update(item["cites"])
        if item.get("anchor"):
            out["insert_anchors"].extend([item["anchor"]["heading_line"], item["anchor"]["last_line"]])
    out["allowed_lines"] = sorted(allowed)
    out["insert_anchors"] = sorted(set(out["insert_anchors"]))
    result = join_lines(lines)
    if file_data != src_data and file_data != result:
        raise Refused("file changed since it was read: it is neither the archived copy nor the result already computed")
    if file_data != result:
        write_replace(a.file, result)
    write_replace(a.pre, result)
    return out


def run_plan(a, stats):
    try:
        out = build_plan(a)
    except Refused as e:
        stats["reason"] = str(e)[:200]
        print(f"repair_scope.py: {e}", file=sys.stderr)
        return 2
    text = json.dumps(out)
    try:
        write_replace(a.out, text.encode("utf-8"))
    except OSError as e:
        stats["reason"] = f"cannot write {a.out}"
        print(f"repair_scope.py: cannot write {a.out}: {e}", file=sys.stderr)
        return 2
    stats.update(mechanical_applied=len(out["mechanical_applied"]), agent_items=len(out["agent_items"]), conflict_skipped=len(out["conflict_skipped"]),
                 uncited=len(out["uncited"]), not_applied_no_anchor=len(out["not_applied_no_anchor"]), already_applied=len(out["already_applied"]), unscoped_checks=len(out["unscoped_checks"]))
    print(text)
    return 0


def insert_at(pre, i1):
    """The as-read line an insert follows (0 = the top). After the empty piece a final newline leaves, it follows the last real line."""
    return len(pre) - 1 if pre and pre[-1] == "" and i1 == len(pre) else i1


def rebuild(pre, post, allowed, anchors, adjacent=True):
    """The file as it should be: every change on an allowed line kept, every other change put back. Returns (lines, reverted [{kind, pre_line, lines, text, pre_lines, final_lines, after, final_at}]).
    `adjacent=True` (scope) keeps an insert next to an allowed line; `adjacent=False` (confirm) keeps an insert only when its own `After line N` is in `anchors`, and a replace that adds lines also needs `After line <its last line>` there.
    `pre_lines` and `final_lines` are the as-read and final-file numbers of the lines put back; `after` is the `After line N` key of a put-back insert (or of a put-back replace that added lines) and `final_at` its final-file number (0 = the top)."""
    sm = difflib.SequenceMatcher(None, pre, post, autojunk=False)
    out, reverted = [], []

    def ok(n):
        return n in allowed

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.extend(pre[i1:i2])
        elif tag == "replace":
            if i2 - i1 == j2 - j1:
                bad, bad_final = [], []
                for k in range(i2 - i1):
                    if ok(i1 + k + 1):
                        out.append(post[j1 + k])
                    else:
                        out.append(pre[i1 + k])
                        bad.append(i1 + k + 1)
                        bad_final.append(len(out))
                if bad:
                    reverted.append({"kind": "replace", "pre_line": i1 + 1, "lines": len(bad), "text": post[j1:j2][:5], "pre_lines": bad, "final_lines": bad_final, "after": None, "final_at": None})
            else:
                extra = j2 - j1 > i2 - i1
                if all(ok(n) for n in range(i1 + 1, i2 + 1)) and (adjacent or not extra or i2 in anchors):
                    out.extend(post[j1:j2])
                else:
                    first = len(out) + 1
                    out.extend(pre[i1:i2])
                    reverted.append({"kind": "replace", "pre_line": i1 + 1, "lines": max(i2 - i1, j2 - j1), "text": post[j1:j2][:5], "pre_lines": list(range(i1 + 1, i2 + 1)),
                                     "final_lines": list(range(first, first + i2 - i1)), "after": i2 if extra else None, "final_at": len(out) if extra else None})
        elif tag == "delete":
            if all(ok(n) for n in range(i1 + 1, i2 + 1)):
                continue
            first = len(out) + 1
            out.extend(pre[i1:i2])
            reverted.append({"kind": "delete", "pre_line": i1 + 1, "lines": i2 - i1, "text": pre[i1:i2][:5], "pre_lines": list(range(i1 + 1, i2 + 1)),
                             "final_lines": list(range(first, first + i2 - i1)), "after": None, "final_at": None})
        else:  # insert after pre line i1 (0 = before the first line)
            at = insert_at(pre, i1)
            if (ok(at) or ok(at + 1) or at in anchors) if adjacent else at in anchors:
                out.extend(post[j1:j2])
            else:
                reverted.append({"kind": "insert", "pre_line": at, "lines": j2 - j1, "text": post[j1:j2][:5], "pre_lines": [], "final_lines": [], "after": at,
                                 "final_at": len(out) - (1 if at != i1 else 0)})
    return out, reverted


def region_of(pre, final, cites):
    """The lines of `final` that stand where the cited pre lines stood: through equal, replace and delete blocks, plus an insert right before or after a cited line."""
    sm = difflib.SequenceMatcher(None, pre, final, autojunk=False)
    out = []
    wanted = set(cites)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                if i1 + k + 1 in wanted:
                    out.append(final[j1 + k])
        elif tag in ("replace", "delete"):
            if any(n in wanted for n in range(i1 + 1, i2 + 1)):
                out.extend(final[j1:j2])
        elif i1 in wanted or i1 + 1 in wanted:
            out.extend(final[j1:j2])
    return "\n".join(out)


def run_scope(a, stats):
    try:
        pre = split_lines(read_bytes(a.pre))
        post_data = read_bytes(a.file)
        try:
            plan = json.loads(read_bytes(a.plan).decode("utf-8"))
        except ValueError as e:
            raise Refused(f"{a.plan} is not JSON: {e}")
    except Refused as e:
        stats["reason"] = str(e)[:200]
        print(f"repair_scope.py: {e}", file=sys.stderr)
        return 2
    post = split_lines(post_data)
    allowed = set(plan.get("allowed_lines") or [])
    anchors = set(plan.get("insert_anchors") or [])
    final, reverted = rebuild(pre, post, allowed, anchors)
    if reverted:
        write_replace(a.file, join_lines(final))
    whole = "\n".join(final)
    unapplied, unchecked = [], []
    checked = {(c["check"], c["index"]) for c in plan.get("checked") or []}
    for it in plan.get("agent_items") or []:
        if (it["check"], it["index"]) not in checked:
            unchecked.append({"check": it["check"], "index": it["index"]})
    for c in plan.get("checked") or []:
        region = region_of(pre, final, c["cites"]) if c.get("cites") else whole
        bad = any((cl["new"] and cl["new"] not in region) or (not cl["new"] and cl["old"] in region) for cl in c["clauses"])
        if bad:
            unapplied.append({"check": c["check"], "index": c["index"]})
    out = {"reverted": [{k: v for k, v in r.items() if k not in ("text", "pre_lines", "final_lines", "after", "final_at")} for r in reverted], "out_of_scope_reverted": sum(r["lines"] for r in reverted), "unapplied": unapplied, "unchecked": unchecked,
           "uncited": plan.get("uncited") or [], "not_applied_no_anchor": plan.get("not_applied_no_anchor") or [], "conflict_skipped": plan.get("conflict_skipped") or [],
           "unscoped_checks": plan.get("unscoped_checks") or []}
    if a.result:
        rows = ["# Repair result", "", f"- Lines put back (out of scope): {out['out_of_scope_reverted']}"]
        rows += [f"  - {r['kind']} at line {r['pre_line']}: {r['lines']} line(s): {' | '.join(x[:80] for x in r['text'])}" for r in reverted]
        def label(items):
            return ", ".join("%s item %s" % (u["check"], u["index"]) for u in items) or "none"

        rows.append("- Unapplied (the item's `new` text is not on its cited lines): " + label(unapplied))
        rows.append("- Not checked by code (no clean exact change): " + label(unchecked))
        rows.append("- Skipped, conflict: " + label(out["conflict_skipped"]))
        rows.append("- Not applied, no cite: " + label(out["uncited"]))
        rows.append("- Not applied, no anchor: " + label(out["not_applied_no_anchor"]))
        rows.append("- Unscoped checks (no report or no items): " + (", ".join(out["unscoped_checks"]) or "none"))
        try:
            with open(a.result, "w", encoding="utf-8") as fh:
                fh.write("\n".join(rows) + "\n")
        except OSError as e:
            stats["reason"] = f"cannot write {a.result}"
            print(f"repair_scope.py: cannot write {a.result}: {e}", file=sys.stderr)
            return 2
    stats.update(out_of_scope_reverted=out["out_of_scope_reverted"], unapplied=len(unapplied), unchecked=len(unchecked))
    print(json.dumps(out))
    return 0


ROW = re.compile(r"^\s*[-*]?\s*(Line|After line)\s+(\d+)\s*:\s*(\S+)", re.I)
SENTENCE_PRECISION = "Line %d: a reader said part of this line does not stand. The correction did not pass a second read. Not checked."
SENTENCE_RECALL = "Line %d: a reader said something is missing here. The addition did not pass a second read. Not checked."
BRIEF_HEADS = ("## Applied by code (confirm each is in the file)", "## Sent to the repairer", "## Skipped, conflict: not to be applied (the smaller change wins)",
               "## Not applied: no cite, no anchor, or no parseable items", "## Already applied")
WITHDRAWN_HEAD = "## Withdrawn at the second read: not to be applied"
WITHDRAWN_LABEL = "Line numbers in this section are lines of the final file (the numbers of the list at its end); the items above cite lines of the file as it was first read."


def key_text(k):
    return ("Line %d" if k[0] == "L" else "After line %d") % k[1]


def change_units(pre, post):
    """The changed lines as keys, one unit per block that stands or goes back whole: ("L", n) for as-read line n, ("A", n) for an insert after as-read line n. The same opcodes `rebuild` walks."""
    units = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, pre, post, autojunk=False).get_opcodes():
        if tag == "replace" and i2 - i1 == j2 - j1:
            units.extend([("L", n)] for n in range(i1 + 1, i2 + 1))
        elif tag in ("replace", "delete"):
            units.append([("L", n) for n in range(i1 + 1, i2 + 1)] + ([("A", i2)] if tag == "replace" and j2 - j1 > i2 - i1 else []))
        elif tag == "insert":
            units.append([("A", insert_at(pre, i1))])
    return units


def read_verdicts(data):
    """{key: True when every row for it says CONFIRMED}. A fixed row shape; the reason after the word is never read."""
    rows = {}
    for row in data.decode("utf-8", "replace").split("\n"):
        m = ROW.match(row)
        if not m:
            continue
        key = ("L" if m.group(1).lower() == "line" else "A", int(m.group(2)))
        rows[key] = rows.get(key, True) and m.group(3).strip("*`") == "CONFIRMED"
    return rows


def move_brief(text, plan, owners):
    """The brief with every item of `owners` ({(check, index): [final lines]}) moved out of "Applied by code" and "Sent to the repairer" into the withdrawn section (after "Skipped, conflict").
    Items are found in plan order, one header line each, never by how a line of the reader's words looks. A section left with no item holds `- none`."""
    lines = text.split("\n")
    pos = []
    for h in BRIEF_HEADS:
        try:
            pos.append(lines.index(h, pos[-1] + 1 if pos else 0))
        except ValueError:
            raise Refused(f"the brief has no `{h}` line")
    sections = [(pos[0], pos[1], [c for c in plan.get("checked") or [] if c.get("by") == "code"]), (pos[1], pos[2], plan.get("agent_items") or [])]
    out = lines[: pos[0] + 1]
    for n, (head, nxt, items) in enumerate(sections):
        at, starts = head + 1, []
        for it in items:
            want = re.compile(r"^- %s item %d(?= |$)" % (re.escape(it["check"]), it["index"]))
            while at < nxt and not want.match(lines[at]):
                at += 1
            if at >= nxt:
                raise Refused(f"the brief has no `- {it['check']} item {it['index']}` line")
            starts.append(at)
            at += 1
        ends = starts[1:] + [nxt]
        kept = []
        for it, st, en in zip(items, starts, ends):
            while en > st + 1 and lines[en - 1] == "":
                en -= 1  # the blank line before the next section is not the item's
            if (it["check"], it["index"]) not in owners:
                kept.extend(lines[st:en])
        out += (kept or ["- none"]) + [""] + ([lines[nxt]] if n == 0 else [])
    out += lines[pos[2]: pos[3]]  # "Skipped, conflict" with its items and its blank line
    out += [WITHDRAWN_HEAD, WITHDRAWN_LABEL]
    out += ["- %s item %d (L%s)" % (c, i, ",L".join(str(n) for n in nums)) for (c, i), nums in sorted(owners.items(), key=lambda kv: (kv[1], kv[0]))] or ["- none"]
    return "\n".join(out + [""] + lines[pos[3]:])


def rewrite_result(text, withdrawn_items):
    rows = []
    gone = {"%s item %s" % (x["check"], x["index"]) for x in withdrawn_items}
    for row in text.split("\n"):
        if row.startswith("- Unapplied ("):
            head, _, rest = row.partition("): ")
            keep = [x.strip() for x in rest.split(",") if x.strip() and x.strip() != "none" and x.strip() not in gone]
            row = head + "): " + (", ".join(keep) or "none")
        rows.append(row)
    while rows and rows[-1] == "":
        rows.pop()
    rows.append("- Withdrawn at the second read: " + (", ".join(sorted(gone)) or "none"))
    return "\n".join(rows) + "\n"


def confirm_run(a):
    pre, post = split_lines(read_bytes(a.pre)), split_lines(read_bytes(a.post))
    units = change_units(pre, post)
    keys = list(dict.fromkeys(k for u in units for k in u))
    if a.list:
        write_replace(a.list, ("\n".join(key_text(k) for k in keys) + "\n").encode("utf-8"))
        print(json.dumps({"keys": [key_text(k) for k in keys]}))
        return {"judged": len(keys)}
    for need in ("file", "plan", "verdicts"):
        if not getattr(a, need):
            raise Refused(f"--{need} is required")
    if bool(a.brief_in) != bool(a.brief) or bool(a.result_in) != bool(a.result):
        raise Refused("--brief-in goes with --brief, and --result-in with --result")
    try:
        plan = json.loads(read_bytes(a.plan).decode("utf-8"))
    except ValueError as e:
        raise Refused(f"{a.plan} is not JSON: {e}")
    if not os.path.isfile(a.verdicts):
        raise Refused(f"no verdict file: {a.verdicts} (SECOND-READ.md was not written)")
    verdicts = read_verdicts(read_bytes(a.verdicts))
    allowed = {n for (kind, n), ok in verdicts.items() if kind == "L" and ok}
    anchors = {n for (kind, n), ok in verdicts.items() if kind == "A" and ok}
    final, reverted = rebuild(pre, post, allowed, anchors, adjacent=False)
    where = {}  # withdrawn key -> its number in the final file
    for r in reverted:
        for n, f in zip(r["pre_lines"], r["final_lines"]):
            where[("L", n)] = max(f, 1)
        if r["after"] is not None:
            where[("A", r["after"])] = max(r["final_at"], 1)
    items = [(c, c.get("cites") or [], c.get("anchor")) for c in plan.get("agent_items") or []] + [(c, c.get("cites") or [], None) for c in plan.get("checked") or [] if c.get("by") == "code"]
    owners, checks_of = {}, {}
    for it, cites, anchor in items:
        mine = set()
        for kind, n in where:
            if kind == "L" and n in cites:
                mine.add((kind, n))
            elif kind == "A" and (n in cites or n + 1 in cites or (anchor and n in (anchor.get("heading_line"), anchor.get("last_line")))):
                mine.add((kind, n))
        if mine:
            owners[(it["check"], it["index"])] = sorted({where[k] for k in mine})
            for k in mine:
                checks_of.setdefault(where[k], set()).add(it["check"])
    lines_out = sorted(set(where.values()))
    bullets = ["- " + (SENTENCE_PRECISION if checks_of.get(n, set()) & {"precision", "facts"} else SENTENCE_RECALL) % n for n in lines_out]
    if bullets:
        tail = [""] if final and final[-1] == "" else []
        final = (final[:-1] if tail else final) + [""] + bullets + tail
    brief_text = move_brief(read_bytes(a.brief_in).decode("utf-8", "replace"), plan, owners) if a.brief_in and where else None
    withdrawn_items = [{"check": c, "index": i} for (c, i) in sorted(owners)]
    result_text = rewrite_result(read_bytes(a.result_in).decode("utf-8", "replace"), withdrawn_items) if a.result_in and where else None
    for path, data in ((a.brief, brief_text), (a.result, result_text)):
        if data is not None:
            write_replace(path, data.encode("utf-8"))
    write_replace(a.file, join_lines(final))
    withdrawn = len(where)
    out = {"judged": len(keys), "confirmed": len(keys) - withdrawn, "withdrawn": withdrawn, "withdrawn_lines": lines_out, "no_verdict": sum(1 for k in keys if k not in verdicts),
           "withdrawn_items": withdrawn_items, "keys": [key_text(k) for k in keys]}
    print(json.dumps(out))
    return out


def run_confirm(a, stats):
    try:
        out = confirm_run(a)
    except Refused as e:
        stats["reason"] = str(e)[:200]
        print(f"repair_scope.py: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        stats["reason"] = f"cannot write: {e.strerror or e}"[:200]
        print(f"repair_scope.py: cannot write: {e}", file=sys.stderr)
        return 2
    stats.update({k: (v if isinstance(v, int) else len(v)) for k, v in out.items() if k in ("judged", "confirmed", "withdrawn", "no_verdict")})
    return 0


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="repair_scope.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="apply the readers' exact changes and list what is left for the repairer")
    p.add_argument("--file", required=True)
    p.add_argument("--source", required=True, help="the archived copy of FILE as the readers read it")
    p.add_argument("--reports", nargs="+", required=True)
    p.add_argument("--failed", default="")
    p.add_argument("--lacking", default="")
    p.add_argument("--pre", required=True, help="where the file as it stands before the repairer is copied")
    p.add_argument("--out", required=True, help="PLAN.json")
    s = sub.add_parser("scope", help="put back what the repairer changed outside the cited lines")
    s.add_argument("--file", required=True)
    s.add_argument("--pre", required=True)
    s.add_argument("--plan", required=True)
    s.add_argument("--result")
    c = sub.add_parser("confirm", help="keep only the changed lines a second reader confirmed")
    c.add_argument("--pre", required=True, help="the as-read copy (a private snapshot)")
    c.add_argument("--post", required=True, help="the file after scope (a private snapshot)")
    c.add_argument("--list", help="write the keys to judge here and stop")
    c.add_argument("--file", help="the live file: written, never read")
    c.add_argument("--plan")
    c.add_argument("--verdicts", help="SECOND-READ.md")
    c.add_argument("--brief-in")
    c.add_argument("--brief")
    c.add_argument("--result-in")
    c.add_argument("--result")
    a = ap.parse_args(argv)
    stats["check"] = a.cmd
    if a.cmd == "confirm":
        return run_confirm(a, stats)
    return run_plan(a, stats) if a.cmd == "plan" else run_scope(a, stats)


if __name__ == "__main__":
    sys.exit(logged("repair_scope.py", "repair-scope", cli, sys.argv[1:]))
