"""The static ban on a bare T3 `ask`: every workflow reaches the owner through `askOwner` (workflow_clients/ask-owner.ts), which notifies the Coordinator first.

`violations(source)` returns the places in one TypeScript file that name T3's `ask` any way but through that wrapper. Comments and the text of string and template literals are
blanked first (change.ts has the words "every explicit ask (" inside a prompt), then these are refused:
  a bare call `ask(`, `ask (`, `ask<T>(`; a member `T3.ask`, `T3?.ask`; an index `T3["ask"]`; a destructure `const { ask } = T3` or `{ ask: x }`; an import `{ ask as x }`;
  an alias `const a = ask`; and, to catch the rest, any standalone word `ask` in code.
`scan_tree(root)` applies it to every workflow and harness helper except ask-owner.ts itself, the one file allowed to read `T3.ask`.
"""
from __future__ import annotations

import re
from pathlib import Path

ALLOWED = {"ask-owner.ts"}


def _blank(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


def strip(source: str) -> tuple[str, str]:
    """(no_comments, no_comments_or_strings): the same length as `source`, with comments (and for the second string and template text) replaced by spaces; newlines stay."""
    a, b = [], []
    i, n = 0, len(source)
    stack: list[str] = []  # "tpl" inside a template literal's text, "expr:<depth>" inside a ${ } expression
    depth: list[int] = []

    def put(ch_a: str, ch_b: str) -> None:
        a.append(ch_a)
        b.append(ch_b)

    while i < n:
        ch = source[i]
        in_tpl = bool(stack) and stack[-1] == "tpl"
        if in_tpl:
            if ch == "\\" and i + 1 < n:
                put(source[i : i + 2], _blank(source[i : i + 2]))
                i += 2
            elif ch == "`":
                stack.pop()
                put(ch, ch)
                i += 1
            elif ch == "$" and source[i : i + 2] == "${":
                stack.append("expr")
                depth.append(0)
                put("${", "${")
                i += 2
            else:
                put(ch, _blank(ch))
                i += 1
            continue
        if ch == "/" and source[i : i + 2] == "//":
            j = source.find("\n", i)
            j = n if j < 0 else j
            put(_blank(source[i:j]), _blank(source[i:j]))
            i = j
        elif ch == "/" and source[i : i + 2] == "/*":
            j = source.find("*/", i + 2)
            j = n if j < 0 else j + 2
            put(_blank(source[i:j]), _blank(source[i:j]))
            i = j
        elif ch in "'\"":
            j = i + 1
            while j < n and source[j] != ch and source[j] != "\n":
                j += 2 if source[j] == "\\" else 1
            j = min(j + 1, n)
            put(source[i:j], ch + _blank(source[i + 1 : j - 1]) + (ch if j - 1 > i else ""))
            i = j
        elif ch == "`":
            stack.append("tpl")
            put(ch, ch)
            i += 1
        elif stack and stack[-1] == "expr":
            if ch == "{":
                depth[-1] += 1
            elif ch == "}":
                if depth[-1] == 0:
                    stack.pop()
                    depth.pop()
                else:
                    depth[-1] -= 1
            put(ch, ch)
            i += 1
        else:
            put(ch, ch)
            i += 1
    return "".join(a), "".join(b)


PATTERNS = [
    ("a call to ask(", re.compile(r"(?<![\w$])ask\s*(?:<[^>()]*>)?\s*\(")),
    ("T3.ask / T3?.ask", re.compile(r"(?<![\w$])T3\s*\??\.\s*ask(?![\w$])")),
    ("a destructure that takes ask", re.compile(r"\{[^{}]*(?<![\w$])ask(?![\w$])[^{}]*\}\s*=\s*T3(?![\w$])")),
    ("an import that takes ask", re.compile(r"import\s*\{[^{}]*(?<![\w$])ask(?![\w$])[^{}]*\}")),
    ("an alias of ask", re.compile(r"[=,]\s*ask(?![\w$])")),
    ("the word ask in code", re.compile(r"(?<![\w$])ask(?![\w$])")),
]
INDEXED = re.compile(r"T3\s*\??\.?\s*\[\s*[\"'`]ask[\"'`]\s*\]")


def violations(source: str) -> list[str]:
    no_comments, code = strip(source)
    found: list[str] = []
    for label, rx in PATTERNS:
        for m in rx.finditer(code):
            found.append(f"{label} at line {code.count(chr(10), 0, m.start()) + 1}")
    for m in INDEXED.finditer(no_comments):
        found.append(f'T3["ask"] at line {no_comments.count(chr(10), 0, m.start()) + 1}')
    # one finding per line is enough: the patterns overlap on purpose
    seen, out = set(), []
    for f in found:
        line = f.rsplit("line ", 1)[1]
        if line not in seen:
            seen.add(line)
            out.append(f)
    return out


def scan_tree(root: Path) -> dict[str, list[str]]:
    files = sorted((root / "dot_t3/workflows").glob("*.ts")) + sorted((root / "dot_local/share/agent-harness").rglob("*.ts"))
    out: dict[str, list[str]] = {}
    for f in files:
        if f.name in ALLOWED:
            continue
        found = violations(f.read_text(encoding="utf-8"))
        if found:
            out[str(f.relative_to(root))] = found
    return out
