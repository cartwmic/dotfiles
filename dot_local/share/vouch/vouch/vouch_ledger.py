"""The adapter for the owner's ledger: numeric asks from `coordinator/ledger.sqlite` (opened read-only), and 32-hex native T3 decision cards
read via `t3 workflow show <run_id> --json` and cross-checked against `agent-ops/workflows.jsonl` and `agent-ops/decision-cli.jsonl`.

Paths follow `$XDG_DATA_HOME` / `$XDG_STATE_HOME` (or `~/.local/share` / `~/.local/state` when unset), with no env override variables.
Anything that cannot be read or fails cross-checking raises LedgerError, which the rules treat as not signed off.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

from vouch.vouch_actions import AskRow
from vouch.vouch_rules import LedgerError, parse_decision_id


def ledger_path() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "coordinator", "ledger.sqlite")


def _state_ops_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "agent-ops")


def _options(text: Any) -> List[Any]:
    if text is None or text == "":
        return []
    try:
        value = json.loads(text)
    except ValueError as error:
        raise LedgerError("the options of the ask are not JSON", cause="sqlite-options-invalid") from error
    if not isinstance(value, list):
        raise LedgerError("the options of the ask are not a list", cause="sqlite-options-invalid")
    return value


class SqliteLedger:
    """Reads one ask by id. Opened read-only: a missing or unreadable file is a LedgerError, never a created file."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or ledger_path()

    def ask(self, id: str) -> Optional[AskRow]:
        text = str(id).strip()
        if not text.isdigit():
            return None
        uri = Path(os.path.abspath(self.path)).as_uri() + "?mode=ro"
        try:
            con = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as error:
            raise LedgerError(f"cannot open the owner's ledger: {error}", cause="sqlite-open-error") from error
        try:
            cur = con.execute(
                "SELECT id, state, question, summary, evidence, cites, recommendation, why, answer, answer_other, answer_choice, "
                "answered_at, answered_by, closed_by, options FROM asks WHERE id = ?",
                (int(text),),
            )
            row = cur.fetchone()
        except sqlite3.Error as error:
            raise LedgerError(f"cannot read the owner's ledger: {error}", cause="sqlite-read-error") from error
        finally:
            con.close()
        if row is None:
            return None
        (rid, state, question, summary, evidence, cites, recommendation, why, answer, answer_other, answer_choice,
         answered_at, answered_by, closed_by, options) = row
        return AskRow(
            id=str(rid), state=state, question=question, summary=summary, evidence=evidence, cites=cites,
            recommendation=recommendation, why=why, answer=answer, answer_other=answer_other,
            answer_choice=answer_choice, answered_at=answered_at, answered_by=answered_by, closed_by=closed_by,
            options=_options(options),
        )


@dataclass(frozen=True)
class ParsedDecisionRun:
    key: str
    choice: str
    answered_by: Optional[str]
    answered_at: Optional[str]
    reason: Optional[str]
    owner_message: Optional[str]


def _optional_str(mapping: dict[str, Any], field: str, run_id: str) -> Optional[str]:
    if field not in mapping or mapping[field] is None:
        return None
    value = mapping[field]
    if not isinstance(value, str):
        raise LedgerError(f"decision run {run_id} field {field} must be a string", cause="t3-field-invalid")
    return value


def parse_jsonl(raw: str, source: str = "jsonl", *, tag: str = "log") -> List[dict[str, Any]]:
    """Parse JSONL splitting strictly on `\\n` so valid U+2028/U+2029 inside JSON strings never split a record and bare CR is not a delimiter."""
    rows: List[dict[str, Any]] = []
    for line in raw.split("\n"):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError) as error:
            raise LedgerError(f"malformed JSON in {source}: {error}", cause=f"{tag}-malformed-json") from error
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _read_jsonl(path: str, *, tag: str = "log") -> List[dict[str, Any]]:
    try:
        raw = Path(path).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise LedgerError(f"cannot read {path}: {error}", cause=f"{tag}-read-error") from error
    return parse_jsonl(raw, path, tag=tag)


def parse_decision_run(run_id: str, data: Any) -> AskRow | ParsedDecisionRun:
    """Validate `t3 workflow show --json` output for a decision run; return an open/unanswered AskRow or typed ParsedDecisionRun."""
    run = data.get("run") if isinstance(data, dict) else None
    if not isinstance(run, dict) or run.get("workflow") != "decision" or run.get("runId") != run_id:
        raise LedgerError(f"t3 workflow show {run_id} is not a matching decision run", cause="t3-run-mismatch")
    status = run.get("status")
    if not isinstance(status, str) or not status.strip():
        raise LedgerError(f"decision run {run_id} is missing a valid status", cause="t3-status-invalid")
    if status != "completed":
        return AskRow(id=run_id, state=status, source="t3")
    result = run.get("result")
    if not isinstance(result, dict):
        raise LedgerError(f"decision run {run_id} has invalid result object", cause="t3-result-invalid")
    outcome = result.get("outcome")
    if not isinstance(outcome, str) or not outcome.strip():
        raise LedgerError(f"decision run {run_id} is missing a valid outcome", cause="t3-result-invalid")
    if outcome != "answered":
        return AskRow(id=run_id, state="unanswered", source="t3")
    steps = data.get("steps")
    if not isinstance(steps, list):
        raise LedgerError(f"t3 workflow show {run_id} has invalid steps list", cause="t3-steps-invalid")
    choice = result.get("choice")
    key = result.get("key")
    if not isinstance(key, str) or not key.strip():
        raise LedgerError(f"decision run {run_id} is missing a non-empty key", cause="t3-key-invalid")
    if not isinstance(choice, str) or not choice.strip():
        raise LedgerError(f"decision run {run_id} is missing a non-empty choice", cause="t3-choice-invalid")
    step = next((s for s in steps if isinstance(s, dict) and s.get("name") == "decision"), None)
    step_result = step.get("result") if step and step.get("status") == "completed" else None
    if not isinstance(step_result, dict):
        raise LedgerError(f"decision run {run_id} is missing a completed decision step result", cause="t3-step-invalid")
    if step_result.get("choice") != choice:
        raise LedgerError(f"decision run {run_id} has inconsistent choice values", cause="t3-choice-mismatch")
    return ParsedDecisionRun(
        key=key,
        choice=choice,
        answered_by=_optional_str(step_result, "answeredBy", run_id),
        answered_at=_optional_str(step_result, "answeredAt", run_id),
        reason=_optional_str(step_result, "reason", run_id),
        owner_message=_optional_str(step_result, "ownerMessage", run_id),
    )


def _without_sign_in(message_id: Any) -> Any:
    """The message id as `decision-answer` logs it: "owner's assistant" in place of an outside sign-in. Lines from before still hold the sign-in."""
    if not isinstance(message_id, str):
        return message_id
    return re.sub(r"^(message:mcp:client%3A)[^:]+", r"\1owner's assistant", message_id)


def verify_decision_logs(
    run_id: str,
    key: str,
    choice: str,
    answered_by: Optional[str],
    owner_message: Optional[str],
    wf_rows: List[dict[str, Any]],
    cli_rows: Optional[List[dict[str, Any]]] = None,
) -> None:
    """Cross-check a parsed T3 decision answer against `workflows.jsonl` rows and (for Main relays) `decision-cli.jsonl` rows."""
    matches = [r for r in wf_rows
               if r.get("workflow") == "decision" and r.get("stage") == "decision"
               and r.get("run") == run_id and r.get("outcome") == "answered"]
    if not matches:
        raise LedgerError(f"workflows.jsonl has no answered record for decision {run_id}", cause="workflows-missing")
    last = matches[-1]
    if (last.get("choiceValid") is not True or last.get("choice") != choice
            or last.get("answeredBy") != answered_by or last.get("key") != key):
        raise LedgerError(f"workflows.jsonl disagrees with t3 workflow show for decision {run_id}", cause="workflows-mismatch")
    if answered_by == "Main":
        if not owner_message or not owner_message.strip():
            raise LedgerError(f"Main-relayed decision {run_id} is missing ownerMessage", cause="owner-message-missing")
        sent = [r for r in (cli_rows or [])
                if r.get("cmd") == "decision-answer send" and r.get("outcome") == "ok"
                and r.get("run_id") == run_id and r.get("choice") == choice
                and _without_sign_in(r.get("owner_message")) == _without_sign_in(owner_message)]
        if not sent:
            raise LedgerError(f"decision-cli.jsonl has no matching Main relay send for decision {run_id}", cause="decision-cli-missing")


class T3DecisionLedger:
    """Reads one native T3 decision run read-only via `t3 workflow show`, cross-checked against `workflows.jsonl` and `decision-cli.jsonl`."""

    def __init__(self, t3_bin: str = "t3", workflows_path: Optional[str] = None,
                 decision_log_path: Optional[str] = None) -> None:
        ops = _state_ops_dir()
        self.t3_bin = t3_bin
        self.workflows_path = workflows_path or os.path.join(ops, "workflows.jsonl")
        self.decision_log_path = decision_log_path or os.path.join(ops, "decision-cli.jsonl")

    def ask(self, id: str) -> Optional[AskRow]:
        parsed_id = parse_decision_id(id)
        if parsed_id is None or parsed_id[0] != "t3":
            return None
        run_id = parsed_id[1]
        try:
            done = subprocess.run([self.t3_bin, "workflow", "show", run_id, "--json"],
                                  capture_output=True, timeout=30)
            stdout = done.stdout.decode("utf-8")
            stderr = done.stderr.decode("utf-8")
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as error:
            raise LedgerError(f"cannot run t3 workflow show for {run_id}: {error}", cause="t3-exec-error") from error
        if done.returncode != 0:
            detail = (stderr or stdout or "").strip()
            if detail.lower().rstrip(".") == f"workflow run {run_id} was not found":
                return None
            raise LedgerError(f"t3 workflow show {run_id} failed: {detail or f'exit {done.returncode}'}", cause="t3-exit-error")
        try:
            data = json.loads(stdout)
        except (ValueError, RecursionError) as error:
            raise LedgerError(f"t3 workflow show {run_id} returned invalid JSON", cause="t3-invalid-json") from error
        parsed = parse_decision_run(run_id, data)
        if isinstance(parsed, AskRow):
            return parsed
        wf_rows = _read_jsonl(self.workflows_path, tag="workflows")
        cli_rows = _read_jsonl(self.decision_log_path, tag="decision-cli") if parsed.answered_by == "Main" else None
        verify_decision_logs(
            run_id, parsed.key, parsed.choice, parsed.answered_by, parsed.owner_message, wf_rows, cli_rows,
        )
        return AskRow(
            id=run_id,
            state="answered",
            options=[parsed.choice],
            answer_choice=1,
            answered_at=parsed.answered_at,
            answered_by=parsed.answered_by,
            source="t3",
            detail=parsed.reason if parsed.reason else None,
        )


class OwnerLedger:
    """Routes numeric ids to SqliteLedger and 32-hex run ids to T3DecisionLedger."""

    def __init__(self, sqlite: Optional[SqliteLedger] = None, t3: Optional[T3DecisionLedger] = None) -> None:
        self.sqlite = sqlite or SqliteLedger()
        self.t3 = t3 or T3DecisionLedger()

    def ask(self, id: str) -> Optional[AskRow]:
        route = parse_decision_id(id)
        if route is None:
            return None
        kind, value = route
        return self.t3.ask(value) if kind == "t3" else self.sqlite.ask(value)
