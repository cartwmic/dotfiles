from __future__ import annotations

import hashlib
import json
import re


CURRENT = {
    "empty-promise": ("Promise check", "Promise lead", "supported and unsupported promises"),
    "unverified-assertion": ("Claim check", "Claims lead", "backed and unproved claims"),
    "quantitative-show-work": ("Figures", "Claims lead", "sourced and unsourced figures"),
    "claim-check": ("Evidence", "Claims lead", "supported and unsupported claims"),
    "intent-preservation": ("Intent", "Review lead", "kept and dropped requirements"),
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
    key = fingerprint(incident, row.get("start_byte"), sentence)
    cases = record.setdefault("cases", {})
    old = cases.get(key)
    if old and old.get("owner_message"):
        if row.get("owner_message") and row != old:
            raise ValueError("An owner answer is already bound to this passage")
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
    cases[key] = row
    return key


def reserved(record):
    return {key: row for key, row in record.get("cases", {}).items()
            if row.get("split") == "unseen" and row.get("owner_message") and row.get("owner_reason")
            and row.get("question") == record.get("question") and type(row.get("verdict")) is bool}


def permission(record, program, version):
    existing = record.get("program")
    if existing and (existing != program or record.get("duplicate") or len(record.get("misses", [])) >= 2):
        raise ValueError(
            f"Whose answers are we scoring against? Which program already asks this? "
            f"Reuse {existing} and test against the owner's answers. "
            f"Run agent-cases resolve {record['name']} --answers owner --reuse {existing}"
        )
    return bool(existing and authorized(record, version))


def authorized(record, version):
    score = record.get("score", {})
    cases = reserved(record)
    return (score.get("version") == version and score.get("set") == fingerprint(cases)
            and score.get("tested") == len(cases) and {x["verdict"] for x in cases.values()} == {True, False}
            and score.get("use") == "live" and bool(score.get("approval")))


def finish_score(record, version, answers):
    cases = reserved(record)
    if not cases or set(answers) != set(cases) or any(type(v) is not bool for v in answers.values()):
        raise ValueError("Incomplete answers cannot authorize a check")
    expected = {k: row["verdict"] for k, row in cases.items()}
    if set(expected.values()) != {True, False}:
        raise ValueError("Keep both a catch and a clean case unseen")
    missed = sum(expected[k] and not answer for k, answer in answers.items())
    false = sum(not expected[k] and answer for k, answer in answers.items())
    score = dict(version=version, set=fingerprint(cases), tested=len(cases),
                 missed=missed, false_alarms=false, use="pending")
    record["score"] = score
    if not (missed or false):
        record["misses"] = []
    elif version not in record.setdefault("misses", []):
        record["misses"].append(version)
    return score
