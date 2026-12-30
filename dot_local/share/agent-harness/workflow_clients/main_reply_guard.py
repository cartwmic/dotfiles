"""Plain-code (no-model) guard ensuring every Main reply that mentions an open decision card number includes its full story and choices.

Personal profile only. Called from Antigravity's Stop hook (antigravity_agent_check.py) ONLY when the active thread is Main.
Never calls an AI model. Logs every check (pass, continue, skip, error) as one JSON line to
`<state>/agent-harness/main-reply-guard.jsonl`.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

# Patterns that look like numbers in prose/markdown/links but are NOT open decision card numbers.
_URL_OR_CODE_RE = re.compile(
    r"```.*?```|`[^`\n]+`|(?:https?|t3-citation|t3-thread)://\S+",
    re.S | re.I,
)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?\b")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:am|pm|a\.m\.|p\.m\.|UTC|PT|PST|PDT|Z))?\b", re.I)
_PCT_RE = re.compile(r"\b\d+(?:\.\d+)?%")
_DECIMAL_RE = re.compile(r"\b\d+\.\d+\b")
_CURRENCY_RE = re.compile(r"\$\d+(?:,\d{3})*(?:\.\d+)?\b")
_TICKET_RE = re.compile(r"\b[A-Z]{2,}-\d+\b")
_PR_OR_ISSUE_RE = re.compile(r"\b(?:PR|pull\s+request|issue|change|commit|run|job|port)\s*#?\d+\b", re.I)
_MONTHS = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE_MD_RE = re.compile(rf"\b(?:{_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTHS})\b", re.I)
_UNIT_RE = re.compile(
    r"\b\d+(?:,\d{3})*\s*(?:minutes?|mins?|hours?|hrs?|days?|seconds?|secs?|weeks?|months?|years?|"
    r"points?|jobs?|chats?|tickets?|questions?|cards?|items?|lines?|files?|bytes?|chars?|characters?|"
    r"KB|MB|GB|GiB|TB|ms|W|watts?|photos?|runs?|misses?|agents?|copies|replies|entries|messages?|"
    r"notices?|results?|pages?|rounds?|findings?|checks?|tests?|slots?|employees?|groups?|limits?|"
    r"versions?|parts?|steps?|words?|sentences?|blocks?|links?|records?|threads?|models?|servers?|"
    r"drives?|disks?|bays?|ports?|cords?|outlets?|plugs?|batteries|sensors?|units?|times?|tries)\b",
    re.I,
)
_RANGE_RE = re.compile(r"\b(\d{1,4})\s*(?:[-–—]|to|through)\s*(\d{1,4})\b", re.I)
_INT_RE = re.compile(r"(?<![A-Za-z0-9_])#?(\d{1,4})(?![A-Za-z0-9_]|\.\d)")

_CARD_SECTION_RE = re.compile(
    r"(?m)^(?:#{1,4}\s+(?:(?:Card|Question|Item|#)\s*)?(\d{1,4})[.,):\s]+|\*\*(\d{1,4})[.,)]\s+)",
    re.I,
)
_CHOICE_HEADER_RE = re.compile(r"(?im)^(?:\*\*Your choices:?\*\*|\*\*Choices:?\*\*|Answers:|Choices:)\s*$")
_CHOICE_BULLET_RE = re.compile(r"(?m)^\s*[-*]\s+(?:\*\*)?[A-Za-z0-9][A-Za-z0-9 _',/-]{0,50}(?:\*\*)?\s*:")

_STOPWORDS = frozenset({
    "about", "after", "again", "against", "already", "always", "another", "answer", "answers",
    "because", "before", "being", "between", "cannot", "check", "choice", "choices", "could",
    "decision", "decisions", "every", "first", "found", "going", "happened", "haven", "having",
    "instead", "keeps", "leave", "means", "might", "needs", "never", "nothing", "opened",
    "other", "owner", "please", "question", "questions", "really", "reply", "should", "since",
    "still", "story", "their", "there", "these", "thing", "things", "think", "those", "through",
    "today", "under", "until", "using", "waiting", "wants", "where", "whether", "which", "while",
    "without", "would", "write", "your",
})


def strip_non_card_numbers(text: str) -> str:
    """Remove URLs, code spans, timestamps, dates, percentages, PR/ticket refs, and unit quantities."""
    s = _URL_OR_CODE_RE.sub(" ", text)
    for pat in (_ISO_DATE_RE, _TIME_RE, _PCT_RE, _DECIMAL_RE, _CURRENCY_RE, _TICKET_RE, _PR_OR_ISSUE_RE, _DATE_MD_RE, _UNIT_RE):
        s = pat.sub(" ", s)
    return s


def extract_referenced_open_numbers(reply_text: str, open_numbers: set[int]) -> list[int]:
    """Return sorted open card numbers referenced in `reply_text` (including ranges like '95-97' or '95 to 97')."""
    if not reply_text or not open_numbers:
        return []
    cleaned = strip_non_card_numbers(reply_text)
    found: set[int] = set()
    for m in _RANGE_RE.finditer(cleaned):
        lo, hi = int(m.group(1)), int(m.group(2))
        if 0 < hi - lo <= 20:
            for n in range(lo, hi + 1):
                if n in open_numbers:
                    found.add(n)
    for m in _INT_RE.finditer(cleaned):
        n = int(m.group(1))
        if n in open_numbers:
            found.add(n)
    return sorted(found)


def _content_words(text: str) -> set[str]:
    words = {w.lower() for w in re.findall(r"[A-Za-z]{5,}", text or "")}
    return words - _STOPWORDS


def _section_for_number(reply_text: str, n: int, total_referenced: int = 1) -> str:
    """Return the section of `reply_text` dedicated to card `n` (from its heading to the next card/h2 heading), or ''."""
    matches = list(_CARD_SECTION_RE.finditer(reply_text))
    for i, m in enumerate(matches):
        num = int(m.group(1) or m.group(2))
        if num != n:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(reply_text)
        # Also stop at a later unnumbered '## ' heading (e.g. '## Still waiting for you')
        next_h2 = re.search(r"(?m)^##\s+", reply_text[m.end():end])
        if next_h2:
            end = m.end() + next_h2.start()
        return reply_text[m.start():end].strip()
    # Single-card reply with no numbered heading (e.g. "You're right about 95. I cut out the story...")
    if total_referenced == 1 and not matches:
        return reply_text.strip()
    return ""


def has_requisite_contents(reply_text: str, n: int, card: dict, *, total_referenced: int = 1) -> bool:
    """Return True iff `reply_text` includes both the story/context AND choices for open card `n`."""
    section = _section_for_number(reply_text, n, total_referenced=total_referenced)
    if len(section) < 220:
        return False
    # Check choices: either an Answers:/Choices: header or >=2 choice bullets (e.g. "- **Yes:** ..." / "- done: ...")
    choice_bullets = _CHOICE_BULLET_RE.findall(section)
    has_choices = len(choice_bullets) >= 2
    if not has_choices and _CHOICE_HEADER_RE.search(section):
        after_hdr = _CHOICE_HEADER_RE.split(section, maxsplit=1)[1]
        has_choices = len(re.findall(r"(?m)^\s*[-*]\s+\S+", after_hdr)) >= 2
    if not has_choices:
        return False
    # Check story/context overlap when we know the card's title/story
    card_text = " ".join(
        str(card.get(k) or "") for k in ("title", "story", "question", "background") if card.get(k)
    )
    expected_words = _content_words(card_text)
    if expected_words:
        section_words = _content_words(section)
        overlap = expected_words & section_words
        if len(overlap) < min(2, len(expected_words)):
            return False
    return True


def check_reply_against_open_cards(reply_text: str, open_cards: dict[int, dict]) -> list[int]:
    """Return sorted list of referenced open card numbers in `reply_text` that are missing their full story/choices."""
    referenced = extract_referenced_open_numbers(reply_text, set(open_cards.keys()))
    missing: list[int] = []
    for n in referenced:
        if not has_requisite_contents(reply_text, n, open_cards[n], total_referenced=len(referenced)):
            missing.append(n)
    return missing


# Unnumbered-ask detector (experimental/diagnostic for AGENT-736 Part 2 gap analysis)
_DIRECT_ASK_RE = re.compile(
    r"(?im)^(?:##\s+|\*\*)?(?:May|Should|Can|Do you want|Would you like|Which|Are you okay)\b[^?\n]{10,160}\?",
)


def detect_unnumbered_asks(reply_text: str, open_cards: dict[int, dict]) -> dict:
    """Plain-code heuristic for unnumbered asks in a Main reply.

    Returns {'direct_questions_missing_choices': [...], 'title_matches_missing_contents': [...]}.
    Cannot catch implicit asks with no '?' and no open-card title overlap (e.g. 'Let me know what you prefer').
    """
    direct_missing: list[str] = []
    for m in _DIRECT_ASK_RE.finditer(reply_text):
        q = m.group(0).strip()
        tail = reply_text[m.start(): m.start() + 1800]
        if len(_CHOICE_BULLET_RE.findall(tail)) < 2 and not _CHOICE_HEADER_RE.search(tail):
            direct_missing.append(q)
    title_missing: list[int] = []
    reply_words = _content_words(reply_text)
    referenced = set(extract_referenced_open_numbers(reply_text, set(open_cards.keys())))
    for n, card in sorted(open_cards.items()):
        if n in referenced:
            continue
        title_words = _content_words(str(card.get("title") or ""))
        if len(title_words) >= 3 and len(title_words & reply_words) >= max(3, int(0.6 * len(title_words))):
            if not has_requisite_contents(reply_text, n, card):
                title_missing.append(n)
    return {
        "direct_questions_missing_choices": direct_missing,
        "title_matches_missing_contents": title_missing,
    }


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


def load_open_cards(state_dir: Path | None = None) -> dict[int, dict]:
    """Load currently open decision cards keyed by their persistent fixed number."""
    st = state_dir or _state_dir()
    nums_file = st / "card-numbers.json"
    if not nums_file.exists():
        return {}
    try:
        nums_data = json.loads(nums_file.read_text(encoding="utf-8"))
        by_run = nums_data.get("by_run") if isinstance(nums_data, dict) else None
        if not isinstance(by_run, dict) or not by_run:
            return {}
    except (OSError, ValueError):
        return {}
    paragraphs: dict[str, str] = {}
    p_file = st / "card-paragraphs.json"
    if p_file.exists():
        try:
            loaded = json.loads(p_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                paragraphs = {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}
        except (OSError, ValueError):
            pass
    # Query currently open decision cards via t3 workflow questions (fast, local SQLite via t3)
    t3_bin = os.environ.get("MAIN_REPLY_GUARD_T3_BIN") or "t3"
    try:
        res = subprocess.run(
            [t3_bin, "workflow", "questions", "--kind", "decision", "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, check=False,
        )
        if res.returncode != 0:
            return {}
        qs = json.loads(res.stdout)
        if not isinstance(qs, list):
            return {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    out: dict[int, dict] = {}
    for q in qs:
        if not isinstance(q, dict):
            continue
        rid = str(q.get("runId") or "").strip()
        if not rid or rid not in by_run:
            continue
        n = by_run[rid]
        if not isinstance(n, int) or n < 1:
            continue
        data = (q.get("request") or {}).get("data") or {}
        if not isinstance(data, dict):
            data = {}
        story_text = paragraphs.get(rid) or ""
        if not story_text and isinstance(data.get("story"), dict):
            story_text = " ".join(str(data["story"].get(k) or "") for k in ("what", "happened", "his_words", "today"))
        out[n] = {
            "runId": rid,
            "title": str(q.get("title") or data.get("decision") or ""),
            "question": str(data.get("decision") or ""),
            "story": story_text,
            "background": str(data.get("background") or ""),
            "choices": data.get("choices") if isinstance(data.get("choices"), list) else [],
            "recommendation": str(data.get("recommendation") or ""),
        }
    return out


def render_card_paste(n: int) -> str:
    fv = os.environ.get("MAIN_REPLY_GUARD_FLEET_VIEW_BIN") or str(Path.home() / ".local/bin/fleet-view")
    try:
        res = subprocess.run(
            [fv, "--card", str(n)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def log_guard_event(record: dict) -> None:
    try:
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        path = Path(os.environ.get("MAIN_REPLY_GUARD_LOG") or root / "agent-harness/main-reply-guard.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        row = {"ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **record}
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def check_main_reply(reply_text: str, *, thread_id: str | None = None, state_dir: Path | None = None) -> str | None:
    """Check a Main reply against currently open decision cards.

    Returns a continuation instruction string (including the paste-ready card text) if any referenced open card
    is missing its story/choices, or None when the reply passes or is not from Main.
    """
    if not is_main_thread(thread_id=thread_id, state_dir=state_dir):
        return None
    open_cards = load_open_cards(state_dir=state_dir)
    if not open_cards:
        log_guard_event({"outcome": "skip-no-open-cards", "reply_len": len(reply_text or "")})
        return None
    missing = check_reply_against_open_cards(reply_text, open_cards)
    if not missing:
        log_guard_event({"outcome": "pass", "open_count": len(open_cards), "reply_len": len(reply_text or "")})
        return None
    blocks = []
    for n in missing:
        pasted = render_card_paste(n)
        if pasted:
            blocks.append(pasted)
        else:
            c = open_cards[n]
            blocks.append(f"**{n}. {c.get('title', 'Open question')}**\n{c.get('story') or c.get('question') or ''}")
    log_guard_event({
        "outcome": "continue",
        "missing_numbers": missing,
        "open_count": len(open_cards),
        "reply_len": len(reply_text or ""),
    })
    nums_str = ", ".join(str(n) for n in missing)
    return (
        f"Your reply mentioned open decision card(s) {nums_str} without their full story and choices. "
        "Michael requires the full contents every time an open question number is mentioned (assume he has not read earlier messages). "
        "Paste the complete card text below verbatim in your continuation:\n\n"
        + "\n\n---\n\n".join(blocks)
    )
