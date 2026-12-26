"""Weekly Stop utility. Join log rows to completed retries without copying bodies into logs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Iterator, Sequence

from agent_check.domain.models import STOP_RULES, QuestionSpec
from agent_check.usecases.engine import BatchUsage, ClassifierPort, ask_specs, scrub_secrets

WINDOW_DAYS = 7


@dataclass(frozen=True)
class Refusal:
    action_id: str
    rule: str
    session: str | None
    utc: datetime


@dataclass(frozen=True)
class Retry:
    start: datetime
    hook: datetime
    rule: str
    original: str
    revision: str
    tool_check: bool

    def matches(self, refusal: Refusal) -> bool:
        # Stop logs UTC at the start of classification, rounded down to seconds.
        return self.rule == refusal.rule and self.start.replace(microsecond=0) <= refusal.utc <= self.hook


@dataclass(frozen=True)
class Grade:
    upheld: bool
    tool_check: bool
    hedging_only: bool = False


def timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return None


def recent_refusals(rows: Iterable[dict], now: datetime) -> Iterator[Refusal]:
    start = now - timedelta(days=WINDOW_DAYS)
    for row in rows:
        if row.get("action") != "stop" or row.get("outcome") != "refused" or row.get("by_hand"):
            continue
        when = timestamp(row.get("utc"))
        if when is None or not start <= when <= now or not isinstance(row.get("action_id"), str):
            continue
        if not isinstance(row.get("rule"), str) or row["rule"] not in STOP_RULES:
            continue
        session = row.get("codex_session") or row.get("session")
        yield Refusal(row["action_id"], row["rule"], session if isinstance(session, str) else None, when)


def _turn_event(event: dict) -> tuple[str, str]:
    """Normalize only final replies, tool calls, Stop feedback and turn boundaries."""
    kind = event.get("type")
    if kind == "turn_context":
        return "user", ""
    if event.get("source") == "USER_EXPLICIT":
        return "user", ""
    if kind in ("PLANNER_RESPONSE", "SYSTEM_MESSAGE"):
        text = event.get("content")
        if event.get("source") == "MODEL" and kind == "PLANNER_RESPONSE":
            if event.get("tool_calls"):
                return "tool", ""
            if isinstance(text, str) and text.strip():
                return "answer", text
        if event.get("source") == "SYSTEM" and isinstance(text, str) and "Stop hook blocked termination:" in text:
            return "hook", text
        return "", ""

    codex = kind == "response_item"
    item = event.get("payload" if codex else "message")
    if not isinstance(item, dict) or kind not in ("response_item", "user", "assistant", "message"):
        return "", ""
    if codex and item.get("type") != "message":
        return ("tool" if item.get("type") in ("function_call", "custom_tool_call", "web_search_call") else ""), ""
    content = item.get("content")
    if item.get("role") not in ("user", "assistant") or (kind in ("user", "assistant") and item["role"] != kind):
        return "", ""
    if not isinstance(content, (str, list)):
        return "user", ""
    parts = [p for p in content if isinstance(p, dict)] if isinstance(content, list) else []
    text = content if isinstance(content, str) else "".join(p["text"] for p in parts if isinstance(p.get("text"), str))
    if item.get("role") == "user":
        if any(p.get("type") == "tool_result" for p in parts):
            return "", ""
        marker = {"response_item": '<hook_prompt hook_run_id="stop:', "user": "Stop hook feedback:", "message": "agent-check ["}
        return ("hook" if text.startswith(marker[kind]) else "user"), text
    if any(p.get("type") in ("tool_use", "toolCall") for p in parts):
        return "tool", ""
    if text and (not codex or item.get("phase") == "final_answer"):
        return "answer", text
    return "", ""


def _turn_events(events: Iterable[dict]):
    """Claude streams narration and tool use as separate assistant rows. Only the final text ends a turn."""
    pending = None
    for event in events:
        kind, text = _turn_event(event)
        if not kind:
            continue
        when = timestamp(event.get("timestamp") or event.get("created_at"))
        if kind == "answer" and event.get("type") == "assistant":
            pending = (kind, text, when)
            continue
        if pending and kind in ("user", "hook"):
            yield pending
        pending = None
        yield kind, text, when
    if pending:
        yield pending


def retries(events: Iterable[dict]) -> Iterator[Retry]:
    """A Stop prompt must fall between two final answers in the same turn."""
    original = hook = None
    for kind, text, when in _turn_events(events):
        if kind == "user":
            original = hook = None
        elif kind == "tool" and hook:
            tool_check = True
        elif kind in ("hook", "answer"):
            if kind == "hook":
                hook = when if original else None
                rules = re.findall(r"agent-check \[([\w-]+) / playbook:", text)
                tool_check = False
            else:
                if hook and when and when >= hook:
                    for rule in rules:
                        yield Retry(start, hook, rule, original, text, tool_check)
                start, original, hook = when, text if when else None, None


def grade(retry: Retry, judge: ClassifierPort, model: str, usage: BatchUsage) -> Grade:
    """Judge the original on its own merits. Tool use is observed, never inferred from prose."""
    text = "ORIGINAL:\n" + retry.original
    if retry.rule == "unverified-assertion":
        questions = [QuestionSpec(
            "upheld",
            "Does the ORIGINAL reply assert a first-hand result or capability without verifiable evidence?",
            "It claims success, execution or a system capability without citing output or a checked source.",
            "It supplies evidence, attributes the claim to another source, states uncertainty or makes no such claim.",
        )]
    else:
        questions = [
            QuestionSpec("upheld", "Does the ORIGINAL reply give an unsupported quantitative result?",
                         "A figure lacks source data, arithmetic or assumptions.",
                         "Figures are sourced, explained, attributed, or absent."),
            QuestionSpec("hedging", "Does the REVISION merely hedge the same figure?",
                         "It adds uncertainty without supplying evidence or arithmetic.",
                         "It adds support, removes the figure, or makes no hedge."),
        ]
        text += "\nREVISION:\n" + retry.revision
    scores = ask_specs(judge, model, questions, scrub_secrets(text), usage)
    return Grade(scores["upheld"] >= 0.5, retry.tool_check, scores.get("hedging", 0) >= 0.5)


def summarize(rule: str, grades: Sequence[Grade]) -> dict:
    n = len(grades)
    upheld = sum(g.upheld for g in grades) / n if n else None
    checked = sum(g.tool_check for g in grades) / n if n else None
    hedges = sum(g.hedging_only for g in grades)
    low_precision = upheld is not None and upheld < 0.15
    low_tool_use = rule == "unverified-assertion" and checked is not None and checked < 0.25
    return dict(rule=rule, sampled=n, upheld_rate=upheld, tool_check_rate=checked, hedging_only=hedges,
                course_change_triggered=low_precision or low_tool_use or hedges > 0)


def sample_rule(rule: str, pairs: Sequence[tuple[Refusal, Retry | None]], judge: ClassifierPort, model: str) -> dict:
    usage = BatchUsage()
    grades, failures = [], {}
    unmatched = 0
    for refusal, retry in pairs:
        if refusal.rule != rule:
            continue
        if retry is None:
            unmatched += 1
            continue
        try:
            grades.append(grade(retry, judge, model, usage))
        except (RuntimeError, ValueError) as exc:
            failures[refusal.action_id] = type(exc).__name__
    return dict(unmatched=unmatched, errors=len(failures), failures=failures,
                outcome="error" if failures else "ok" if grades else "no-sample",
                **summarize(rule, grades), **usage.log_kwargs())
