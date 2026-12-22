"""The four things vouch does, against ports it is handed: a store, the file's bytes, a clock and a command runner.

Nothing here touches the disk, the clock or a process; `vouch_disk.py` supplies those. A refusal raises Usage (typed wrong) or VouchError.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, ContextManager, Dict, List, Optional, Protocol, Sequence, Tuple

from vouch import vouch_rules as d
from vouch.vouch_rules import LedgerError, LowerRefused, Record, SelfVouch, Usage, VouchError, WaiveRefused


@dataclass
class RunResult:
    exit: int
    out: str
    cut: int = 0


class Store(Protocol):
    def records(self) -> List[Record]: ...
    def append(self, *records: Record) -> None: ...
    def locked(self) -> ContextManager[None]: ...


class Files(Protocol):
    def read(self, path: str) -> bytes: ...


class Clock(Protocol):
    def now(self) -> str: ...


class Runner(Protocol):
    def run(self, argv: Sequence[str]) -> RunResult: ...


@dataclass
class AskRow:
    """One ask from the owner's ledger, with its fields already parsed by the adapter. `options` holds a str or a {title, consequence} dict."""
    id: str
    state: Optional[str] = None
    question: Optional[str] = None
    summary: Optional[str] = None
    evidence: Optional[str] = None
    cites: Optional[str] = None
    recommendation: Optional[str] = None
    why: Optional[str] = None
    answer: Optional[str] = None
    answer_other: Optional[str] = None
    answer_choice: Optional[int] = None
    answered_at: Optional[str] = None
    answered_by: Optional[str] = None
    closed_by: Optional[str] = None
    options: List[Any] = field(default_factory=list)
    source: str = "sqlite"
    detail: Optional[str] = None


class Ledger(Protocol):
    def ask(self, id: str) -> Optional[AskRow]:
        """The ask with this id, or None when there is none. Raises LedgerError when the ledger cannot be read."""
        ...


@dataclass
class Ports:
    store: Store
    files: Files
    clock: Clock
    runner: Optional[Runner] = None
    ledger: Optional[Ledger] = None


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
    state: str = "failed"  # one of vouch_rules.STATES
    waive: Optional[Record] = None
    waive_fault: Optional[str] = None
    waive_decision: Optional[str] = None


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


def _filled(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def owner_answer_fault(row: AskRow) -> Optional[str]:
    """Why this ask does not hold Michael's own answer, or None when it does. Ports ledger `ownerAnswerFault` (04-owner-answer.ts), except that
    an absent or null `answered_by` is refused here, not read as his. Native T3 decision cards accept only `Main` or `owner`."""
    if row.state not in ("answered", "relayed", "decided"):
        return "no-answer"
    if not _filled(row.answered_at) or not (row.answer_choice is not None or _filled(row.answer_other) or _filled(row.answer)):
        return "no-answer"
    if row.source == "t3":
        if row.answered_by not in ("Main", "owner"):
            return "not-michael"
    elif row.answered_by != "michael":
        return "not-michael"
    if isinstance(row.closed_by, str) and row.closed_by.startswith("t3:"):
        return "thread"
    return None


def answer_words(row: AskRow) -> List[str]:
    """The words of the recorded answer, in the order of `answerWordsOf` (04-owner-answer.ts:58-61): the picked option (its title and
    consequence, or the string), then the Other text, then the answer (and any T3 `detail`, bound into `answer_sha` without affecting
    choice matching). Empty words are dropped."""
    words: List[str] = []
    options = row.options or []
    if row.answer_choice is not None and 1 <= row.answer_choice <= len(options):
        picked = options[row.answer_choice - 1]
        if isinstance(picked, str):
            words.append(picked)
        elif isinstance(picked, dict):
            words.extend(picked[key] for key in ("title", "consequence") if isinstance(picked.get(key), str))
    words.extend(value for value in (row.answer_other, row.answer, row.detail) if isinstance(value, str))
    return [word for word in words if word != ""]


def answer_sha(row: AskRow) -> str:
    """SHA-256 of the answer words, each as its UTF-8 byte length in decimal, a colon, the bytes and a newline. One function for waive and verify."""
    h = hashlib.sha256()
    for word in answer_words(row):
        raw = word.encode("utf-8")
        h.update(f"{len(raw)}:".encode("ascii") + raw + b"\n")
    return h.hexdigest()


# An answer word that starts with one of these is a refusal, even when it names the SHA-256 ("No, do not waive <sha>").
NEGATIVE_KEYS = ("no", "reject", "deny", "stop", "hold", "cancel")
# The answer word that names the SHA-256 must start with one of these. A decline worded any other way ("Do not waive <sha>", "Keep the
# findings blocking on <sha>") then fails closed.
AFFIRMATIVE_KEYS = ("waive", "yes", "accept", "approve")


_SHA_TOKEN = re.compile(r"(?<![0-9a-f])([0-9a-f]{32,64})(?![0-9a-f])", re.I)


def _first_key(word: Any, *, split_hyphen: bool = False) -> str:
    """The first word of `word`, lower-cased with punctuation around it removed. When `split_hyphen` is True (native T3 choice slugs such as
    `waive-<sha>`), split on the first `-` before stripping punctuation so a leading hyphen yields an empty segment; legacy SQLite asks keep
    whole-word matching."""
    tokens = word.split() if isinstance(word, str) else []
    if not tokens:
        return ""
    raw = tokens[0].split("-", 1)[0] if split_hyphen else tokens[0]
    return raw.strip(".,:;!?()[]\"'`*_-").lower()


def _names_sha(row: AskRow, text: str, sha: str) -> bool:
    """True when `text` names `sha`. Legacy SQLite asks require the full 64-hex SHA; native T3 decision cards always use bounded 32-64 hex
    token matching (so a 65-hex token never bypasses boundaries) because T3 records short choice slugs such as
    `waive-c3d99d6398df3532eaa98b90f8b2cf10c2`."""
    if row.source != "t3":
        return sha in text
    target = sha.lower()
    return any(target.startswith(m.group(1).lower()) for m in _SHA_TOKEN.finditer(text))


def _choices(row: AskRow) -> List[Tuple[Any, str]]:
    """The owner's own choices, each as (its head, its text): the option he picked (head its title, or the option when it is a string; text
    its title and consequence), his Other text and his answer. The head is what he chose; the text is what it names."""
    choices: List[Tuple[Any, str]] = []
    options = row.options or []
    if row.answer_choice is not None and 1 <= row.answer_choice <= len(options):
        picked = options[row.answer_choice - 1]
        if isinstance(picked, str):
            choices.append((picked, picked))
        elif isinstance(picked, dict):
            choices.append((picked.get("title"), "\n".join(picked[k] for k in ("title", "consequence") if isinstance(picked.get(k), str))))
    choices.extend((value, value) for value in (row.answer_other, row.answer) if isinstance(value, str))
    return choices


def negative_answer(row: AskRow) -> bool:
    """True when the owner's choice is a refusal: the picked option's title (or the option, when it is a string), his Other text or his answer
    has a first word in NEGATIVE_KEYS. The picked option's consequence is not read: it describes what follows ("No further checks run") and is
    not his choice."""
    split = row.source == "t3"
    return any(_first_key(head, split_hyphen=split) in NEGATIVE_KEYS for head, _ in _choices(row))


def sha_named(row: AskRow, sha: str) -> bool:
    """True when the file's SHA-256 (or, for a T3 decision card, a bounded >=32-hex prefix of it) is in the owner's answer itself: the option
    he picked (its title or consequence), his Other text, or his answer. The question, summary or an option he did not pick naming it is not
    enough: a "no" to a question that names the SHA must not waive the file."""
    return any(_names_sha(row, text, sha) for _, text in _choices(row))


def affirmed(row: AskRow, sha: str) -> bool:
    """True when a choice of the owner's that names the SHA-256 starts with a word in AFFIRMATIVE_KEYS: the picked option's title, his Other
    text or his answer. A picked "Do not waive <sha>" or "Keep the findings blocking on <sha>" is not a waiver."""
    split = row.source == "t3"
    return any(_names_sha(row, text, sha) and _first_key(head, split_hyphen=split) in AFFIRMATIVE_KEYS for head, text in _choices(row))


def other_affirmed(row: AskRow) -> bool:
    """True when the owner's Other text, if he typed any, starts with a word in AFFIRMATIVE_KEYS. Whitespace-only Other text is no Other text.
    A stricter rule than negative_answer: "Actually, keep it blocked" and "I waive it" both fail it, so an Other answer must itself say yes."""
    if not _filled(row.answer_other):
        return True
    return _first_key(row.answer_other) in AFFIRMATIVE_KEYS


def _ask_or_none(ports: Ports, decision: str) -> Optional[AskRow]:
    """The ask from the ledger. An unreadable ledger, or no ledger port, raises LedgerError: the caller fails closed."""
    if ports.ledger is None:
        raise LedgerError("the owner's ledger is not available to vouch")
    return ports.ledger.ask(decision)


def waive_file(ports: Ports, path: str, by: str, decision: str, reason: str) -> Record:
    """Record the owner's waiver of this file's failed checks: one `waive` record, appended to the file's vouch records. Every failed check
    stays where it is. Refused, and nothing written, unless `by` is `owner` and not a writer of the bytes, the file is at level sign-off with
    every reviewer finished with its latest submission, and the ask `decision` holds Michael's own answer, not a refusal, whose
    affirmative choice (starting waive, yes, accept or approve) names the file's full SHA-256."""
    if by != "owner":
        raise WaiveRefused(f"{path}: only the owner can waive a failed check (--by owner), not {by.strip() or 'nobody'}", "by")
    if decision.strip() == "":
        raise Usage("waive needs --decision ASK_ID, the ask that holds the owner's answer")
    if reason.strip() == "":
        raise Usage("waive needs --reason TEXT, why the owner accepts the failed checks")
    fp = d.fingerprint(ports.files.read(path))
    stored = records = ports.store.records()
    if not any(r.get("fp") == fp for r in d.contents(records)):
        raise WaiveRefused(f"{path}: not recorded; record it at level sign-off and run its checks first", "not-recorded")
    if d.same_person(by) in d.writers(records, fp):
        raise WaiveRefused(f"{path}: {by} wrote this file and cannot waive it", "self-vouch")
    if d.level_of(records, fp) != d.SIGN_OFF_LEVEL:
        raise WaiveRefused(f"{path}: only a file recorded at level {d.SIGN_OFF_LEVEL} can be waived", "not-sign-off")
    records = signed_records(ports, path, records, fp)
    waiting = unfinished(d.independent_checks(records, fp), path)
    if waiting:
        raise WaiveRefused(f"{path}: not finished with this text and its evidence: {', '.join(waiting)}. Send the page through the check again and waive "
                           "once every reviewer has finished. While a finding holds for this exact text, change the page or its evidence first", "not-run")
    try:
        row = _ask_or_none(ports, decision.strip())
    except LedgerError as error:
        raise WaiveRefused(f"{path}: {error}", "ledger", cause=error.cause) from error
    if row is None:
        raise WaiveRefused(f"{path}: no ask {decision.strip()} in the owner's ledger", "no-ask")
    fault = owner_answer_fault(row)
    if fault is not None:
        raise WaiveRefused(f"{path}: ask {decision.strip()} does not hold the owner's own answer ({fault})", fault)
    if negative_answer(row):
        raise WaiveRefused(f"{path}: the owner's answer to ask {decision.strip()} is a refusal (it starts with one of: {', '.join(NEGATIVE_KEYS)})", "negative-answer")
    if not sha_named(row, fp):
        raise WaiveRefused(f"{path}: ask {decision.strip()} does not name this file's SHA-256 ({fp}) in the owner's answer; the option he picks, or his own words, must name it", "sha-not-named")
    if not affirmed(row, fp):
        raise WaiveRefused(f"{path}: the owner's answer to ask {decision.strip()} that names this file's SHA-256 does not start with one of: {', '.join(AFFIRMATIVE_KEYS)}", "not-affirmative")
    if not other_affirmed(row):
        raise WaiveRefused(f"{path}: the owner's Other text in ask {decision.strip()} does not start with one of: {', '.join(AFFIRMATIVE_KEYS)}", "other-not-affirmative")
    record: Record = {"t": "waive", "fp": fp, "decision": decision.strip(), "reason": reason.strip(), "answer_sha": answer_sha(row),
                      "by": "owner", "at": ports.clock.now()}
    record["submission"] = latest_submission(records, path)["submission"]
    with ports.store.locked():
        if any(r.get("fp") == fp or r.get("file") == path for r in ports.store.records()[len(stored):]):
            raise WaiveRefused(f"{path}: something was recorded about this page while the owner's answer was read; look at it, then waive again", "changed")
        ports.store.append(record)
    return record


def _waiver(ports: Ports, path: str, raw: Sequence[Record], stored: Sequence[Record], records: Sequence[Record], fp: str, level: str) -> Tuple[Optional[Record], Optional[str], Optional[str]]:
    """The last waive record for these bytes, when it still counts, plus a safe rejection cause and decision id when a waive record is rejected."""
    waives = [r for r in stored if r.get("t") == "waive" and r.get("fp") == fp]
    if not waives:
        return None, None, None
    waive = waives[-1]
    parsed_id = d.parse_decision_id(waive.get("decision"))
    decision_id = parsed_id[1] if parsed_id is not None else None
    if level != d.SIGN_OFF_LEVEL:
        return None, "wrong-level", decision_id
    if waive.get("by") != "owner" or d.same_person("owner") in d.writers(stored, fp):
        return None, "self-vouch", decision_id
    if unfinished(records, path):
        return None, "checks-missing", decision_id
    # The owner answered for what was found by then. A review that was still running may find more.
    if any(r in raw[len(raw) - raw[::-1].index(waive):] for r in d.standing(raw, fp, latest_submission(raw, path)["sources"])):
        return None, "new-finding", decision_id
    try:
        row = _ask_or_none(ports, str(waive.get("decision", "")))
    except LedgerError as error:
        return None, error.cause, decision_id
    if row is None:
        return None, "no-ask", decision_id
    fault = owner_answer_fault(row)
    if fault is not None:
        return None, fault, decision_id
    if negative_answer(row):
        return None, "negative-answer", decision_id
    if not affirmed(row, fp):
        return None, "not-affirmative", decision_id
    if not other_affirmed(row):
        return None, "other-not-affirmative", decision_id
    if answer_sha(row) != waive.get("answer_sha"):
        return None, "answer-sha-mismatch", decision_id
    return waive, None, decision_id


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
    a writer of these bytes does not count. A level that needs no check is a pass only when it was reached by lowering. A lowered file is not a pass while any check ran and found faults.
    A failed file is waived when the owner's waive record still counts (`_waiver`); a passed file never opens the ledger."""
    fp = d.fingerprint(ports.files.read(path))
    raw = stored = ports.store.records()
    files = d.contents(stored)
    records = d.independent_checks(stored, fp)
    if any(r.get("fp") == fp for r in files):
        level = d.level_of(records, fp)
        if level is None:
            return Verdict(False, d.NOT_PASSED, fp, None, state="failed")
        if level == d.SIGN_OFF_LEVEL:
            stored = signed_records(ports, path, stored, fp)
            records = d.independent_checks(stored, fp)
        needs = d.needs_of(level)
        missing = d.lacking(records, fp, needs)
        low = d.lowering(records, fp)
        failed = _failed_of(records, fp, missing if low is None else d.checks_run(records, fp))
        passed = (len(needs) > 0 or low is not None) and len(missing) == 0 and (low is None or len(failed) == 0)
        if passed:
            return Verdict(True, d.PASSED, fp, level, missing, failed, low, state="lowered" if low is not None else "passed")
        waive, waive_fault, waive_decision = _waiver(ports, path, raw, stored, records, fp, level)
        if waive is not None:
            return Verdict(True, d.WAIVED, fp, level, missing, failed, None, state="waived", waive=waive)
        return Verdict(False, d.NOT_PASSED, fp, level, missing, failed, low, state="failed",
                       waive_fault=waive_fault, waive_decision=waive_decision)
    name = d.name_of(path)
    changed = any(r.get("name") == name for r in files)
    return Verdict(False, d.BYTES_CHANGED if changed else d.NOT_RECORDED, fp, None, state="bytes-changed" if changed else "not-recorded")


def latest_submission(records, path):
    return next((r for r in reversed(records) if r.get("kind") == "mechanical" and r.get("file") == path), None)


def counted(judgments):
    """A review counts unless a reviewer did not finish and nobody found anything misleading."""
    return any(not r.get("incomplete") or d.misleading(r) for r in judgments)


def unfinished(records, path):
    """The reviewers who have not finished with the latest submission of this path. A reply nobody could read is not finished: it may hold
    a risk the owner has not seen."""
    latest = latest_submission(records, path)
    judged = [r for r in records if latest and r.get("kind") == "judgment" and r.get("submission") == latest["submission"]]
    if not {"precision", "recall"} <= {r["check"] for r in judged}:
        return [r["name"] for r in (latest or {}).get("reviewers", ())] or ["every reviewer"]
    late = [x["reviewer"] for r in judged for x in (*r.get("incomplete", ()), *(f for f in r.get("findings", ()) if f.get("kind") == d.UNREADABLE))]
    return list(dict.fromkeys(name or "every reviewer (the page or its evidence changed during the review)" for name in late))


def next_round(records, path):
    """The number the next counted review of this path gets: one more than the last one saved, or 1 when that one signed the page off or
    the owner has waived it since. A review saved without a number counts as nothing."""
    own = {r["submission"] for r in records if r.get("kind") == "mechanical" and r.get("file") == path}
    last = next((r for r in reversed(records) if r.get("submission") in own and (r.get("t") == "waive" or "round" in r)), {"signed": True})
    return 1 if last.get("t") == "waive" or last["signed"] else last["round"] + 1


def signs(ports, path, stored, fp):
    """Do these records sign this text off, with no waiver?"""
    return not d.lacking(d.independent_checks(signed_records(ports, path, stored, fp), fp), fp, d.needs_of(d.SIGN_OFF_LEVEL))


def inputs_current(ports, receipt, path):
    """Are the page and its evidence still what this submission read? A file that cannot be read has changed."""
    try:
        return all(d.fingerprint(ports.files.read(p)) == digest for p, digest in [(path, receipt["fp"]), *receipt["sources"].items()])
    except VouchError:
        return False


def signed_records(ports, path, stored, fp):
    """Only the most recent submission of this path may sign it, and never over a review that found the same text misleading."""
    review = latest_submission(stored, path)
    other = [r for r in stored if r.get("t") not in ("check", "waive")]
    if not review or review["fp"] != fp:
        return other
    if not inputs_current(ports, review, path):
        return other + [dict(review, passed=False)]
    # The standing ones come last, so they are the latest word on their check.
    return other + [r for r in stored if r.get("submission") == review["submission"]] + d.standing(stored, fp, review["sources"])
