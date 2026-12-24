"""The rules of vouch, with no I/O: the checks, the record shapes, and what makes a file pass.

A record is a plain dict, tied to a file's text by `fp`, the SHA-256 of the file's bytes (CONTRACT.md). Nothing here imports another vouch module.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence

# What a file needs before it is signed off. This is the one place the checks are written.
CHECKS = ("recall", "precision", "mechanical")

PASSED = "signed off by vouch"
NOT_PASSED = "Not passed"
NOT_RECORDED = "not recorded"
BYTES_CHANGED = "not recorded (its bytes changed)"

# The finding kind that fails each check. A note fails neither. A reply nobody can read may hold either, so it fails both.
BLOCKING = {"precision": "false-claim", "recall": "hidden-risk"}
UNREADABLE = "unreadable-reply"


class VouchError(Exception):
    """A refusal the caller can fix: a blank name, a file that cannot be read, a log line that is not JSON. The message says what to change."""


class Usage(VouchError):
    """The command was typed wrong (exit 2)."""


_T3_RUN_ID = re.compile(r"^[0-9a-f]{32}$")
_SQLITE_ASK_ID = re.compile(r"^[0-9]{1,31}$")


def parse_decision_id(value: Any) -> Optional[Tuple[str, str]]:
    """Classify a decision identifier as ('t3', lowered_32_hex) or ('sqlite', 1..31 ascii digits), else None.
    Rejects Unicode digits, >=32-digit decimal strings (except exact 32-hex T3 ids), and arbitrary text."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    lowered = text.lower()
    if _T3_RUN_ID.fullmatch(lowered):
        return ("t3", lowered)
    if _SQLITE_ASK_ID.fullmatch(text):
        return ("sqlite", text)
    return None


class LedgerError(VouchError):
    """The owner's ledger cannot be read, or an ask in it is not readable. Fails closed: the file is not signed off. `cause` is a fixed, safe log code."""

    def __init__(self, message: str, cause: str = "ledger-error") -> None:
        super().__init__(message)
        self.cause = cause


class WaiveRefused(VouchError):
    """A `waive` the rules refuse: nothing is written. `why` is the short reason and `cause` (when set) is a fixed, safe ledger code."""

    def __init__(self, message: str, why: str, cause: str | None = None) -> None:
        super().__init__(message)
        self.why = why
        self.cause = cause


Record = Dict[str, Any]


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def name_of(path: str) -> str:
    """The file's name without its folder: two files with one name are not told apart, a moved file is still the same file."""
    parts = [part for part in re.split(r"[\\/]", path) if part != ""]
    return parts[-1] if parts else path


def contents(records: Sequence[Record]) -> List[Record]:
    return [r for r in records if r.get("t") == "content"]


def same_person(name: Any) -> str:
    """A name as compared for independence: trimmed and lower-cased. Not text gives the empty name, which no one has."""
    return name.strip().lower() if isinstance(name, str) else ""


def writers(records: Sequence[Record], fp: str) -> List[str]:
    """Who recorded these bytes: the `by` of every content record that holds them, normalised by `same_person`.
    The same bytes submitted under another file name by somebody else add a writer."""
    out: List[str] = []
    for record in contents(records):
        who = same_person(record.get("by"))
        if record.get("fp") == fp and who != "" and who not in out:
            out.append(who)
    return out


def independent_checks(records: Sequence[Record], fp: str) -> List[Record]:
    """The records with every check of these bytes that a writer of them made taken out: an author's own check counts for nothing."""
    own = writers(records, fp)
    return [r for r in records if not (r.get("t") == "check" and r.get("fp") == fp and same_person(r.get("by")) in own)]


def latest_check(records: Sequence[Record], fp: str, check: str) -> Optional[Record]:
    for record in reversed(records):
        if record.get("t") == "check" and record.get("fp") == fp and record.get("check") == check:
            return record
    return None


def lacking(records: Sequence[Record], fp: str) -> List[str]:
    """The checks whose latest record for these bytes is not a pass, or that have none."""
    return [check for check in CHECKS if (latest_check(records, fp, check) or {}).get("passed") is not True]


def checks_run(records: Sequence[Record], fp: str) -> List[str]:
    """The checks that ran for these bytes, each once, in the order they first appear."""
    seen: List[str] = []
    for record in records:
        if record.get("t") == "check" and record.get("fp") == fp and record.get("check") not in seen:
            seen.append(record.get("check"))
    return seen


def misleading(judgment: Record) -> List[Record]:
    """The misleading things this judgment found. A reply nobody could read says nothing yet, so it is not one: the same text may be
    read again. Records from before reviewers gave each finding a kind have none."""
    return [f for f in judgment.get("findings", ()) if f.get("kind") == BLOCKING.get(judgment.get("check", ""))]


def standing(records: Sequence[Record], fp: str, sources: Dict[str, str]) -> List[Record]:
    """The judgments that found this exact text, with this exact evidence, misleading. They hold until the text or its evidence changes,
    whatever a later review of the same text says and whatever paths the text and its evidence have."""
    same = {r["submission"] for r in records if r.get("kind") == "mechanical" and r.get("fp") == fp
            and set(r.get("sources", {}).values()) == set(sources.values())}
    return [r for r in records if r.get("kind") == "judgment" and r.get("submission") in same and misleading(r)]
