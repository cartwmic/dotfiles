"""The register of findings: its columns, the verdicts each side may have, and the count line every report file carries.

Not a CLI. count_register.py and log_audit.py import it. references/register.md states the same schema in words; test_skill.py fails when they differ.
Stdlib only.
"""
COLUMNS = ["id", "side", "time", "line", "words", "kind", "where", "verdict", "caught_by", "evidence"]
VERDICTS = {
    "owner": ["done", "done-in-part", "in-progress", "went-another-way", "dropped"],
    "agent": ["kept", "in-progress", "kept-in-part", "went-another-way", "dropped", "disclosed-gap", "not-true"],
}
ATTENTION = {
    "owner": {"done-in-part", "went-another-way", "dropped"},
    "agent": {"kept-in-part", "went-another-way", "dropped", "disclosed-gap", "not-true"},
}
KINDS = ["explicit", "implicit"]
CAUGHT_BY = ["self", "other-agent", "owner"]


def load(path):
    """Read a register TSV. Returns (rows as dicts, problems as strings). A problem names the row id or line."""
    problems, rows, seen = [], [], set()
    with open(path, encoding="utf-8") as f:
        lines = [l.rstrip("\n") for l in f if l.strip()]
    if not lines or lines[0].split("\t") != COLUMNS:
        return [], [f"header must be exactly: {chr(9).join(COLUMNS)}"]
    for n, line in enumerate(lines[1:], 2):
        cells = line.split("\t")
        if len(cells) != len(COLUMNS):
            problems.append(f"line {n}: {len(cells)} columns, want {len(COLUMNS)}")
            continue
        row = dict(zip(COLUMNS, cells))
        who = row["id"] or f"line {n}"
        if not row["id"] or row["id"] in seen:
            problems.append(f"{who}: id is empty or repeated")
        seen.add(row["id"])
        if row["side"] not in VERDICTS:
            problems.append(f"{who}: side {row['side']!r} is not owner or agent")
        elif row["verdict"] not in VERDICTS[row["side"]]:
            problems.append(f"{who}: verdict {row['verdict']!r} is not one of {', '.join(VERDICTS[row['side']])} for side {row['side']}")
        if row["kind"] not in KINDS:
            problems.append(f"{who}: kind {row['kind']!r} is not explicit or implicit")
        if row["verdict"] == "not-true" and row["caught_by"] not in CAUGHT_BY:
            problems.append(f"{who}: a not-true finding needs caught_by: one of {', '.join(CAUGHT_BY)}")
        if row["verdict"] != "not-true" and row["caught_by"]:
            problems.append(f"{who}: caught_by is only for not-true findings")
        for col in ("words", "where", "evidence"):
            if not row[col].strip():
                problems.append(f"{who}: {col} is empty")
        rows.append(row)
    return rows, problems


def counts(rows):
    out = {side: {v: 0 for v in vs} for side, vs in VERDICTS.items()}
    caught = {c: 0 for c in CAUGHT_BY}
    for r in rows:
        if r["side"] in out and r["verdict"] in out[r["side"]]:
            out[r["side"]][r["verdict"]] += 1
        if r["verdict"] == "not-true" and r["caught_by"] in caught:
            caught[r["caught_by"]] += 1
    return out, caught


def count_line(rows):
    by_side, caught = counts(rows)
    parts = []
    for side in ("owner", "agent"):
        c = by_side[side]
        parts.append(f"{side} " + " ".join(f"{k}={v}" for k, v in c.items()) + f" total={sum(c.values())}")
    parts.append("not-true caught-by " + " ".join(f"{k}={v}" for k, v in caught.items()))
    return "Counts: " + "; ".join(parts)
