"""Pure lexer for check-proof-shape. No I/O.

Splits a source file into word, punct, string and comment tokens with character offsets, then builds two masked
views of the text (same length, same newlines) that the rules match against:

  masked       comments blanked; string contents blanked, except module specifiers of import/require/from
  masked_all   comments blanked; every string kept (SQL and shell live in strings)
"""
import bisect
import io
import re
import tokenize
from dataclasses import dataclass, field

FSTRING_START = getattr(tokenize, "FSTRING_START", None)  # Python 3.12 and later
FSTRING_END = getattr(tokenize, "FSTRING_END", None)
KINDS = {"py": "py", "ts": "ts", "mts": "ts", "tsx": "ts", "js": "ts", "mjs": "ts", "cjs": "ts", "sh": "sh"}


@dataclass(frozen=True)
class Tok:
    kind: str  # word | punct | str | comment
    value: str  # word/punct text; for str, the raw literal text including quotes
    start: int
    end: int


@dataclass
class Lexed:
    text: str
    toks: list = field(default_factory=list)
    masked: str = ""
    masked_all: str = ""
    _starts: list = field(default_factory=list)

    def line_of(self, offset):
        return bisect.bisect_right(self._starts, offset)

    def lines_of(self, start, end):
        return range(self.line_of(start), self.line_of(max(start, end - 1)) + 1)

    def content(self, tok):
        """The text of a string token between its quotes (prefixes and triple quotes removed)."""
        raw = tok.value
        raw = re.sub(r"^[A-Za-z]{1,2}(?=['\"`])", "", raw)
        for q in ('"""', "'''", '"', "'", "`"):
            if raw.startswith(q) and raw.endswith(q) and len(raw) >= 2 * len(q):
                return raw[len(q):-len(q)]
        return raw


def _starts(text):
    starts = [0]
    for i, ch in enumerate(text):
        if ch == "\n":
            starts.append(i + 1)
    return starts


def _lex_py(text):
    starts = _starts(text)
    offset = lambda rc: starts[rc[0] - 1] + rc[1]  # noqa: E731
    toks, fstart = [], None
    for tt in tokenize.generate_tokens(io.StringIO(text).readline):
        s, e = offset(tt.start), offset(tt.end)
        if FSTRING_START is not None and tt.type == FSTRING_START:
            fstart = s
        elif FSTRING_END is not None and tt.type == FSTRING_END and fstart is not None:
            toks.append(Tok("str", text[fstart:e], fstart, e))
            fstart = None
        elif fstart is not None:
            continue
        elif tt.type == tokenize.NAME or tt.type == tokenize.NUMBER:
            toks.append(Tok("word", tt.string, s, e))
        elif tt.type == tokenize.OP:
            toks.append(Tok("punct", tt.string, s, e))
        elif tt.type == tokenize.STRING:
            toks.append(Tok("str", tt.string, s, e))
        elif tt.type == tokenize.COMMENT:
            toks.append(Tok("comment", tt.string, s, e))
    return toks


def _lex_generic(text, kind):
    """TS/JS/sh scanner: // and /* */ comments (TS/JS), # comments (sh), quoted strings, template literals, words, punct.
    Regex literals are not recognised; a regex holding a quote can mis-lex (a known limit)."""
    toks, i, n = [], 0, len(text)
    ts = kind == "ts"
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ts and text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            toks.append(Tok("comment", text[i:j], i, j))
            i = j
        elif ts and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            toks.append(Tok("comment", text[i:j], i, j))
            i = j
        elif kind == "sh" and ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";(|&"):
            j = text.find("\n", i)
            j = n if j < 0 else j
            toks.append(Tok("comment", text[i:j], i, j))
            i = j
        elif ch in "'\"":
            j = i + 1
            while j < n and text[j] != ch:
                if text[j] == "\\" and kind == "ts":
                    j += 1
                elif text[j] == "\n" and ts:
                    break
                j += 1
            j = min(j + 1, n)
            toks.append(Tok("str", text[i:j], i, j))
            i = j
        elif ch == "`":
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            toks.append(Tok("str", text[i:j], i, j))
            i = j
        elif ch.isalnum() or ch in "_$":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            toks.append(Tok("word", text[i:j], i, j))
            i = j
        else:
            toks.append(Tok("punct", ch, i, i + 1))
            i += 1
    return toks


def _mask(text, spans):
    """Blank each (start, end) span to spaces, keeping newlines so offsets and line numbers hold."""
    out = list(text)
    for s, e in spans:
        for k in range(s, e):
            if out[k] != "\n":
                out[k] = " "
    return "".join(out)


def lex(kind, text):
    """Lex one file. kind is py, ts or sh (see KINDS). Pure: no reads, no writes."""
    toks = None
    if kind == "py":
        try:
            toks = _lex_py(text)
        except (tokenize.TokenError, SyntaxError, IndentationError):
            toks = None
    if toks is None:
        toks = _lex_generic(text, "ts" if kind == "ts" else "sh" if kind == "sh" else "py")
    lx = Lexed(text=text, toks=toks, _starts=_starts(text))
    comments = [(t.start, t.end) for t in toks if t.kind == "comment"]
    strings = [t for t in toks if t.kind == "str"]
    keep = set()
    sig = [t for t in toks if t.kind != "comment"]
    for idx, t in enumerate(sig):
        if t.kind != "str" or idx == 0:
            continue
        prev = sig[idx - 1]
        prev2 = sig[idx - 2] if idx >= 2 else None
        if prev.value in ("from", "import") or (prev.value == "(" and prev2 is not None and prev2.value in ("require", "import")):
            keep.add((t.start, t.end))
    blank = [(t.start, t.end) for t in strings if (t.start, t.end) not in keep]
    lx.masked = _mask(text, comments + blank)
    lx.masked_all = _mask(text, comments)
    return lx
