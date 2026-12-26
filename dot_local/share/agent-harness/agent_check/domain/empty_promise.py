from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Sequence, Tuple

from agent_check.domain.models import EMPTY_PROMISE_RULE


DEFAULT_CODEX_MODEL = "gpt-6-luna"
MAX_NAMED_REFS = 5


@dataclass(frozen=True)
class TurnToolEvent:
    kind: str
    name: str
    command: str = ""
    args_text: str = ""
    path: str = ""


@dataclass(frozen=True)
class TurnCreation:
    kind: str
    description: str


@dataclass(frozen=True)
class NamedReference:
    kind: str
    ref: str


@dataclass(frozen=True)
class OpenReference:
    kind: str
    ref: str
    title: str


@dataclass(frozen=True)
class PendingPromise:
    session: str
    reply: str
    pre_refusal_creations: int
    retries: int = 0
    created_epoch: float = 0.0


@dataclass(frozen=True)
class JudgeVerdict:
    answer: bool
    model: str
    duration_ms: int = 0


_NOTE_PATH_RE = re.compile(
    r"(MEMORY\.md|/memory/|STATE\.md|NEXT\.md|OPEN-PRS\.md|MORNING-MESSAGE\.md"
    r"|FACTS-FOR-MAIN|morning-list\.md|QUESTION-[^/\s]+\.md|^/tmp/|/tmp/)",
    re.IGNORECASE,
)

_CREATION_CMD_RE = re.compile(
    r"\b(decision-open|plane-item\s+add|pr-open|gh\s+pr\s+create|git\s+commit|change\s+intent\b[^\n]*--ask)\b",
    re.IGNORECASE,
)

_PLANE_KEY_RE = re.compile(r"(?<!\w)([A-Z][A-Z0-9]+-[1-9]\d*)\b")
_PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9]\d*)\b")
_PR_HASH_RE = re.compile(r"(?<!\w)#([1-9]\d{1,5})\b")
_CARD_ID_RE = re.compile(r"(?:\bcard\s+(?:run\s+)?|\brun\s+)([0-9a-f]{8,32})\b", re.IGNORECASE)


def is_note_path(text: str) -> bool:
    return bool(text and _NOTE_PATH_RE.search(text))


def extract_turn_creations(events: Sequence[TurnToolEvent]) -> Tuple[TurnCreation, ...]:
    out = []
    for ev in events:
        if ev.kind == "tool":
            if ev.name in ("mcp__t3-code__t3_thread_launch", "t3_thread_launch"):
                out.append(TurnCreation("lead-launch", f"Launched lead thread: {ev.args_text[:240]}"))
            elif ev.name in ("mcp__plane__workitem", "plane__workitem") and '"create"' in ev.args_text:
                out.append(TurnCreation("board-item", f"Created board item: {ev.args_text[:240]}"))
            elif ev.name in ("Write", "Edit", "NotebookEdit", "write_file", "edit_file"):
                if ev.path and not is_note_path(ev.path):
                    out.append(TurnCreation("code-edit", f"Edited file: {ev.path[:200]}"))
        elif ev.kind == "command":
            match = _CREATION_CMD_RE.search(ev.command)
            if match:
                out.append(TurnCreation("command", f"Ran {match.group(1)}: {ev.command[:240]}"))
        elif ev.kind == "file_change":
            if ev.path and not is_note_path(ev.path):
                out.append(TurnCreation("code-edit", f"Changed file: {ev.path[:200]}"))
    return tuple(out)


def extract_named_references(text: str) -> Tuple[NamedReference, ...]:
    seen = set()
    refs = []

    def add(kind: str, ref: str) -> None:
        key = (kind, ref)
        if key not in seen and len(refs) < MAX_NAMED_REFS:
            seen.add(key)
            refs.append(NamedReference(kind, ref))

    for m in _PLANE_KEY_RE.finditer(text):
        add("plane", m.group(1))
    for m in _PR_URL_RE.finditer(text):
        add("pr", f"{m.group(1)}#{m.group(2)}")
    for m in _PR_HASH_RE.finditer(text):
        add("pr", f"#{m.group(1)}")
    for m in _CARD_ID_RE.finditer(text):
        add("card", m.group(1).lower())
    return tuple(refs)


def build_promise_prompt(reply_text: str) -> str:
    return (
        "You are a strict binary classifier. Decide whether the assistant message below "
        "promises or declares that the assistant, Coordinator, or agents will behave or "
        "operate differently going forward as a new standing practice, habit, rule, or workflow.\n"
        "Answer true ONLY if the message declares or promises a new standing way of working going forward.\n"
        "Answer false if it only reports status or an already-merged/live change, asks the user a "
        "question, describes a proposal waiting for approval, reports a one-off task/order, or "
        "gives a one-off next step.\n"
        'Output ONLY a single JSON object: {"answer": true} or {"answer": false}, with no extra text.\n\n'
        f"ASSISTANT MESSAGE:\n{reply_text[:4000]}"
    )


def build_backing_match_prompt(reply_text: str, backings: Sequence[str]) -> str:
    joined = "\n".join(f"- {b}" for b in backings)
    return (
        "You are a strict binary classifier. Decide whether any item under BACKING "
        "(an open board item, decision card, pull request, or new task/code change created in this turn) "
        "actually covers the specific change in how we work promised in REPLY.\n"
        "Answer true ONLY if a listed BACKING item specifically names or implements the exact "
        "behavior change promised in REPLY.\n"
        "Answer false if every BACKING item is about a different feature or only shares a broad "
        "umbrella theme (such as general efficiency, cleanup, or corrections) without covering "
        "this specific promised behavior change.\n"
        'Output ONLY a single JSON object: {"answer": true} or {"answer": false}, with no extra text.\n\n'
        f"REPLY:\n{reply_text[:3000]}\n\n"
        f"BACKING:\n{joined[:3000]}"
    )


def parse_judge_json(raw: str) -> bool:
    text = raw.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("judge response did not contain a JSON object")
    obj = json.loads(text[start : end + 1])
    if not isinstance(obj, dict) or not isinstance(obj.get("answer"), bool):
        raise ValueError("judge response must be {\"answer\": true|false}")
    return obj["answer"]


def empty_promise_refusal(kind: str = "initial") -> str:
    if kind == "dodged-retry":
        return (
            "Your follow-up did not start or cite a matching open task, card, lead, or pull request. "
            "Saying it is only an intention, rewording the promise away, writing a memory note, or "
            "naming an unrelated item does not pass. Start the real change now at the highest layer "
            "of the inverted pyramid that works (code or design first, then static check or test, "
            "then runtime check; written rule last with why nothing higher works) per design-principles.md, "
            "or cite the open item, card, or pull request that covers it."
        )
    return (
        "The reply promises we will work differently without a matching card, board item, lead, "
        "pull request, or code change behind it (memory notes and bare chat messages do not count). "
        "Never say it is only an intention and never reword the promise away. Follow through now "
        "in this same turn at the highest layer of the inverted pyramid that works (code or design "
        "first, then static check or test, then runtime check; written rule last with why nothing "
        "higher works) per design-principles.md: open a decision card if owner approval is needed, "
        "file a board item and order a lead until seen working, or name the existing open item, "
        "card, or pull request that already covers it."
    )
