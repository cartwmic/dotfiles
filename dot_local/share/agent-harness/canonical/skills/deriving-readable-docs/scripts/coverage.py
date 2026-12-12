#!/usr/bin/env python3
"""Turn the coverage grades of a guide into a to-do list for the appendix writers, and record the coverage.

usage: coverage.py <facts.txt> <grades.md> <GUIDE.md> <repo> --label first|final --budget N --part1-budget N --work DIR [--min PERCENT]
       coverage.py --facts <facts.txt> <repo>
       coverage.py --help

facts.txt   the lister's must-know facts, one a line: `F<n> | core|detail | kind | the fact | path:line` (a range `path:START-END` is fine). The cited line is where the code shows it.
            kind is purpose, run, setting, limit, failure, flow or interface. Every label grades the same file, so the figures compare.
grades.md   the grader's rows, one for each fact: `F<n> | COVERED|PARTIAL|MISSING | "a line of the guide, verbatim"` (MISSING takes `-` in place of the quote).
GUIDE.md    the guide the grader saw. A COVERED or PARTIAL quote that is not in it (tags, backticks and spacing aside) counts as MISSING, and the to-do says so.
--label     first (step 7b, after round-1 assembly) or final (step 13, the shipped guide). Any other value is refused. A label already recorded in DIR is refused:
            the earlier record is never overwritten.
--budget    words for the appendix coverage lines, 25 for each fact the to-do keeps. Core facts are kept first, then the rest in file order; the rest go under
            `Over budget`. Default 1000 (500 under 30k lines).
--part1-budget  Part 1's word budget. The room left in it sets how many core facts get a Part 1 sentence of at most 18 words. Default: lint_main's WORDS_MAX.
--min       exit 1 when COVERED facts are fewer than this percent of all facts (the files are written first).

--facts     only checks the lister's file (every row well formed, every cited line in the repo, no repeated id) and prints the counts: run it before any grader starts.
--help      prints this text and exits 0.

Routing: a PARTIAL fact goes to the appendix line its grader quoted (`edit`: the writer edits that line in place). Several lines holding the quote: one citing
the fact's file first, then the longest, then the first in the guide. A quote in no appendix line is routed as a MISSING new line but still counted PARTIAL (`partial_unlocated`). A MISSING fact goes to
the section that cites its file most (ties go to the lower number), a file no section cites to More surfaces, or to a new `A<last+1>` section when the guide has
none. Its `new` anchor is the section line citing the nearest line of the file (else the line sharing the longest folder prefix; `end` for a section with no line).
The to-do names each row's anchor; the writer marks each new line `#### @after <anchor>` (or `#### @end`).

usage: coverage.py --merge <A<n>.md> <cov-A<n>.md> --todo <coverage-<label>.json> --repo <repo>
       merges a section's cov file into A<n>.md at the anchors of its kept rows; ids stay unchanged. A refused merge leaves A<n>.md as it was (exit 1).

Writes to DIR: `coverage-<label>.json` (counts, rates, each fact's grade), `coverage-<label>.todo.md` (what to add) and one row in `coverage.md` (every label,
side by side). The to-do has a `Budget:` and a `Files:` line for each appendix section, then its rows. It ends with the Part 1 list: the core facts the room left
in Part 1 can take, the rest marked `appendix only`.
Prints one line: label, counts, COVERED percent, Part 1 words.
Exit 1 when a file is malformed (a fact with no row or two rows, a row for no fact, a fact citing a line the repo lacks, a label already recorded) or --min is not met;
2 on bad usage. Stdlib only.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I leaves the script's folder off the path
sys.dont_write_bytecode = True  # the skill folder is deployed; leave no __pycache__ in it
from claims import TAG, appendix_lines, appendix_problems, line_items, part1_slice, split_lines, word_count  # noqa: E402
from lint_main import WORDS_MAX  # noqa: E402
from markers import MARKER  # noqa: E402
from runlog import log_run  # noqa: E402

KINDS = ("purpose", "run", "setting", "limit", "failure", "flow", "interface")
STATES = ("COVERED", "PARTIAL", "MISSING")
LABELS = ("first", "final")
WORDS_PER_FACT, WORDS_PER_CORE, DEFAULT_BUDGET = 25, 18, 1000
FACT_ROW = re.compile(r"^(F\d+)\s*\|\s*(core|detail)\s*\|\s*(%s)\s*\|\s*(.+?)\s*\|\s*([^\s|]+:\d+(?:-\d+)?)\s*$" % "|".join(KINDS))
GRADE_ROW = re.compile(r"^(F\d+)\s*\|\s*(COVERED|PARTIAL|MISSING)\s*\|\s*(.*?)\s*$")
OPEN_QUOTES, CLOSE_QUOTES = '"“', '"”'
# A citation span: a backticked `path:line` or `path:start-end`; a run of them split by commas or semicolons is one.
_ONE = r"`[^`\n]*[\w/.@+-]:\d+[^`\n]*`"
CITATION_SPAN = re.compile(_ONE + r"(?:\s*[,;]\s*" + _ONE + r")*")
CITE = re.compile(r"^(.+):(\d+)(?:-(\d+))?$")
POSITIVE = re.compile(r"[1-9]\d*")
VALUE_OPTS = ("--label", "--work", "--min", "--budget", "--part1-budget")


class CoverageError(Exception):
    pass


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def read_facts(path, repo):
    """[(id, core, kind, fact, cite)] in file order. Raises CoverageError for a line that is not a fact row (comments and blank lines are skipped), a repeated id, or a cite the repo lacks."""
    out, seen = [], set()
    for n, line in enumerate(read(path).split("\n"), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = FACT_ROW.match(line)
        if not m:
            raise CoverageError("%s:%d: not a fact row (`F1 | core|detail | kind | the fact | path:line`, kind one of %s): %s" % (path, n, ", ".join(KINDS), line[:80]))
        fid, core, kind, fact, cite = m.groups()
        if fid in seen:
            raise CoverageError("%s:%d: %s is on two rows" % (path, n, fid))
        seen.add(fid)
        c = CITE.match(cite)
        lo, hi = int(c.group(2)), int(c.group(3) or c.group(2))
        target = os.path.join(repo, c.group(1))
        if not os.path.isfile(target) or lo < 1 or hi < lo or hi > len(split_lines(read(target))):
            raise CoverageError("%s:%d: %s cites %s, which is not a line of the repo: the lister invented the place" % (path, n, fid, cite))
        out.append((fid, core == "core", kind, fact, cite))
    if not out:
        raise CoverageError("%s holds no fact" % path)
    return out


def read_grades(path, facts):
    """{id: (state, quote)}. Raises CoverageError for a fact with no row or two rows, or a row for an id that is not a fact."""
    known, out = {f[0] for f in facts}, {}
    for n, line in enumerate(read(path).split("\n"), 1):
        m = GRADE_ROW.match(line.strip())
        if not m:
            continue
        fid, state, quote = m.groups()
        if fid not in known:
            raise CoverageError("%s:%d: %s is not in the facts file" % (path, n, fid))
        if fid in out:
            raise CoverageError("%s:%d: %s has two rows" % (path, n, fid))
        out[fid] = (state, quote_of(quote))
    missing = [f[0] for f in facts if f[0] not in out]
    if missing:
        raise CoverageError("%s has no row for: %s (the grader skipped them: run it again)" % (path, ", ".join(missing)))
    return out


def quote_of(cell):
    """The quote of a grade row's last cell: the text between its first quote mark and its last (a note after the closing mark, `(value differs)`, is not part of it);
    a cell with no quote marks is taken whole."""
    cell = cell.strip()
    if cell and cell[0] in OPEN_QUOTES:
        close = max(cell.rfind(q) for q in CLOSE_QUOTES)
        if close > 0:
            return cell[1:close].strip()
    return cell


def squash(text):
    """A text as a quote is compared: tags, citations, backticks, quotation marks and spacing out, no space before a mark of punctuation, lower case."""
    text = CITATION_SPAN.sub(" ", TAG.sub(" ", text)).replace("`", " ").replace('"', " ").replace("“", " ").replace("”", " ")
    return re.sub(r"\s+([.,;:!?])", r"\1", re.sub(r"\s+", " ", text)).strip().lower()


def verify(grades, guide):
    """{id: (state, quote, where, why)}: a COVERED or PARTIAL row whose quote is not in the guide (or has none) becomes MISSING and says why; where is "part1", "appendix" or ""."""
    whole, part1 = squash(guide), squash(part1_slice(guide))
    out = {}
    for fid, (state, quote) in grades.items():
        q = squash(quote)
        if state == "MISSING":
            out[fid] = ("MISSING", "", "", "")
        elif not q or q == "-":
            out[fid] = ("MISSING", "", "", "graded %s with no quote" % state)
        elif q not in whole:
            out[fid] = ("MISSING", quote, "", "graded %s but the quote is not in the guide" % state)
        else:
            out[fid] = (state, quote, "part1" if q in part1 else "appendix", "")
    return out


def sections(guide, repo):
    """{file: {section number: lines citing it}} of the appendix, to route a fact. A line counts for the section file its id names (`A4.3f9a` is A4's),
    not the section it sits in: assemble.py gathers the table rows of every file into sections of their own that have no file."""
    lines, raw = appendix_lines(guide, repo), guide.split("\n")
    by_file = {}
    for l in lines:
        home = l["ids"][0].split(".")[0][1:] if l["ids"] else l["section"]
        for _, _, cites, _ in line_items(raw[l["line"] - 1], repo):
            for path, _, _ in cites:
                by_file.setdefault(path, {})
                by_file[path][home] = by_file[path].get(home, 0) + 1
    return by_file


def section_numbers(guide):
    """(the numbers of the `## A<n>` headings, the number of the More surfaces heading or None). `## A-last` is not numbered."""
    nums = [int(m.group(1)) for m in re.finditer(r"^## A(\d+)\b", guide, re.M)]
    more = re.search(r"^## A(\d+) More surfaces\s*$", guide, re.M)
    return nums, (more.group(1) if more else None)


def more_key(guide):
    """The section that takes the facts no section cites: More surfaces if the guide has it, else the next number after the last `## A<n>` heading."""
    nums, more = section_numbers(guide)
    return "A%s" % more if more else "A%d" % ((max(nums) if nums else 0) + 1)


def suggest(cite, by_file, more):
    """The appendix section to add a fact to: the one citing the fact's file most (ties go to the lower number); a file no section cites goes to `more`."""
    counts = by_file.get(CITE.match(cite).group(1), {})
    return "A" + min(counts, key=lambda s: (-counts[s], int(s))) if counts else more


def home(line):
    """The appendix section a line belongs to: its id's section (`A4.3f9a` is A4's), else the heading it sits under."""
    return line["ids"][0].split(".")[0][1:] if line["ids"] else line["section"]


def cited_files(raw_line, repo):
    """[(path, start)] of the citations of one guide line, in the order they are written (a range uses its start)."""
    return [(path, lo) for _, _, cites, _ in line_items(raw_line, repo) for path, lo, _ in cites]


def dir_common(a, b):
    """How many leading folders two repo paths share."""
    n = 0
    for x, y in zip(os.path.dirname(a).split("/"), os.path.dirname(b).split("/")):
        if not x or x != y:
            break
        n += 1
    return n


def locate_partial(quote, lines, raw, repo, fact_file):
    """The appendix line a PARTIAL quote sits in, or None. Several lines may hold it: one citing the fact's file first, then the longest, then the first in guide order."""
    q = squash(quote)
    hits = [l for l in lines if l["ids"] and q in squash(raw[l["line"] - 1])]
    if not hits:
        return None
    return min(hits, key=lambda l: (0 if any(p == fact_file for p, _ in cited_files(raw[l["line"] - 1], repo)) else 1,
                                    -len(squash(raw[l["line"] - 1])), l["line"]))


def anchor_for(fact_file, fact_line, section, lines, raw, repo):
    """(op, anchor) for a new line of `section` about fact_file:fact_line: after the section line that cites the nearest line of that file (a range uses its start;
    a tie goes to the earlier line); else after the section line whose first cite shares the longest folder prefix with the file; `end` for a section with no line."""
    mine = [l for l in lines if l["ids"] and "A" + home(l) == section]
    if not mine:
        return "new", "end"
    near = []
    for l in mine:
        same = [lo for p, lo in cited_files(raw[l["line"] - 1], repo) if p == fact_file]
        if same:
            near.append((abs(same[0] - fact_line), l["line"], l["ids"][0]))
    if near:
        return "new", min(near)[2]
    alike = []
    for l in mine:
        cites = cited_files(raw[l["line"] - 1], repo)
        if cites:
            alike.append((-dir_common(cites[0][0], fact_file), l["line"], l["ids"][0]))
    return "new", min(alike)[2] if alike else mine[-1]["ids"][0]


def build(facts, grades, guide, repo, budget=DEFAULT_BUDGET, part1_budget=WORDS_MAX):
    checked = verify(grades, guide)
    by_file, more = sections(guide, repo), more_key(guide)
    lines, raw = appendix_lines(guide, repo), guide.split("\n")
    rows, placed = [], {"partial_located": 0, "partial_unlocated": 0, "end_anchor": 0}
    for fid, core, kind, fact, cite in facts:
        state, quote, where, why = checked[fid]
        grade = state  # the grade after verify(); an unlocated PARTIAL is routed as MISSING but still counted as PARTIAL
        fact_file, fact_line = CITE.match(cite).group(1), int(CITE.match(cite).group(2))
        section, op, anchor = suggest(cite, by_file, more), "new", None
        if state != "COVERED":  # a covered fact adds no line, so it is routed and anchored by nothing
            hit = locate_partial(quote, lines, raw, repo, fact_file) if state == "PARTIAL" else None
            if state == "PARTIAL":
                placed["partial_located" if hit else "partial_unlocated"] += 1
                if not hit:  # routed as MISSING, so the to-do row reads as the new-line row it is
                    state, why = "MISSING", 'partial, unlocated: guide has "%s"' % quote
            if hit:
                section, op, anchor = "A" + home(hit), "edit", hit["ids"][0]
            else:
                op, anchor = anchor_for(fact_file, fact_line, section, lines, raw, repo)
                placed["end_anchor"] += anchor == "end"
        rows.append({"id": fid, "core": core, "kind": kind, "fact": fact, "cite": cite, "grade": grade, "state": state, "quote": quote, "where": where, "why": why,
                     "section": section, "op": op, "anchor": anchor})
    todo = [r for r in rows if r["state"] != "COVERED"]
    # core facts first, then the rest, each in file order, while each keeps its 25 words of the appendix budget
    kept = {r["id"] for r in ([r for r in todo if r["core"]] + [r for r in todo if not r["core"]])[:budget // WORDS_PER_FACT]}
    for r in rows:
        r["kept"] = r["id"] in kept
    words = word_count(part1_slice(guide), repo)
    room = part1_budget - words
    cap = max(0, room) // WORDS_PER_CORE
    core_kept = [r for r in rows if r["core"] and r["kept"]]
    for i, r in enumerate(core_kept):
        r["part1"] = i < cap
    counts = {s: sum(1 for r in rows if r["grade"] == s) for s in STATES}  # the grader's grades: a routed-as-MISSING PARTIAL counts as PARTIAL
    total = len(rows)
    return {"facts": total, **{s.lower(): counts[s] for s in STATES},
            "covered_percent": round(100.0 * counts["COVERED"] / total, 1), "covered_or_partial_percent": round(100.0 * (counts["COVERED"] + counts["PARTIAL"]) / total, 1),
            "core": sum(1 for r in rows if r["core"]), "core_covered": sum(1 for r in rows if r["core"] and r["state"] == "COVERED"),
            "todo": sum(1 for r in rows if r["kept"]), "over_budget": sum(1 for r in todo if not r["kept"]),
            "part1_candidates": sum(1 for r in rows if r.get("part1")), "budget": budget, "part1_budget": part1_budget,
            "part1_words": words, "part1_room": room, "part1_cap": cap, "more": more, "rows": rows, **placed}


def todo_text(label, rec):
    rows = rec["rows"]
    kept = [r for r in rows if r["kept"]]
    out = ["# Coverage to-do (%s): %d of %d facts to add" % (label, len(kept), rec["facts"]), "",
           "Add each fact as one cited line in its section (`references/coverage.md`): the value, default, limit, unit or failure result the code has.",
           "A PARTIAL fact keeps its old line's id and gains what it lacks. Steps 8 to 12 check these lines like any other line.", ""]
    nums, more_num = section_numbers(rec["guide"])
    for sec in sorted({r["section"] for r in kept}, key=lambda s: int(s[1:])):
        mine = [r for r in kept if r["section"] == sec]
        title = "## %s" % sec
        if sec == rec["more"]:
            title += " More surfaces" + ("" if more_num else " (new)")
        out += [title, "Budget: %d words" % (WORDS_PER_FACT * len(mine)),
                "Files: " + ", ".join(sorted({CITE.match(r["cite"]).group(1) for r in mine})), ""]
        for r in mine:
            has = r["why"] or ("guide has: \"%s\"" % r["quote"] if r["state"] == "PARTIAL" else "guide has no line for it")
            place = "edit [%s]" % r["anchor"] if r["op"] == "edit" else ("at end" if r["anchor"] == "end" else "after [%s]" % r["anchor"])
            out.append("- %s %s %s | %s | code: `%s` | %s | %s" % (r["id"], r["state"], "core" if r["core"] else "detail", r["fact"], r["cite"], place, has))
        out.append("")
    over = [r for r in rows if r["state"] != "COVERED" and not r["kept"]]
    if over:
        out += ["## Over budget (not added)", ""]
        out += ["- %s %s %s | %s | code: `%s`" % (r["id"], r["state"], "core" if r["core"] else "detail", r["fact"], r["cite"]) for r in over]
        out.append("")
    out += ["## Part 1 (core facts)", "",
            "Part 1 holds %d of %d words: room %d. Add one plain sentence of at most %d words for each core fact below, tagged to its new appendix line;" % (
                rec["part1_words"], rec["part1_budget"], rec["part1_room"], WORDS_PER_CORE),
            "a fact marked `appendix only` stays in the appendix. Never cut How to start or the Who it is for sentence.", ""]
    core = [r for r in rows if r["core"] and r["kept"]]
    out += ["- %s | %s%s" % (r["id"], r["fact"], "" if r["part1"] else " | appendix only") for r in core] or ["- none: no core fact is left to add"]
    return "\n".join(out) + "\n"


def merge_text(a_text, cov_text, rows, repo):
    """(merged text, counts) for one section: the cov file's lines go into A<n>.md at the anchors the kept to-do rows name. Raises CoverageError with the
    reason when the input is refused; the caller then leaves A<n>.md as it was."""
    a_raw, cov_raw = split_lines(a_text), split_lines(cov_text)
    heads = [n for n, line in enumerate(cov_raw, 1) if line.startswith("#") and not MARKER.match(line)]
    m = re.match(r"^## (A\d+)(\s|$)", cov_raw[heads[0] - 1]) if len(heads) == 1 else None
    if not m:
        raise CoverageError("the cov file's only heading must be the copied `## A<n>` line: no other heading and no `###` (heading lines %s)" % heads)
    sec = m.group(1)
    unstamped, dups = appendix_problems(cov_text, repo)
    if unstamped:
        raise CoverageError("cov file line %d has no id: the writer skipped `stamp.py --avoid`" % unstamped[0][0])
    if dups:
        raise CoverageError("cov file has id %s on two lines (%d and %d)" % dups[0])
    kept = [r for r in rows if r["kept"] and r["section"] == sec]
    edits = {r["anchor"] for r in kept if r["op"] == "edit"}
    news = [r["anchor"] for r in kept if r["op"] == "new" and r["anchor"] != "end"]
    end_rows = sum(1 for r in kept if r["op"] == "new" and r["anchor"] == "end")
    prose = {l["line"]: l for l in appendix_lines(cov_text, repo)}
    a_at = {i: l["line"] for l in appendix_lines(a_text, repo) for i in l["ids"]}
    got_edit, got_after, got_end, pending, pending_line = {}, {}, [], None, 0
    for n, line in enumerate(cov_raw, 1):
        m = MARKER.match(line)
        if m:
            if pending is not None:
                raise CoverageError("line %d: marker on line %d is dangling, another marker follows it" % (n, pending_line))
            pending, pending_line = m.group(1) or "end", n
            continue
        if n not in prose:
            if line.strip() and pending is not None:
                raise CoverageError("line %d: marker on line %d is dangling, the next line is not a new line" % (n, pending_line))
            continue
        i = prose[n]["ids"][0]
        if i in a_at:
            if pending is not None:
                raise CoverageError("line %d: marker on line %d is dangling, %s is an edit line" % (n, pending_line, i))
            if i not in edits:
                raise CoverageError("line %d: %s is in %s.md but is not the anchor of a kept edit row" % (n, i, sec))
            got_edit[i] = line
            continue
        if pending is None:
            raise CoverageError("line %d: new line %s has no marker `#### @after <anchor>` (or `#### @end`) on the line before" % (n, i))
        if pending == "end":
            if not end_rows:
                raise CoverageError("line %d: `#### @end` but no kept row for %s goes at the end" % (pending_line, sec))
            got_end.append(line)
        else:
            if pending not in news:
                raise CoverageError("line %d: `#### @after %s` names no kept new row for %s" % (pending_line, pending, sec))
            got_after.setdefault(pending, []).append(line)
        pending = None
    if pending is not None:
        raise CoverageError("line %d: marker at the end of the file is dangling" % pending_line)
    for i in sorted(edits):
        if i not in a_at:
            raise CoverageError("a kept row names %s, which is missing from %s.md" % (i, sec))
        if i not in got_edit:
            raise CoverageError("the kept edit row for %s has no line in the cov file" % i)
    for i in news:
        if i not in a_at:
            raise CoverageError("a kept row names %s, which is missing from %s.md" % (i, sec))
    for i in set(news):
        if len(got_after.get(i, [])) != news.count(i):
            raise CoverageError("%d kept rows go after %s but %d new lines are marked for it" % (news.count(i), i, len(got_after.get(i, []))))
    if len(got_end) != end_rows:
        raise CoverageError("%d kept rows go at the end but %d new lines are marked `@end`" % (end_rows, len(got_end)))
    start = [n for n, line in enumerate(a_raw, 1) if re.match(r"^## %s(\s|$)" % sec, line)]
    if not start:
        raise CoverageError("%s.md has no `## %s` heading" % (sec, sec))
    start = start[0]
    stop = next((n for n, line in enumerate(a_raw, 1) if n > start and re.match(r"^#{1,2}\s", line)), len(a_raw) + 1)
    body = [n for n in range(start + 1, stop) if a_raw[n - 1].strip()]
    extra = {}  # A<n>.md line number -> the new lines that follow it
    for i, lines_ in got_after.items():
        extra.setdefault(a_at[i], []).extend(lines_)
    if got_end:
        extra.setdefault(body[-1] if body else start, []).extend(got_end)
    edit_at = {a_at[i]: text for i, text in got_edit.items()}
    out = []
    for n, line in enumerate(a_raw, 1):
        out.append(edit_at.get(n, line))
        out.extend(extra.get(n, []))
    merged = "\n".join(out) + ("\n" if a_text.endswith("\n") else "")
    unstamped, dups = appendix_problems(merged, repo)
    if unstamped or dups:
        raise CoverageError("the merged %s.md would have an unstamped line or a duplicate id" % sec)
    seen = {}
    for l in appendix_lines(merged, repo):
        for i in l["ids"]:
            seen[i] = seen.get(i, 0) + 1
    if any(seen.get(i, 0) != 1 for l in prose.values() for i in l["ids"]):
        raise CoverageError("after the merge a cov id is not on exactly one line")
    if any(MARKER.match(line) for line in split_lines(merged)):
        raise CoverageError("a marker line would be left in the merged %s.md" % sec)
    counts = {"edited": len(got_edit), "inserted": sum(len(v) for v in got_after.values()), "at_end": len(got_end)}
    return merged, counts


def merge_mode(argv):
    """coverage.py --merge <A<n>.md> <cov-A<n>.md> --todo <coverage-<label>.json> --repo <repo>: refused input leaves A<n>.md as it was."""
    rest, opts, it = [], {}, iter(argv[1:])
    for a in it:
        if a == "--merge":
            continue
        if a in ("--todo", "--repo"):
            opts[a] = next(it, None)
        else:
            rest.append(a)
    if len(rest) != 2 or not all(os.path.isfile(a) for a in rest) or not opts.get("--todo") or not os.path.isfile(opts["--todo"]) \
            or not opts.get("--repo") or not os.path.isdir(opts["--repo"]):
        log_run("coverage.py", "coverage-merge", "refused", reason="usage")
        return usage()
    a_path, cov_path = rest
    try:
        rows = json.loads(read(opts["--todo"]))["rows"]
        merged, counts = merge_text(read(a_path), read(cov_path), rows, os.path.realpath(opts["--repo"]))
    except (CoverageError, ValueError, KeyError, IndexError) as e:
        log_run("coverage.py", "coverage-merge", "refused", reason=str(e)[:300])
        print(e, file=sys.stderr)
        return 1
    with open(a_path, "w", encoding="utf-8") as f:
        f.write(merged)
    log_run("coverage.py", "coverage-merge", "ok", **counts)
    print("merged %s: %d edited, %d inserted, %d at end" % (a_path, counts["edited"], counts["inserted"], counts["at_end"]))
    return 0


HEAD = ["| label | facts | covered | partial | missing | covered % | covered or partial % | core covered | Part 1 words |", "|---|---|---|---|---|---|---|---|---|"]


def log_row(label, rec):
    return "| %s | %d | %d | %d | %d | %s | %s | %d of %d | %d |" % (label, rec["facts"], rec["covered"], rec["partial"], rec["missing"], rec["covered_percent"],
                                                                 rec["covered_or_partial_percent"], rec["core_covered"], rec["core"], rec["part1_words"])


def record(work, label, rec):
    """Write the label's three files; refuse a label that was recorded already."""
    paths = [os.path.join(work, "coverage-%s.json" % label), os.path.join(work, "coverage-%s.todo.md" % label)]
    if any(os.path.exists(p) for p in paths):
        raise CoverageError("label %s is already recorded in %s: an earlier record is never overwritten" % (label, work))
    with open(paths[0], "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in rec.items() if k != "guide"}, f, indent=2)
    with open(paths[1], "w", encoding="utf-8") as f:
        f.write(todo_text(label, rec))
    log = os.path.join(work, "coverage.md")
    lines = read(log).rstrip("\n").split("\n") if os.path.isfile(log) else HEAD
    with open(log, "w", encoding="utf-8") as f:
        f.write("\n".join(lines + [log_row(label, rec)]) + "\n")


def usage(code=2):
    print(__doc__.split("\n\n")[1], file=sys.stderr)  # the usage paragraph, after the one-line title
    return code


def facts_mode(argv):
    rest = [a for a in argv[1:] if a != "--facts"]
    if len(rest) != 2 or not os.path.isfile(rest[0]) or not os.path.isdir(rest[1]):
        return usage()
    try:
        facts = read_facts(rest[0], os.path.realpath(rest[1]))
    except CoverageError as e:
        log_run("coverage.py", "coverage-facts", "refused", reason=str(e)[:300])
        print(e, file=sys.stderr)
        return 1
    log_run("coverage.py", "coverage-facts", "ok", facts=len(facts), core=sum(1 for f in facts if f[1]))
    print("%d facts, %d core" % (len(facts), sum(1 for f in facts if f[1])))
    return 0


def main(argv):
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    if "--facts" in argv:
        return facts_mode(argv)
    if "--merge" in argv:
        return merge_mode(argv)
    args, opts, it = [], {}, iter(argv[1:])
    for a in it:
        if a in VALUE_OPTS:
            opts[a] = next(it, None)
        else:
            args.append(a)
    label = opts.get("--label")
    if label not in LABELS:
        log_run("coverage.py", "coverage", "refused", reason="bad label")
        return usage()
    low, budget, part1 = opts.get("--min"), opts.get("--budget", str(DEFAULT_BUDGET)), opts.get("--part1-budget", str(WORDS_MAX))
    bad_min = low is not None and not re.fullmatch(r"\d+(?:\.\d+)?", low)
    bad_num = not (POSITIVE.fullmatch(budget or "") and POSITIVE.fullmatch(part1 or ""))
    if len(args) != 4 or not all(os.path.isfile(a) for a in args[:3]) or not os.path.isdir(args[3]) or not opts.get("--work") \
            or not os.path.isdir(opts["--work"]) or bad_min or bad_num:
        return usage()
    facts_path, grades_path, guide_path, repo = args[0], args[1], args[2], os.path.realpath(args[3])
    try:
        guide = read(guide_path)
        facts = read_facts(facts_path, repo)
        rec = build(facts, read_grades(grades_path, facts), guide, repo, int(budget), int(part1))
        rec["guide"] = guide
        record(opts["--work"], label, rec)
    except CoverageError as e:
        log_run("coverage.py", "coverage", "refused", reason=str(e)[:300])
        print(e, file=sys.stderr)
        return 1
    numbers = {"facts": rec["facts"], "covered": rec["covered"], "partial": rec["partial"], "missing": rec["missing"], "todo": rec["todo"],
               "over_budget": rec["over_budget"], "part1_candidates": rec["part1_candidates"], "partial_located": rec["partial_located"],
               "partial_unlocated": rec["partial_unlocated"], "end_anchor": rec["end_anchor"]}
    print("%s: %d facts, covered %d, partial %d, missing %d: %s%% covered, %s%% covered or partial; core %d of %d covered; Part 1 %d of %d words" % (
        label, rec["facts"], rec["covered"], rec["partial"], rec["missing"], rec["covered_percent"], rec["covered_or_partial_percent"],
        rec["core_covered"], rec["core"], rec["part1_words"], rec["part1_budget"]))
    if low is not None and rec["covered_percent"] < float(low):
        log_run("coverage.py", "coverage", "failed", reason="below --min", **numbers)
        print("BELOW %s%%: %d facts are still not covered (coverage-%s.todo.md)" % (low, rec["partial"] + rec["missing"], label))
        return 1
    log_run("coverage.py", "coverage", "ok", **numbers)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
