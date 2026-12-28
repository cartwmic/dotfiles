from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Sequence, Tuple

from agent_check.domain.models import EMPTY_PROMISE_RULE


MAX_NAMED_REFS = 15
MAX_PROMPT_REPLY_CHARS = 16_000


@dataclass(frozen=True)
class TurnToolEvent:
    kind: str
    name: str
    cwd: str = ""
    args_text: str = ""
    path: str = ""
    output: str = ""
    failed: bool = False
    confirmed: bool = True
    in_repo: bool = True


@dataclass(frozen=True)
class TurnCreation:
    kind: str
    description: str
    source_id: str = ""
    verified: bool = True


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
class LookupResult:
    open_refs: Tuple[OpenReference, ...] = ()
    had_error: bool = False
    error_detail: str = ""
    unavailable_keys: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PendingPromise:
    session: str
    reply: str
    pre_refusal_keys: Tuple[str, ...] = ()
    retries: int = 0
    created_epoch: float = 0.0
    request_id: str = ""
    choices: Tuple[str, ...] = ()
    selected: str = ""
    selected_key: str = ""
    board_keys: dict[str, str] = field(default_factory=dict)

    def accepts(self, request: str, number: int) -> bool:
        return bool(request and self.request_id == request and 1 <= number <= len(self.choices))


_NOTE_PATH_RE = re.compile(
    r"(?:^|/)(?:MEMORY\.md|STATE\.md|NEXT\.md|OPEN-PRS\.md|MORNING-MESSAGE\.md"
    r"|FACTS-FOR-MAIN[^/]*|morning-list\.md|QUESTION-[^/\s]+\.md)$|(?:^|/)(?:memory|scratch|notes)/",
    re.IGNORECASE,
)

_PLANE_KEY_RE = re.compile(r"(?<!\w)([A-Z][A-Z0-9]{1,12}-[1-9]\d*)\b")
_NON_BOARD_PREFIXES = frozenset(
    {"UTF", "SHA", "MD", "HTTP", "HTTPS", "ISO", "RFC", "TLS", "SSL", "AES", "RSA", "GPT", "EXIT", "CVE", "CWE", "POSIX", "ASCII", "ARM", "X86"}
)
_PR_URL_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9]\d*)\b")
_PR_MD_LINK_RE = re.compile(
    r"\[#([1-9]\d{1,5})\]\(\s*https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\1\b[^)]*\)"
)
_PR_QUALIFIED_RE = re.compile(r"(?<![/\w])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9]\d*)\b")
_PR_REPO_SHORT_RE = re.compile(r"(?<![/\w.-])([A-Za-z][A-Za-z0-9_.-]{1,63})#([1-9]\d*)\b")
_PR_BARE_RE = re.compile(r"(?<!\w)#([1-9]\d{1,5})\b")
_CARD_ID_RE = re.compile(r"(?:\bcard\s+(?:run\s+)?|\brun\s+)([0-9a-f]{8,32})\b", re.IGNORECASE)


def is_note_path(text: str) -> bool:
    return bool(text and _NOTE_PATH_RE.search(text))


def _has_receipt(output: str, field: str) -> bool:
    try:
        result = json.loads(output)
    except ValueError:
        return False
    if not isinstance(result, dict) or result.get("isError") or result.get("error"):
        return False
    if isinstance(result.get(field), str) and result[field]:
        return True
    blocks = result.get("content")
    return isinstance(blocks, list) and any(
        isinstance(block, dict) and isinstance(block.get("text"), str) and _has_receipt(block["text"], field)
        for block in blocks
    )


def extract_turn_creations(events: Sequence[TurnToolEvent]) -> Tuple[TurnCreation, ...]:
    out = []
    for ev in events:
        if ev.failed or not ev.confirmed:
            continue
        if ev.kind == "tool":
            norm_name = ev.name.replace("-", "_")
            if norm_name in ("mcp__t3_code__t3_thread_launch", "t3_code__t3_thread_launch", "t3_thread_launch"):
                if _has_receipt(ev.output, "threadId"):
                    out.append(TurnCreation("lead-launch", f"Launched lead thread: {ev.args_text}"))
            elif norm_name in ("mcp__plane__workitem", "plane__workitem") and _has_receipt(ev.output, "id"):
                try:
                    args = json.loads(ev.args_text)
                except ValueError:
                    continue
                if isinstance(args, dict) and args.get("action") == "create":
                    out.append(TurnCreation("board-item", f"Created board item: {ev.args_text}"))
            elif ev.name in ("Write", "Edit", "NotebookEdit", "write_file", "edit_file"):
                if not ev.in_repo:
                    continue
                if ev.path and not is_note_path(ev.path):
                    out.append(TurnCreation("code-edit", f"Edited file: {ev.path[:240]}"))
        elif ev.kind == "file_change":
            if ev.in_repo and ev.path and not is_note_path(ev.path):
                out.append(TurnCreation("code-edit", f"Changed file: {ev.path[:240]}"))
    return tuple(out)


def _creation_fingerprint(creation: TurnCreation) -> str:
    raw = f"{creation.kind}:{creation.source_id or creation.description}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def creation_keys(creations: Sequence[TurnCreation]) -> Tuple[str, ...]:
    return tuple(_creation_fingerprint(c) for c in creations)


def diff_new_creations(before_keys: Sequence[str], creations_now: Sequence[TurnCreation]) -> Tuple[TurnCreation, ...]:
    remaining = Counter(before_keys)
    added = []
    for c in creations_now:
        key = _creation_fingerprint(c)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            added.append(c)
    return tuple(added)


def extract_named_references(text: str) -> Tuple[NamedReference, ...]:
    seen = set()
    refs = []
    qualified_spans = []
    md_link_spans = [m.span() for m in _PR_MD_LINK_RE.finditer(text)]

    def add(kind: str, ref: str) -> None:
        key = (kind, ref)
        if key not in seen and len(refs) < MAX_NAMED_REFS:
            seen.add(key)
            refs.append(NamedReference(kind, ref))

    for m in _PR_URL_RE.finditer(text):
        add("pr", f"{m.group(1)}#{m.group(2)}")
        qualified_spans.append(m.span())
    for m in _PR_QUALIFIED_RE.finditer(text):
        add("pr", f"{m.group(1)}#{m.group(2)}")
        qualified_spans.append(m.span())
    for m in _PR_REPO_SHORT_RE.finditer(text):
        if any(s <= m.start() < e for s, e in qualified_spans):
            continue
        add("pr", f"{m.group(1)}#{m.group(2)}")
        qualified_spans.append(m.span())
    for m in _CARD_ID_RE.finditer(text):
        add("card", m.group(1).lower())
    for m in _PLANE_KEY_RE.finditer(text):
        prefix = m.group(1).split("-", 1)[0]
        if prefix not in _NON_BOARD_PREFIXES:
            add("plane", m.group(1))
    for m in _PR_BARE_RE.finditer(text):
        if any(s <= m.start() < e for s, e in qualified_spans) or any(s <= m.start() < e for s, e in md_link_spans):
            continue
        add("pr", f"#{m.group(1)}")
    return tuple(refs)


def record_keys(records: Sequence[str]) -> Tuple[str, ...]:
    return tuple(hashlib.sha256(record.encode()).hexdigest() for record in records)


def empty_promise_refusal(request: str) -> str:
    return (
        f"For a current job or standing promise, privately run agent-check confirm {request} KEY "
        "(replace KEY with the matching open board key or record number below) — mentioning it in your reply is not enough. "
        "Otherwise start work in the same turn at the highest layer of the inverted pyramid that works (design-principles.md, code first) and "
        "never say it is only an intention, reword it away or rely on notes."
    )
