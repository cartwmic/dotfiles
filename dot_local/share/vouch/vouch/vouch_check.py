"""Mechanical evidence checks. All inputs are text or bytes supplied by the caller."""
from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import PurePath

from vouch.vouch_rules import fingerprint

CITE = re.compile(r"(?<![\w:/.-])([~\w./@+-]+):(\d+)(?:[-–](\d+))?(?!\w)")
QUOTE = re.compile(r'"([^"\n]+)"|“([^”\n]+)”')
NUMBER = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
CELL = re.compile(rf"([$£€]?)({NUMBER})\s*([a-zA-Z%]*)(?:\s+\([\d.]+[-–][\d.]+\))?")
SUM = re.compile(rf"(?<![\w.-])({NUMBER}(?:\s*\+\s*{NUMBER})+)\s*=\s*({NUMBER})(?![\w.]\w)")
BINARY = re.compile(rf"(?<![\w.-])({NUMBER})\s*([-×*/÷])\s*({NUMBER})\s*=\s*({NUMBER})(%?)(?![\w.]\w)")
PARTS = re.compile(r"\b(\d+)\s+[^()\d\n]*\((\d+ [\w-]+(?:,\s*\d+ [\w-]+)+)\)")
TOTAL = {"total", "sum", "whole step", "grand total"}
HIDDEN = re.compile(r"<(style|script)\b[^>]*>.*?</\1\s*>|<!--.*?-->|</?[a-z][^>]*>", re.I | re.S)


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


def arithmetic(text):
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
        for m in SUM.finditer(line):
            actual = sum(decimal(term) for term in m[1].split("+"))
            if actual != decimal(m[2]):
                errors.append(error(n, "arithmetic", f"Expected {actual}, found {m[2]}", m.start(2) + 1))
        for m in BINARY.finditer(line):
            left, op, right = decimal(m[1]), m[2], decimal(m[3])
            if op in "/÷" and right == 0:
                errors.append(error(n, "arithmetic", "Division by zero", m.start(3) + 1))
                continue
            result = left - right if op == "-" else left * right if op in "*×" else left / right
            expected = decimal(m[4])
            if m[5]:
                result *= 100
            if op in "/÷":
                result = round(result, -expected.as_tuple().exponent)
            if result != expected:
                errors.append(error(n, "arithmetic", f"Expected {result}, found {expected}", m.start(4) + 1))
        for m in PARTS.finditer(line):
            actual = sum(int(part.split()[0]) for part in m[2].split(","))
            if actual != int(m[1]):
                errors.append(error(n, "arithmetic", f"Parts sum to {actual}, found {m[1]}", m.start() + 1))
    return [e for e in errors if e]


def citations(line):
    for m in CITE.finditer(line):
        if re.fullmatch(r"(?:\d{4}-\d\d-\d\dT)?\d+", m[1]) or "://" in line[:m.start()].split(" ")[-1]:
            continue
        yield m


def references(text):
    return {m[1] for line in visible(text).splitlines() for m in citations(line)}


def mentions(text, name):
    return re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w/-]|\.\w)", text)


def evidence_errors(text, declared, paths, evidence, root):
    """paths maps written names to absolute names. Missing files are absent from evidence."""
    text = visible(text)
    errors, seen = [], set()
    lines = {key: value.splitlines() for key, value in evidence.items()}
    names = Counter(PurePath(k).name for k in declared)
    for n, line in enumerate(text.splitlines(), 1):
        spans = []
        for m in citations(line):
            path = paths[m[1]]
            seen.add(path)
            start, end = int(m[2]), int(m[3] or m[2])
            if path not in lines:
                errors.append(error(n, "missing-path", f"Cannot read {path}", m.start() + 1))
            elif not 1 <= start <= end <= len(lines[path]):
                errors.append(error(n, "line-bounds", f"{m[0]} outside 1–{len(lines[path])}", m.start() + 1))
            else:
                spans.append("\n".join(lines[path][start-1:end]))
        if not spans and declared:
            spans = [evidence[p] for p in declared if p in evidence]
        for quote in QUOTE.finditer(line):
            words = quote[1] or quote[2]
            if spans and not any(words in span for span in spans):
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
    """Only carry positive decisions common to both readers of the preceding submission."""
    if not previous or any(previous.get(k) != receipt[k] for k in ("sources", "scope")):
        return []
    if set(judgments) != {"precision", "recall"}:
        return []
    eligible = set(previous["sections"])
    for judgment in judgments.values():
        eligible.intersection_update(judgment["cleared"])
    return [i for i, digest in receipt["sections"].items()
            if i in eligible and previous["sections"][i] == digest]


def validate_judgments(receipt, judgments, writers):
    if not isinstance(judgments, dict) or set(judgments) != {"precision", "recall"}:
        raise ValueError("Expected precision and recall")
    readers = set(writers)
    for name, j in judgments.items():
        reader = j["reader"].strip().lower()
        if not reader or reader in readers or j["file_sha256"] != receipt["sha256"]:
            raise ValueError(f"{name}: reader or reviewed bytes do not match")
        readers.add(reader)
        findings = j["findings"]
        if not isinstance(findings, list) or j["verdict"] != ("fail" if findings else "pass"):
            raise ValueError(f"{name}: verdict disagrees with findings")
        if not isinstance(j["sources"], list) or sorted(j["sources"]) != sorted(receipt["sources"]):
            raise ValueError(f"{name}: incomplete source coverage")
        if not isinstance(j["cleared"], list) or not set(j["cleared"]) <= set(receipt["sections"]):
            raise ValueError(f"{name}: unknown section")
        cleared = set(j["cleared"]) | set(receipt["cached"])
        for item in findings:
            if not item["detail"].strip() or item["section"] not in (*receipt["sections"], "global"):
                raise ValueError(f"{name}: missing finding or invalid location")
            cleared.discard(item["section"])
        if not findings and cleared != set(receipt["sections"]):
            raise ValueError(f"{name}: incomplete report coverage")
        yield dict(t="check", kind="judgment", check=name, passed=not findings,
                   by=reader, fp=receipt["sha256"], submission=receipt["submission"],
                   cleared=sorted(cleared), findings=findings)
