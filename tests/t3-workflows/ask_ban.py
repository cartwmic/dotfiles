"""The static ban on a bare T3 `ask`: every workflow reaches the owner through `askOwner` (workflow_clients/ask-owner.ts), which notifies the Coordinator first.

`violations(source)` returns the places in one TypeScript file that name T3's `ask` any way but through that wrapper. Comments, regex literals and the text of string and template literals are
blanked first (change.ts has the words "one per ask" inside a prompt), then these are refused:
  a bare call `ask(`, `ask (`, `ask<T>(`; a member `T3.ask`, `T3?.ask`; an index `T3["ask"]`; a destructure `const { ask } = T3` or `{ ask: x }`; an import `{ ask as x }`;
  an alias `const a = ask`; and, to catch the rest, any standalone word `ask` in code.
`scan_tree(root)` applies it to every workflow and harness helper except ask-owner.ts itself, the one file allowed to read `T3.ask`.
"""
from __future__ import annotations

import re
from pathlib import Path

ALLOWED = {"ask-owner.ts"}

# Gates that can be offered to the judge (ask-owner.ts `delegate`). Their delegated card `delegated-<gate>` is opened by the wrapper, not by a call site, so it counts as used when its gate is.
DELEGABLE = {"approve-plan", "approve-merge"}
DELEGATED_PREFIX = "delegated-"


def _blank(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


# Words after which a `/` starts a regex literal, not a division.
_REGEX_AFTER_WORD = {"return", "typeof", "case", "do", "else", "in", "of", "void", "yield", "await", "throw", "new", "delete"}


def _regex_can_start(source: str, i: int) -> bool:
    """True when the `/` at i opens a regex literal: the last code character before it is an operator or punctuation that cannot end an expression."""
    k = i - 1
    while k >= 0 and source[k] in " \t\r\n":
        k -= 1
    if k < 0:
        return True
    prev = source[k]
    if prev in "(,=:[!&|?{};+-*%<>~^":
        return True
    if prev.isalnum() or prev in "_$":
        word = re.search(r"[\w$]+$", source[: k + 1])
        return bool(word) and word.group(0) in _REGEX_AFTER_WORD
    return False


def _regex_end(source: str, i: int) -> int | None:
    """The index just past the regex literal that starts at i, or None when no closing `/` is on the same line (then the `/` is not a regex)."""
    n = len(source)
    j, in_class = i + 1, False
    while j < n:
        c = source[j]
        if c == "\n":
            return None
        if c == "\\":
            j += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
        elif c == "[":
            in_class = True
        elif c == "/":
            j += 1
            while j < n and (source[j].isalpha()):
                j += 1
            return j
        j += 1
    return None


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
        elif ch == "/" and _regex_can_start(source, i) and _regex_end(source, i) is not None:
            # a regex literal is not code: a backtick or quote inside it must not open a string or template that blinds the rest of the file
            j = _regex_end(source, i)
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


# ---- gate movers: every askOwner name has exactly one entry in gate-movers.json ----
#
# A table key is a stem of a gate name (`[a-z-]+`), with a regex suffix in the table. A name matches a key when `^(?:stem suffix)$` matches it, and exactly one key may match.
# The same rule is in ask-owner.ts (gateMover) and executable_open-items (gate_mover); tests/t3-workflows/gate_mover_cases.json runs against both.
#
# `askOwner(` calls and their names are read from the raw source (see ask_sites).
# A `${v}` placeholder resolves to the nearest `const v = <cond> ? "<lit>" : \`<lit>\`` above the call: each literal is one alternative (`${k}` inside one becomes 1).
# Any other placeholder becomes 1. A ternary with a non-literal alternative is a violation, so a suffix that cannot be read fails instead of being guessed.

GATE_MOVERS_REL = "dot_local/share/agent-harness/workflow_clients/gate-movers.json"
ASK_CALL = re.compile(r"(?<![\w$])(?:[\w$]+\s*\.\s*)?askOwner\s*\(\s*")
_LIT = re.compile(r'"([^"]*)"|`([^`]*)`')
_STEM = re.compile(r"^[a-z-]+$")


def ask_sites(source: str) -> list[tuple[str, int]]:
    """(name template, line) of each askOwner call, found in the raw source. It reads the source as is and does not strip comments or strings first, so a regex literal with a backtick cannot blind it (test_a_regex_literal_with_a_backtick_does_not_blind_the_scan). A comment or string that names askOwner( shows up as a finding, which fails closed. A name that is neither a string nor a template literal comes back as ("?", line)."""
    out: list[tuple[str, int]] = []
    for m in ASK_CALL.finditer(source):
        line = source.count("\n", 0, m.start()) + 1
        rest = source[m.end():]
        if rest[:1] in ('"', "`"):
            end = rest.find(rest[0], 1)
            out.append((rest[1:end], line) if end > 0 else ("?", line))
        else:
            out.append(("?", line))
    return out


def _suffix_alternatives(lines: list[str], var: str, line: int) -> list[str] | None:
    """The alternatives of the nearest `const var = <cond> ? <literal> : <literal>` above `line`; None when there is no such ternary. Raises ValueError for a ternary with a non-literal alternative."""
    pat = re.compile(r"^\s*const\s+" + re.escape(var) + r"\s*=\s*(.+?);?\s*$")
    for text in reversed(lines[: line - 1]):
        m = pat.match(text)
        if not m:
            continue
        rhs = m.group(1)
        rest = _LIT.sub(" ", rhs)
        if "?" not in rest:
            return None
        if not re.fullmatch(r"[\w\s=!<>.]*\?[\s:]*", rest):
            raise ValueError(f"const {var} at line {line} is not a ternary of string literals")
        return [re.sub(r"\$\{[^}]*\}", "1", a or b) for a, b in _LIT.findall(rhs)]
    return None


def expand_name(template: str, source: str, line: int) -> list[str]:
    """Every runtime name a template can give at this call. Raises ValueError when a suffix variable cannot be read."""
    lines = source.split("\n")
    cands = [""]
    for tok in re.split(r"(\$\{[^}]*\})", template):
        if not tok:
            continue
        if tok.startswith("${"):
            alts = _suffix_alternatives(lines, tok[2:-1].strip(), line)
            alts = ["1"] if alts is None else alts
            cands = [c + a for c in cands for a in alts]
        else:
            cands = [c + tok for c in cands]
    return cands


def gate_matches(name: str, table: dict) -> list[str]:
    """The table keys that fully match one name (`^(?:stem suffix)$`). Exactly one is the rule."""
    return [stem for stem, row in table.items() if re.fullmatch("(?:%s%s)" % (stem, row["suffix"]), name)]


def scanned_files(root: Path) -> list[Path]:
    """The files the ask rules cover: the workflows and every harness helper, minus ask-owner.ts (the one place that writes the ask and reads the table)."""
    files = sorted((root / "dot_t3/workflows").glob("*.ts")) + sorted((root / "dot_local/share/agent-harness").rglob("*.ts"))
    return [f for f in files if f.name not in ALLOWED]


def scan_movers(root: Path) -> dict:
    """{"scanned": [...], "violations": [...]}: every askOwner name in the scanned files must match exactly one key of root's gate-movers.json, and every key must be used."""
    import json

    table = json.loads((root / GATE_MOVERS_REL).read_text(encoding="utf-8"))["gates"]
    out: dict = {"scanned": [], "violations": []}
    bad = [s for s in table if not _STEM.match(s)]
    out["violations"] += [f"table key {s!r} is not [a-z-]+" for s in bad]
    used: set[str] = set()
    for f in scanned_files(root):
        rel = str(f.relative_to(root))
        out["scanned"].append(rel)
        source = f.read_text(encoding="utf-8")
        for tmpl, line in ask_sites(source):
            if tmpl == "?":
                out["violations"].append(f"{rel}:{line} askOwner name is neither a string nor a template literal")
                continue
            try:
                names = expand_name(tmpl, source, line)
            except ValueError as err:
                out["violations"].append(f"{rel}:{line} {err}")
                continue
            for name in names:
                hits = gate_matches(name, table)
                if len(hits) != 1:
                    why = "no exact entry" if not hits else f"two entries ({', '.join(hits)})"
                    out["violations"].append(f"{rel}:{line} gate {name!r}: {why} in {GATE_MOVERS_REL}")
                else:
                    used.add(hits[0])
    used |= {DELEGATED_PREFIX + s for s in used if s in DELEGABLE}
    out["violations"] += [f"{GATE_MOVERS_REL}: stale key {s!r} has no askOwner call" for s in table if s not in used and _STEM.match(s)]
    return out
