"""Pure rules for check-proof-shape. No I/O: callers pass the text they already read.

A rule fires only when its match touches a line the diff adds, so the existing tests pass untouched.
"""
import re

MOCK, PORT, STORE, BUILD = "mock-import", "port-stand-in", "foreign-store-write", "test-build-step"

STEER = {
    MOCK: "Test the pure logic with a zero-mock pure test, or the wiring with a real-caller journey; mocks pass while the real thing is broken.",
    PORT: "Split the pure logic out and test it directly, or run the real port in a journey; do not hand-write a fake of an I/O type.",
    STORE: "Go through the owning component's command or API; do not write its private tables.",
    BUILD: "Use the tool the test image already has, or a checked-in fixture; do not download or compile inside tests/.",
}

PY_MOCK = [
    r"^[ \t]*import[ \t]+(unittest\.mock|mock|pytest_mock)\b",
    r"^[ \t]*from[ \t]+(unittest\.mock|mock|pytest_mock)[ \t]+import\b",
    r"^[ \t]*from[ \t]+unittest[ \t]+import[ \t]+[^\n]*\bmock\b",
    r"(?<![\w.])patch\(",
    r"\bmock\.patch\(",
    r"def\s+test\w*\s*\([^)]*\b(monkeypatch|mocker)\b",
]
TS_MOCK = [
    r"(from|require\(|import\()\s*[\"'](sinon|testdouble|jest-mock)[\"']",
    r"\bvi\.mock\(",
    r"\bjest\.mock\(",
]
TS_MOCK_CALL = r"\bmock\.(method|module|fn)\("
TS_NODE_TEST_MOCK = r"import\s*\{[^}]*\bmock\b[^}]*\}\s*from\s*[\"']node:test[\"']"

IO_TS = re.compile(r"(from|require\(|import\()\s*[\"'](node:)?(child_process|fs|fs/promises|net|http|https|better-sqlite3|sqlite3)[\"']"
                   r"|\bfetch\(|\bspawnSync\(|\bexecFileSync\(")
IO_PY = re.compile(r"^[ \t]*(import|from)[ \t]+(subprocess|socket|sqlite3|urllib|requests|http)\b|(?<![\w.])open\(", re.M)

STORE_RE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?)\s+orchestration_v2_\w+", re.I)

CALL_WORDS = {"run", "call", "check_output", "check_call", "Popen", "system", "exec", "execFile", "execFileSync", "spawn", "spawnSync",
              "execSync"}
RECEIVERS = {"subprocess", "os", "child_process", "cp"}
SHELL_CALLS = {"system", "exec", "execSync"}


def _hits(pattern, text, flags=re.M):
    return [m for m in re.finditer(pattern, text, flags)]


def _touched(lx, start, end, added):
    return sorted(set(lx.lines_of(start, end)) & added)


def has_io(kind, lx):
    """A module does I/O if it imports or calls a process, file, network or database API."""
    if kind == "py":
        return bool(IO_PY.search(lx.masked))
    return bool(IO_TS.search(lx.masked))


def local_imports(kind, lx):
    """Relative module specs the file imports: './x.js' for TS, '.x' or 'x' (beside the file) for Python."""
    if kind == "py":
        return [m.group(1) for m in re.finditer(r"^[ \t]*from[ \t]+(\.*[\w.]+)[ \t]+import\b", lx.masked, re.M)]
    specs = []
    sig = [t for t in lx.toks if t.kind != "comment"]
    for i, t in enumerate(sig):
        if t.kind == "str" and i and (sig[i - 1].value in ("from", "import") or (sig[i - 1].value == "(" and i >= 2 and sig[i - 2].value in ("require", "import"))):
            spec = lx.content(t)
            if spec.startswith("."):
                specs.append(spec)
    return specs


def ports_in(kind, lx):
    """Names of exported I/O port types in a module: function types, or interfaces and Protocols whose members are all functions,
    in a module that does I/O. A data type with an optional function field is not a port."""
    names = set()
    if not has_io(kind, lx):
        return names
    if kind == "py":
        for m in re.finditer(r"^(\w+)\s*=\s*Callable\[", lx.masked, re.M):
            names.add(m.group(1))
        for m in re.finditer(r"^([ \t]*)class\s+(\w+)\(\s*Protocol\s*\)\s*:", lx.masked, re.M):
            indent, name = m.group(1), m.group(2)
            body = lx.masked[m.end():].split("\n")[1:]
            members = []
            for line in body:
                if not line.strip():
                    continue
                cur = len(line) - len(line.lstrip())
                if cur <= len(indent):
                    break
                members.append((cur, line.strip()))
            if members and any(s.startswith("def ") for _, s in members):
                body_indent = min(c for c, _ in members)
                if all(s.startswith(("def ", "async def ", "@", '"""', "...")) or c != body_indent for c, s in members):
                    names.add(name)
        return names
    for m in re.finditer(r"export\s+type\s+(\w+)\s*=\s*\(", lx.masked):
        names.add(m.group(1))
    for m in re.finditer(r"export\s+interface\s+(\w+)\s*\{([^}]*)\}", lx.masked):
        members = [s.strip() for s in re.split(r"[;\n]", m.group(2)) if s.strip()]
        if members and all(re.match(r"\w+\s*\(", s) for s in members):
            names.add(m.group(1))
    return names


def _port_refusals(kind, lx, added, modules):
    names = set()
    for mod_lx, mod_kind in modules:
        names |= ports_in(mod_kind, mod_lx)
    lines = []
    for name in sorted(names):
        n = re.escape(name)
        if kind == "py":
            pats = [rf"^\s*class\s+\w+\(\s*{n}\s*\)", rf":\s*{n}\s*=(?!=)", rf"->\s*{n}\s*:"]
        else:
            pats = [rf":\s*{n}\s*=(?!=)", rf"\bas\s+{n}\b", rf"\bsatisfies\s+{n}\b", rf"\bimplements\s+{n}\b", rf"\)\s*:\s*{n}\s*[{{=]"]
        for p in pats:
            for m in _hits(p, lx.masked):
                lines += _touched(lx, m.start(), m.end(), added)
    return sorted(set(lines))


def _mock_refusals(kind, lx, added):
    lines = []
    if kind == "py":
        pats = PY_MOCK
    else:
        pats = list(TS_MOCK)
        if re.search(TS_NODE_TEST_MOCK, lx.masked):
            pats.append(TS_MOCK_CALL)
    for p in pats:
        for m in _hits(p, lx.masked):
            lines += _touched(lx, m.start(), m.end(), added)
    return sorted(set(lines))


def _store_refusals(lx, added):
    lines = []
    for m in _hits(STORE_RE.pattern, lx.masked_all, re.M | re.I):
        lines += _touched(lx, m.start(), m.end(), added)
    return sorted(set(lines))


def _segments_build(text):
    for seg in re.split(r"&&|\|\||;|\||\$\(|`|\n", text):
        words = seg.strip().split()
        while words and (words[0] in ("env", "sudo", "exec") or re.match(r"^\w+=", words[0])):
            words = words[1:]
        if words and words[0].rsplit("/", 1)[-1] in ("curl", "gcc"):
            return True
    return False


def _build_refusals(kind, lx, added):
    lines = set()
    if kind == "sh":
        raw = lx.text.split("\n")
        i = 0
        while i < len(raw):
            start, parts = i, []
            while i < len(raw):
                line = re.sub(r"(^|\s)#.*$", "", raw[i])
                parts.append(line.rstrip("\\"))
                cont = raw[i].rstrip().endswith("\\")
                i += 1
                if not cont:
                    break
            rng = set(range(start + 1, i + 1))
            if rng & added and _segments_build(" ".join(parts)):
                lines |= rng & added
        return sorted(lines)
    sig = [t for t in lx.toks if t.kind != "comment"]
    for i, t in enumerate(sig):
        if t.kind != "word" or t.value not in CALL_WORDS or i + 1 >= len(sig) or sig[i + 1].value != "(":
            continue
        prev = sig[i - 1] if i else None
        if prev is not None and prev.value == ".":
            if not (i >= 2 and sig[i - 2].value in RECEIVERS):
                continue
        elif t.value not in ("execFile", "execFileSync", "spawn", "spawnSync", "execSync", "exec", "Popen"):
            continue
        depth, j = 0, i + 1
        while j < len(sig):
            if sig[j].value == "(" and sig[j].kind == "punct":
                depth += 1
            elif sig[j].value == ")" and sig[j].kind == "punct":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        region = sig[i + 2:j]
        strs = [x for x in region if x.kind == "str"]
        if not strs:
            continue
        shell = t.value in SHELL_CALLS or any(
            a.value == "shell" and b.value == "=" and c.value == "True" for a, b, c in zip(region, region[1:], region[2:]))
        if shell:
            hit = any(_segments_build(lx.content(s)) for s in strs)
        else:
            words = lx.content(strs[0]).split()
            hit = bool(words) and words[0].rsplit("/", 1)[-1] in ("curl", "gcc")
        if hit:
            lines |= set(lx.lines_of(t.start, sig[j].end if j < len(sig) else t.end)) & added
    return sorted(lines)


def refusals(kind, lx, added, modules=(), under_tests=False):
    """Refused rules for one test file: a list of (rule, [line numbers the diff adds]). modules is a list of (Lexed, kind) for the
    file's resolved relative imports. Pure: no I/O."""
    added = set(added)
    out = []
    for rule, lines in (
        (MOCK, _mock_refusals(kind, lx, added)),
        (PORT, _port_refusals(kind, lx, added, modules)),
        (STORE, _store_refusals(lx, added)),
        (BUILD, _build_refusals(kind, lx, added) if under_tests else []),
    ):
        if lines:
            out.append((rule, lines))
    return out
