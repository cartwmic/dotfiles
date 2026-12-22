"""The rules of vouch, with no I/O: levels, the record shapes, and what makes a file pass.

A record is a plain dict, tied to a file's text by `fp`, the SHA-256 of the file's bytes. The on-disk shape is the one the agent kit's
`vouch` wrote (CONTRACT.md), so a log written by either command is read by the other. Nothing here imports another vouch module.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence

# The levels: what a file recorded at each level needs before it passes. This is the one place the names and their checks are written.
LEVELS: Dict[str, List[str]] = {
    "sign-off": ["recall", "precision", "mechanical"],
    "answer": ["precision"],
    "read-only": [],
}

FILE_WORD = "{file}"
OUTPUT_LIMIT = 16384  # the most output bytes kept from a check's command; when there is more, the start is dropped

PASSED = "passed"
NOT_PASSED = "Not passed"
NOT_RECORDED = "not recorded"
BYTES_CHANGED = "not recorded (its bytes changed)"
WAIVED = "waived"

# The states `verify --json` reports. Only passed and waived at level sign-off mean sign-off; that is `sign_off` below.
STATES = ("passed", "waived", "lowered", "failed", "not-recorded", "bytes-changed")
SIGN_OFF_LEVEL = "sign-off"

# The finding kind that fails each check. A note fails neither. A reply nobody can read may hold either, so it fails both.
BLOCKING = {"precision": "false-claim", "recall": "hidden-risk"}
UNREADABLE = "unreadable-reply"


def sign_off(state: Optional[str], level: Optional[str]) -> bool:
    """The one sign-off rule: a file is signed off only when it passed, or was waived, at level sign-off. Every caller reads this."""
    return state in ("passed", "waived") and level == SIGN_OFF_LEVEL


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


class LowerRefused(VouchError):
    def __init__(self, message: str, why: str) -> None:
        super().__init__(message)
        self.why = why


class SelfVouch(VouchError):
    """The name given as the checker is one that recorded these bytes: the author of a file cannot vouch for it."""

    def __init__(self, message: str, fp: str) -> None:
        super().__init__(message)
        self.why = "self-vouch"
        self.fp = fp


Record = Dict[str, Any]


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def name_of(path: str) -> str:
    """The file's name without its folder: two files with one name are not told apart, a moved file is still the same file."""
    parts = [part for part in re.split(r"[\\/]", path) if part != ""]
    return parts[-1] if parts else path


def cut_marker(cut: int) -> str:
    return f"[vouch: the first {cut} bytes of the output were dropped; this is the end of it]\n"


def contents(records: Sequence[Record]) -> List[Record]:
    return [r for r in records if r.get("t") == "content"]


def is_command_check(record: Record) -> bool:
    return record.get("kind") == "command"


def choosable_levels() -> List[str]:
    """The levels `add` accepts: those that need at least one check. `read-only` is reached only by lowering a recorded level."""
    return [name for name, needs in LEVELS.items() if needs]


def is_level(level: Any) -> bool:
    return isinstance(level, str) and level in LEVELS


def has_level(record: Record) -> bool:
    return is_level(record.get("level"))


def needs_of(level: str) -> List[str]:
    return LEVELS.get(level, [])


def recorded_level(records: Sequence[Record], fp: str) -> Optional[str]:
    """The level of the earliest content record of these bytes that has one (a record with none, or an unknown one, is skipped)."""
    for record in records:
        if record.get("fp") == fp and has_level(record):
            return record["level"]
    return None


def same_person(name: Any) -> str:
    """A name as compared for independence: trimmed and lower-cased. Not text gives the empty name, which no one has."""
    return name.strip().lower() if isinstance(name, str) else ""


def writers(records: Sequence[Record], fp: str) -> List[str]:
    """Who recorded these bytes: the `by` of every content record that holds them, whatever its level, normalised by `same_person`.
    A second `add` of the same bytes under another name, or a repair that adds them again, adds a writer."""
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


def lacking(records: Sequence[Record], fp: str, needs: Sequence[str]) -> List[str]:
    """The checks in `needs` whose latest record for these bytes is not a pass, or that have none."""
    return [check for check in needs if (latest_check(records, fp, check) or {}).get("passed") is not True]


def lighter_than(level: str) -> List[str]:
    """The levels that need strictly fewer checks than `level`, every one of which `level` needs too: where it can be lowered to."""
    needs = needs_of(level)
    return [name for name in LEVELS if len(needs_of(name)) < len(needs) and all(c in needs for c in needs_of(name))]


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def lowering(records: Sequence[Record], fp: str) -> Optional[Record]:
    """The last `lower` record for these bytes that is whole: a known level, and who, why and from which level, each as text."""
    for record in reversed(records):
        if (record.get("t") == "lower" and record.get("fp") == fp and is_level(record.get("level"))
                and _is_text(record.get("by")) and _is_text(record.get("reason")) and _is_text(record.get("from"))):
            return record
    return None


def level_of(records: Sequence[Record], fp: str) -> Optional[str]:
    """The level that governs these bytes: the last lowering, else the earliest recorded level. None when the bytes have no level."""
    recorded = recorded_level(contents(records), fp)
    if recorded is None:
        return None
    low = lowering(records, fp)
    return low["level"] if low else recorded


def checks_run(records: Sequence[Record], fp: str) -> List[str]:
    """The checks that ran for these bytes, each once, in the order they first appear."""
    seen: List[str] = []
    for record in records:
        if record.get("t") == "check" and record.get("fp") == fp and record.get("check") not in seen:
            seen.append(record.get("check"))
    return seen


def failed_checks(records: Sequence[Record], fp: str) -> List[str]:
    return [check for check in checks_run(records, fp) if (latest_check(records, fp, check) or {}).get("passed") is not True]


def misleading(judgment: Record) -> List[Record]:
    """The misleading things this judgment found. A reply nobody could read says nothing yet, so it is not one: the same text may be
    read again. Records from before reviewers gave each finding a kind have none."""
    return [f for f in judgment.get("findings", ()) if f.get("kind") == BLOCKING.get(judgment.get("check", ""))]


def standing(records: Sequence[Record], fp: str, sources: Dict[str, str]) -> List[Record]:
    """The judgments that found this exact text, with this exact evidence, misleading. They hold until the text or its evidence changes,
    whatever a later review of the same text says and whatever paths the text and its evidence have."""
    same = {r["submission"] for r in records if r.get("kind") == "mechanical" and r.get("fp") == fp
            and sorted(r.get("sources", {}).values()) == sorted(sources.values())}
    return [r for r in records if r.get("kind") == "judgment" and r.get("submission") in same and misleading(r)]
