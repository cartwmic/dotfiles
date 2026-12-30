"""Plain-code (no-model) guard ensuring every Main reply that mentions an open decision/gate number includes its full story, advice, and choices.

Personal profile only. Called from `agent-check stop` (shared by Claude Code, Antigravity, Codex, and Cursor)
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

OWNER_MOVERS = frozenset({"owner", "both", "owner-or-agent"})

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
# Numbered list steps inside a card's prose (e.g. "1. **It only stops agents...**") are not card references.
_PROSE_LIST_STEP_RE = re.compile(r"(?m)^\s*\d+\.\s+(?!Question\b|Request\b|Approval\b|Gate\b)")
_RANGE_RE = re.compile(r"\b(\d+)\s*(?:[-–—]|to|through)\s*(\d+)\b", re.I)
_INT_RE = re.compile(r"(?<![A-Za-z0-9_])#?(\d+)(?![A-Za-z0-9_]|\.\d)")

_CARD_SECTION_RE = re.compile(
    r"(?m)^(?:#{1,4}\s+(?:(?:Card|Question|Item|#)\s*)?(\d+)[.,):\s]+|\*\*(\d+)[.,)]\s+)",
    re.I,
)
_CHOICE_HEADER_RE = re.compile(r"(?im)^(?:\*\*Your choices:?\*\*|\*\*Choices:?\*\*|Answers:|Choices:)\s*$")
_CHOICE_BULLET_RE = re.compile(r"(?m)^\s*[-*]\s+(?:\*\*)?[A-Za-z0-9][A-Za-z0-9 _',/-]{0,50}(?:\*\*)?\s*:")
_ADVICE_RE = re.compile(r"(?:→|\*\*My advice:?\*\*|\*\*Advice:?\*\*|\bI advise\b|\brecommend(?:ation|ed)?\b)", re.I)

_META_CHOICES = frozenset({"dismissed", "other"})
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
    """Remove URLs, code spans, timestamps, dates, percentages, PR/ticket refs, unit quantities, and prose list indices."""
    s = _URL_OR_CODE_RE.sub(" ", text)
    s = _PROSE_LIST_STEP_RE.sub(" ", s)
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
        if 0 < hi - lo <= 100:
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


def _section_for_number(reply_text: str, n: int) -> str:
    """Return the section of `reply_text` dedicated to card `n` (from its heading to the next card/h2 heading), or ''."""
    matches = list(_CARD_SECTION_RE.finditer(reply_text))
    for i, m in enumerate(matches):
        num = int(m.group(1) or m.group(2))
        if num != n:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(reply_text)
        next_h2 = re.search(r"(?m)^##\s+", reply_text[m.end():end])
        if next_h2:
            end = m.end() + next_h2.start()
        return reply_text[m.start():end].strip()
    return ""


def _choice_mentioned(choice_val: str, choice_desc: str, bullet_lines_lower: str) -> bool:
    """Return True if a non-meta choice value (or its words/description) appears in the section's choice bullets."""
    val = choice_val.strip().lower()
    if not val:
        return True
    if val in bullet_lines_lower or val.replace("-", " ") in bullet_lines_lower:
        return True
    # Match individual words of hyphenated choice values (e.g. 'one-of-two' -> 'one' and 'two'; 'rule-only' -> 'rule')
    tokens = [t for t in re.split(r"[^a-z0-9]+", val) if len(t) >= 3 and t not in ("the", "and", "for", "only")]
    if tokens and all(t in bullet_lines_lower for t in tokens):
        return True
    desc_words = [w for w in re.findall(r"[a-z]{4,}", choice_desc.lower()) if w not in _STOPWORDS]
    if desc_words and sum(1 for w in desc_words[:6] if w in bullet_lines_lower) >= min(2, len(desc_words)):
        return True
    return False


def has_requisite_contents(reply_text: str, n: int, card: dict) -> bool:
    """Return True iff `reply_text` has a dedicated section for card `n` with its story, advice, and non-meta choices."""
    section = _section_for_number(reply_text, n)
    if len(section) < 220:
        return False
    # Must include advice/recommendation
    if not _ADVICE_RE.search(section):
        return False
    # Must include bulleted choices
    bullet_lines = [ln for ln in section.splitlines() if _CHOICE_BULLET_RE.match(ln)]
    if len(bullet_lines) < 2 and _CHOICE_HEADER_RE.search(section):
        after_hdr = _CHOICE_HEADER_RE.split(section, maxsplit=1)[1]
        bullet_lines = [ln for ln in after_hdr.splitlines() if re.match(r"^\s*[-*]\s+\S+", ln)]
    if len(bullet_lines) < 2:
        return False
    # Every non-meta choice offered by the card must appear in the choice bullets
    bullet_blob = "\n".join(bullet_lines).lower()
    raw_choices = card.get("choices") if isinstance(card.get("choices"), list) else []
    for c in raw_choices:
        if isinstance(c, dict):
            cval = str(c.get("value") or "").strip()
            cdesc = str(c.get("description") or "").strip()
        elif isinstance(c, str):
            cval, cdesc = c.strip(), ""
        else:
            continue
        if not cval or cval.lower() in _META_CHOICES:
            continue
        if not _choice_mentioned(cval, cdesc, bullet_blob):
            return False
    # Must overlap with the card's story/title/question
    card_text = " ".join(
        str(card.get(k) or "") for k in ("title", "story", "question", "background") if card.get(k)
    )
    expected_words = _content_words(card_text)
    if expected_words:
        section_words = _content_words(section)
        if len(expected_words & section_words) < min(2, len(expected_words)):
            return False
    return True


def check_reply_against_open_cards(reply_text: str, open_cards: dict[int, dict]) -> list[int]:
    """Return sorted list of referenced open card numbers in `reply_text` that are missing their full story/advice/choices."""
    referenced = extract_referenced_open_numbers(reply_text, set(open_cards.keys()))
    return [n for n in referenced if not has_requisite_contents(reply_text, n, open_cards[n])]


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


def load_open_cards(state_dir: Path | None = None) -> tuple[dict[int, dict], str | None]:
    """Load currently open decision cards AND owner gates keyed by their persistent fixed numbers.

    Returns `(open_cards, error)`. `error` is non-None on read/subprocess failure so errors are never masked as empty.
    """
    st = state_dir or _state_dir()
    nums_file = st / "card-numbers.json"
    if not nums_file.exists():
        return {}, None
    try:
        nums_data = json.loads(nums_file.read_text(encoding="utf-8"))
        by_run = nums_data.get("by_run") if isinstance(nums_data, dict) else None
        if not isinstance(by_run, dict):
            return {}, "card-numbers.json missing by_run map"
        if not by_run:
            return {}, None
    except (OSError, ValueError) as exc:
        return {}, f"card-numbers.json unreadable: {exc}"
    paragraphs: dict[str, str] = {}
    p_file = st / "card-paragraphs.json"
    if p_file.exists():
        try:
            loaded = json.loads(p_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                paragraphs = {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}
        except (OSError, ValueError) as exc:
            return {}, f"card-paragraphs.json unreadable: {exc}"
    oi_bin = os.environ.get("MAIN_REPLY_GUARD_OPEN_ITEMS_BIN") or str(Path.home() / ".local/bin/open-items")
    try:
        res = subprocess.run(
            [oi_bin, "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
        )
        if res.returncode != 0:
            return {}, f"open-items exited {res.returncode}: {(res.stderr or res.stdout).strip()[:160]}"
        rows = json.loads(res.stdout)
        if not isinstance(rows, list):
            return {}, "open-items did not return a JSON list"
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {}, f"open-items failed: {exc}"
    out: dict[int, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("kind") != "card" and row.get("mover") not in OWNER_MOVERS:
            continue
        rid = str(row.get("runId") or "").strip()
        if not rid:
            continue
        story_text = paragraphs.get(rid) or ""
        if not story_text and isinstance(row.get("story"), dict):
            story_text = " ".join(str(row["story"].get(k) or "") for k in ("what", "happened", "his_words", "today"))
        entry = {
            "runId": rid,
            "title": str(row.get("question") or ""),
            "question": str(row.get("question") or ""),
            "story": story_text,
            "background": str(row.get("background") or ""),
            "choices": row.get("choices") if isinstance(row.get("choices"), list) else [],
            "recommendation": str(row.get("recommendation") or ""),
        }
        nums_for_row: list[int] = []
        if rid in by_run and isinstance(by_run[rid], int) and by_run[rid] >= 1:
            nums_for_row.append(by_run[rid])
        for fid in (row.get("folds") or []):
            if isinstance(fid, str) and fid in by_run and isinstance(by_run[fid], int) and by_run[fid] >= 1:
                nums_for_row.append(by_run[fid])
        for n in nums_for_row:
            out[n] = entry
    return out, None


def _fallback_card_text(n: int, card: dict) -> str:
    lines = [f"**{n}. {card.get('title') or 'Open question'}**"]
    body = str(card.get("story") or card.get("background") or card.get("question") or "").strip()
    if body:
        lines.append(body)
    rec = str(card.get("recommendation") or "").strip()
    if rec:
        lines.append("")
        lines.append(f"→ {rec}")
    choices = card.get("choices") if isinstance(card.get("choices"), list) else []
    if choices:
        lines.append("")
        lines.append("Answers:")
        for c in choices:
            if isinstance(c, dict):
                val = str(c.get("value") or "").strip()
                desc = str(c.get("description") or "").strip()
                if val:
                    lines.append(f"- {val}{': ' + desc if desc else ''}")
            elif isinstance(c, str) and c.strip():
                lines.append(f"- {c.strip()}")
    return "\n".join(lines)


def render_card_paste(n: int) -> tuple[str, str | None]:
    fv = os.environ.get("MAIN_REPLY_GUARD_FLEET_VIEW_BIN") or str(Path.home() / ".local/bin/fleet-view")
    try:
        res = subprocess.run(
            [fv, "--card", str(n)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip(), None
        return "", f"fleet-view --card {n} exited {res.returncode}: {(res.stderr or res.stdout).strip()[:160]}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", f"fleet-view --card {n} failed: {exc}"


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
    is_retry: bool = False,
) -> str | None:
    """Check a Main reply against currently open decision cards and owner gates.

    Returns a continuation instruction string (including the paste-ready card text) if any referenced open card
    is missing its story/advice/choices on a first stop, or None when the reply passes, is a retry, or is not from Main.
    """
    started = time.monotonic()
    if not is_main_thread(thread_id=thread_id, state_dir=state_dir):
        return None
    open_cards, load_err = load_open_cards(state_dir=state_dir)
    dur_ms = lambda: int((time.monotonic() - started) * 1000)
    if load_err:
        log_guard_event({
            "outcome": "error-open-items",
            "session": session,
            "is_retry": is_retry,
            "error": load_err,
            "reply_len": len(reply_text or ""),
            "duration_ms": dur_ms(),
        })
        return None
    if not open_cards:
        log_guard_event({
            "outcome": "skip-no-open-cards",
            "session": session,
            "is_retry": is_retry,
            "reply_len": len(reply_text or ""),
            "duration_ms": dur_ms(),
        })
        return None
    missing = check_reply_against_open_cards(reply_text, open_cards)
    if not missing:
        log_guard_event({
            "outcome": "pass-retry" if is_retry else "pass",
            "session": session,
            "is_retry": is_retry,
            "open_count": len(open_cards),
            "reply_len": len(reply_text or ""),
            "duration_ms": dur_ms(),
        })
        return None
    if is_retry:
        log_guard_event({
            "outcome": "retry-still-missing",
            "session": session,
            "is_retry": True,
            "missing_numbers": missing,
            "open_count": len(open_cards),
            "reply_len": len(reply_text or ""),
            "duration_ms": dur_ms(),
        })
        return None
    blocks = []
    render_errors = []
    for n in missing:
        pasted, r_err = render_card_paste(n)
        if pasted:
            blocks.append(pasted)
        else:
            if r_err:
                render_errors.append(r_err)
            blocks.append(_fallback_card_text(n, open_cards[n]))
    log_guard_event({
        "outcome": "continue",
        "session": session,
        "is_retry": False,
        "missing_numbers": missing,
        "open_count": len(open_cards),
        "reply_len": len(reply_text or ""),
        "render_errors": render_errors,
        "duration_ms": dur_ms(),
    })
    nums_str = ", ".join(str(n) for n in missing)
    return (
        f"Your reply mentioned open decision card(s) {nums_str} without their full story, advice, and choices. "
        "Michael requires the full contents every time an open question number is mentioned (assume he has not read earlier messages). "
        "Paste the complete card text below verbatim in your continuation:\n\n"
        + "\n\n---\n\n".join(blocks)
    )
