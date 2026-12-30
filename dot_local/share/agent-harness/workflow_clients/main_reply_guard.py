"""Plain-code (no-model) guard ensuring every Main reply that mentions an open decision/gate number includes its finished text.

Personal profile only. Called from `agent-check stop` (shared by Claude Code, Antigravity, Codex, Cursor, and Pi)
ONLY when the active thread is Main. Never calls an AI model. Logs every check as one JSON line to
`<state>/agent-harness/main-reply-guard.jsonl`.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

# Patterns that look like numbers in prose/markdown/links but are NOT open decision card numbers.
_URL_OR_CODE_RE = re.compile(
    r"```.*?```|`[^`\n]+`|(?:https?|t3-citation|t3-thread)://\S+",
    re.S | re.I,
)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?\b")
_TIME_RE = re.compile(
    r"\b\d{1,2}(?::\d{2}(?::\d{2})?|\s*(?:[-–—]|to)\s*\d{1,2})\s*(?:am|pm|a\.m\.|p\.m\.|UTC|PT|PST|PDT|Z)\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b",
    re.I,
)
_PCT_RE = re.compile(r"\b\d+(?:\.\d+)?%")
_DECIMAL_RE = re.compile(r"\b\d+\.\d+\b")
_CURRENCY_RE = re.compile(r"\$\d+(?:,\d{3})*(?:\.\d+)?\b")
_TICKET_RE = re.compile(r"\b[A-Z]{2,}-\d+\b")
_PR_OR_ISSUE_RE = re.compile(r"\b(?:PR|pull\s+request|issue|change|commit|run|job|port)\s*#?\d+\b", re.I)
_RATIO_RE = re.compile(
    r"\b\d+\s+(?:out\s+of|of)\s+(?:today'?s\s+|the\s+|your\s+|all\s+)?\d+\b",
    re.I,
)
_MONTHS = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE_MD_RE = re.compile(rf"\b(?:{_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTHS})\b", re.I)
_UNIT_RE = re.compile(
    r"\b\d+(?:,\d{3})*(?:\s*(?:[-–—]|to)\s*\d+(?:,\d{3})*)?\s+"
    r"(?:(?:open|real|clean|new|old|other|more|full|short|waiting|pending|active|completed|running|finished|remaining|extra|total|earlier|later)\s+)?"
    r"(?:minutes?|mins?|hours?|hrs?|days?|seconds?|secs?|weeks?|months?|years?|"
    r"points?|jobs?|chats?|tickets?|questions?|cards?|items?|lines?|files?|bytes?|chars?|characters?|"
    r"KB|MB|GB|GiB|TB|ms|W|watts?|photos?|runs?|misses?|agents?|copies|replies|entries|messages?|"
    r"notices?|results?|pages?|rounds?|findings?|checks?|tests?|slots?|employees?|groups?|limits?|"
    r"versions?|parts?|steps?|words?|sentences?|blocks?|links?|records?|threads?|models?|servers?|"
    r"drives?|disks?|bays?|ports?|cords?|outlets?|plugs?|batteries|sensors?|units?|times?|tries|turns?|ones?)\b",
    re.I,
)
_RANGE_RE = re.compile(r"\b(\d+)\s*(?:[-–—]|to|through)\s*(\d+)\b", re.I)
_INT_RE = re.compile(r"(?<![A-Za-z0-9_])#?(\d+)(?![A-Za-z0-9_]|\.\d)")

# Leading writer-only metadata lines emitted by `fleet-view --card N` that Main may omit or replace with a heading.
_WRITER_HEADER_RE = re.compile(r"^\*\*\d+\.\s+(?:Question|Request|Approval|Gate)\b.*\*\*\s*$")
_WRITER_MARKER_RE = re.compile(r"^\[(?:VERBATIM|WRITE NEW)\b.*\]\s*$")

# Temporary for legacy numbers 1-19 (new questions start at 201+); delete once legacy cards 1-19 are answered.
_LEGACY_MAX = 19
_LIST_ITEM_LINE_RE = re.compile(r"^\s*(?:\*\*)?(\d+)\.\s+(.*)$")
_EXPLICIT_CARD_LABEL_RE = re.compile(r"^(?:\*\*)?(?:Question|Card|Request|Approval|Gate)\b", re.I)
_STOPWORDS = frozenset({
    "about", "after", "again", "against", "already", "always", "another", "answer", "answers",
    "because", "before", "being", "between", "cannot", "check", "choice", "choices", "could",
    "decision", "decisions", "every", "first", "found", "going", "happened", "having", "instead",
    "keeps", "leave", "means", "might", "needs", "never", "nothing", "opened", "other", "owner",
    "please", "question", "questions", "really", "reply", "should", "since", "still", "story",
    "their", "there", "these", "thing", "things", "think", "those", "through", "today", "under",
    "until", "using", "waiting", "wants", "where", "whether", "which", "while", "without", "would",
    "write", "your",
})


def normalize_ws(text: str) -> str:
    """Collapse all whitespace and line breaks to single spaces for word-for-word comparison."""
    return re.sub(r"\s+", " ", text or "").strip()


def owner_facing_card_text(rendered_card: str) -> str:
    """Strip writer-only header/marker lines from `fleet-view --card N` output, keeping title through Answers."""
    lines = (rendered_card or "").splitlines()
    out: list[str] = []
    leading = True
    for ln in lines:
        stripped = ln.strip()
        if leading:
            if not stripped or _WRITER_HEADER_RE.match(stripped) or _WRITER_MARKER_RE.match(stripped):
                continue
            leading = False
        out.append(ln)
    return "\n".join(out).strip()


def _content_words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z]{4,}", text or "")} - _STOPWORDS


def strip_non_card_numbers(text: str, rendered_cards: dict[int, str] | None = None) -> str:
    """Remove URLs, code spans, timestamps, dates, percentages, ratios, PR/ticket refs, and unit quantities.

    Temporary for legacy numbers 1-19 (new questions start at 201+): for a line starting with a numbered list
    step (`1. ...` or `**1. ...**`) where the number is <= 19, strip that leading list index unless the line
    explicitly says Question/Card/Request/Approval/Gate or shares a content word with that card's title/body.
    Delete this legacy list-step filter once cards 1-19 are answered.
    """
    s = _URL_OR_CODE_RE.sub(" ", text)
    if rendered_cards:
        cleaned_lines: list[str] = []
        for ln in s.splitlines():
            m = _LIST_ITEM_LINE_RE.match(ln)
            if m:
                n = int(m.group(1))
                rest = m.group(2)
                if 1 <= n <= _LEGACY_MAX and n in rendered_cards:
                    card_words = _content_words(owner_facing_card_text(rendered_cards[n]).splitlines()[0] if owner_facing_card_text(rendered_cards[n]) else "")
                    line_words = _content_words(rest)
                    if not _EXPLICIT_CARD_LABEL_RE.search(rest) and not (card_words & line_words):
                        cleaned_lines.append(rest)
                        continue
            cleaned_lines.append(ln)
        s = "\n".join(cleaned_lines)
    for pat in (_ISO_DATE_RE, _TIME_RE, _PCT_RE, _DECIMAL_RE, _CURRENCY_RE, _TICKET_RE, _PR_OR_ISSUE_RE, _RATIO_RE, _DATE_MD_RE, _UNIT_RE):
        s = pat.sub(" ", s)
    return s


def extract_referenced_open_numbers(
    reply_text: str,
    open_numbers: set[int],
    rendered_cards: dict[int, str] | None = None,
) -> list[int]:
    """Return sorted open card numbers referenced in `reply_text` (including ranges like '95-97' or '201 to 203')."""
    if not reply_text or not open_numbers:
        return []
    cleaned = strip_non_card_numbers(reply_text, rendered_cards=rendered_cards)
    found: set[int] = set()
    for m in _RANGE_RE.finditer(cleaned):
        lo, hi = int(m.group(1)), int(m.group(2))
        if 0 < hi - lo <= 100:
            for n in range(lo, hi + 1):
                if n in open_numbers:
                    found.add(n)
    for m in _INT_RE.finditer(cleaned):
        n = int(m.group(1))
        if n in open_numbers:
            found.add(n)
    return sorted(found)


def find_missing_cards(
    reply_text: str,
    rendered_cards: dict[int, str],
) -> tuple[list[int], list[int]]:
    """Return `(mentioned, missing)` for `reply_text` against `{num: rendered_card_text}`.

    A referenced card passes iff its owner-facing text (title, story, advice, date, follow-up, answers)
    appears word for word in `reply_text` ignoring whitespace/line breaks. Matched pasted card text is
    removed before checking outside references so inline `1.`/`2.` steps inside a pasted card never trigger
    unrelated open cards.
    """
    open_numbers = set(rendered_cards.keys())
    initial = extract_referenced_open_numbers(reply_text, open_numbers, rendered_cards=rendered_cards)
    if not initial:
        return [], []
    norm_reply = normalize_ws(reply_text)
    matched_texts: list[str] = []
    present: set[int] = set()
    for n in initial:
        expected = normalize_ws(owner_facing_card_text(rendered_cards.get(n, "")))
        if expected and expected in norm_reply:
            present.add(n)
            matched_texts.append(expected)
    if not matched_texts:
        return initial, initial
    # Strip legacy 1-19 numbered prose list prefixes on multiline text BEFORE collapsing whitespace
    # so numbered steps outside a pasted card keep their line starts and never falsely trigger cards 1-19.
    multiline_cleaned = strip_non_card_numbers(reply_text, rendered_cards=rendered_cards)
    remainder = normalize_ws(multiline_cleaned)
    for txt in matched_texts:
        norm_cleaned_card = normalize_ws(strip_non_card_numbers(txt, rendered_cards=rendered_cards))
        if norm_cleaned_card:
            remainder = remainder.replace(norm_cleaned_card, " ")
        remainder = remainder.replace(txt, " ")
    outside_refs = set(extract_referenced_open_numbers(remainder, open_numbers))
    mentioned = sorted(present | outside_refs)
    missing = [n for n in mentioned if n not in present]
    return mentioned, missing


def _state_dir() -> Path:
    if os.environ.get("FLEET_VIEW_STATE"):
        return Path(os.environ["FLEET_VIEW_STATE"])
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return root / "agent-ops"


def main_thread_id(state_dir: Path | None = None) -> str:
    st = state_dir or _state_dir()
    p = st / "main-thread-id"
    try:
        tid = p.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        if tid:
            return tid
    except (OSError, IndexError):
        pass
    return "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf"


def is_main_thread(thread_id: str | None = None, state_dir: Path | None = None) -> bool:
    tid = (thread_id if thread_id is not None else os.environ.get("T3CODE_THREAD_ID") or "").strip()
    return bool(tid) and tid == main_thread_id(state_dir)


def load_rendered_cards() -> tuple[dict[int, str], str | None]:
    """Load all currently numbered open cards/gates/folded/undelivered questions in one `fleet-view --cards-json` call."""
    fv = os.environ.get("MAIN_REPLY_GUARD_FLEET_VIEW_BIN") or str(Path.home() / ".local/bin/fleet-view")
    try:
        res = subprocess.run(
            [fv, "--cards-json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False,
        )
        if res.returncode != 0:
            return {}, f"fleet-view --cards-json exited {res.returncode}: {(res.stderr or res.stdout).strip()[:160]}"
        payload = json.loads(res.stdout)
        raw_cards = payload.get("cards") if isinstance(payload, dict) else None
        if not isinstance(raw_cards, dict):
            return {}, "fleet-view --cards-json missing cards map"
        out: dict[int, str] = {}
        for k, v in raw_cards.items():
            if isinstance(v, str) and str(k).isdigit():
                out[int(k)] = v
        return out, None
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {}, f"fleet-view --cards-json failed: {exc}"


def log_guard_event(record: dict) -> None:
    try:
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        path = Path(os.environ.get("MAIN_REPLY_GUARD_LOG") or root / "agent-harness/main-reply-guard.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        row = {
            "id": uuid.uuid4().hex,
            "action": "main-reply-guard",
            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **record,
        }
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def check_main_reply(
    reply_text: str,
    *,
    thread_id: str | None = None,
    state_dir: Path | None = None,
    session: str = "",
    invocation_id: str = "",
    turn_key: str = "",
    is_retry: bool = False,
) -> str | None:
    """Check a Main reply against all currently numbered open questions in one batch call.

    Returns a continuation instruction string (prefixed with `agent-check [main-reply-guard / playbook: AGENT-736]:`
    and including the ready-to-paste finished card text) if any referenced open card is missing its finished text
    on a first stop, or None when the reply passes, is a retry, or is not from Main.
    """
    started = time.monotonic()
    if not is_main_thread(thread_id=thread_id, state_dir=state_dir):
        return None
    base_fields = {
        "session": session,
        "invocation_id": invocation_id,
        "turn_key": turn_key,
        "is_retry": is_retry,
    }
    rendered_cards, load_err = load_rendered_cards()
    if load_err:
        log_guard_event({
            **base_fields,
            "outcome": "error-open-items",
            "error": load_err,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "reply_len": len(reply_text or ""),
        })
        return None
    if not rendered_cards:
        log_guard_event({
            **base_fields,
            "outcome": "skip-no-open-cards",
            "duration_ms": int((time.monotonic() - started) * 1000),
            "open_count": 0,
            "reply_len": len(reply_text or ""),
        })
        return None
    mentioned, missing = find_missing_cards(reply_text, rendered_cards)
    if not missing:
        log_guard_event({
            **base_fields,
            "outcome": "pass-retry" if is_retry else "pass",
            "duration_ms": int((time.monotonic() - started) * 1000),
            "open_count": len(rendered_cards),
            "mentioned": mentioned,
            "missing": [],
            "reply_len": len(reply_text or ""),
        })
        return None
    if is_retry:
        log_guard_event({
            **base_fields,
            "outcome": "retry-still-missing",
            "duration_ms": int((time.monotonic() - started) * 1000),
            "open_count": len(rendered_cards),
            "mentioned": mentioned,
            "missing": missing,
            "reply_len": len(reply_text or ""),
        })
        return None
    blocks: list[str] = []
    for n in missing:
        paste = owner_facing_card_text(rendered_cards.get(n, ""))
        if paste:
            blocks.append(f"## {n}.\n{paste}")
        else:
            blocks.append(f"Card {n} could not be rendered automatically — run `fleet-view --card {n}` and paste its finished text.")
    log_guard_event({
        **base_fields,
        "outcome": "continue",
        "duration_ms": int((time.monotonic() - started) * 1000),
        "open_count": len(rendered_cards),
        "mentioned": mentioned,
        "missing": missing,
        "reply_len": len(reply_text or ""),
    })
    nums_str = ", ".join(str(n) for n in missing)
    return (
        f"agent-check [main-reply-guard / playbook: AGENT-736]: Your reply mentioned open question(s) {nums_str} "
        f"without their finished text. Per the owner's standing rule, assume he has not read earlier messages and "
        f"post the full text below word for word now:\n\n"
        + "\n\n---\n\n".join(blocks)
    )
