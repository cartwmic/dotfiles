#!/usr/bin/env python3
"""rosterRoundCheck (workflow_clients/review-acceptance.ts): exact execution completeness over normalized results (AGENT-279, first cut).

The helper is pure and has no caller yet. These tests call the real module through ts_loader.js: the standalone rows run in one node process,
and H1-H3 go through the shared run() helper in test_review_acceptance.py. A clean call whose result differs from the contract fails with
ContractMismatch, which carries the row id, the expected and the actual JSON. Any execution problem (load, missing export, a throw, unusable
output, timeout, a changed input) is a RunError, which unittest reports as an error and never as a contract result.

    python3 -B -m unittest discover -s tests/t3-workflows -v

Inputs are a list of normalized replies `{name, failed}` and the expected name list. The helper never builds the expected list from the replies.
"""
from __future__ import annotations

import itertools
import json
import subprocess
import unittest
from dataclasses import dataclass
from typing import Any

from test_review_acceptance import ACCEPTANCE, LOADER, run


class RunError(Exception):
    """An invalid run: the module did not load, the export is missing, a call threw, or the output was unusable."""


class ContractMismatch(AssertionError):
    """A clean call returned a result other than the contract's."""


def result(ok: bool, missing=(), duplicate=(), unexpected=(), failed=()) -> dict[str, Any]:
    return {"ok": ok, "missing": list(missing), "duplicate": list(duplicate), "unexpected": list(unexpected), "failed": list(failed)}


PASS = result(True)
EMPTY = result(False)


def mismatch(row_id: str, expected: Any, actual: Any) -> str:
    return "CONTRACT-MISMATCH " + json.dumps({"row": row_id, "expected": expected, "actual": actual}, sort_keys=True)


# JS literal builders: every standalone row is a JS expression for [replies, expected] (or a list of such pairs when multi is set).
def q(name: str) -> str:
    return "'%s'" % name


def A(*names: str) -> str:
    return "[" + ",".join(q(n) for n in names) + "]"


def L(*items: str) -> str:
    return "[" + ",".join(items) + "]"


def RP(name: str, failed: str = "false") -> str:
    return "{name:%s,failed:%s}" % (q(name), failed)


def C(replies: str, expected: str) -> str:
    return "[" + replies + "," + expected + "]"


@dataclass(frozen=True)
class Row:
    id: str
    args: str
    expected: Any
    multi: bool = False


F = RP("a")
T = RP("a", "true")
X = RP("x", "true")
ROWS: list[Row] = []

# Sizes: one, two and three reviewers, every order.
ROWS.append(Row("S1", C(L(RP("r-a")), A("r-a")), PASS))
for perm in itertools.permutations(["r-a", "r-b"]):
    ROWS.append(Row("S2-" + "".join(p[-1] for p in perm), C(L(*[RP(n) for n in perm]), A("r-a", "r-b")), PASS))
for perm in itertools.permutations(["r-a", "r-b", "r-c"]):
    ROWS.append(Row("S3-" + "".join(p[-1] for p in perm), C(L(*[RP(n) for n in perm]), A("r-a", "r-b", "r-c")), PASS))
ROWS.append(Row("S1m", C("[]", A("r-a")), result(False, missing=["r-a"])))
ROWS.append(Row("S2m", C(L(RP("r-a")), A("r-a", "r-b")), result(False, missing=["r-b"])))
ROWS.append(Row("S3m", C(L(RP("r-a"), RP("r-b")), A("r-a", "r-b", "r-c")), result(False, missing=["r-c"])))

# Refusals.
ROWS.append(Row("R1", C(L(RP("a")), A("a", "b")), result(False, missing=["b"])))
ROWS.append(Row("R2", C(L(RP("a"), RP("a")), A("a")), result(False, duplicate=["a"])))
ROWS.append(Row("R3", C(L(RP("a"), RP("x")), A("a")), result(False, unexpected=["x"])))
ROWS.append(Row("R4", C(L(RP("a"), RP("c")), A("a", "b")), result(False, missing=["b"], unexpected=["c"])))
ROWS.append(Row("R5", C(L(RP("a")), A("a", "b")), result(False, missing=["b"])))
ROWS.append(Row("R6", C(L(RP("a"), RP("b", "true")), A("a", "b")), result(False, failed=["b"])))
ROWS.append(Row("R7", C(L(RP("a"), RP("b", "true"), RP("c")), A("a", "b", "c")), result(False, failed=["b"])))

# Strict failed: only a literal false passes.
ROWS.append(Row("F1", C(L(RP("a", "true")), A("a")), result(False, failed=["a"])))
ROWS.append(Row("F2", C(L(RP("a", "'false'")), A("a")), result(False, failed=["a"])))
ROWS.append(Row("F3", C(L(RP("a", "0")), A("a")), result(False, failed=["a"])))
ROWS.append(Row("F4", C(L(RP("a", "null")), A("a")), result(False, failed=["a"])))
ROWS.append(Row("F5", C(L(RP("a", "1")), A("a")), result(False, failed=["a"])))
ROWS.append(Row("F6", C(L("{name:'a'}"), A("a")), result(False, failed=["a"])))
ROWS.append(Row("F7", C(L("{name:'a',failed:false,verdict:'fail'}"), A("a")), PASS))

# Expected list: empty, not an array, null, blank or non-string entries.
ROWS.append(Row("E1", C(L(RP("a")), "[]"), EMPTY))
ROWS.append(Row("E2", C(L(RP("a")), "'a'"), EMPTY))
ROWS.append(Row("E3", C(L(RP("a")), "null"), EMPTY))
ROWS.append(Row("E4", C(L(RP("a")), A("a", " ")), EMPTY))
ROWS.append(Row("E5", C(L(RP("a")), "['a',7]"), EMPTY))
ROWS.append(Row("E6", C(L(RP("a"), RP("b")), A("a", "a", "b")), result(False, duplicate=["a"])))
ROWS.append(Row("E7", C("[]", A("a", "a")), result(False, missing=["a"], duplicate=["a"])))

# Malformed replies: a non-array is no replies; a bad entry is the positional marker reply[i].
ROWS.append(Row("M-1", C("null", A("a")), result(False, missing=["a"])))
ROWS.append(Row("M-2", C("'x'", A("a")), result(False, missing=["a"])))
ROWS.append(Row("M-3", C(L("null", q("a"), "{}", "{name:''}", "{name:'  '}", "{name:5}", RP("a")), A("a")),
                result(False, unexpected=["reply[0]", "reply[1]", "reply[2]", "reply[3]", "reply[4]", "reply[5]"])))
ROWS.append(Row("M-4", C(L(RP(" a")), A("a")), result(False, missing=["a"], unexpected=[" a"])))
ROWS.append(Row("M-5", C(L(RP("A")), A("a")), result(False, missing=["a"], unexpected=["A"])))
ROWS.append(Row("M-6", C(L("null", RP("reply[0]"), RP("a")), A("a")), result(False, unexpected=["reply[0]"])))
ROWS.append(Row("M-7", C("[null]", A("reply[0]")), result(False, missing=["reply[0]"], unexpected=["reply[0]"])))

# Repeated replies: the fixed P1 table. Each order is its own row.
P1_EXPECTED = result(False, duplicate=["a"], unexpected=["x"], failed=["a", "x"])
for order, items in {"FTX": [F, T, X], "FXT": [F, X, T], "TFX": [T, F, X], "TXF": [T, X, F], "XFT": [X, F, T], "XTF": [X, T, F]}.items():
    ROWS.append(Row("P1-" + order, C(L(*items), A("a")), P1_EXPECTED))
ROWS.append(Row("P2", C(L(RP("a", "true"), RP("a")), A("a")), result(False, duplicate=["a"], failed=["a"])))
ROWS.append(Row("P3", C(L(RP("a"), RP("x", "true")), A("a")), result(False, unexpected=["x"], failed=["x"])))

# Prototype names: lookups use Map and Set only.
ROWS.append(Row("X1", C("[]", A("constructor")), result(False, missing=["constructor"])))
ROWS.append(Row("X2", C(L(RP("r-a"), RP("constructor")), A("r-a")), result(False, unexpected=["constructor"])))
ROWS.append(Row("X3", C(L(RP("constructor"), RP("tostring"), RP("valueof")), A("constructor", "tostring", "valueof")), PASS))
ROWS.append(Row("X4", C("[]", A("__proto__")), result(False, missing=["__proto__"])))
ROWS.append(Row("X5", C(L(RP("r-a"), RP("__proto__")), A("r-a")), result(False, unexpected=["__proto__"])))
ROWS.append(Row("X6", C(L(RP("constructor"), RP("constructor")), A("constructor")), result(False, duplicate=["constructor"])))

# undefined inputs.
ROWS.append(Row("U1", C("undefined", A("r-a")), result(False, missing=["r-a"])))
ROWS.append(Row("U2", C("[]", "undefined"), EMPTY))
ROWS.append(Row("U3", C("[]", "['r-a',undefined]"), EMPTY))
ROWS.append(Row("U4", C("undefined", "undefined"), EMPTY))
ROWS.append(Row("U5", C(L("undefined", RP("r-a")), A("r-a")), result(False, unexpected=["reply[0]"])))
ROWS.append(Row("U6", C(L("{name:'r-a',failed:undefined}"), A("r-a")), result(False, failed=["r-a"])))
ROWS.append(Row("U7", C(L("{name:undefined,failed:false}"), A("r-a")), result(False, missing=["r-a"], unexpected=["reply[0]"])))

# Determinism: sorted lists, and the same result in every order.
ROWS.append(Row("D1", C("[]", A("c", "b", "a")), result(False, missing=["a", "b", "c"])))
D2_REPLIES = [RP("r-c", "true"), RP("r-a"), RP("x"), RP("r-b")]
D2_PAIRS = []
for exp_perm in itertools.permutations(["r-a", "r-b", "r-c"]):
    for reply_perm in itertools.permutations(D2_REPLIES):
        D2_PAIRS.append(C(L(*reply_perm), A(*exp_perm)))
ROWS.append(Row("D2", "[" + ",".join(D2_PAIRS) + "]", [result(False, unexpected=["x"], failed=["r-c"])] * len(D2_PAIRS), multi=True))
ROWS.append(Row("D3", C(L("null", RP("r-a")), A("r-a")), result(False, unexpected=["reply[0]"])))
ROWS.append(Row("D4", C(L(RP("r-a"), "null"), A("r-a")), result(False, unexpected=["reply[1]"])))
ROWS.append(Row("D5", C(L(RP("r-b", "true"), RP("y"), RP("r-a", "true"), RP("x")), A("r-b", "r-a")),
                result(False, unexpected=["x", "y"], failed=["r-a", "r-b"])))


# The standalone runner: one node process loads the module through ts_loader.js, reports the preflight, and runs every standalone row.
NODE = r"""
let inp = '';
process.stdin.on('data', (d) => { inp += d; }).on('end', () => {
  const util = require('node:util');
  const req = JSON.parse(inp);
  const { loadTs } = require(req.loader);
  const mod = loadTs(req.acceptance);
  const fn = mod.rosterRoundCheck;
  const cases = req.cases.map((c) => {
    const args = (new Function('return (' + c.args + ');'))();
    const calls = c.multi ? args : [args];
    const before = structuredClone(calls);
    try {
      const values = calls.map((pair) => fn(pair[0], pair[1]));
      return { id: c.id, status: 'ok', value: c.multi ? values : values[0], unchanged: util.isDeepStrictEqual(calls, before) };
    } catch (e) {
      return { id: c.id, status: 'threw', error: String((e && e.message) || e) };
    }
  });
  process.stdout.write(JSON.stringify({ loaded: true, exported: typeof fn, cases }));
});
"""

_CACHE: dict[str, dict[str, Any]] | None = None


def _batch() -> dict[str, dict[str, Any]]:
    global _CACHE
    if _CACHE is None:
        payload = json.dumps({"loader": str(LOADER), "acceptance": str(ACCEPTANCE),
                              "cases": [{"id": r.id, "args": r.args, "multi": r.multi} for r in ROWS]})
        try:
            proc = subprocess.run(["node", "-e", NODE], input=payload, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as exc:
            raise RunError("standalone run: timeout") from exc
        if proc.returncode != 0:
            raise RunError(f"standalone run: node exit {proc.returncode}: {proc.stderr.strip()[-400:]}")
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RunError(f"standalone run: undecodable output: {exc}") from exc
        if out.get("loaded") is not True:
            raise RunError("standalone run: module did not load")
        if out.get("exported") != "function":
            raise RunError("export missing: rosterRoundCheck")
        _CACHE = {c["id"]: c for c in out["cases"]}
    return _CACHE


def standalone(row_id: str) -> Any:
    case = _batch().get(row_id)
    if case is None:
        raise RunError(f"{row_id}: no result")
    if case["status"] != "ok":
        raise RunError(f"{row_id}: call threw: {case['error']}")
    if case["unchanged"] is not True:
        raise RunError(f"{row_id}: an input changed during the call")
    return case["value"]


def shared(replies: list, expected: list) -> Any:
    """The shared run() helper; any failure it raises (AssertionError, decode error, timeout) is an invalid run, not a contract result."""
    try:
        (value,) = run([["rosterRoundCheck", [replies, expected]]], workflow=str(ACCEPTANCE))
    except Exception as exc:
        raise RunError(f"shared run: {type(exc).__name__}: {exc}") from exc
    return value


class RosterRoundCheckContract(unittest.TestCase):
    """Each standalone row is its own test method, named by its row id."""


def _row_test(row: Row):
    def test(self):
        actual = standalone(row.id)
        if actual != row.expected:
            raise ContractMismatch(mismatch(row.id, row.expected, actual))
    test.__doc__ = row.id
    return test


for _row in ROWS:
    setattr(RosterRoundCheckContract, "test_" + _row.id.replace("-", "_").lower(), _row_test(_row))


class RosterRoundCheckShared(unittest.TestCase):
    """H1-H3: the same clean results through the shared run() helper."""

    def check(self, row_id: str, replies: list, expected: list) -> None:
        actual = shared(replies, expected)
        if actual != PASS:
            raise ContractMismatch(mismatch(row_id, PASS, actual))

    def test_h1_one_reviewer(self):
        self.check("H1", [{"name": "r-a", "failed": False}], ["r-a"])

    def test_h2_two_reviewers(self):
        self.check("H2", [{"name": "r-a", "failed": False}, {"name": "r-b", "failed": False}], ["r-a", "r-b"])

    def test_h3_three_reviewers(self):
        self.check("H3", [{"name": "r-a", "failed": False}, {"name": "r-b", "failed": False}, {"name": "r-c", "failed": False}],
                   ["r-a", "r-b", "r-c"])


if __name__ == "__main__":
    unittest.main()
