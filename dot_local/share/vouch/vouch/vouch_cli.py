"""The command line: arguments, what is printed, and one JSON log line per run (design principle 14).

Synchronous entrypoints: `verify --json` (used by shartifact_vouch_gate.py and vouch-sign-off.ts) and `waive`.
Internal workflow helpers: `check` and `judge` (driven by dot_t3/workflows/vouch.ts).

Exit codes: 0 pass or recorded; 1 not passed or refused; 2 typed wrong. A refusal prints the reason and a `Next:` line on stderr.
The log is `${XDG_STATE_HOME:-~/.local/state}/agent-ops/vouch.jsonl` (`VOUCH_LOG` moves it). A line holds the action, the outcome, the
exit code, the duration, the file's name and a 12-character fingerprint. It never holds a file's text.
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
from vouch.vouch_rules import Usage, VouchError
from vouch.vouch_disk import ports_for

# ---- the `Next:` lines -------------------------------------------------------------------------------------------------


def shell_word(text: str) -> str:
    """A word as a shell would take it whole, so a `Next:` line can be pasted as it stands. Only ASCII letters and digits are bare."""
    return text if re.fullmatch(r"[\w@%+=:,./-]+", text, re.ASCII) else "'" + text.replace("'", "'\\''") + "'"


def file_word(path: str) -> str:
    return shell_word("./" + path if path.startswith("-") else path)


INTERNAL_COMMANDS = ("check", "judge")
NEXT = {
    "verify": "verify {file}",
    "waive": "waive {file} --by owner --decision ASK_ID --reason TEXT",
}


def next_line(program: str, name: str, positionals: Sequence[str]) -> str:
    """What to type next, with the file that was typed. The first line is the whole command; what is not to be typed goes on a line below it."""
    if name in INTERNAL_COMMANDS:
        target = os.path.abspath(positionals[0]) if positionals else "/abs/path/to/FILE"
        payload = {
            "name": "NAME",
            "file": target,
            "writer": "WRITER_THREAD_ID",
            "project": "mcp:PROJECT_ID",
            "bar": "shared",
            "scope": "SCOPE",
            "sources": ["/abs/path/to/SOURCE"],
            "instructions": "REVIEW_INSTRUCTIONS",
        }
        return (
            f"t3 workflow start vouch --key NAME-v1 --input {shell_word(json.dumps(payload))}\n"
            f"  (replace mcp:PROJECT_ID with the id from t3_project_list, sources with your evidence paths, and bump --key on each edit)"
        )
    return f"{program} {NEXT[name].format(file=file_word(positionals[0]) if positionals else 'FILE')}"


# ---- argument reading ---------------------------------------------------------------------------------------------------------------

OPTIONS = {
    "check": ("json", "sources", "scope", "root", "by"),
    "judge": ("submission",),
    "verify": ("json",),
    "waive": ("by", "decision", "reason"),
}
ALL_OPTIONS = ("by", "reason", "decision", "sources", "scope", "root", "submission")
BOOLEANS = ("json",)  # a flag that takes no value: `--json` is on, and the word after it is not its value
USAGE = {
    "check": "FILE [--sources PATH...] [--scope TEXT] [--json]   run mechanical evidence checks only (read-only); for sign-off run the vouch workflow",
    "verify": "FILE [--json]   is the file signed off, for exactly these bytes? --json prints one JSON object (state, sign_off, failed, lacking, waive)",
    "waive": "FILE --by owner --decision ASK_ID --reason TEXT   the owner accepts the failed checks of a file; the ask must hold his own answer naming the file's SHA-256",
}


class Parsed:
    def __init__(self) -> None:
        self.positionals: List[str] = []
        self.values: Dict[str, str] = {}
        self.sources: List[str] = []
        self.flags: List[str] = []  # every `--name` seen before `--`, known or not


def scan(args: Sequence[str], allowed: Sequence[str], strict: bool) -> Parsed:
    """Read `--name value`, `--name=value`, positionals and a bare `--` (every word after it is a positional). Strict refuses what it cannot read;
    lenient reads as much as it can, so a `Next:` line can reuse what was typed. A name in BOOLEANS is a flag: it stores "true" and takes no value."""
    out = Parsed()
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            out.positionals.extend(args[i + 1:])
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
    return out


def usage_text(program: str, name: Optional[str]) -> str:
    return "\n".join(f"{program} {row} {text}" for row, text in USAGE.items() if name is None or row == name)


# ---- the commands -------------------------------------------------------------------------------------------------------------------


class Call:
    def __init__(self, program: str, parsed: Parsed, out: Callable[[str], None], warn: Callable[[str], None],
                 stop: Callable[[str, int, str], int], stats: Dict[str, Any]) -> None:
        self.program, self.positionals, self.values = program, parsed.positionals, parsed.values
        self.sources = parsed.sources
        self.out, self.warn, self.stop, self.stats = out, warn, stop, stats

    def next(self, name: str) -> str:
        return next_line(self.program, name, self.positionals)


def _one_file(verb: str, positionals: Sequence[str]) -> str:
    if len(positionals) != 1:
        raise Usage(f"{verb} needs a file" if not positionals else f"{verb} takes one file, got {len(positionals)}")
    return positionals[0]


def _ports(call: Call, path: str) -> u.Ports:
    return ports_for(path, call.warn)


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


def cmd_check(call: Call) -> int:
    from vouch import vouch_check as check
    from pathlib import Path
    import uuid

    path = os.path.abspath(_one_file("check", call.positionals))
    writer = call.values.get("by")
    ports = _ports(call, path)
    seats = os.environ.get("SEAT_MODELS_PATH") or os.path.expanduser("~/.config/agent-harness/seat-models.json")
    # Read here, never named by the caller: a page checked by hand needs every configured reviewer too.
    reviewers = [] if writer is None else check.reviewer_list(ports.files.read(seats))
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
    found = [] if writer is None else d.standing(ports.store.records(), result["sha256"], result["sources"])
    for f in {json.dumps(f, sort_keys=True): f for r in found for f in r["findings"] if f["kind"] in d.BLOCKING.values()}.values():
        result["errors"].append(check.error(int(f["section"]) if f["section"] in result["sections"] else 1, "already-failed",
                                            f"{f['reviewer']}'s finding about this exact text still stands. Change the page or its evidence. {f['kind']}: {f['detail']}"))
    result["verdict"] = "fail" if result["errors"] else "pass"
    if writer is not None and not found:
        if u.record_page(ports, path, writer) != result["sha256"]:
            raise VouchError(f"{path}: file changed")
        records = ports.store.records()
        result["reviewers"] = reviewers
        previous = u.latest_submission(records, path)
        judgments = {r["check"]: r for r in records if previous and r.get("kind") == "judgment"
                     and r.get("submission") == previous["submission"]}
        result["cached"] = check.cached_sections(result, previous, judgments)
        result["submission"] = uuid.uuid4().hex
        ports.store.append(dict(result, t="check", check="mechanical", kind="mechanical",
                                passed=not result["errors"], by="vouch check", writer=writer,
                                at=ports.clock.now(), fp=result["sha256"]))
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
    token = call.values.get("submission")
    # Not only the latest: what a review found holds for its text, also when the page was submitted again meanwhile.
    current = next((r for r in ports.store.records() if r.get("kind") == "mechanical" and r["submission"] == token and r["file"] == path and r["passed"]), None)
    if not current:
        raise VouchError("No matching successful mechanical check")
    replies = sys.stdin.read()
    with ports.store.locked():  # One step: a review saved at the same moment cannot take the same number or be judged twice.
        records = ports.store.records()
        if any(r.get("submission") == token and r.get("kind") == "judgment" for r in records):
            raise VouchError("This submission was already judged")
        writers = [*d.writers(records, current["fp"]),
                   *(r.get("writer") for r in records if r.get("kind") == "mechanical" and r.get("fp") == current["fp"])]
        try:
            rows = judge_replies(current, json.loads(replies), writers)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise VouchError(f"Invalid judgment: {exc}") from exc
        findings, incomplete, retried = (rows[0][k] for k in ("findings", "incomplete", "retried"))
        changed = not u.inputs_current(ports, current, path)
        for row in rows:
            row["at"] = ports.clock.now()
            if changed:  # It cannot sign, but what it found stays true of the submitted text.
                row.update(passed=False, cleared=[], incomplete=[*incomplete, dict(reviewer="", thread="", reason="Report or evidence changed during review")])
        # A misleading finding goes first, so a save that is cut off keeps it or keeps nothing.
        rows.sort(key=lambda row: not d.misleading(row))
        counted = u.counted(rows)
        if counted:  # On the last record only, so a save that is cut off has no number.
            rows[-1].update(round=u.next_round(records, path), signed=u.signs(ports, path, [*records, *rows], current["fp"]))
        ports.store.append(*rows)
    call.out(json.dumps({"round": rows[-1].get("round", 0),
                         "findings": findings, "incomplete": incomplete, "retried": retried}, ensure_ascii=False))
    if changed:
        raise VouchError("Report or evidence changed during review")
    _note(call, path, current["fp"], outcome="recorded" if counted else "not-judged", submission=token,
          failed=[r["check"] for r in rows if not r["passed"]])
    return 0


def cmd_verify(call: Call) -> int:
    path = _one_file("verify", call.positionals)
    as_json = "json" in call.values
    try:
        result = u.verify_file(_ports(call, path), os.path.abspath(path))
    except (VouchError, OSError) as error:
        if as_json:
            call.out(json.dumps({"file": path, "sha256": None, "state": "unreadable", "failed": [], "lacking": [], "waive": None,
                                 "sign_off": False, "reason": str(error)}, separators=(",", ":"), ensure_ascii=False))
        raise
    signed = result.state in ("passed", "waived")
    not_run = [c for c in result.lacking if c not in result.failed]
    _note(call, path, result.fp, state=result.state)
    if as_json:
        call.out(json.dumps({"file": path, "sha256": result.fp, "state": result.state, "failed": result.failed, "lacking": not_run,
                             "waive": result.waive, "sign_off": signed}, separators=(",", ":"), ensure_ascii=False))
    if signed:
        call.stats["outcome"] = "pass" if result.state == "passed" else "waived"
        if as_json:
            return 0
        if result.state == "passed":
            call.out(f"{path}: {d.PASSED}")
            return 0
        call.out(f"{path}: waived (decision {result.waive['decision']}); the failed checks still stand:")
        for check in result.failed:
            call.out(f"  failed: {check}")
        return 0
    says = {"bytes-changed": d.BYTES_CHANGED, "not-recorded": d.NOT_RECORDED}.get(result.state, d.NOT_PASSED)
    call.stats.update(outcome="not-passed", says=says, lacking=result.lacking, failed=result.failed)
    if result.waive_fault is not None:
        call.stats["waive_fault"] = result.waive_fault
        if result.waive_decision is not None:
            call.stats["decision"] = result.waive_decision
    parts = [f"{what}: {', '.join(checks)}" for what, checks in (("failed", result.failed), ("not run", not_run)) if checks]
    return call.stop("; ".join([f"{path}: {says}", *parts]), 1, call.next("check"))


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
        return call.stop(str(error), 1, call.next("waive"))
    _note(call, path, record["fp"], outcome="waived", decision=record["decision"])
    call.out(f"{path}: waived by owner (decision {record['decision']}); verify still lists the failed checks")
    return 0


COMMANDS: Dict[str, Callable[[Call], int]] = {"check": cmd_check, "judge": cmd_judge, "verify": cmd_verify, "waive": cmd_waive}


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
    before_dash = args[:args.index("--")] if "--" in args else args
    if "--help" in before_dash or "-h" in before_dash:
        named = next((a for a in before_dash if not a.startswith("-")), None)
        out("usage:\n" + usage_text(program, named if named in USAGE else None))
        stats.update(action="help", outcome="help")
        return 0
    lenient = scan(rest if known else [], ALL_OPTIONS, strict=False)

    def stop(message: str, code: int, nxt: str) -> int:
        err(f"{program}: {message}")
        err(f"Next: {nxt}")
        return code

    try:
        if not known:
            names = ", ".join(USAGE)
            raise Usage(f"no command given (commands: {names})" if word == "" else f'unknown command "{word}" (commands: {names})')
        parsed = scan(rest, OPTIONS[word], strict=True)
        is_internal = word == "judge" or (word == "check" and "by" in parsed.values)
        if is_internal and os.environ.get("VOUCH_WORKFLOW_INTERNAL") != "1":
            names = ", ".join(USAGE)
            raise Usage(f'"{word}" submission/judgment is internal to the vouch workflow; run `t3 workflow start vouch ...` instead (public commands: {names})')
        call = Call(program, parsed, out, err, stop, stats)
        stats["action"] = word
        return COMMANDS[word](call)
    except Exception as error:  # a refusal (Usage exits 2, VouchError 1) or an unforeseen failure (1): said on stderr, never a traceback
        usage = isinstance(error, Usage)
        stats.update(outcome="usage-error" if usage else "error", reason=str(error)[:200])
        if not isinstance(error, VouchError):
            stats["error"] = type(error).__name__
        return stop(str(error) if isinstance(error, VouchError) else f"{type(error).__name__}: {error}", 2 if usage else 1,
                    next_line(program, word, lenient.positionals) if known else f"{program} verify FILE")


if __name__ == "__main__":
    raise SystemExit(main())
