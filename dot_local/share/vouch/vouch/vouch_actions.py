"""The four things vouch does, against ports it is handed: a store, the file's bytes, a clock and a command runner.

Nothing here touches the disk, the clock or a process; `vouch_disk.py` supplies those. A refusal raises Usage (typed wrong) or VouchError.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence

from vouch import vouch_rules as d
from vouch.vouch_rules import LowerRefused, Record, SelfVouch, Usage, VouchError


@dataclass
class RunResult:
    exit: int
    out: str
    cut: int = 0


class Store(Protocol):
    def records(self) -> List[Record]: ...
    def append(self, record: Record) -> None: ...


class Files(Protocol):
    def read(self, path: str) -> bytes: ...


class Clock(Protocol):
    def now(self) -> str: ...


class Runner(Protocol):
    def run(self, argv: Sequence[str]) -> RunResult: ...


@dataclass
class Ports:
    store: Store
    files: Files
    clock: Clock
    runner: Optional[Runner] = None


@dataclass
class Added:
    fp: str
    name: str
    level: str
    appended: bool


@dataclass
class Ran:
    ran: bool
    bytes_changed: bool = False
    passed: bool = False
    exit: int = 0
    reason: str = ""
    fp: str = ""


@dataclass
class Verdict:
    passed: bool
    says: str
    fp: str
    level: Optional[str]
    lacking: List[str] = field(default_factory=list)
    failed: List[Dict[str, Any]] = field(default_factory=list)
    lowered: Optional[Record] = None


def add_file(ports: Ports, path: str, by: str, level: str) -> Added:
    """Record the file's exact bytes, who recorded it, when, and its level. The level is recorded once: the same bytes under the same name
    again change nothing, whatever level it names. A record with no level, or one this release does not know, does not count."""
    if by.strip() == "":
        raise Usage("name who recorded it (by)")
    levels = d.choosable_levels()
    if level not in levels:
        what = "name a level" if level == "" else f'level "{level}" cannot be chosen'
        raise Usage(f"{what} (levels: {', '.join(levels)})")
    fp = d.fingerprint(ports.files.read(path))
    name = d.name_of(path)
    before = ports.store.records()
    known = any(r.get("fp") == fp and r.get("name") == name and d.has_level(r) for r in d.contents(before))
    added: Record = {"t": "content", "fp": fp, "name": name, "by": by.strip(), "at": ports.clock.now(), "level": level}
    if not known:
        ports.store.append(added)
    return Added(fp, name, d.level_of(before if known else [*before, added], fp) or level, not known)


def lower_file(ports: Ports, path: str, level: str, by: str, reason: str) -> Record:
    """Record that this file's level is lowered to `level`. Refused when any check's latest record for these bytes did not pass: only work
    that could not be checked may go out lighter. The level must need strictly fewer checks than the one that governs now."""
    if by.strip() == "":
        raise Usage("name who lowered it (by)")
    if reason.strip() == "":
        raise Usage("a reason is required to lower a level")
    fp = d.fingerprint(ports.files.read(path))
    records = ports.store.records()
    name = d.name_of(path)
    if not any(r.get("fp") == fp for r in d.contents(records)):
        changed = any(r.get("name") == name for r in d.contents(records))
        raise LowerRefused(f"{path}: {'not recorded (its bytes changed)' if changed else 'not recorded'}; only a recorded file can be lowered", "not-recorded")
    current = d.level_of(records, fp)
    if current is None:
        raise LowerRefused(f"{path}: recorded with no level this release knows; record it with a level first", "no-level")
    failed = d.failed_checks(records, fp)
    if failed:
        raise LowerRefused(
            f"{path}: a check ran and found faults ({', '.join(failed)}). Only work that could not be checked may go out lighter; "
            "the failed check comes to the file's owner", "faults")
    lighter = d.lighter_than(current)
    if not lighter:
        raise LowerRefused(f"{path}: already at the lightest level ({current}); no level is lighter", "lightest")
    if level not in lighter:
        what = "name a level" if level == "" else f'level "{level}" is not lighter than "{current}"'
        raise LowerRefused(f"{what} (lighter levels: {', '.join(lighter)})", "not-lighter")
    lowered: Record = {"t": "lower", "fp": fp, "level": level, "from": current, "by": by.strip(), "reason": reason.strip(), "at": ports.clock.now()}
    ports.store.append(lowered)
    return lowered


def run_check(ports: Ports, path: str, check: str, by: str, argv: Sequence[str], how: str) -> Ran:
    """Run `argv` with `{file}` in any argument replaced by `path`, and record the result as the check `check` for exactly this file's
    bytes: a clean exit is a pass, anything else a fail. The file must be recorded, or nothing runs. Whoever recorded these bytes (any content
    record's `by`, compared trimmed and lower-cased) cannot run a check for them: SelfVouch, and nothing runs or is appended. A file that
    changes while the command runs is refused: the result would not be for the bytes that were recorded."""
    if check.strip() == "":
        raise Usage("name the check (CHECK)")
    if by.strip() == "":
        raise Usage("name who ran it (by)")
    if len(argv) == 0 or argv[0] == "":
        raise Usage("no command given after --")
    assert ports.runner is not None
    fp = d.fingerprint(ports.files.read(path))
    files = d.contents(ports.store.records())
    if not any(r.get("fp") == fp for r in files):
        return Ran(ran=False, bytes_changed=any(r.get("name") == d.name_of(path) for r in files))
    if d.same_person(by) in d.writers(files, fp):
        raise SelfVouch(f"{path}: {by.strip()} wrote this file and cannot vouch for it", fp)
    result = ports.runner.run([word.replace(d.FILE_WORD, path) for word in argv])
    if d.fingerprint(ports.files.read(path)) != fp:
        raise VouchError(f"{path} changed while the command ran, so no result was recorded")
    record: Record = {
        "t": "check", "fp": fp, "check": check.strip(), "passed": result.exit == 0, "by": by.strip(), "at": ports.clock.now(),
        "kind": "command", "how": how, "exit": result.exit, "out": (d.cut_marker(result.cut) if result.cut > 0 else "") + result.out,
    }
    ports.store.append(record)
    last = next((line.strip() for line in reversed(result.out.split("\n")) if line.strip() != ""), "")
    return Ran(ran=True, passed=record["passed"], exit=result.exit, reason=last, fp=fp)


def _failed_of(records: Sequence[Record], fp: str, checks: Sequence[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for check in checks:
        latest = d.latest_check(records, fp, check)
        if latest is None or latest.get("passed") is True:
            continue
        out.append({"check": check, "how": latest.get("how"), "exit": latest.get("exit")} if d.is_command_check(latest) else {"check": check})
    return out


def verify_file(ports: Ports, path: str) -> Verdict:
    """Has this exact text been checked at the level recorded for it? The recorded level governs; the caller names none. A check made by
    a writer of these bytes does not count. A level that needs no check is a pass only when it was reached by lowering. A lowered file is not a pass while any check ran and found faults."""
    fp = d.fingerprint(ports.files.read(path))
    stored = ports.store.records()
    files = d.contents(stored)
    records = d.independent_checks(stored, fp)
    if any(r.get("fp") == fp for r in files):
        level = d.level_of(records, fp)
        if level is None:
            return Verdict(False, d.NOT_PASSED, fp, None)
        needs = d.needs_of(level)
        missing = d.lacking(records, fp, needs)
        low = d.lowering(records, fp)
        failed = _failed_of(records, fp, missing if low is None else d.checks_run(records, fp))
        passed = (len(needs) > 0 or low is not None) and len(missing) == 0 and (low is None or len(failed) == 0)
        return Verdict(passed, d.PASSED if passed else d.NOT_PASSED, fp, level, missing, failed, low)
    name = d.name_of(path)
    return Verdict(False, d.BYTES_CHANGED if any(r.get("name") == name for r in files) else d.NOT_RECORDED, fp, None)
