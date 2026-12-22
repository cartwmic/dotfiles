"""The command line: arguments, what is printed, and one JSON log line per run (design principle 14).

Exit codes: 0 pass or recorded; 1 not passed or refused; 2 typed wrong. A refusal prints the reason and a `Next:` line on stderr.
The log is `${XDG_STATE_HOME:-~/.local/state}/agent-ops/vouch.jsonl` (`VOUCH_LOG` moves it). A line holds the action, the outcome, the
exit code, the duration, the file's name and a 12-character fingerprint, the level and the check. It never holds a file's text, a command or its output.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

from vouch import vouch_rules as d
from vouch import vouch_actions as u
from vouch.vouch_rules import LowerRefused, SelfVouch, Usage, VouchError
from vouch.vouch_disk import ports_for

# ---- shared words for `Next:` lines -------------------------------------------------------------------------------------------------


def shell_word(text: str) -> str:
    """A word as a shell would take it whole, so a `Next:` line can be pasted as it stands. Only ASCII letters and digits are bare, as in the kit."""
    return text if re.fullmatch(r"[\w@%+=:,./-]+", text, re.ASCII) else "'" + text.replace("'", "'\\''") + "'"


def file_word(path: str) -> str:
    return shell_word("./" + path if path.startswith("-") else path)


def option_word(flag: str, value: str) -> str:
    return f"{flag}={shell_word(value)}" if value.startswith("-") else f"{flag} {shell_word(value)}"


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def text_of(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() != "" else None


class Typed:
    """What was typed after a known command, as far as it can be read, so a `Next:` line can reuse the file, the name and the folder."""

    def __init__(self, program: str, positionals: List[str], values: Dict[str, str], after: Optional[List[str]]) -> None:
        self.program, self.positionals, self.values, self.after = program, positionals, values, after


def file_of(t: Typed) -> str:
    return "FILE" if not t.positionals else file_word(t.positionals[0])


def dir_of(t: Typed) -> str:
    return " " + option_word("--dir", t.values["dir"]) if "dir" in t.values else ""


def add_next(t: Typed) -> str:
    level = text_of(t.values.get("level"))
    by = text_of(t.values.get("by")) or "WHO"
    shown = level if level is not None and level in d.choosable_levels() else "LEVEL"
    return f"{t.program} add {file_of(t)} {option_word('--by', by)} {option_word('--level', shown)}{dir_of(t)}"


def lower_next(t: Typed, level: Optional[str] = None) -> str:
    level = level if level is not None else (t.positionals[1] if len(t.positionals) > 1 else None)
    by = text_of(t.values.get("by")) or "WHO"
    reason = text_of(t.values.get("reason")) or "TEXT"
    return f"{t.program} lower {file_of(t)} {'LEVEL' if level is None else shell_word(level)} {option_word('--by', by)} {option_word('--reason', reason)}{dir_of(t)}"


def faults_next(t: Typed) -> str:
    plain = Typed(t.program, t.positionals, {k: v for k, v in t.values.items() if k != "by"}, t.after)
    return f"the failed check goes to the file's owner to fix; the fixed file is recorded again with {add_next(plain)}"


def run_line(program: str, check: Optional[str], path: Optional[str], directory: str, words: str, by: str = "") -> str:
    who = f" {option_word('--by', by)}" if by else ""
    return f"{program} run {'CHECK' if check is None else shell_word(check)} {'FILE' if path is None else file_word(path)}{who}{directory} -- {words}"


def _before_dashes(t: Typed) -> List[str]:
    return t.positionals if t.after is None else t.positionals[: len(t.positionals) - len(t.after)]


def run_next(t: Typed) -> str:
    before = _before_dashes(t)
    return run_line(t.program, before[0] if before else None, before[1] if len(before) > 1 else None, dir_of(t), f"COMMAND {d.FILE_WORD}")


def verify_next(t: Typed) -> str:
    return f"{t.program} verify {file_of(t)}{dir_of(t)}"


# ---- argument reading ---------------------------------------------------------------------------------------------------------------

OPTIONS = {
    "check": ("json", "sources", "scope", "root", "by", "reviewers"),
    "judge": ("submission",),
    "read": ("submission", "by", "found"),
    "add": ("by", "level", "dir"),
    "lower": ("by", "reason", "dir"),
    "run": ("by", "dir"),
    "verify": ("dir", "json"),
    "waive": ("by", "decision", "reason", "dir"),
}
ALL_OPTIONS = ("by", "level", "dir", "reason", "decision")
BOOLEANS = ("json",)  # a flag that takes no value: `--json` is on, and the word after it is not its value
USAGE = {
    "check": "FILE [--sources FILE ...] [--root DIR] [--scope TEXT] [--json] [--by WRITER --reviewers JSON]   mechanical checks. --by starts a sign-off submission that every named reviewer must read",
    "judge": "FILE --submission ID   record every reviewer's structured reply from stdin; print the review round and the replies that could not be counted",
    "read": "FILE --submission ID --by WHO --found misleading|notes|nothing   say you read that submission's replies that could not be counted, and the worst they held",
    "add": "FILE --by WHO --level LEVEL [--dir DIR]   record the file's exact bytes, who recorded it, when, and its level",
    "lower": "FILE LEVEL --by WHO --reason TEXT [--dir DIR]   record that the file goes out at a lighter level, with a reason; refused if a check ran and found faults",
    "run": "CHECK FILE [--by WHO] [--dir DIR] -- COMMAND...   run the command ({file} is the file), record its exit code as the check: 0 is a pass",
    "verify": "FILE [--dir DIR] [--json]   has every check its recorded level needs passed for exactly these bytes? --json prints one JSON object (state, sign_off, failed, lacking, waive)",
    "waive": "FILE --by owner --decision ASK_ID --reason TEXT [--dir DIR]   the owner accepts the failed checks of a file at level sign-off; the ask must hold his own answer naming the file's SHA-256",
}


class Parsed:
    def __init__(self) -> None:
        self.positionals: List[str] = []
        self.values: Dict[str, str] = {}
        self.after: Optional[List[str]] = None
        self.sources: List[str] = []
        self.flags: List[str] = []  # every `--name` seen before `--`, known or not
        self.dashes_at: Optional[int] = None


def scan(args: Sequence[str], allowed: Sequence[str], strict: bool) -> Parsed:
    """Read `--name value`, `--name=value`, positionals and a bare `--` (what follows is the command). Strict refuses what it cannot read;
    lenient reads as much as it can, so a `Next:` line can reuse what was typed. A name in BOOLEANS is a flag: it stores "true" and takes no value."""
    out = Parsed()
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            out.after = list(args[i + 1:])
            out.dashes_at = i
            break
        if arg.startswith("--") and len(arg) > 2:
            name, eq, inline = arg[2:].partition("=")
            out.flags.append(name)
            if name in allowed and name in BOOLEANS and not eq:
                out.values[name] = "true"
            elif name == "sources" and name in allowed:
                if eq and inline:
                    out.sources.append(inline)
                elif i + 1 >= len(args) or args[i+1].startswith("-"):
                    raise Usage("--sources needs one or more files")
                else:
                    while i + 1 < len(args) and not args[i+1].startswith("-"):
                        i += 1
                        out.sources.append(args[i])
            elif name in allowed:
                if eq:
                    out.values[name] = inline
                elif i + 1 < len(args) and not (strict and args[i + 1].startswith("-") and args[i + 1] != "-"):
                    out.values[name] = args[i + 1]
                    i += 1
                elif strict:
                    nxt = i + 1 < len(args)
                    raise Usage(f"Option '--{name} <value>' argument {'is ambiguous; use --' + name + '=VALUE for a value that starts with -' if nxt else 'missing'}")
            elif strict and name != "help":
                raise Usage(f"Unknown option '--{name}'")
        elif arg.startswith("-") and arg != "-":
            if strict:
                raise Usage(f"Unknown option '{arg}'")
        else:
            out.positionals.append(arg)
        i += 1
    if out.after is not None:  # the words after `--` are positionals too, as in the kit; `run` takes them back off
        out.positionals.extend(out.after)
    return out


def usage_text(program: str, name: Optional[str]) -> str:
    return "\n".join(f"{program} {row} {text}" for row, text in USAGE.items() if name is None or row == name)


# ---- the commands -------------------------------------------------------------------------------------------------------------------


class Call:
    def __init__(self, program: str, parsed: Parsed, out: Callable[[str], None], warn: Callable[[str], None],
                 stop: Callable[[str, int, str], int], stats: Dict[str, Any]) -> None:
        self.program, self.positionals, self.values, self.after = program, parsed.positionals, parsed.values, parsed.after
        self.sources = parsed.sources
        self.out, self.warn, self.stop, self.stats = out, warn, stop, stats

    def typed(self) -> Typed:
        return Typed(self.program, self.positionals, self.values, self.after)


def _one_file(verb: str, positionals: Sequence[str]) -> str:
    if len(positionals) != 1:
        raise Usage(f"{verb} needs a file" if not positionals else f"{verb} takes one file, got {len(positionals)}")
    return positionals[0]


def _ports(call: Call, path: str) -> u.Ports:
    return ports_for(path, call.values.get("dir"), call.warn)


def _note(call: Call, path: str, fp: str = "", **more: Any) -> None:
    call.stats.update({"name": d.name_of(path), "fp": fp[:12], **more})


def _file_fp(path: str) -> str:
    """The file's SHA-256 for a log line, or "" when the file cannot be read. A plain open, not the ports: a refusal can come before the
    file is read, and an unreadable file must still log its refusal rather than an error."""
    try:
        with open(path, "rb") as fh:
            return d.fingerprint(fh.read())
    except OSError:
        return ""


def check_next(t: Typed) -> str:
    return f"{t.program} check {file_of(t)} --json and resubmit to the vouch workflow"


def cmd_check(call: Call) -> int:
    from vouch import vouch_check as check
    from pathlib import Path
    import uuid

    path = os.path.abspath(_one_file("check", call.positionals))
    writer = call.values.get("by")
    if (writer is None) != ("reviewers" not in call.values):
        raise Usage("a sign-off submission needs both --by WRITER and --reviewers JSON")
    reviewers = [] if writer is None else check.reviewer_list(call.values["reviewers"])
    ports = _ports(call, path)
    root = Path(call.values.get("root") or Path(path).parent).absolute()
    try:
        if not Path(path).is_file():
            raise VouchError(f"Cannot read report {path}")
        raw = ports.files.read(path)
        report = raw.decode()
    except (VouchError, UnicodeError) as exc:
        detail = str(exc) if isinstance(exc, VouchError) else "Report must be UTF-8"
        if "json" in call.values:
            call.out(json.dumps({"file": path, "verdict": "fail", "errors": [check.error(1, "unreadable", detail)]}))
        else:
            call.warn(detail)
        _note(call, path, outcome="failed", errors=[(1, "unreadable")])
        return 1
    def source_path(name):
        candidate = Path(name).expanduser()
        if "root" not in call.values and candidate.is_file():
            return str(candidate.absolute())
        return str(root / candidate)

    declared = list(dict.fromkeys(source_path(p) for p in call.sources))
    paths = {}
    for name in sorted(check.references(report, declared)):
        candidate = root / Path(name).expanduser()
        if not candidate.is_file():
            matches = [p for p in declared if Path(p).name == name]
            if len(matches) == 1:
                candidate = Path(matches[0])
            elif "root" not in call.values and Path(name).is_file():
                candidate = Path(name).absolute()
        paths[name] = str(candidate)
    evidence = {}
    for source in sorted(set(declared) | set(paths.values())):
        try:
            if Path(source).is_file():
                evidence[source] = ports.files.read(source).decode()
        except (VouchError, UnicodeError):
            continue
    result = check.inspect_document(raw, declared, paths, evidence, root)
    result["file"] = path
    result["scope"] = d.fingerprint(json.dumps([str(root), sorted(declared), call.values.get("scope", ""), writer, reviewers]).encode())
    result["verdict"] = "fail" if result["errors"] else "pass"
    if writer is not None:
        added = u.add_file(ports, path, writer, d.SIGN_OFF_LEVEL)
        if added.fp != result["sha256"] or added.level != d.SIGN_OFF_LEVEL:
            raise VouchError(f"{path}: file changed or level is {added.level}")
        records = ports.store.records()
        result["reviewers"] = reviewers
        previous = u.latest_submission(records, path)
        judgments = {r["check"]: r for r in records if previous and r.get("kind") == "judgment"
                     and r.get("submission") == previous["submission"]}
        result["cached"] = check.cached_sections(result, previous, judgments)
        result["submission"] = uuid.uuid4().hex
        ports.store.append(dict(result, t="check", check="mechanical", kind="mechanical",
                                passed=not result["errors"], by="vouch check", writer=writer,
                                at=ports.clock.now(), fp=added.fp))
    errors = result["errors"]
    _note(call, path, result["sha256"], outcome="failed" if errors else "passed",
          errors=[(e["line"], e["kind"]) for e in errors], submission=result.get("submission"))
    if "json" in call.values:
        call.out(json.dumps(result, ensure_ascii=False))
    elif not errors:
        call.out(f"{path}: mechanical checks passed")
    else:
        for e in errors:
            call.warn(f"{path}:{e['line']}:{e['column']}: {e['kind']}: {e['detail']}")
        call.warn("Next: correct these lines and rerun vouch check")
    return int(bool(errors))


def cmd_judge(call: Call) -> int:
    from vouch.vouch_check import judge_replies

    path = os.path.abspath(_one_file("judge", call.positionals))
    ports = _ports(call, path)
    records = ports.store.records()
    current = u.latest_submission(records, path)
    if not current or not current["passed"] or current["submission"] != call.values.get("submission"):
        raise VouchError("No matching successful mechanical check")
    token = current["submission"]
    if any(r.get("submission") == token and (r.get("kind") == "judgment" or r.get("t") == "unusable-reply" and r["stops"]) for r in records):
        raise VouchError("This submission was already judged")
    writers = [*d.writers(records, current["fp"]),
               *(r.get("writer") for r in records if r.get("kind") == "mechanical" and r.get("fp") == current["fp"])]
    try:
        rows, faults = judge_replies(current, json.load(sys.stdin), writers)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise VouchError(f"Invalid judgment: {exc}") from exc
    changed = current["fp"] != d.fingerprint(ports.files.read(path)) or not u.inputs_current(ports, current)
    if changed:
        rows = []
    # Kept even when the review comes to nothing. A try that never got a thread left nothing to read.
    kept = [dict(f, t="unusable-reply", file=path, fp=current["fp"], submission=token) for f in faults if f["thread"]]
    for row in [*kept, *rows]:
        ports.store.append(dict(row, at=ports.clock.now()))
    records = ports.store.records()
    call.out(json.dumps({"round": u.review_round(records, path) if rows else 0, "faults": faults, "unread": u.unread_replies(records, path)}))
    if changed:
        raise VouchError("Report or evidence changed during review")
    _note(call, path, current["fp"], outcome="recorded" if rows else "not-judged", submission=token,
          failed=[r["check"] for r in rows if not r["passed"]])
    return 0


def read_next(t: Typed) -> str:
    return f"{t.program} read {file_of(t)} --submission ID --by WHO --found misleading|notes|nothing"


def cmd_read(call: Call) -> int:
    path = os.path.abspath(_one_file("read", call.positionals))
    token, by, found = (text_of(call.values.get(k)) for k in ("submission", "by", "found"))
    if not token or not by or found not in ("misleading", "notes", "nothing"):
        raise Usage("read needs --submission ID, --by WHO and --found misleading, notes or nothing")
    ports = _ports(call, path)
    if token not in {r["submission"] for r in u.unread_replies(ports.store.records(), path)}:
        raise VouchError(f"{path}: submission {token} has no unread reply")
    ports.store.append(dict(t="read", file=path, submission=token, by=by, found=found, at=ports.clock.now()))
    call.out(f"{path}: marked as read")
    _note(call, path, submission=token, found=found)
    return 0


def cmd_add(call: Call) -> int:
    path = _one_file("add", call.positionals)
    if "by" not in call.values:
        raise Usage("add needs --by WHO, the name of who recorded it")
    added = u.add_file(_ports(call, path), path, call.values["by"], call.values.get("level", ""))
    sha = f"sha-256 {added.fp[:12]}"
    by = text_of(call.values.get("by"))
    call.out(f"{path}: recorded by {by} at level {added.level} ({sha})" if added.appended else f"{path}: already recorded at level {added.level} ({sha})")
    _note(call, path, added.fp, outcome="recorded" if added.appended else "already-recorded", level=added.level)
    return 0


def cmd_lower(call: Call) -> int:
    if len(call.positionals) != 2:
        raise Usage("lower needs a file and a level" if len(call.positionals) < 2 else f"lower takes a file and a level, got {len(call.positionals)} words")
    path, level = call.positionals
    if "by" not in call.values:
        raise Usage("lower needs --by WHO, the name of who lowered it")
    try:
        lowered = u.lower_file(_ports(call, path), path, level, call.values["by"], call.values.get("reason", ""))
    except LowerRefused as error:
        _note(call, path, outcome="refused", why=error.why)
        t = call.typed()
        if error.why == "faults":
            return call.stop(str(error), 1, faults_next(t))
        if error.why == "not-lighter":
            return call.stop(str(error), 1, lower_next(t, "LEVEL"))
        if error.why == "lightest":
            return call.stop(str(error), 1, "nothing to lower: this file is at the lightest level")
        return call.stop(str(error), 1, add_next(t))
    _note(call, path, lowered["fp"], outcome="lowered", level=lowered["level"])
    call.out(f"{path}: lowered from level {lowered['from']} to {lowered['level']} by {lowered['by']}: {squash(lowered['reason'])}")
    return 0


def cmd_run(call: Call) -> int:
    if call.after is None:
        raise Usage("run needs -- before the command: run CHECK FILE -- COMMAND...")
    if len(call.after) == 0:
        raise Usage("no command given after --")
    before = _before_dashes(call.typed())
    if len(before) != 2:
        raise Usage("run needs a check name and a file before --" if len(before) < 2 else f"run takes one check name and one file before --, got {len(before)} words")
    check, path = before
    by = text_of(call.values.get("by")) or "command"
    how = " ".join(shell_word(word) for word in call.after)
    try:
        result = u.run_check(_ports(call, path), path, check, by, call.after, how)
    except SelfVouch as error:
        _note(call, path, error.fp, check=check.strip(), outcome="refused", why=error.why)
        return call.stop(str(error), 1, run_line(call.program, check, path, dir_of(call.typed()), f"COMMAND {d.FILE_WORD}", "REVIEWER"))
    if not result.ran:
        _note(call, path, check=check.strip(), outcome="refused", why="bytes-changed" if result.bytes_changed else "not-recorded")
        t = Typed(call.program, [path], call.values, None)
        return call.stop(f"{path}: {d.BYTES_CHANGED if result.bytes_changed else d.NOT_RECORDED}", 1, add_next(t))
    tail = "" if result.passed or result.reason == "" else f": {result.reason[:99] + '…' if len(result.reason) > 100 else result.reason}"
    call.out(f"{path}: {check.strip()} {'passed' if result.passed else 'failed'} (command exited {result.exit}{tail})")
    _note(call, path, result.fp, check=check.strip(), outcome="check-passed" if result.passed else "check-failed", command_exit=result.exit)
    return 0


def _lacking_next(t: Typed, path: str, lacking: List[str], failed: List[Dict[str, Any]], lowered: bool) -> str:
    directory = dir_of(t)
    if lowered and failed:
        return faults_next(t)
    if not lacking:
        return "this level needs no check and is a pass only when it was reached with the lower command, so this file cannot pass as recorded"
    again = next((one for one in failed if one.get("how") is not None), None)
    if again is not None:
        return run_line(t.program, again["check"], path, directory, again["how"] or "")
    return run_line(t.program, lacking[0], path, directory, f"COMMAND {d.FILE_WORD}")


def cmd_verify(call: Call) -> int:
    path = _one_file("verify", call.positionals)
    result = u.verify_file(_ports(call, path), os.path.abspath(path))
    low = result.lowered
    _note(call, path, result.fp, level=result.level, state=result.state)
    as_json = "json" in call.values
    if as_json:
        call.out(json.dumps(_verify_body(path, result), separators=(",", ":"), ensure_ascii=False))
    if result.passed:
        call.stats["outcome"] = "pass" if result.state != "waived" else "waived"
        if as_json:
            return 0
        if result.state == "waived":
            call.out(f"{path}: waived at level {result.level} (decision {result.waive['decision']}); the failed checks still stand:")
            for f in result.failed:
                call.out(f"  failed: {f['check']}" + ("" if f.get("exit") is None else f" (command exited {f['exit']})"))
            return 0
        if low is None:
            call.out(f"{path}: passed at level {result.level}")
        else:
            call.out(f"{path}: let out at a lowered level {result.level} (from {low['from']}) by {low['by']}: {squash(low['reason'])}")
        return 0
    t = call.typed()
    call.stats.update(outcome="not-passed", says=result.says, lacking=result.lacking, failed=[f["check"] for f in result.failed])
    if result.waive_fault is not None:
        call.stats["waive_fault"] = result.waive_fault
        if result.waive_decision is not None:
            call.stats["decision"] = result.waive_decision
    if result.held and not result.lacking:
        return call.stop(f"{path}: {d.NOT_PASSED}. The reply that stopped submission {result.held[0]['submission']} is unread, or was read as misleading about this text",
                         1, read_next(t))
    if result.level == d.SIGN_OFF_LEVEL:
        return call.stop(f"{path}: {d.NOT_PASSED} (level sign-off). Check {', '.join(result.lacking)}", 1, check_next(t))
    if result.says != d.NOT_PASSED:
        return call.stop(f"{path}: {result.says}", 1, add_next(t))
    if result.level is None:
        return call.stop(f"{path}: {d.NOT_PASSED} (recorded with no level this release knows)", 1, add_next(t))
    failed = {f["check"]: f for f in result.failed}

    def mark(check: str) -> str:
        if check in failed:
            exit_code = failed[check].get("exit")
            return f"\n  failed: {check}" + ("" if exit_code is None else f" (command exited {exit_code})")
        return f"\n  lacking: {check}"

    outside = "".join(mark(f["check"]) for f in result.failed if f["check"] not in result.lacking)
    suffix = "" if low is None else f", lowered from {low['from']}"
    return call.stop(f"{path}: {d.NOT_PASSED} (level {result.level}{suffix}){''.join(mark(c) for c in result.lacking)}{outside}", 1,
                     _lacking_next(t, path, result.lacking, result.failed, low is not None))


def cmd_waive(call: Call) -> int:
    path = _one_file("waive", call.positionals)
    for key in ("by", "decision", "reason"):
        if key not in call.values:
            raise Usage(f"waive needs --{key} (waive FILE --by owner --decision ASK_ID --reason TEXT)")
    try:
        record = u.waive_file(_ports(call, path), os.path.abspath(path), call.values["by"], call.values["decision"], call.values["reason"])
    except d.WaiveRefused as error:
        extra: Dict[str, Any] = {}
        parsed_id = d.parse_decision_id(call.values["decision"])
        if parsed_id is not None:
            extra["decision"] = parsed_id[1]
        if error.cause is not None:
            extra["cause"] = error.cause
        _note(call, path, _file_fp(path), outcome="refused", why=error.why, **extra)
        return call.stop(str(error), 1, waive_next(call.typed()))
    _note(call, path, record["fp"], outcome="waived", decision=record["decision"])
    call.out(f"{path}: waived at level {d.SIGN_OFF_LEVEL} by owner (decision {record['decision']}); verify still lists the failed checks")
    return 0


def waive_next(t: Typed) -> str:
    return f"{t.program} waive {file_of(t)} --by owner --decision ASK_ID --reason TEXT{dir_of(t)}"


def _verify_body(path: str, result: u.Verdict) -> Dict[str, Any]:
    """The `verify --json` object: the schema in CONTRACT.md. `failed` and `lacking` never share a name."""
    failed = [f["check"] for f in result.failed]
    return {
        "file": path, "sha256": result.fp, "level": result.level, "state": result.state,
        "failed": failed, "lacking": [c for c in result.lacking if c not in failed],
        "waive": result.waive, "sign_off": d.sign_off(result.state, result.level),
    }


COMMANDS: Dict[str, Callable[[Call], int]] = {"check": cmd_check, "judge": cmd_judge, "read": cmd_read, "add": cmd_add, "lower": cmd_lower, "run": cmd_run, "verify": cmd_verify, "waive": cmd_waive}
NEXT: Dict[str, Callable[[Typed], str]] = {"check": check_next, "judge": check_next, "read": read_next, "add": add_next, "lower": lambda t: lower_next(t), "run": run_next, "verify": verify_next, "waive": waive_next}


# ---- the log ------------------------------------------------------------------------------------------------------------------------


def log_path() -> str:
    env = os.environ.get("VOUCH_LOG")
    if env:
        return env
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "agent-ops", "vouch.jsonl")


def write_log(row: Dict[str, Any]) -> None:
    """One JSON line per run. A log that cannot be written never changes what the command did."""
    try:
        path = log_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n")
    except Exception:
        pass


def main(argv: Optional[Sequence[str]] = None, program: str = "vouch") -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    started = time.monotonic()
    stats: Dict[str, Any] = {}
    code = 1
    try:
        code = _run(args, program, stats)
        return code
    except BaseException as error:  # a crash leaves a line too; the exception goes on
        stats.update(outcome="crashed", error=type(error).__name__)
        code = 1
        raise
    finally:
        now = datetime.now(timezone.utc)
        row = {"utc": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z",
               "action": stats.pop("action", args[0] if args and args[0] in COMMANDS else "usage"), "outcome": stats.pop("outcome", "ok" if code == 0 else "refused"),
               "exit": code, "duration_ms": round((time.monotonic() - started) * 1000), **stats}
        write_log(row)


def _run(args: List[str], program: str, stats: Dict[str, Any]) -> int:
    def out(text: str) -> None:
        print(text)

    def err(text: str) -> None:
        print(text, file=sys.stderr)

    word = args[0] if args else ""
    rest = args[1:]
    known = word in COMMANDS
    everything = scan(args, ALL_OPTIONS, strict=False)
    named = everything.positionals[0] if everything.positionals else None
    if "help" in everything.flags and (named is None or named in COMMANDS):
        out("usage:\n" + usage_text(program, named))
        stats.update(action="help", outcome="help")
        return 0
    lenient = scan(rest if known else [], ALL_OPTIONS, strict=False)
    typed = Typed(program, lenient.positionals, lenient.values, lenient.after)

    def stop(message: str, code: int, nxt: str) -> int:
        err(f"{program}: {message}")
        err(f"Next: {nxt}")
        return code

    try:
        if not known:
            names = ", ".join(COMMANDS)
            raise Usage(f"no command given (commands: {names})" if word == "" else f'unknown command "{word}" (commands: {names})')
        parsed = scan(rest, OPTIONS[word], strict=True)
        call = Call(program, parsed, out, err, stop, stats)
        stats["action"] = word
        return COMMANDS[word](call)
    except Exception as error:  # a refusal (Usage exits 2, VouchError 1) or an unforeseen failure (1): said on stderr, never a traceback
        usage = isinstance(error, Usage)
        stats.update(outcome="usage-error" if usage else "error", reason=str(error)[:200])
        if not isinstance(error, VouchError):
            stats["error"] = type(error).__name__
        return stop(str(error) if isinstance(error, VouchError) else f"{type(error).__name__}: {error}", 2 if usage else 1,
                    NEXT[word](typed) if known else f"{program} verify FILE")


if __name__ == "__main__":
    raise SystemExit(main())
