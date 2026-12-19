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
        if row.get("action") != "stop" or row.get("outcome") != "refused":
            continue
        when = timestamp(row.get("utc"))
        if when is None or not start <= when <= now or not isinstance(row.get("action_id"), str):
            continue
        if not isinstance(row.get("rule"), str) or row["rule"] not in STOP_RULES:
            continue
        session = row.get("codex_session") or row.get("session")
        yield Refusal(row["action_id"], row["rule"], session if isinstance(session, str) else None, when)


def retries(events: Iterable[dict]) -> Iterator[Retry]:
    """A Codex Stop prompt must fall between two final answers in the same turn."""
    original = None
    hook = None
    for event in events:
        if event.get("type") == "turn_context":
            original = hook = None
        if event.get("type") != "response_item" or not isinstance(event.get("payload"), dict):
            continue
        item = event["payload"]
        if item.get("type") in ("function_call", "custom_tool_call", "web_search_call"):
            if hook:
                tool_check = True
            continue
        if item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            original = hook = None
            continue
        text = "".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
        when = timestamp(event.get("timestamp"))
        if item.get("role") == "user":
            if original and when and text.startswith('<hook_prompt hook_run_id="stop:'):
                hook = when
                rules = re.findall(r"agent-check \[([\w-]+) / playbook:", text)
                tool_check = False
            else:
                original = hook = None
        elif item.get("role") == "assistant" and item.get("phase") == "final_answer":
            if hook and text:
                for rule in rules:
                    yield Retry(start, hook, rule, original, text, tool_check)
            start, original, hook = when, text if when else None, None


def grade(retry: Retry, judge: ClassifierPort, model: str, usage: BatchUsage) -> Grade:
    """Judge the original on its own merits. Tool use is observed, never inferred from prose."""
    text = "ORIGINAL:\n" + scrub_secrets(retry.original)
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
        text += "\nREVISION:\n" + scrub_secrets(retry.revision)
    scores = ask_specs(judge, model, questions, text, usage)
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
