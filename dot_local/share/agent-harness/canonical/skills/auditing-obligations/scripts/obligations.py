"""The obligation register and the verdict table: columns, the values each may hold, and the count line a report carries.

Not a CLI. merge_obligations.py, shard_obligations.py and check_coverage.py import it. references/obligations.md states the same schema in words;
tests/auditing-obligations/test_skill.py fails when they differ. Stdlib only.

`target` is free text on purpose: whatever the obligation is about and where its live state can be read (a repository, a page, a person's reply, a
calendar entry, a running service, a document, a number). No list of categories is kept here, so a new kind of work needs no change to this file.
"""
import re

COLUMNS = ["id", "source", "ref", "time", "type", "kind", "words", "target", "check"]
TYPES = ["intent", "idea", "ask", "decision", "promise", "expectation"]
KINDS = ["explicit", "implicit"]
VERDICT_COLUMNS = ["id", "verdict", "probe", "probed_at", "evidence"]
VERDICTS = ["DONE", "PARTIAL", "GATED", "DROPPED", "UNVERIFIED"]
NEEDS_PROBE = {"DONE", "PARTIAL", "DROPPED"}   # a claim about live state: it needs the read that shows it, and when it was made
ATTENTION = {"PARTIAL", "DROPPED", "UNVERIFIED"}  # what blocks a hand-over without the owner's sign-off; GATED is waiting on a named gate
NOT_A_PROBE = {"transcript", "the transcript", "session", "session record", "the session record", "the closeout", "closeout", "the report", "n/a", "none", "-", "the agent's own account", "agent's own account"}
ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?(\.\d+)?(Z|[+-]\d\d:?\d\d)?$")


def read_table(path, columns):
    """Return (rows as dicts, problems). Tab-separated, one header exactly `columns`, no quoting; a blank line is skipped."""
    with open(path, encoding="utf-8") as f:
        lines = [l.rstrip("\n") for l in f if l.strip()]
    if not lines or lines[0].split("\t") != columns:
        return [], [f"{path}: the header must be exactly: {chr(9).join(columns)}"]
    rows, problems = [], []
    for n, line in enumerate(lines[1:], 2):
        cells = line.split("\t")
        if len(cells) != len(columns):
            problems.append(f"{path} line {n}: {len(cells)} columns, want {len(columns)}")
            continue
        rows.append(dict(zip(columns, cells)))
    return rows, problems


def load_obligations(path):
    rows, problems = read_table(path, COLUMNS)
    seen = set()
    for r in rows:
        who = r["id"] or "(no id)"
        if not ID.match(r["id"]):
            problems.append(f"{who}: the id must start with a letter and hold letters, digits, `_` or `-`")
        if r["id"] in seen:
            problems.append(f"{who}: the id is repeated")
        seen.add(r["id"])
        if r["type"] not in TYPES:
            problems.append(f"{who}: type {r['type']!r} is not one of {', '.join(TYPES)}")
        if r["kind"] not in KINDS:
            problems.append(f"{who}: kind {r['kind']!r} is not explicit or implicit")
        for col in ("source", "ref", "time", "words", "target", "check"):
            if not r[col].strip():
                problems.append(f"{who}: {col} is empty")
    if not rows and not problems:
        problems.append(f"{path}: the register has no rows")
    return rows, problems


def load_verdicts(path, known=None):
    rows, problems = read_table(path, VERDICT_COLUMNS)
    seen = set()
    for r in rows:
        who = r["id"] or "(no id)"
        if known is not None and r["id"] not in known:
            problems.append(f"{who}: a verdict for an id that is not in the register")
        if r["id"] in seen:
            problems.append(f"{who}: more than one verdict row")
        seen.add(r["id"])
        if r["verdict"] not in VERDICTS:
            problems.append(f"{who}: verdict {r['verdict']!r} is not one of {', '.join(VERDICTS)}")
            continue
        if not r["evidence"].strip():
            problems.append(f"{who}: {r['verdict']} needs evidence (for UNVERIFIED, the reason it was not checked; for GATED, the gate)")
        if r["verdict"] in NEEDS_PROBE:
            if not r["probe"].strip() or r["probe"].strip().lower() in NOT_A_PROBE:
                problems.append(f"{who}: {r['verdict']} needs `probe`: the live read that was made (a command, a page or a record read now), not the closeout or the transcript")
            if not ISO.match(r["probed_at"].strip()):
                problems.append(f"{who}: {r['verdict']} needs `probed_at` as an ISO time, the moment the live read was made")
    return rows, problems


def counts(verdict_rows):
    out = {v: 0 for v in VERDICTS}
    for r in verdict_rows:
        if r["verdict"] in out:
            out[r["verdict"]] += 1
    return out


def count_line(total, tally):
    return "Counts: total=%d " % total + " ".join(f"{v}={tally[v]}" for v in VERDICTS)
