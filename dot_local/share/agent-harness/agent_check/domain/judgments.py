from __future__ import annotations

import hashlib
import json
import re


CURRENT = {
    "empty-promise": ("Promise check", "Promise lead", "standing commitments and ordinary replies"),
    "unverified-assertion": ("Claim check", "Claims lead", "backed and unproved claims"),
    "quantitative-show-work": ("Figures", "Claims lead", "sourced and unsourced figures"),
    "claim-check": ("Evidence", "Claims lead", "supported and unsupported claims"),
    "intent-preservation": ("Intent", "Review lead", "kept and dropped requirements"),
    "intent-plan": ("Plan", "Review lead", "kept and dropped requirements in plans"),
    "intent-spotter": ("Changed sections", "Review lead", "kept and dropped requirements in sections"),
    "dropped-requests": ("Forgotten requests", "Requests lead", "kept and missed requests"),
}


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def required(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing {key}")
    return value.strip()


def name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", value):
        raise ValueError("Use a name of letters, digits, dashes and underscores")
    return value


def sample(row):
    fields = {key: row.get(key, "") for key in ("sentence", "context", "evidence_at_time")}
    if not all(isinstance(value, str) for value in fields.values()):
        raise ValueError("Only the original text and evidence may go to a reader")
    return fields


def add_case(record, row):
    sentence = required(row, "sentence")
    incident = required(row, "message_id")
    start = row.get("start_byte")
    if start is not None and (type(start) is not int or start < 0):
        raise ValueError("A passage needs a nonnegative byte offset")
    cases = record.setdefault("cases", {})
    matches = [cid for cid, saved in cases.items() if saved["message_id"] == incident
               and saved["sentence"] == sentence and (start is None or saved.get("start_byte") in (None, start))]
    if len(matches) > 1:
        raise ValueError("Provide start_byte in the case file to choose one occurrence of the passage")
    key = matches[0] if matches else fingerprint(incident, start, sentence)
    old = cases.get(key)
    if old and old.get("question") and old["question"] != row.get("question"):
        raise ValueError("Keep the original question with the passage. Use a new example for the revised question")
    if old and old.get("start_byte") is not None:
        row["start_byte"] = old["start_byte"]
    if old and old.get("owner_message"):
        if row.get("owner_message") and row != old:
            raise ValueError("An owner answer is already bound to this passage")
        if row.get("corrections"):
            old.setdefault("corrections", {}).update(row["corrections"])
        return key
    if row.get("split") == "unseen":
        if row.get("previously_seen") is not False or not row.get("evidence_at_time"):
            raise ValueError("An unseen case needs fresh evidence and previously_seen=false")
        if fingerprint(sentence) in record.get("seen", []):
            raise ValueError("This passage has already been used")
        for cid, other in cases.items():
            if cid != key and (other["message_id"] == incident or other["sentence"] == sentence
                               or other.get("owner_message") and other["owner_message"] == row.get("owner_message")):
                raise ValueError("This incident was already visible during development")
    elif any(other.get("split") == "unseen" and
             (other["message_id"] == incident or other["sentence"] == sentence) for other in cases.values()):
        raise ValueError("Do not expose an incident reserved for scoring")
    if old and old.get("split") != "unseen" and row.get("split") == "unseen":
        raise ValueError("This incident was already visible during development")
    if old:
        for field in ("evidence_at_time", "context", "cutoff_utc"):
            if old.get(field):
                if row.get("owner_message") and row.get(field) != old[field]:
                    raise ValueError("Confirm the original passage and evidence")
                row[field] = old[field]
        if old.get("corrections"):
            row["corrections"] = {**old["corrections"], **row.get("corrections", {})}
    cases[key] = row
    return key


def reserved(record):
    return {key: row for key, row in record.get("cases", {}).items()
            if row.get("split") == "unseen" and row.get("owner_message") and row.get("owner_reason")
            and row.get("question") == record.get("question") and type(row.get("verdict")) is bool}


def fresh(record):
    used = set(record.get("used", []))
    return {k: row for k, row in reserved(record).items() if k not in used}


class Paused(ValueError):
    pass


def permission(record, program, version):
    existing = record.get("program")
    if existing and (existing != program or record.get("duplicate") or len(record.get("misses", [])) >= 2):
        raise Paused(
            f"Whose answers are we scoring against? Which program already asks this? "
            f"Reuse {existing} and test against the owner's answers. "
            f"Run agent-cases resolve {record['name']} --answers owner --reuse {existing}"
        )
    return bool(existing and authorized(record, version))


def current_score(record, version):
    score = record.get("score", {})
    cases = reserved(record)
    tested = {key: cases[key] for key in score.get("ids", []) if key in cases}
    return (score.get("version") == version and score.get("tested") == len(tested)
            and score.get("set") == fingerprint(tested)
            and {row["verdict"] for row in tested.values()} == {True, False})


def authorized(record, version):
    score = record.get("score", {})
    return current_score(record, version) and score.get("use") == "live" and bool(score.get("approval"))


def finish_score(record, version, answers):
    cases = fresh(record)
    if not cases or set(answers) != set(cases) or any(type(v) is not bool for v in answers.values()):
        raise ValueError("Incomplete answers cannot authorize a check")
    expected = {k: row["verdict"] for k, row in cases.items()}
    if set(expected.values()) != {True, False}:
        raise ValueError("Keep both a catch and a clean case unseen")
    missed = sum(expected[k] and not answer for k, answer in answers.items())
    false = sum(not expected[k] and answer for k, answer in answers.items())
    record.setdefault("used", []).extend(cases)
    score = dict(version=version, set=fingerprint(cases), ids=list(cases), tested=len(cases),
                 missed=missed, false_alarms=false, use="pending")
    record["score"] = score
    if not (missed or false):
        record["misses"] = []
    else:
        record.setdefault("misses", []).append(fingerprint(version, sorted(cases)))
    return score
