"""Mechanical evidence checks. All inputs are text or bytes supplied by the caller."""
from __future__ import annotations

import json
import re
from collections import Counter
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import PurePath

from vouch.vouch_rules import BLOCKING, UNREADABLE, VouchError, fingerprint, same_person

CITE = re.compile(r"(?<![\w:/.-])([~\w./@+-]+):(\d+)(?:[-–](\d+))?(?!\w)")
QUOTE = re.compile(r'"([^"\n]+)"|“([^”\n]+)”')
NUMBER = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
CELL = re.compile(rf"([$£€]?)({NUMBER})\s*([a-zA-Z%]*)(?:\s+\([\d.]+[-–][\d.]+\))?")
OP = r"[-+×*/÷]"
EQUATION = re.compile(rf"(?<![\w.-])({NUMBER}(?:\s*{OP}\s*{NUMBER})+)\s*=\s*({NUMBER})(%?)(?![\w.]\w)")
TERM = re.compile(rf"({OP})\s*({NUMBER})")
PARTS = re.compile(r"\b(?:(total(?: of)?:?)\s+)?(\d+)\s*([^()\d\n]*)\((\d+ [\w-]+(?:,\s*\d+ [\w-]+)+)\)", re.I)
TOTAL = {"total", "sum", "whole step", "grand total"}
HIDDEN = re.compile(r"<(style|script|pre|code)\b[^>]*>.*?</\1\s*>|<!--.*?-->|</?[a-z][^>]*>", re.I | re.S)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
INLINE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")


def prose(text):
    """Blank Markdown examples without moving the surrounding prose."""
    lines, fence = [], ""
    for line in text.splitlines(keepends=True):
        marker = FENCE.match(line)
        # CommonMark forbids backticks in a backtick fence's info string.
        if marker and marker[1].startswith("`") and "`" in marker[2]:
            marker = None
        if marker or fence:
            lines.append(re.sub(r"[^\r\n]", " ", line))
            if not fence:
                fence = marker[1]
            elif marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        else:
            lines.append(INLINE.sub(lambda m: " " * len(m[0]), line))
    return "".join(lines)


def visible(text):
    """Keep offsets intact, including across multiline CSS and HTML attributes."""
    return HIDDEN.sub(lambda m: re.sub(r"[^\r\n]", " ", m[0]), text)


def error(line, kind, detail, column=1):
    return dict(line=line, column=column, kind=kind, detail=detail)


class Tables(HTMLParser):
    """Keep source locations even when several rows share one line."""

    def __init__(self):
        super().__init__()
        self.tables = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr" and self.tables:
            self.tables[-1].append([])
        elif tag in ("td", "th") and self.tables and self.tables[-1]:
            line, col = self.getpos()
            self.cell = [line, col + 1, ""]
            self.tables[-1][-1].append(self.cell)

    def handle_data(self, data):
        if self.cell is not None:
            self.cell[2] += data

    def handle_endtag(self, tag):
        if tag in ("td", "th", "tr", "table"):
            self.cell = None


def tables(text):
    if "<table" in text.lower():
        parser = Tables()
        parser.feed(text)
        parser.close()
        yield from parser.tables
    rows = []
    for n, line in enumerate(text.splitlines() + [""], 1):
        if "|" in line:
            cells = [(n, m.start(1) + 1, m[1]) for m in re.finditer(r"(?:^|\|)([^|]*)", line)]
            if not cells[0][2].strip():
                cells.pop(0)
            if cells and not cells[-1][2].strip():
                cells.pop()
            if cells and not all(re.fullmatch(r"\s*:?-+:?\s*", c[2]) for c in cells):
                rows.append(cells)
        elif rows:
            yield rows
            rows = []


def clean(cell):
    return cell[2].strip(" \t\n*`").strip()


def decimal(value):
    return Decimal(value.replace(",", ""))


def total_error(parts, expected, kind):
    numbers = [CELL.fullmatch(clean(c)) for c in [*parts, expected]]
    if not parts or not all(numbers) or len({(m[1], m[3]) for m in numbers}) != 1:
        return None
    actual = sum(decimal(m[2]) for m in numbers[:-1])
    if actual != decimal(numbers[-1][2]):
        return error(expected[0], kind, f"Expected {actual}, found {clean(expected)}", expected[1])


def equation_error(n, match):
    """Accumulate additive terms, folding multiplication and division into each term."""
    expression, answer, percent = match.groups()
    first = re.match(NUMBER, expression)
    subtotal, term = Decimal(0), decimal(first[0])
    for token in TERM.finditer(expression, first.end()):
        op, value = token[1], decimal(token[2])
        if op in "+-":
            subtotal += term
            term = value if op == "+" else -value
        elif op in "*×":
            term *= value
        elif not value:
            return error(n, "arithmetic", "Division by zero", match.start() + token.start(2) + 1)
        else:
            term /= value
    result = (subtotal + term) * (100 if percent else 1)
    expected = decimal(answer)
    if "/" in expression or "÷" in expression:
        result = round(result, -expected.as_tuple().exponent)
    if result != expected:
        return error(n, "arithmetic", f"Expected {result}, found {answer}", match.start(2) + 1)


def arithmetic(text):
    text = prose(text)
    errors = []
    for table in tables(text):
        if len(table) < 2 or not table[0]:
            continue
        header, *body = table
        data = []
        if CELL.fullmatch(clean(header[-1])):
            data.append(header)
        for row in body:
            if not row:
                continue
            if clean(row[0]).casefold() in TOTAL:
                for index, cell in enumerate(row[1:], 1):
                    if all(index < len(r) for r in data):
                        errors.append(total_error([r[index] for r in data], cell, "column-sum"))
            else:
                data.append(row)
            for i, label in enumerate(header):
                if i < len(row) and clean(label).casefold() in TOTAL:
                    start = 0 if CELL.fullmatch(clean(row[0])) else 1
                    errors.append(total_error(row[start:i], row[i], "row-sum"))
    for n, line in enumerate(visible(text).splitlines(), 1):
        errors.extend(equation_error(n, m) for m in EQUATION.finditer(line))
        for m in PARTS.finditer(line):
            parts = [part.split() for part in m[4].split(",")]
            label = m[3].strip().casefold()
            if not (m[1] or re.search(r"\b(?:total|missing|have no entry)\b", label)
                    or all(unit.casefold() == label for _, unit in parts)):
                continue
            actual = sum(int(count) for count, _ in parts)
            if actual != int(m[2]):
                errors.append(error(n, "arithmetic", f"Parts sum to {actual}, found {m[2]}", m.start(2) + 1))
    return [e for e in errors if e]


def citations(line, names=()):
    for m in CITE.finditer(line):
        if m[1] not in names:
            if "/" not in m[1] and "." not in m[1]:
                continue
            if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", m[1]):
                continue
        if "://" in line[:m.start()].split(" ")[-1]:
            continue
        yield m


def references(text, declared=()):
    names = {PurePath(p).name for p in declared}
    return {m[1] for line in visible(prose(text)).splitlines() for m in citations(line, names)}


def mentions(text, name):
    return re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w/-]|\.\w)", text)


def evidence_errors(text, declared, paths, evidence, root):
    """paths maps written names to absolute names. Missing files are absent from evidence."""
    text = visible(prose(text))
    errors, seen = [], set()
    lines = {key: value.splitlines() for key, value in evidence.items()}
    names = Counter(PurePath(k).name for k in declared)
    for n, line in enumerate(text.splitlines(), 1):
        spans = []
        for m in citations(line, names):
            path = paths[m[1]]
            seen.add(path)
            start, end = int(m[2]), int(m[3] or m[2])
            if path not in lines:
                errors.append(error(n, "missing-path", f"Cannot read {path}", m.start() + 1))
            elif not 1 <= start <= end <= len(lines[path]):
                errors.append(error(n, "line-bounds", f"{m[0]} outside 1–{len(lines[path])}", m.start() + 1))
            else:
                spans.append("\n".join(lines[path][start-1:end]))
        if not spans:
            spans = evidence.values()
        for quote in QUOTE.finditer(line):
            words = quote[1] or quote[2]
            if not any(words in span for span in spans):
                errors.append(error(n, "quote", "Copy the literal words from the cited evidence", quote.start() + 2))
    for path in declared:
        base = PurePath(path).name
        if path not in evidence:
            errors.append(error(1, "missing-source", f"Cannot read {path}"))
        elif path not in seen and not mentions(text, path) and not (
            (names[base] == 1 and mentions(text, base))
            or (PurePath(path).is_relative_to(root) and mentions(text, str(PurePath(path).relative_to(root))))
        ):
            errors.append(error(1, "source-omitted", f"Cite {path} or explain its exclusion"))
    return errors


def sections(text):
    """Key sections by start line. Moving a section or changing a table header forces review."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if i == 0 or re.match(r"\s*(?:#{1,6}\s|<h[1-6]\b)", line, re.I)]
    return {str(i + 1): fingerprint("".join(lines[i:j]).encode()) for i, j in zip(starts, starts[1:] + [len(lines)])}


def inspect_document(raw, declared, paths, evidence, root):
    text = raw.decode()
    errors = arithmetic(text) + evidence_errors(text, declared, paths, evidence, root)
    if not text.strip():
        errors.append(error(1, "empty", "Write the report before submitting it"))
    return {"sha256": fingerprint(raw), "sections": sections(text),
            "sources": {k: fingerprint(v.encode()) for k, v in evidence.items()},
            "errors": sorted(errors, key=lambda e: (e["line"], e["column"]))}


def cached_sections(receipt, previous, judgments):
    """Only carry sections that no reader of the preceding submission found misleading."""
    if not previous or any(previous.get(k) != receipt[k] for k in ("sources", "scope")):
        return []
    if set(judgments) != {"precision", "recall"}:
        return []
    eligible = set(previous["sections"])
    for judgment in judgments.values():
        eligible.intersection_update(judgment["cleared"])
    return [i for i, digest in receipt["sections"].items()
            if i in eligible and previous["sections"][i] == digest]


def reviewer_list(text):
    """The reviewers every submission must hear from, as [{name, model}]: all of the seat table's."""
    try:
        items = [dict(name=r["name"], model=r["model"]) for r in json.loads(text)["reviewers"]]
        named = {r["name"].strip() for r in items if r["model"].strip()} - {""}
    except (ValueError, TypeError, KeyError, AttributeError):
        named = items = []
    if len({r["model"].split("-")[0] for r in items}) < 2 or len(named) != len(items):
        raise VouchError("The seat table needs at least two reviewer families, each with a name and model, each name once. Run: seat-models check")
    return items


def shape_fault(reply):
    """Why a reviewer's reply cannot be read, or "" when it has exactly the form asked for."""
    if not isinstance(reply, dict) or set(reply) != {"file_sha256", "unread", "findings"}:
        return "it does not hold exactly file_sha256, unread and findings"
    if not isinstance(reply["unread"], list) or not all(isinstance(v, str) for v in reply["unread"]):
        return "unread is not a list of texts"
    if not isinstance(reply["findings"], list):
        return "findings is not a list"
    for n, item in enumerate(reply["findings"], 1):
        kind = item.get("kind") if isinstance(item, dict) else None
        texts = {"kind", "section", "detail"} | ({"misleads"} if kind != "note" else set())
        if kind not in ("note", *BLOCKING.values()):
            return f"finding {n} has no known kind"
        if set(item) != texts or not all(isinstance(v, str) and v.strip() for v in item.values()):
            return f"finding {n}, a {kind}, does not hold exactly {', '.join(sorted(texts))}, each with text"
    return ""


def unfinished(receipt, reply):
    """Why a readable reply does not cover the whole page, or ""."""
    if reply["file_sha256"] != receipt["sha256"]:
        return "it does not name the submitted bytes"
    if reply["unread"]:
        return "it says it could not read: " + "; ".join(reply["unread"])
    return ""


def last_word(receipt, attempt):
    """What one try leaves behind, as (findings, why the review is incomplete).

    Findings always count, also in a reply that did not cover the whole page. A reply nobody can read counts as one finding, with
    the reply itself or the thread that holds it. A try that ended before anything was handed over leaves no finding."""
    if "reply" in attempt:
        why = shape_fault(attempt["reply"])
        if not why:
            return attempt["reply"]["findings"], unfinished(receipt, attempt["reply"])
        held = json.dumps(attempt["reply"], ensure_ascii=False)
    elif attempt["refused"]:
        why, held = attempt["failed"], "read it in thread " + attempt["reader"].strip()
    else:
        return [], attempt["failed"] or "it gave no reason"
    return [dict(kind=UNREADABLE, section="global", detail=f"Nobody could read this reply ({why}): {held}",
                 misleads="It may report a false claim or a hidden risk")], ""


def judge_replies(receipt, sent, writers):
    """The precision and the recall record of one review. The last try of every reviewer in the receipt counts.

    Each record holds every finding. A check passes when every reviewer finished and nobody found its blocking kind.
    `incomplete` says which reviewers did not finish and why. `retried` holds the tries that were repeated."""
    if not isinstance(sent, dict) or set(sent) != {r["name"] for r in receipt["reviewers"]}:
        raise ValueError("Expected the tries of each of " + ", ".join(r["name"] for r in receipt["reviewers"]))
    used = {same_person(w) for w in writers}
    readers, findings, incomplete, retried = [], [], [], []
    for name, model in ((r["name"], r["model"]) for r in receipt["reviewers"]):
        if sent[name]["model"] != model:
            raise ValueError(f"{name}: expected model {model}")
        *earlier, last = sent[name]["tries"]
        for attempt in (*earlier, last):
            thread = same_person(attempt["reader"])
            if thread in used or ("reply" in attempt and not thread):
                raise ValueError(f"{name}: the reader thread wrote this file or already read it")
            used.update({thread} - {""})
        if any("reply" in attempt or attempt["refused"] for attempt in earlier):
            raise ValueError(f"{name}: a reader that replied was asked again")
        retried += [dict(reviewer=name, thread=a["reader"].strip(), reason=a["failed"]) for a in earlier]
        found, why = last_word(receipt, last)
        findings += [dict(f, reviewer=name) for f in found]
        if why:
            incomplete.append(dict(reviewer=name, thread=last["reader"].strip(), reason=why))
        readers.append(dict(name=name, model=model, thread=same_person(last["reader"])))
    records = []
    for check, kind in BLOCKING.items():
        faulty = {f["section"] for f in findings if f["kind"] in (kind, UNREADABLE)}
        # A blocking finding about the whole report, or about a section the report does not have, clears nothing.
        cleared = [i for i in receipt["sections"] if i not in faulty] if faulty <= set(receipt["sections"]) and not incomplete else []
        records.append(dict(t="check", kind="judgment", check=check, passed=not faulty and not incomplete, by="vouch judge", readers=readers,
                            fp=receipt["sha256"], submission=receipt["submission"], cleared=cleared, findings=findings,
                            incomplete=incomplete, retried=retried))
    return records
