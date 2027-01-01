"""Plain-code (no-model) guard ensuring every Main reply that mentions an open decision/gate number includes its finished text.

Personal profile only. Stores prepared questions for fleet-view and verifies numbered replies for decision-answer.
Called from `agent-check stop` (shared by Claude Code, Antigravity, Codex, Cursor, and Pi)
ONLY when the active thread is Main. Never calls an AI model. Logs every check as one JSON line to
`<state>/agent-harness/main-reply-guard.jsonl`.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import runpy
import subprocess
import time
import uuid
from contextlib import closing
from itertools import pairwise

if __package__:
    from .card_story import CHOICE_LABELS, numbers_path
else:
    from card_story import CHOICE_LABELS, numbers_path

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
    r"(?:(?:open|real|clean|new|old|other|more|full|short|waiting|pending|active|completed|running|finished|remaining|extra|total|earlier|later|incomplete|wrongly)\s+)?"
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

# --- Temporary low-number (< 201) name matching; delete this entire block once legacy cards 1-21 are answered. ---
# New questions start at 201+ (CARD_NUMBER_MIN = 201) and use bare-number matching unchanged.
_LEGACY_MAX = 200
_NUM_LIST = r"#?\d+(?:(?:\s*,\s*(?:and|or)\s*|\s*(?:,|[-–—])\s*|\s+(?:and|or|to|through)\s+)#?\d+)*"
_LOW_LABEL_RE = re.compile(
    rf"\b(?:question|card|item|number|approval|gate|request)s?\s*[:#]?\s*({_NUM_LIST})",
    re.I,
)
_LOW_PHRASE_RE = re.compile(
    rf"\b(?:yes\s+to|no\s+to|right\s+about|story\s+behind|except|answer(?:ing|ed)?(?:\s+to)?|advice\s+on|waiting\s+on|still\s+waiting\s*:|waiting\s+for\s+you\s+(?:is|are)|need|call\s+it)\s+({_NUM_LIST})",
    re.I,
)
_LOW_HASH_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d+)\b")
_LOW_SUBJECT_RE = re.compile(
    rf"(?<![A-Za-z0-9_])({_NUM_LIST})\s+(?:is|are|was|were)\s+(?:still\s+)?(?:waiting|open|pending|pressing|ready|missing|blocked|answered|closed|things?\s+only\s+you|a\s+(?:yes|no))\b",
    re.I,
)
_LOW_IS_YES_RE = re.compile(r"\b(?:is|are)\s+#?(\d+)\s+a\s+(?:yes|no)\b", re.I)
_LOW_QUOTED_CMD_RE = re.compile(
    r"""["']([^"'\n]{1,200})["']""",
)
_LOW_CMD_PAIR_RE = re.compile(
    r"\b(\d+)\s+(?:yes|no|block|approve|reject|done|cannot|skip|rule[- ]only|round[- ]two[- ]complete|only[- ]one|no[- ]change|repairs[- ]only|final[- ]read)\b",
    re.I,
)
_LOW_HEADING_RE = re.compile(r"(?m)^(?:#{1,4}\s+(?:(?:Card|Question|Item|#)\s*)?(\d+)[.,):\s]|\s*[-*]\s+\*\*(\d+)[:.)])")
_LIST_ITEM_LINE_RE = re.compile(r"^\s*(?:\*\*)?(\d+)\.(?:\*\*)?\s+(.*)$")
_EXPLICIT_CARD_LABEL_RE = re.compile(r"^(?:\*\*)?(?:Question|Card|Request|Approval|Gate)\b", re.I)
_STOPWORDS = frozenset({
    "about", "after", "again", "against", "already", "also", "always", "another", "answer", "answers",
    "because", "been", "before", "being", "between", "both", "cannot", "check", "choice", "choices",
    "could", "decision", "decisions", "does", "each", "every", "first", "found", "from", "going",
    "happened", "have", "having", "instead", "into", "just", "keeps", "leave", "made", "make", "means",
    "might", "more", "most", "needs", "never", "nothing", "only", "opened", "other", "owner", "please",
    "question", "questions", "really", "reply", "should", "since", "some", "still", "story", "than",
    "that", "their", "them", "then", "there", "these", "they", "thing", "things", "think", "this",
    "those", "through", "today", "under", "until", "using", "waiting", "wants", "were", "what", "when",
    "where", "whether", "which", "while", "will", "with", "without", "would", "write", "your",
})
# --- End temporary low-number (1-20) block ---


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


def _subject_words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _STOPWORDS]


def _names_card(subject: str, rendered: str) -> bool:
    if _EXPLICIT_CARD_LABEL_RE.match(subject):
        return True
    title = owner_facing_card_text(rendered).partition("\n")[0]
    title_words = _subject_words(title)
    if set(pairwise(title_words)).intersection(pairwise(_subject_words(subject))):
        return True
    subject = re.sub(r"^(?:\*\*)?\w+:(?:\*\*)?\s+", "", subject)
    for clause in re.split(r"[:—–]|\s+-\s+", subject):
        words = _subject_words(clause)
        if words and words[0] in title_words:
            return True
    return False


def _expand_num_list(snippet: str, allowed: set[int]) -> set[int]:
    out: set[int] = set()
    for m in _RANGE_RE.finditer(snippet):
        lo, hi = int(m.group(1)), int(m.group(2))
        if 0 < hi - lo <= 100:
            for n in range(lo, hi + 1):
                if n in allowed:
                    out.add(n)
    for m in _INT_RE.finditer(snippet):
        n = int(m.group(1))
        if n in allowed:
            out.add(n)
    return out


def strip_non_card_numbers(text: str) -> str:
    """Remove URLs, code spans, timestamps, dates, percentages, ratios, PR/ticket refs, and unit quantities."""
    s = _URL_OR_CODE_RE.sub(" ", text)
    for pat in (_ISO_DATE_RE, _TIME_RE, _PCT_RE, _DECIMAL_RE, _CURRENCY_RE, _TICKET_RE, _PR_OR_ISSUE_RE, _RATIO_RE, _DATE_MD_RE, _UNIT_RE):
        s = pat.sub(" ", s)
    return s


def _extract_legacy_low_numbers(
    cleaned: str,
    low_open: set[int],
    rendered_cards: dict[int, str] | None = None,
) -> tuple[set[int], set[int]]:
    """Temporary for legacy numbers < 201; delete once legacy cards 1-21 are answered.

    Returns `(named_low, ambiguous_low)`:
    - `named_low`: low numbers (< 201) used as a question's name (explicit label, `#N`, decision/waiting phrase,
      heading, quoted answer command, or list step carrying the card's subject).
    - `ambiguous_low`: bare low numbers (< 201) present in `cleaned` that were NOT used as a question name
      (logged without blocking Main so counts like 'at most 3' never cause false alarms).
    """
    if not low_open:
        return set(), set()
    named: set[int] = set()
    for pat in (_LOW_LABEL_RE, _LOW_PHRASE_RE, _LOW_SUBJECT_RE):
        for m in pat.finditer(cleaned):
            named |= _expand_num_list(m.group(1), low_open)
    for m in _LOW_HASH_RE.finditer(cleaned):
        n = int(m.group(1))
        if n in low_open:
            named.add(n)
    for m in _LOW_IS_YES_RE.finditer(cleaned):
        n = int(m.group(1))
        if n in low_open:
            named.add(n)
    for m in _LOW_QUOTED_CMD_RE.finditer(cleaned):
        for pm in _LOW_CMD_PAIR_RE.finditer(m.group(1)):
            n = int(pm.group(1))
            if n in low_open:
                named.add(n)
    for m in _LOW_HEADING_RE.finditer(cleaned):
        n = int(m.group(1) or m.group(2))
        if n in low_open:
            line = cleaned[m.start():].splitlines()[0].strip()
            section = re.fullmatch(r"#{1,4}\s+\d+[.):]\s+(.+)", line)
            if section and rendered_cards and n in rendered_cards:
                if not _names_card(section[1], rendered_cards[n]):
                    continue
            named.add(n)
    if rendered_cards:
        for ln in cleaned.splitlines():
            m = _LIST_ITEM_LINE_RE.match(ln)
            if not m:
                continue
            n = int(m.group(1))
            if n not in low_open or n not in rendered_cards:
                continue
            if _names_card(m.group(2), rendered_cards[n]):
                named.add(n)
    all_low_seen = _expand_num_list(cleaned, low_open)
    return named, all_low_seen - named


def extract_referenced_open_numbers(
    reply_text: str,
    open_numbers: set[int],
    rendered_cards: dict[int, str] | None = None,
) -> list[int]:
    """Return sorted open card numbers referenced in `reply_text` (narrow name rules for 1-20; bare numbers for 201+)."""
    found, _ = extract_open_numbers_with_ambiguous(reply_text, open_numbers, rendered_cards=rendered_cards)
    return found


def extract_open_numbers_with_ambiguous(
    reply_text: str,
    open_numbers: set[int],
    rendered_cards: dict[int, str] | None = None,
) -> tuple[list[int], list[int]]:
    """Return `(referenced, ambiguous_low)` open card numbers in `reply_text`."""
    if not reply_text or not open_numbers:
        return [], []
    cleaned = strip_non_card_numbers(reply_text)
    high_open = {n for n in open_numbers if n > _LEGACY_MAX}
    low_open = {n for n in open_numbers if 1 <= n <= _LEGACY_MAX}
    found: set[int] = set()
    if high_open:
        found |= _expand_num_list(cleaned, high_open)
    named_low, ambiguous_low = _extract_legacy_low_numbers(cleaned, low_open, rendered_cards=rendered_cards)
    found |= named_low
    return sorted(found), sorted(ambiguous_low)


_NUMBERED_LINE = re.compile(
    r"^[ \t]*(?:#{1,4}[ \t]+|[-*][ \t]+)?(?:\*\*)?"
    r"(?:(?:Question|Card|Item|Request|Approval|Gate|Number)[ \t]+)?#?(\d+)"
    r"[.:)]?(?:\*\*)?(?=\s|$)",
    re.M | re.I,
)


def _misnumbered_cards(reply: str, cards: dict[int, str]) -> set[int]:
    bodies = {n: normalize_ws(owner_facing_card_text(card)) for n, card in cards.items()}
    wrong = set()
    for marker in _NUMBERED_LINE.finditer(reply):
        n = int(marker[1])
        rest = reply[marker.end():]
        heading, _, below = rest.partition("\n")
        candidates = [rest] if heading.strip() else []
        if below:
            candidates.append(below)
        for candidate in candidates:
            candidate = candidate.lstrip()
            if _NUMBERED_LINE.match(candidate):
                break
            text = normalize_ws(owner_facing_card_text(candidate))
            matches = {key for key, body in bodies.items() if body and text.startswith(body)}
            if matches:
                if n not in matches:
                    wrong.update({n} if n in cards else matches)
                break
    return wrong


def find_missing_cards(
    reply_text: str,
    rendered_cards: dict[int, str],
) -> tuple[list[int], list[int], list[int]]:
    """Return `(mentioned, missing, ambiguous_low)` for `reply_text` against `{num: rendered_card_text}`.

    A referenced card passes iff its owner-facing text (title, story, advice, date, follow-up, answers)
    appears word for word in `reply_text` ignoring whitespace/line breaks. Matched pasted card text is
    removed before checking outside references.
    """
    open_numbers = set(rendered_cards.keys())
    initial, ambiguous_low = extract_open_numbers_with_ambiguous(reply_text, open_numbers, rendered_cards=rendered_cards)
    named = {}
    for number, rendered in rendered_cards.items():
        body = owner_facing_card_text(rendered)
        title = body.partition("\n")[0]
        if title.startswith("**") and "- **Advice:**" in body and title in reply_text:
            named[number] = title
    wrong = _misnumbered_cards(reply_text, rendered_cards)
    initial = sorted(set(initial) | set(named) | wrong)
    if not initial:
        return [], [], ambiguous_low
    norm_reply = normalize_ws(reply_text)
    matched_raw: list[str] = []
    present: set[int] = set()
    for n in initial:
        raw_owner = owner_facing_card_text(rendered_cards.get(n, ""))
        expected = normalize_ws(raw_owner)
        if expected and expected in norm_reply:
            present.add(n)
            matched_raw.append(raw_owner)
    if not matched_raw:
        return initial, initial, ambiguous_low
    # Remove matched pasted card bodies directly from the multiline reply_text so any subsequent
    # headings (`## 15.`), bullets (`- **15:**`), or list items (`1. Indoor freezer...`) keep their line starts.
    remainder = reply_text
    for raw_owner in matched_raw:
        tokens = [re.escape(tok) for tok in raw_owner.split()]
        if tokens:
            remainder = re.sub(r"\s+".join(tokens), " ", remainder)
    outside_refs, amb_after = extract_open_numbers_with_ambiguous(remainder, open_numbers, rendered_cards=rendered_cards)
    remaining_titles = {n for n, title in named.items() if title in remainder}
    mentioned = sorted(present | remaining_titles | set(outside_refs) | wrong)
    missing = [n for n in mentioned if n not in present or n in wrong]
    return mentioned, missing, sorted(set(amb_after) - present)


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


def answer_identity(row):
    """Everything that can change the meaning or destination of a workflow answer."""
    return {key: row.get(key) for key in (
        "runId", "name", "kind", "card_key", "askedAt", "thread", "replyThreadId",
        "question", "readerText", "choices", "links", "intent", "missing", "folded_cards",
    )}


def answer_history():
    folder = _state_dir() / "question-history"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "prepared.sqlite")
    db.execute("""CREATE TABLE IF NOT EXISTS prepared (
        thread TEXT, number INTEGER, prepared_at TEXT, block TEXT, need TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS by_question ON prepared(thread,number,prepared_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS numbered (
        run TEXT, wait TEXT, number INTEGER, PRIMARY KEY(run,wait,number))""")
    return db


def remember_questions(thread, timestamp, entries):
    """Keep each candidate separately. Printing a batch does not prove anyone saw it."""
    with closing(answer_history()) as db, db:
        # A body expiring must not turn a numbered workflow into a direct one.
        db.executemany("INSERT OR IGNORE INTO numbered VALUES (?,?,?)", [
            (need["runId"], need["name"], need["n"]) for need, _ in entries
        ])
        db.execute("DELETE FROM prepared WHERE julianday(prepared_at)<julianday(?, '-30 days')", (timestamp,))
        db.executemany("INSERT INTO prepared VALUES (?,?,?,?,?)", [
            (thread, need["n"], timestamp, block.strip(), json.dumps(need))
            for need, block in entries
        ])


# Question boundaries are independent of the prose Main adds between entries.
_GROUP = re.compile(r"^\s*(yes to all|approve all)(?=\s*(?:$|[.,;!]|except\b))", re.I)
_OFFER = re.compile(
    rf"""\byes to all\b["”’'*\s]*?(?:covers?|for|means|applies to|takes my advice on|:)[ \t:*]*(?:only[ \t]+)?({_NUM_LIST})""", re.I)
_RESULTS = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}\s+)?(?:\*\*)?(?:\d+\.\s+)?"
    r"(?:unread results(?: and answers)?|in flight|finished since I last heard|waiting)"
    r"(?:[.:]|\*\*|\s*$|\s+[(—–-])")
_HEADER = re.compile(r"(?m)^[ \t]*(?:\*\*\d+\. (?:Question|Request|Approval|Gate)\b|## \d+\.\s*$)")
_SPOKEN = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()


def _spoken(n):
    if n < 20:
        return _SPOKEN[n] + (r"(?! hundred)" if n < 10 else "")
    if n < 100:
        return _TENS[n // 10 - 2] + (r"[ -]+" + _spoken(n % 10) if n % 10 else r"(?![ -]+(?:" + "|".join(_SPOKEN[1:10]) + r")\b)")
    if n < 1000:
        return _SPOKEN[n // 100] + r" hundred" + (r"(?: and)? " + _spoken(n % 100) if n % 100 else "")
    return r"(?!)"


def names_number(text, number):
    clean = strip_non_card_numbers(text)
    return bool(_expand_num_list(clean, {number}) or re.search(
        rf"(?i)(?:^|[,;.?!]|\b(?:number|question|item|card|to|approve|except))\s*{_spoken(number)}\b", clean))


def _matches_block(after, block, number):
    # The reply guard also pastes a plain numbered heading above the full reader text.
    if after.startswith(f"## {number}.\n"):
        block = f"## {number}.\n" + owner_facing_card_text(block)
    lines = [s.rstrip() for s in after.splitlines()]
    expected = [s.rstrip() for s in block.splitlines()]
    if lines[:len(expected)] != expected:
        return False
    # Prose between questions is free-form. A further option, even under a
    # heading or separator, means the pasted choices differ.
    tail = _HEADER.split(question_part("\n".join(lines[len(expected):])), maxsplit=1)[0]
    return not re.search(r"(?im)^\s*(?:[-+*]\s+|\d+[.)]\s+|answers:|\*\*(?!(?:to answer|deadline|due):)[^*]+:\*\*)", tail)


def complete_choices(need):
    if need["is_gate"] or not need["readerText"]:
        return True  # need_lines printed the authoritative answer list
    options = re.findall(r"(?m)^- \*\*([^*]+):\*\* (.+)$", need["readerText"])
    options = [(label, text) for label, text in options if label != "Advice"]
    for choice in need["choices"]:
        value = choice["value"]
        if value in ("other", "dismissed"):
            continue
        label = CHOICE_LABELS.get(value)
        meaning = " ".join((choice.get("description") or "").split())
        if not meaning:
            return False
        if choice.get("requireReason"):
            meaning += " Give a reason."
        hits = [pair for pair in options if pair[1] == meaning and (not label or label == pair[0])]
        if len(hits) != 1:
            return False
        options.remove(hits[0])
    return not options


def group_choice(post, need, group):
    key = need["identity"].get("card_key") or ""
    if group.lower() == "approve all":
        if not key.startswith("land-intent-"):
            return None
    else:
        # An example of correcting an answer is not another offer.
        offers = _OFFER.findall(post)
        if not offers or not all(_expand_num_list(offer, {need["n"]}) for offer in offers):
            return None
    if key.startswith("land-override:"):
        return None
    choices = [c["value"] for c in need["choices"]
               if c["value"] in ("approve", "yes") and not c.get("requireReason")]
    return choices[0] if len(choices) == 1 else None


def prepared_numbers(run, wait):
    """The fixed run number predates the prepared archive, including for gates."""
    numbers = set()
    path = numbers_path(_state_dir())
    if path.exists():
        number = json.loads(path.read_text())["by_run"].get(run)
        if number is not None:
            numbers.add(int(number))
    if (_state_dir() / "question-history" / "prepared.sqlite").exists():
        with closing(answer_history()) as db:
            numbers.update(n for n, in db.execute("SELECT number FROM numbered WHERE run=? AND wait=?", (run, wait)))
    return numbers


def prior_posts(messages, thread, owner_id, contains=""):
    return messages.execute("""
        SELECT post.created_at, json_extract(post.payload_json, '$.text')
        FROM orchestration_v2_projection_messages post
        JOIN orchestration_v2_projection_messages reply ON reply.thread_id=post.thread_id
        WHERE reply.thread_id=? AND reply.message_id=? AND reply.role='user'
          AND post.role='assistant' AND julianday(post.created_at)<julianday(reply.created_at)
          AND instr(json_extract(post.payload_json, '$.text'), ?) > 0
        ORDER BY julianday(post.created_at) DESC, post.message_id DESC
    """, (thread, owner_id, contains))


def question_part(text):
    return _RESULTS.split(text, maxsplit=1)[0]


def posted_before(messages, thread, owner_id, numbers):
    return any(int(m[1]) in numbers for _, text in prior_posts(messages, thread, owner_id)
               for m in _NUMBERED_LINE.finditer(question_part(text)))


def addressed_by_words(text, reply, number):
    """Only the immediately preceding list can supply an implicit number."""
    headers = list(_HEADER.finditer(text))
    if not headers or re.search(r"\b(?:yes to|approve) all\b", reply, re.I):
        return False
    if re.search(r"\b\d+\b", strip_non_card_numbers(reply)):
        return False
    words = set(_subject_words(reply))
    hits = []
    for i, header in enumerate(headers):
        n = int(re.search(r"\d+", header[0])[0])
        block = text[header.start():headers[i+1].start() if i+1 < len(headers) else None]
        title = block.split("\n", 1)[-1].strip().split("\n", 1)[0]
        if words.intersection(_subject_words(title)):
            hits.append(n)
    if hits:
        return hits == [number]
    return len(headers) == 1 and int(re.search(r"\d+", headers[0][0])[0]) == number and bool(re.fullmatch(
        r"\s*(?:yes(?:,?\s+let['’]s go with your advice)?|no|merge anyway|approve|reject)[.!]?\s*", reply, re.I))


def posted_question(messages, thread, owner_id, number, *, group=None, choice=None, implicit=None):
    """Only the last post of this number before the reply can authorize a send."""
    error = ValueError(f"Cannot match the full post for question {number}.")
    posts = prior_posts(messages, thread, owner_id, "" if group or implicit else str(number))
    for stamp, text in posts:
        text = question_part(text)
        if implicit and not addressed_by_words(text, implicit, number):
            raise error
        markers = [m for m in _NUMBERED_LINE.finditer(text) if int(m[1]) == number]
        if not markers:
            if implicit or (group and _HEADER.search(text)):
                raise error
            continue
        if len(markers) != 1:
            raise error
        after = text[markers[0].start():].strip()
        with closing(answer_history()) as history:
            rows = history.execute("""SELECT block,need FROM prepared
                WHERE thread=? AND number=? AND julianday(prepared_at)<=julianday(?)
                ORDER BY rowid DESC""", (thread, number, stamp))
            matched = None
            for block, raw in rows:
                if not _matches_block(after, block, number):
                    continue
                need = json.loads(raw)
                if not need.get("identity") or (matched and matched["identity"] != need["identity"]):
                    raise error
                matched = need
        if not matched:
            raise error
        if not complete_choices(matched):
            raise ValueError("The displayed choices are incomplete or changed.")
        if group:
            allowed = group_choice(text, matched, group)
            if not allowed or (choice is not None and choice != allowed):
                raise ValueError("The group reply does not cover this answer.")
        return matched
    raise error


def checked_question(owner_id, number, choice=None):
    evidence = runpy.run_path(str(Path(__file__).with_name("land-evidence.py")))
    path = Path.home() / ".t3/userdata/statev2.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as messages:
        reply = evidence["owner_message"](messages, owner_id, "now")
        if not reply:
            raise ValueError("No matching owner message in Main.")
        # Main interprets the answer. A supplied number must still be one the owner named.
        named = names_number(reply, number)
        group = _GROUP.search(reply)
        if group:
            if re.search(r"\b(?:did not|didn['’]t|do not|don['’]t|not all|correction|retract|cancel|I meant)\b", reply, re.I):
                raise ValueError("Cannot confirm a group answer.")
            excluded = re.search(rf"\bexcept\s+({_NUM_LIST})", reply, re.I)
            if excluded and names_number(excluded[1], number):
                raise ValueError("The reply excludes that question.")
        elif re.search(r"\b(?:yes to|approve) all\b", reply, re.I):
            raise ValueError("Cannot confirm a group answer.")
        return posted_question(messages, evidence["main_thread_id"](), owner_id, number,
                               group=group[1] if group and not named else None, choice=choice,
                               implicit=reply if not named and not group else None)


def load_rendered_cards(reply_text="") -> tuple[dict[int, str], str | None]:
    """Load all currently numbered open cards/gates/folded/undelivered questions in one `fleet-view --cards-json` call."""
    fv = os.environ.get("MAIN_REPLY_GUARD_FLEET_VIEW_BIN") or str(Path.home() / ".local/bin/fleet-view")
    try:
        res = subprocess.run(
            [fv, "--cards-json"],
            env=dict(os.environ, MAIN_REPLY_HEADERS=" ".join(m[1] for m in _NUMBERED_LINE.finditer(reply_text))),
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
    rendered_cards, load_err = load_rendered_cards(reply_text)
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
    mentioned, missing, ambiguous_low = find_missing_cards(reply_text, rendered_cards)
    if not missing:
        log_guard_event({
            **base_fields,
            "outcome": "pass-retry" if is_retry else "pass",
            "duration_ms": int((time.monotonic() - started) * 1000),
            "open_count": len(rendered_cards),
            "mentioned": mentioned,
            "missing": [],
            "ambiguous_low_numbers": ambiguous_low,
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
            "ambiguous_low_numbers": ambiguous_low,
            "reply_len": len(reply_text or ""),
        })
        return None
    blocks: list[str] = []
    for n in missing:
        paste = owner_facing_card_text(rendered_cards.get(n, ""))
        if paste:
            blocks.append(f"## {n}.\n{paste}")
        else:
            blocks.append(f"Card {n} could not be rendered automatically — run `fleet-view --card {n}` to get the question.")
    log_guard_event({
        **base_fields,
        "outcome": "continue",
        "duration_ms": int((time.monotonic() - started) * 1000),
        "open_count": len(rendered_cards),
        "mentioned": mentioned,
        "missing": missing,
        "ambiguous_low_numbers": ambiguous_low,
        "reply_len": len(reply_text or ""),
    })
    nums_str = ", ".join(str(n) for n in missing)
    return (
        f"agent-check [main-reply-guard / playbook: AGENT-736]: Your reply mentioned open question(s) {nums_str} "
        f"without their finished text. Per the owner's standing rule, assume he has not read earlier messages and "
        f"repeat the same fleet-view --batch command for a catch-up or --clarify for an unclear answer. "
        f"Replace the entire block in order. For other replies use the decision below, including the choices, advice and record link:\n\n"
        + "\n\n---\n\n".join(blocks)
    )
