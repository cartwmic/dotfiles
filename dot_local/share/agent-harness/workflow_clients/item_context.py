"""Colocate owner context (first ask, later questions, answers or open status) for fleet-view items.

Pure parsers and formatters sit at the top; read-only adapters for T3 SQLite,
unread-results stores, and cached Plane REST lookups sit below. Never mutates
T3, Plane, or unread-results.json; writes only its own local cache file
(`plane-context-cache.json`, mode 0600).
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import fcntl
import html
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import tempfile
import time
import urllib.parse

import fleet_sources as fs

DEFAULT_PLANE_BASE = "https://plane.internal.cartwmic.com"
DEFAULT_PLANE_WORKSPACE = "personal"
DEFAULT_OP_HELPER = "~/.local/user_scripts/op_read_cached.sh"
DEFAULT_OP_KEY_REF = "op://developer/Plane API token/credential"

IGNORED_KEY_PREFIXES = frozenset({
    "UTF", "SHA", "ISO", "HTTP", "HTTPS", "GPT", "TLS", "SSL", "RFC", "CVE",
    "IEEE", "POSIX", "ASCII", "YAML", "JSON", "HTML", "SQL", "CPU", "GPU",
    "RAM", "SSD", "NVME", "USB", "API", "CLI", "SDK", "URL", "URI", "UUID",
    "UID", "GID", "PID", "PR", "MR", "OS", "IP", "DNS", "SSH", "VPN", "MCP",
    "LLM", "PDF", "PNG", "JPG", "MP4", "ZIP", "TAR", "APK", "DMG", "EXE",
    "MSI", "RPM", "DEB", "ARM", "AMD", "INT", "STR", "UTC", "PST", "PDT",
    "EST", "EDT", "CST", "MST", "GMT", "JAN", "FEB", "MAR", "APR", "MAY",
    "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC", "MON", "TUE", "WED",
    "THU", "FRI", "SAT", "SUN",
})

PLANE_KEY_RE = re.compile(r"\b([A-Z]{2,12})-(\d+)\b")
T3_PTR_RE = re.compile(r"\bt3:([A-Za-z0-9._:-]+)/([A-Za-z0-9._:%-]+)")
PR_REF_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b")
LAND_INTENT_KEY_RE = re.compile(r"\bland-intent-([0-9a-f]{64})\b")
URL_RE = re.compile(r"https?://[^\s<>)\"']+")
SAID_LINE_RE = re.compile(r"^Said:\s*(.+)$", re.I)
ELSEWHERE_ANSWERED_RE = re.compile(r"^Elsewhere:\s*(.+?)\s*=>\s*answered:\s*(.+)$", re.I)
EXACT_SOURCE_RE = re.compile(r"^Exact source of quoted words:\s*(.+)$", re.I)
LEGACY_OWNER_QUOTE_RE = re.compile(
    r'^(?:Michael|Owner),\s*([^"“\n]{4,60}):\s*["“]((?:[^"”]|"[^"”]{1,40}"(?=\s+[a-z]))+)["”]',
    re.I,
)
MICHAELS_WORDS_RE = re.compile(
    r"^(?:Additional\s+)?Michael'?s\s+words\s*\(([^)]+)\):\s*[\"“]((?:[^\"”]|\"[^\"”]{1,40}\"(?=\s+[a-z]))+)[\"”](?:\s*\(on\s+([^)]+)\))?",
    re.I,
)
UUID_RE = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.I)
CARD_RUN_REF_RE = re.compile(r"\bcard\s+([0-9a-f]{8})\b", re.I)
LEADING_NUM_RE = re.compile(r"^(?:for\s+)?(\d{1,3})\b", re.I)
REPLY_START_RE = re.compile(
    r"^(?:(?:\d{1,3}\b)|(?:for\s+\d{1,3}\b)|(?:yes|no|yeah|yep|nah|ok|okay|sure|agreed|approved|"
    r"how so|why so|what about|that|this|it\b|same|both|keep|stop|ignore|skip|every day|do for me|re ?run)\b)",
    re.I,
)
RELAYED_PREFIX_RE = re.compile(r"^(?:From Michael:|Michael asked(?: me)?\b)", re.I)
CITATION_RE = re.compile(
    r"\[Assistant quote\]\(t3-citation://v1/[^/\s]+/([^/\s]+)/([^?\s)]+)\?([^)]*)\)"
)
SIGN_IN_MSG_RE = re.compile(r"message:mcp:client%3A[^:\s]+:")
NOTE_TAG_RE = re.compile(
    r"\s*\[(?:([A-Z]{2,12}-\d+)|(t3:[A-Za-z0-9._:-]+/[A-Za-z0-9._:%-]+))\]\s*$"
)
THREAD_ID_BACKTICK_RE = re.compile(r"`((?:mcp:)?[A-Za-z0-9._:-]{12,160})`")

METADATA_PREFIXES = (
    "finished when",
    "who does it:",
    "elsewhere:",
    "no place yet:",
    "needs michael's yes",
    "exact source of quoted words:",
    "answered ",
    "waits for michael:",
    "requirements ",
    "next steps",
    "core jobs to be done",
    "paused-work triage",
)

UNANSWERED_MARKERS = (
    "waiting — no answer yet",
    "waiting - no answer yet",
    "no answer yet",
    "not answered yet",
    "has not been answered",
    "still waiting",
    "unanswered",
)

BARE_VOTE_RE = re.compile(
    r"^(?:yes|no|yep|nah|ok|okay|sure|approve|approved|dismiss|dismissed|later|sent|skip|hold|"
    r"seen|ack|acknowledged|done|all|yes to all|future only|with sticks|both|keep|stop|"
    r"i don'?t care(?:\s+about this)?\.?(?:\s+stop bringing it up\.?)?)$",
    re.I,
)

QUESTION_CLAUSE_RE = re.compile(
    r"(?:^|[.!;\n]\s*)(?:(?:\d{1,3}\s+)|(?:(?:also|and|but|so)\s+))?(?:why|where|how|what|when|which|who|is it|is there|is this|is the|are we|are there|"
    r"do we|do you|does |did |can we|can you|could we|would |will it|will we|has this|have we|any update|define |explain |clarify )\b|"
    r"\b(?:i'?m curious why|curious why|wondering (?:if|why|how|what|whether)|need (?:a bit )?more context|"
    r"where'?s my answer|has this been tried)\b",
    re.I,
)

STOPWORDS = frozenset({
    "about", "after", "again", "against", "almost", "already", "also", "always",
    "another", "answer", "asked", "because", "before", "being", "between", "both",
    "could", "doing", "every", "first", "found", "going", "have", "here", "into",
    "just", "keep", "know", "last", "later", "like", "make", "maybe", "more",
    "most", "much", "need", "never", "next", "none", "only", "other", "over",
    "please", "really", "right", "same", "should", "since", "some", "something",
    "still", "such", "sure", "take", "than", "that", "their", "them", "then",
    "there", "these", "they", "thing", "things", "think", "this", "those",
    "through", "time", "today", "told", "update", "using", "very", "want",
    "well", "were", "what", "when", "where", "which", "while", "will", "with",
    "work", "working", "would", "your",
})


RE_QUOTE_STRIP = re.compile(r'\(re:\s*"[^"]*"\)\s*')


def is_owner_question(text: str) -> bool:
    """True only when the owner's own words ask a question (ignoring quoted assistant text and URL query strings)."""
    raw = flat(RE_QUOTE_STRIP.sub("", str(text or "")))
    if not raw:
        return False
    no_urls = URL_RE.sub("", raw).strip()
    if "?" in no_urls:
        return True
    return bool(QUESTION_CLAUSE_RE.search(no_urls))


def _content_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for w in re.findall(r"[a-z0-9]{4,}", str(text or "").lower()):
        if w in STOPWORDS or w.isdigit():
            continue
        stem = w[:-1] if len(w) >= 5 and w.endswith("s") and not w.endswith("ss") else w
        if stem not in STOPWORDS:
            out.add(stem)
    return out


# ---- pure parsers & formatters (no I/O) -------------------------------------


def flat(text: object) -> str:
    return " ".join(str(text or "").split())


def clip(text: str, limit: int) -> str:
    """Clip cleanly at a sentence or word boundary (never mid-word)."""
    line = flat(text)
    if len(line) <= limit:
        return line
    cut = line[: limit - 1]
    # Prefer ending on a complete sentence if one finishes in the back half of the window
    for sep in (". ", "? ", "! "):
        pos = cut.rfind(sep)
        if pos >= limit // 2:
            return cut[: pos + 1].rstrip()
    sp = cut.rfind(" ")
    if sp >= limit // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:-") + "…"


def extract_plane_keys(text: object, allowed_projects: set[str] | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for proj, num in PLANE_KEY_RE.findall(str(text or "")):
        if proj in IGNORED_KEY_PREFIXES:
            continue
        if int(num) <= 0:
            continue
        if allowed_projects and proj not in allowed_projects:
            continue
        key = f"{proj}-{int(num)}"
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def extract_t3_ptrs(text: object) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for tid, mid in T3_PTR_RE.findall(str(text or "")):
        mid = mid.rstrip(".,;:)")
        if not mid:
            continue
        pair = (tid, mid)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def norm_url(url: str) -> str:
    return str(url or "").strip().rstrip(".,;:)/").lower()


def strip_html_lines(raw_html: str) -> list[str]:
    if not raw_html:
        return []
    text = re.sub(r"</(?:p|div|li|h[1-6]|tr|blockquote)[^>]*>", "\n", raw_html, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return [flat(line) for line in text.splitlines() if flat(line)]


def clean_owner_text(text: str) -> str:
    """Turn inline T3 citations into compact `(re: "...")` notes and scrub sign-in prefixes."""
    raw = str(text or "")

    def repl_citation(m: re.Match[str]) -> str:
        qs = urllib.parse.parse_qs(m.group(3))
        quoted = flat((qs.get("text") or [""])[0])
        if quoted:
            return f'(re: "{clip(quoted, 70)}") '
        return ""

    cleaned = CITATION_RE.sub(repl_citation, raw)
    cleaned = SIGN_IN_MSG_RE.sub("[voice]:", cleaned)
    return flat(cleaned)


def fmt_date(iso_or_hint: str | None) -> str:
    if not iso_or_hint:
        return ""
    dt = fs.parse_time(iso_or_hint)
    if dt is not None:
        return dt.astimezone().strftime("%-d %b")
    m = re.search(r"(\d{1,2}\s+[A-Z][a-z]{2,8}(?:\s+\d{4})?)", str(iso_or_hint))
    if m:
        parts = m.group(1).split()
        return f"{parts[0]} {parts[1][:3]}"
    return clip(str(iso_or_hint), 20)


def is_unanswered_result(result_text: str | None, open_question: bool = False) -> bool:
    if open_question:
        return True
    low = flat(result_text).lower().rstrip(".")
    if not low:
        return True
    return any(low.startswith(marker) or low == marker for marker in UNANSWERED_MARKERS)


def _is_metadata_line(line: str) -> bool:
    low = line.lower()
    return any(low.startswith(p) for p in METADATA_PREFIXES)


def parse_plane_description(description_html: str, comments: list[dict] | None = None) -> dict:
    """Extract ordered owner ask blocks (`Said:`) and `Elsewhere: ... => answered:` notes from Plane."""
    asks: list[dict] = []
    answered: list[dict] = []
    seen_ptrs: set[tuple[str, str]] = set()
    legacy_quotes: list[dict] = []

    def process_lines(lines: list[str], from_comment: bool = False) -> None:
        pending: list[str] = []
        for line in lines:
            m_ans = ELSEWHERE_ANSWERED_RE.match(line)
            if m_ans:
                answered.append({"part": flat(m_ans.group(1)), "answer": flat(m_ans.group(2))})
                pending.clear()
                continue
            m_said = SAID_LINE_RE.match(line)
            if m_said:
                val = m_said.group(1).strip()
                ptrs = extract_t3_ptrs(val)
                new_ptrs = [p for p in ptrs if p not in seen_ptrs]
                if ptrs and not new_ptrs:
                    pending.clear()
                    continue
                for p in new_ptrs:
                    seen_ptrs.add(p)
                excerpt = clean_owner_text(" ".join(pending))
                pending.clear()
                asks.append({
                    "excerpt": excerpt,
                    "ptrs": new_ptrs,
                    "said_raw": val,
                    "off_t3": not bool(ptrs),
                    "date_hint": fmt_date(val) if not ptrs else "",
                    "from_comment": from_comment,
                })
                continue
            m_exact = EXACT_SOURCE_RE.match(line)
            if m_exact:
                # If we already parsed explicit legacy owner quotes on this item, don't duplicate them as raw full-message blocks
                if not legacy_quotes:
                    for p in extract_t3_ptrs(m_exact.group(1)):
                        if p not in seen_ptrs:
                            seen_ptrs.add(p)
                            asks.append({
                                "excerpt": "",
                                "ptrs": [p],
                                "said_raw": f"t3:{p[0]}/{p[1]}",
                                "off_t3": False,
                                "date_hint": "",
                                "from_comment": from_comment,
                            })
                pending.clear()
                continue
            m_mw = MICHAELS_WORDS_RE.match(line)
            if m_mw and not from_comment:
                meta = m_mw.group(1).strip()
                quote = clean_owner_text(m_mw.group(2))
                on_hint = flat(m_mw.group(3) or "")
                ptrs = extract_t3_ptrs(meta)
                if not ptrs:
                    m_u = UUID_RE.search(meta)
                    if m_u:
                        ptrs = [("", m_u.group(1))]
                new_ptrs = [p for p in ptrs if p not in seen_ptrs]
                for p in new_ptrs:
                    seen_ptrs.add(p)
                legacy_quotes.append({
                    "excerpt": quote,
                    "ptrs": new_ptrs,
                    "said_raw": meta,
                    "off_t3": not bool(new_ptrs),
                    "date_hint": fmt_date(meta),
                    "reply_hint": on_hint,
                    "from_comment": False,
                })
                pending.clear()
                continue
            m_legacy = LEGACY_OWNER_QUOTE_RE.match(line)
            if m_legacy and not from_comment:
                meta = m_legacy.group(1).strip()
                ptrs = extract_t3_ptrs(meta)
                if not ptrs:
                    m_u = UUID_RE.search(meta)
                    if m_u:
                        ptrs = [("", m_u.group(1))]
                new_ptrs = [p for p in ptrs if p not in seen_ptrs]
                for p in new_ptrs:
                    seen_ptrs.add(p)
                legacy_quotes.append({
                    "excerpt": clean_owner_text(m_legacy.group(2)),
                    "ptrs": new_ptrs,
                    "said_raw": meta,
                    "off_t3": not bool(new_ptrs),
                    "date_hint": fmt_date(meta),
                    "from_comment": False,
                })
                pending.clear()
                continue
            if _is_metadata_line(line):
                pending.clear()
                continue
            if not from_comment:
                pending.append(line)

    process_lines(strip_html_lines(description_html), from_comment=False)
    for c in comments or []:
        c_html = c.get("comment_html") or c.get("text") or ""
        if "said:" in str(c_html).lower():
            process_lines(strip_html_lines(str(c_html)), from_comment=True)

    if legacy_quotes:
        if not asks:
            asks = legacy_quotes
        else:
            # Prepend legacy quotes that precede later Said: blocks (e.g. AGENT-591 22 Dec ask before 26 Dec updates)
            asks = legacy_quotes + asks

    return {"asks": asks, "answered": answered}


def strip_note_tags(note: str) -> tuple[str, list[str], list[tuple[str, str]]]:
    """Strip optional trailing `[AGENT-123]` or `[t3:...]` tags from a STATE.md note."""
    keys: list[str] = []
    ptrs: list[tuple[str, str]] = []
    text = str(note or "").strip()
    while True:
        m = NOTE_TAG_RE.search(text)
        if not m:
            break
        if m.group(1):
            keys.append(m.group(1))
        elif m.group(2):
            ptrs.extend(extract_t3_ptrs(m.group(2)))
        text = text[: m.start()].rstrip()
    for k in extract_plane_keys(text):
        if k not in keys:
            keys.append(k)
    for p in extract_t3_ptrs(text):
        if p not in ptrs:
            ptrs.append(p)
    return text, keys, ptrs


def resolve_citation_section(
    assistant_text: str,
    quoted_text: str,
    start_hint: int | None,
    shot_needs_by_num: dict[int, list[str]],
    url_to_keys: dict[str, list[str]],
    use_shot_numbers: bool = False,
) -> list[str]:
    """Find which board item key(s) a quoted passage in an assistant message stood under."""
    if not assistant_text:
        return []
    idx = -1
    # Prefer matching the quoted text itself over `start_hint` (which is a rendered-DOM offset, not raw Markdown offset).
    if quoted_text:
        first_line = next((ln.strip() for ln in quoted_text.splitlines() if ln.strip()), "")
        for probe in (quoted_text[:60], first_line[:60], quoted_text[:35], first_line[:35]):
            if not probe:
                continue
            idx = assistant_text.find(probe)
            if idx >= 0:
                break
            idx = assistant_text.lower().find(probe.lower())
            if idx >= 0:
                break
    if idx < 0 and start_hint is not None and 0 <= start_hint < len(assistant_text):
        idx = start_hint
    if idx < 0:
        return []

    # Find enclosing heading/bullet around `idx`; never cross blank lines or pull URLs from a preceding paragraph.
    line_start = assistant_text.rfind("\n", 0, idx) + 1
    before_lines = assistant_text[:line_start].splitlines()
    quoted_end = min(len(assistant_text), idx + max(len(quoted_text), 80))
    quote_block = assistant_text[line_start:quoted_end]
    heading_line = ""
    heading_num: int | None = None
    for ln in reversed(before_lines):
        s = ln.strip()
        if not s:
            break
        m_head = re.match(r"^(?:#{1,4}\s+|\*\*|[-*]\s+\*\*)(\d{1,3})\.(?:\s|$)", s)
        if m_head:
            heading_line = ln
            heading_num = int(m_head.group(1))
            break
        if re.match(r"^(?:#{1,4}\s+|[-*]\s+\*\*)", s):
            heading_line = ln
            break
    # Also inspect the first line of quote_block itself for a numbered heading (e.g. "12. Hide passwords...")
    if heading_num is None:
        m_qhead = re.match(r"^(?:#{1,4}\s+|\*\*|[-*]\s+\*\*)?(\d{1,3})\.(?:\s|$)", quote_block.strip())
        if m_qhead:
            heading_num = int(m_qhead.group(1))
    block = "\n".join(x for x in (heading_line, quote_block) if x)
    # 1. Explicit Plane key in the enclosing section
    keys = extract_plane_keys(block)
    if keys:
        return keys
    # 2. Shartifacts/URL match in the enclosing section
    for u in URL_RE.findall(block):
        matched = url_to_keys.get(norm_url(u))
        if matched:
            return list(matched)
    # 3. Active check-in decision number (only when the assistant message belongs to that check-in)
    if use_shot_numbers and heading_num is not None and heading_num in shot_needs_by_num:
        return list(shot_needs_by_num[heading_num])
    return []


def extract_chat_followups(
    owner_messages: list[dict],
    assistant_by_id: dict[str, dict],
    shot_utc: str | None,
    shot_needs_by_num: dict[int, list[str]],
    url_to_keys: dict[str, list[str]],
) -> dict[str, list[dict]]:
    """Deterministically link quoted or numbered owner follow-up questions in Main chat to board keys."""
    by_key: dict[str, list[dict]] = {}
    shot_dt = fs.parse_time(shot_utc) if shot_utc else None

    for msg in owner_messages:
        text = str(msg.get("text") or "").strip()
        if not text:
            continue
        mid = str(msg.get("message_id") or "")
        created_at = str(msg.get("created_at") or "")
        msg_dt = fs.parse_time(created_at)

        # 1. Inline [Assistant quote](t3-citation://...) segments
        matches = list(CITATION_RE.finditer(text))
        for i, m in enumerate(matches):
            cited_mid = urllib.parse.unquote(m.group(2))
            qs = urllib.parse.parse_qs(m.group(3))
            quoted = (qs.get("text") or [""])[0]
            start_raw = (qs.get("start") or [None])[0]
            start_hint = int(start_raw) if start_raw and str(start_raw).isdigit() else None
            after_start = m.end()
            after_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            reply_seg = flat(text[after_start:after_end])
            if not reply_seg or BARE_VOTE_RE.fullmatch(reply_seg):
                continue
            if not is_owner_question(reply_seg):
                continue
            # Look up cited assistant message (try exact and unquoted)
            asst = assistant_by_id.get(cited_mid) or assistant_by_id.get(m.group(2))
            if not asst:
                continue
            asst_dt = fs.parse_time(asst.get("created_at"))
            use_nums = bool(shot_dt and asst_dt and asst_dt >= shot_dt - timedelta(minutes=2))
            keys = resolve_citation_section(
                str(asst.get("text") or ""),
                quoted,
                start_hint,
                shot_needs_by_num,
                url_to_keys,
                use_shot_numbers=use_nums,
            )
            for k in keys:
                by_key.setdefault(k, []).append({
                    "msg_id": mid,
                    "created_at": created_at,
                    "date": fmt_date(created_at),
                    "question": clip(reply_seg, 180),
                })

        # 2. Numbered follow-ups after the current saved check-in (e.g. "9 where is my context...?")
        if shot_dt and msg_dt and msg_dt >= shot_dt and shot_needs_by_num:
            plain_no_quotes = CITATION_RE.sub("\n", text)
            for line in plain_no_quotes.splitlines():
                ln = line.strip()
                m_num = re.match(r"^(\d{1,3})\s+(.+)$", ln)
                if not m_num:
                    continue
                num = int(m_num.group(1))
                rest = flat(m_num.group(2))
                if num not in shot_needs_by_num or not rest or BARE_VOTE_RE.fullmatch(rest):
                    continue
                if not is_owner_question(rest):
                    continue
                for k in shot_needs_by_num[num]:
                    existing_mids = {x["msg_id"] for x in by_key.get(k, [])}
                    if mid in existing_mids:
                        continue
                    by_key.setdefault(k, []).append({
                        "msg_id": mid,
                        "created_at": created_at,
                        "date": fmt_date(created_at),
                        "question": clip(rest, 180),
                    })

    return by_key


def _norm_q(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()[:80]


def is_reply_like(text: str) -> bool:
    """True when an ask is a bare answer/reaction ('yes', '10 LOL...', 'how so...', 'this/that') needing the question it replied to."""
    raw = flat(RE_QUOTE_STRIP.sub("", str(text or "")))
    if not raw:
        return False
    if LEADING_NUM_RE.match(raw):
        return True
    if len(raw) <= 65 and REPLY_START_RE.match(raw):
        return True
    if len(raw) <= 40:
        return True
    return False


def _strip_md_emphasis(text: str) -> str:
    return flat(re.sub(r"\*\*|\*", "", str(text or "")))


def _extract_quote_before_excerpt(raw_t3_text: str, excerpt: str, board_title: str = "") -> str:
    """Find the `[Assistant quote](t3-citation://...)` in `raw_t3_text` directly preceding `excerpt`."""
    if not raw_t3_text:
        return ""
    cites = list(CITATION_RE.finditer(raw_t3_text))
    if not cites:
        return ""
    probe = flat(RE_QUOTE_STRIP.sub("", excerpt)).lower()
    chosen = None
    if len(probe) >= 12:
        pos = raw_t3_text.lower().find(probe[:28])
        if pos >= 0:
            before = [c for c in cites if c.end() <= pos + 10]
            if before:
                chosen = before[-1]
    if chosen is None and board_title:
        b_kw = _content_tokens(board_title)
        best_sc = 0
        for c in cites:
            qs = urllib.parse.parse_qs(c.group(3))
            qt = _strip_md_emphasis((qs.get("text") or [""])[0])
            sc = len(b_kw & _content_tokens(qt))
            if sc > best_sc:
                best_sc = sc
                chosen = c
    if chosen is None:
        chosen = cites[0]
    qs = urllib.parse.parse_qs(chosen.group(3))
    qtxt = _strip_md_emphasis((qs.get("text") or [""])[0])
    return clip(qtxt, 180) if qtxt else ""


def _extract_numbered_item_from_text(asst_text: str, num: int) -> str:
    m = re.search(rf"(?:^|\n)(?:#{{1,4}}\s+|\*\*|[-*]\s+\*\*)?{num}\.\s+([^\n]+)", asst_text or "")
    if not m:
        return ""
    return clip(_strip_md_emphasis(m.group(1)), 180)


def resolve_reply_target(
    ask_rec: dict,
    t3_messages: dict[str, dict],
    prev_asst_by_msg: dict[str, list[str]],
    board_title: str = "",
) -> str:
    """When `ask_rec` is a reply (a number, yes/no, 'how so', 'this'/'that'), return the question or numbered item it answered."""
    text = ask_rec.get("text") or ""
    if not is_reply_like(text):
        return ""
    # 1. Explicit parenthetical `(on ...)` recorded on Plane (most reliable for legacy multi-quote replies like AGENT-639 / AGENT-581)
    hint = flat(ask_rec.get("reply_hint") or "")
    if hint:
        return clip(hint, 180)
    mid = ask_rec.get("msg_id") or ""
    row = t3_messages.get(mid) if mid else None
    raw_t3 = str((row or {}).get("text") or "")
    # 2. Numbered item N. from the preceding assistant catch-up messages in the same thread (e.g. AGENT-721 "10 LOL...")
    m_num = LEADING_NUM_RE.match(flat(RE_QUOTE_STRIP.sub("", text)))
    if m_num and mid in prev_asst_by_msg:
        num = int(m_num.group(1))
        for asst_txt in prev_asst_by_msg[mid]:
            found = _extract_numbered_item_from_text(asst_txt, num)
            if found:
                return found
    # 3. Inline [Assistant quote] right before his words in the T3 message (e.g. AGENT-714 "how so it sounds like just talk")
    q_before = _extract_quote_before_excerpt(raw_t3, text, board_title=board_title)
    if q_before:
        return q_before
    # 4. Fallback: first sentence of immediately preceding assistant message
    if mid in prev_asst_by_msg and prev_asst_by_msg[mid]:
        first_asst = _strip_md_emphasis(prev_asst_by_msg[mid][0])
        if first_asst:
            return clip(first_asst, 160)
    return ""


def _best_reply_snippet(asst_text: str, q_kw: set[str], limit: int = 240) -> tuple[int, str]:
    """Find the most relevant paragraph/section in `asst_text` for `q_kw`, returning `(overlap_score, clean_snippet)`."""
    raw = str(asst_text or "").strip()
    if not raw:
        return 0, ""
    paras = [p.strip() for p in re.split(r"\n\s*\n", raw) if p.strip()]
    best_score = -1
    best_para = paras[0] if paras else raw
    for i, p in enumerate(paras):
        low = p.lower()
        if low.startswith("sources:"):
            continue
        p_kw = _content_tokens(p)
        ov = len(q_kw & p_kw)
        if ov > best_score:
            best_score = ov
            # Include heading + following paragraph if heading is short
            if len(p) < 70 and i + 1 < len(paras) and not paras[i + 1].lower().startswith("sources:"):
                best_para = f"{p} {paras[i + 1]}"
            else:
                best_para = p
    return max(0, best_score), clip(_strip_md_emphasis(best_para), limit)


def _select_next_replies(
    next_replies: list[dict],
    question_text: str,
    board_kw: set[str],
) -> list[dict]:
    """Pick up to 2 best-matching assistant replies after an unlinked question (skipping bare 'Sources:' messages)."""
    if not next_replies:
        return []
    q_kw = _content_tokens(RE_QUOTE_STRIP.sub("", question_text)) | board_kw
    candidates = []
    for idx, r in enumerate(next_replies):
        txt = str(r.get("text") or "").strip()
        if not txt or txt.lower().startswith("sources:"):
            continue
        sc, snip = _best_reply_snippet(txt, q_kw, limit=220)
        if snip:
            candidates.append((sc, -idx, idx, str(r.get("created_at") or ""), snip))
    if not candidates:
        return []
    # Pick top 2 by topical overlap (ties go to earliest reply), then restore chronological order
    picked = sorted(candidates, key=lambda x: (x[0], x[1]), reverse=True)[:2]
    picked.sort(key=lambda x: x[2])
    out = []
    for _sc, _neg, _idx, ts, snip in picked:
        dt = fs.parse_time(ts)
        t_lbl = dt.astimezone().strftime("%-d %b %H:%M") if dt else fmt_date(ts)
        out.append({"time": t_lbl, "ts": ts, "snippet": snip})
    return out


def build_board_context(
    key: str,
    plane_entry: dict | None,
    t3_messages: dict[str, dict],
    unread_items: list[dict],
    links_map: dict[str, dict],
    chat_followups: list[dict],
    prev_asst_by_msg: dict[str, list[str]] | None = None,
    next_asst_by_msg: dict[str, list[dict]] | None = None,
) -> dict:
    """Assemble first ask, latest change, and chronological Q&A (with [OPEN] for unanswered) for one board key."""
    parsed = parse_plane_description(
        str((plane_entry or {}).get("description_html") or ""),
        (plane_entry or {}).get("comments") or [],
    )
    asks = parsed["asks"]
    plane_answered = parsed["answered"]

    # Index unread_items by asked_message_id and by board_items link
    by_asked_mid: dict[str, list[dict]] = {}
    linked_ur: list[dict] = []
    for it in unread_items:
        am = str(it.get("asked_message_id") or "")
        if am:
            by_asked_mid.setdefault(am, []).append(it)
        link_rec = links_map.get(str(it.get("id") or "")) or {}
        b_items = link_rec.get("board_items") or []
        if key in b_items or key in extract_plane_keys(
            f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}"
        ):
            linked_ur.append(it)

    linked_ur_by_mid: dict[str, list[dict]] = {}
    for it in linked_ur:
        am = str(it.get("asked_message_id") or "")
        if am:
            linked_ur_by_mid.setdefault(am, []).append(it)

    # Enrich each Plane Said: block with T3 date & fallback full text
    enriched_asks: list[dict] = []
    for block in asks:
        best_ts = ""
        best_mid = ""
        fallback_text = ""
        for _tid, mid in block["ptrs"]:
            row = t3_messages.get(mid)
            if row:
                ts = str(row.get("created_at") or "")
                if not best_ts or (ts and ts < best_ts):
                    best_ts = ts
                    best_mid = mid
                    fallback_text = clean_owner_text(str(row.get("text") or ""))
            elif not best_mid:
                best_mid = mid
        excerpt = block["excerpt"] or fallback_text
        if not excerpt:
            continue
        date_str = fmt_date(best_ts) if best_ts else block.get("date_hint") or ""
        is_relayed = bool(
            (best_mid and best_mid in t3_messages and not t3_messages[best_mid].get("is_owner", True))
            or RELAYED_PREFIX_RE.match(excerpt)
        )
        rec = {
            "date": date_str,
            "ts": best_ts,
            "msg_id": best_mid,
            "ptrs": [mid for _, mid in block["ptrs"]],
            "text": clip(excerpt, 380),
            "off_t3": block["off_t3"],
            "reply_hint": block.get("reply_hint") or "",
            "relayed": is_relayed,
        }
        rt = resolve_reply_target(rec, t3_messages, prev_asst_by_msg or {}, board_title=flat((plane_entry or {}).get("name")))
        if rt:
            rec["replied_to"] = rt
        enriched_asks.append(rec)

    first_ask = enriched_asks[0] if enriched_asks else None
    latest_change = None
    qa_entries: list[dict] = []
    seen_ur_ids: set[str] = set()
    seen_qa_keys: set[tuple[str, str]] = set()

    board_title = flat((plane_entry or {}).get("name"))
    board_kw = _content_tokens(board_title)

    def _find_answer_for_ask(ask_rec: dict, *, allow_unlinked: bool = True) -> tuple[str | None, bool]:
        ask_kw = _content_tokens(RE_QUOTE_STRIP.sub("", ask_rec["text"]))
        combined_kw = ask_kw | board_kw
        # 1. Exact unread-results match for this board item & asked_message_id
        for mid in ask_rec.get("ptrs") or []:
            cands = linked_ur_by_mid.get(mid) or []
            if not cands and allow_unlinked:
                # Plain-code fallback: require strong topical overlap (>=3 tokens, or >=2 including a board-title token)
                # so multi-topic owner messages never attach an unrelated topic's answer.
                scored = []
                for it in by_asked_mid.get(mid) or []:
                    it_kw = _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}")
                    ov = len(combined_kw & it_kw)
                    title_ov = len(board_kw & it_kw)
                    ask_ov = len(ask_kw & it_kw)
                    if ov >= 3 or (ov >= 2 and title_ov >= 1 and ask_ov >= 1):
                        scored.append((ov + title_ov, str(it.get("updated_at") or ""), it))
                if scored:
                    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    cands = [scored[0][2]]
            if cands:
                best = sorted(cands, key=lambda x: str(x.get("updated_at") or ""), reverse=True)[0]
                seen_ur_ids.add(str(best.get("id") or ""))
                lrec = links_map.get(str(best.get("id") or "")) or {}
                res = flat(best.get("result"))
                if is_unanswered_result(res, bool(lrec.get("open_question"))):
                    return None, True
                return clip(res, 420), False
        # 2. Plane Elsewhere: <part> => answered: <words>
        ask_low = ask_rec["text"].lower()
        for ans in plane_answered:
            part_low = ans["part"].lower()
            if part_low and (part_low in ask_low or any(w in ask_low for w in part_low.split() if len(w) >= 5)):
                return clip(ans["answer"], 420), False
        return None, True

    # If the first ask itself contains a question and already has a recorded answer, attach that answer right beside it.
    if first_ask and is_owner_question(first_ask["text"]):
        f_ans, _f_open = _find_answer_for_ask(first_ask, allow_unlinked=True)
        if f_ans:
            first_ask = {**first_ask, "answer": f_ans}

    # Process later Plane Said: blocks (index >= 1)
    next_map = next_asst_by_msg or {}
    later_directives: list[dict] = []
    for ask in enriched_asks[1:]:
        is_question = is_owner_question(ask["text"])
        ans_text, is_open = _find_answer_for_ask(ask, allow_unlinked=is_question)
        if is_question or ans_text is not None:
            q_key = (ask.get("msg_id") or "", _norm_q(ask["text"]))
            if q_key not in seen_qa_keys:
                seen_qa_keys.add(q_key)
                mid_q = ask.get("msg_id") or ""
                nxt_replies = _select_next_replies(next_map.get(mid_q) or [], ask["text"], board_kw) if (is_open and not ans_text) else []
                qa_entries.append({
                    "ts": ask.get("ts") or "",
                    "date": ask.get("date") or "",
                    "question": clip(ask["text"], 320),
                    "answer": ans_text,
                    "next_replies": nxt_replies,
                    "open": bool(is_open and not nxt_replies),
                    "unlinked": bool(is_open and nxt_replies),
                    "msg_id": mid_q,
                })
        else:
            later_directives.append(ask)

    if later_directives:
        latest_change = later_directives[-1]

    # Add remaining linked unread-results Q&A entries (both unread and seen!)
    for it in sorted(linked_ur, key=lambda x: (str(x.get("asked_at") or ""), str(x.get("id") or ""))):
        uid = str(it.get("id") or "")
        if uid in seen_ur_ids:
            continue
        req = flat(it.get("request"))
        # Skip raw "Saved update from ..." notices — those are agent status updates, not owner questions
        if req.lower().startswith("saved update from "):
            continue
        res = flat(it.get("result"))
        lrec = links_map.get(uid) or {}
        is_open = is_unanswered_result(res, bool(lrec.get("open_question")))
        am = str(it.get("asked_message_id") or "")
        if first_ask and am and am in (first_ask.get("ptrs") or []) and not is_owner_question(req):
            continue
        q_key = (am, _norm_q(req))
        if q_key in seen_qa_keys:
            continue
        seen_qa_keys.add(q_key)
        seen_ur_ids.add(uid)
        asked_at = str(it.get("asked_at") or "")
        q_txt = clip(req or flat(it.get("title")), 320)
        nxt_replies = _select_next_replies(next_map.get(am) or [], q_txt, board_kw) if is_open else []
        qa_entries.append({
            "ts": asked_at,
            "date": fmt_date(asked_at),
            "question": q_txt,
            "answer": None if is_open else clip(res, 420),
            "next_replies": nxt_replies,
            "open": bool(is_open and not nxt_replies),
            "unlinked": bool(is_open and nxt_replies),
            "msg_id": am,
        })

    # Add deterministic T3 quote/number follow-up questions not already represented
    seen_mids = {q.get("msg_id") for q in qa_entries if q.get("msg_id")}
    if first_ask and first_ask.get("msg_id"):
        seen_mids.add(first_ask["msg_id"])
    for fu in chat_followups:
        mid = fu.get("msg_id") or ""
        if mid and mid in seen_mids:
            continue
        q_key = (mid, _norm_q(fu.get("question") or ""))
        if q_key in seen_qa_keys:
            continue
        # Check if unread-results has a matching answer for this follow-up message
        ans_text, is_open = None, True
        fu_kw = _content_tokens(fu.get("question") or "")
        cands = linked_ur_by_mid.get(mid) or [
            it for it in (by_asked_mid.get(mid) or [])
            if len((fu_kw | board_kw) & _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}")) >= 3
        ]
        if cands:
            best = sorted(cands, key=lambda x: str(x.get("updated_at") or ""), reverse=True)[0]
            lrec = links_map.get(str(best.get("id") or "")) or {}
            res = flat(best.get("result"))
            if not is_unanswered_result(res, bool(lrec.get("open_question"))):
                ans_text, is_open = clip(res, 420), False
        seen_qa_keys.add(q_key)
        q_fu = clip(fu.get("question") or "", 320)
        nxt_replies = _select_next_replies(next_map.get(mid) or [], q_fu, board_kw) if (is_open and not ans_text) else []
        qa_entries.append({
            "ts": fu.get("created_at") or "",
            "date": fu.get("date") or "",
            "question": q_fu,
            "answer": ans_text,
            "next_replies": nxt_replies,
            "open": bool(is_open and not nxt_replies),
            "unlinked": bool(is_open and nxt_replies),
            "msg_id": mid,
        })

    qa_entries.sort(key=lambda x: (x.get("ts") or "9999", x.get("msg_id") or ""))

    return {
        "key": key,
        "title": flat((plane_entry or {}).get("name")),
        "missing_plane": plane_entry is None,
        "first_ask": first_ask,
        "latest_change": latest_change,
        "qa": qa_entries,
    }


def build_direct_ptr_context(
    ptrs: list[tuple[str, str]],
    t3_messages: dict[str, dict],
) -> dict | None:
    """Build context directly from `t3:<thread>/<msg>` pointers when there is no Plane board item."""
    asks = []
    for _tid, mid in ptrs:
        row = t3_messages.get(mid)
        if row:
            txt = clean_owner_text(str(row.get("text") or ""))
            if txt:
                is_relayed = bool(not row.get("is_owner", True) or RELAYED_PREFIX_RE.match(txt))
                asks.append({
                    "date": fmt_date(row.get("created_at")),
                    "ts": str(row.get("created_at") or ""),
                    "msg_id": mid,
                    "text": clip(txt, 380),
                    "relayed": is_relayed,
                })
    if not asks:
        return None
    asks.sort(key=lambda x: x["ts"])
    return {
        "key": "",
        "title": "",
        "missing_plane": False,
        "first_ask": asks[0],
        "latest_change": asks[-1] if len(asks) > 1 else None,
        "qa": [],
    }


def format_context_block(contexts: list[dict], plane_error: str | None = None) -> list[str]:
    """Multi-line context block for Waits for the owner (cards & gates) — open questions first, then answered Q&A."""
    if not contexts:
        return ["Owner context (for writer only — none on record; explain in one sentence why he hears of this)"]
    lines: list[str] = []
    for ctx in contexts:
        label = f"Owner context ({ctx['key']}):" if ctx.get("key") else "Owner context:"
        if ctx.get("missing_plane"):
            reason = f"Plane unreachable: {plane_error}" if plane_error else "board item not found in Plane"
            lines.append(f"{label} none on record ({reason}; writer: explain why he hears of this)")
            continue
        first = ctx.get("first_ask")
        latest = ctx.get("latest_change")
        qa = ctx.get("qa") or []
        if not first and not qa:
            lines.append(f"{label} none on record (no Said: pointer on board item; writer: explain why he hears of this)")
            continue
        lines.append(label)
        if first:
            d = f" ({first['date']})" if first.get("date") else ""
            ans_s = f" -> {first['answer']}" if first.get("answer") else ""
            if first.get("replied_to"):
                lines.append(f'- In reply to: "{first["replied_to"]}"')
            if first.get("relayed"):
                lines.append(f'- Relayed ask{d} (not his own typed words): {first["text"]}{ans_s}')
            else:
                lines.append(f'- First ask{d}: "{first["text"]}"{ans_s}')
        if latest and (not first or latest["text"] != first["text"]):
            d = f" ({latest['date']})" if latest.get("date") else ""
            if latest.get("replied_to"):
                lines.append(f'- Updated ask{d} (in reply to "{clip(latest["replied_to"], 120)}"): "{latest["text"]}"')
            else:
                lines.append(f'- Updated ask{d}: "{latest["text"]}"')
        open_qs = [q for q in qa if q.get("open") and not q.get("answer")]
        unlinked_qs = [q for q in qa if q.get("unlinked") and not q.get("answer")]
        ans_qs = [q for q in qa if q.get("answer")]
        for q in open_qs:
            d = f" {q['date']}" if q.get("date") else ""
            lines.append(f'- [OPEN — no answer yet] Asked{d}: "{q["question"]}"')
        for q in unlinked_qs:
            d = f" {q['date']}" if q.get("date") else ""
            r_bits = "; ".join(f'({r["time"]}) "{r["snippet"]}"' for r in (q.get("next_replies") or []))
            lines.append(f'- [not linked, judge from these] Asked{d}: "{q["question"]}" -> Main replied after: {r_bits}')
        for q in ans_qs:
            d = f" {q['date']}" if q.get("date") else ""
            lines.append(f'- Asked{d}: "{q["question"]}" -> {q["answer"]}')
    return lines


def format_context_inline(contexts: list[dict], plane_error: str | None = None) -> str:
    """One concise indented line for bullet items (PRs, threads, jobs, Coordinator notes, unread items) — open questions first."""
    if not contexts:
        return "  Owner context (for writer only — none on record; explain in one sentence why he hears of this)"
    parts: list[str] = []
    for ctx in contexts[:2]:
        tag = f"({ctx['key']})" if ctx.get("key") else ""
        if ctx.get("missing_plane"):
            reason = "Plane unreachable" if plane_error else "not found in Plane"
            parts.append(f"{tag} none on record ({reason}; writer: explain why he hears of this)".strip())
            continue
        first = ctx.get("first_ask")
        latest = ctx.get("latest_change")
        qa = ctx.get("qa") or []
        if not first and not qa:
            parts.append(f"{tag} none on record (no Said: pointer; writer: explain why he hears of this)".strip())
            continue
        segs: list[str] = []
        if first:
            d = f" ({first['date']})" if first.get("date") else ""
            rt = f' (in reply to "{clip(first["replied_to"], 110)}")' if first.get("replied_to") else ""
            if first.get("relayed"):
                segs.append(f'Relayed ask{d}: {clip(first["text"], 140)}')
            else:
                segs.append(f'First ask{d}{rt}: "{clip(first["text"], 140)}"')
        if latest and (not first or latest["text"] != first["text"]):
            d = f" ({latest['date']})" if latest.get("date") else ""
            segs.append(f'Updated{d}: "{clip(latest["text"], 110)}"')
        if qa:
            open_qs = [q for q in qa if q.get("open") and not q.get("answer")]
            unlinked_qs = [q for q in qa if q.get("unlinked") and not q.get("answer")]
            ans_qs = [q for q in qa if q.get("answer")]
            shown = open_qs + unlinked_qs[-2:] + ans_qs[-2:]
            qa_bits = []
            for q in shown:
                d = f"{q['date']} " if q.get("date") else ""
                if q.get("open") and not q.get("answer"):
                    qa_bits.append(f'[OPEN {d}"{clip(q["question"], 80)}"]')
                elif q.get("unlinked") and not q.get("answer"):
                    r0 = (q.get("next_replies") or [{}])[0]
                    t0 = f"({r0['time']}) " if r0.get("time") else ""
                    qa_bits.append(f'[not linked, judge from these: {d}"{clip(q["question"], 70)}" -> {t0}"{clip(r0.get("snippet", ""), 90)}"]')
                else:
                    qa_bits.append(f'[{d}"{clip(q["question"], 70)}" -> {clip(q["answer"], 90)}]')
            extra = len(qa) - len(shown)
            suffix = f" (+{extra} earlier)" if extra > 0 else ""
            segs.append("Q&A: " + "; ".join(qa_bits) + suffix)
        prefix = f"{tag} " if tag else ""
        parts.append(prefix + " | ".join(segs))
    return "  Owner context: " + " || ".join(parts)


# ---- thin I/O adapters (Plane cache + keep-alive REST, read-only SQLite) ----


def _plane_config() -> tuple[str, str]:
    base = (os.environ.get("PLANE_BASE_URL") or DEFAULT_PLANE_BASE).rstrip("/")
    workspace = (os.environ.get("PLANE_WORKSPACE_SLUG") or DEFAULT_PLANE_WORKSPACE).strip()
    return base, workspace


def _plane_enabled() -> bool:
    flag = os.environ.get("FLEET_VIEW_PLANE_CONTEXT", "").strip()
    if flag == "0":
        return False
    if flag == "1" or os.environ.get("PLANE_BASE_URL", "").strip() or os.environ.get("PLANE_API_KEY", "").strip():
        return True
    # Avoid leaking network calls to live Plane in isolated unit tests that override T3 DB or state dir.
    if os.environ.get("FLEET_VIEW_T3_DB") or os.environ.get("FLEET_VIEW_STATE"):
        return False
    return True


def _plane_api_key() -> tuple[str | None, str | None]:
    env_key = os.environ.get("PLANE_API_KEY", "").strip()
    if env_key:
        return env_key, None
    helper = os.path.expanduser(os.environ.get("PLANE_ITEM_OP_HELPER", DEFAULT_OP_HELPER))
    if not Path(helper).is_file():
        return None, None
    try:
        done = subprocess.run([helper, DEFAULT_OP_KEY_REF], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"1Password helper failed: {type(exc).__name__}"
    if done.returncode != 0 or not done.stdout.strip():
        return None, f"Plane API key unavailable (helper exit {done.returncode})"
    return done.stdout.strip(), None


def _http_conn(parsed: urllib.parse.ParseResult, timeout: float = 10.0) -> http.client.HTTPConnection:
    host = parsed.hostname or ""
    if parsed.scheme == "http":
        return http.client.HTTPConnection(host, parsed.port or 80, timeout=timeout)
    return http.client.HTTPSConnection(host, parsed.port or 443, timeout=timeout, context=ssl.create_default_context())


def _http_get_json(conn: http.client.HTTPConnection, path: str, headers: dict[str, str]) -> tuple[int, object]:
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    if resp.status != 200:
        return resp.status, None
    try:
        return resp.status, json.loads(raw)
    except ValueError:
        return resp.status, None


def load_plane_cache(cache_path: Path) -> dict:
    try:
        doc = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            doc.setdefault("projects", {})
            doc.setdefault("items", {})
            return doc
    except (OSError, ValueError):
        pass
    return {"version": 1, "projects": {}, "items": {}}


def save_plane_cache(cache_path: Path, doc: dict) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = cache_path.with_suffix(".lock")
        with lock_path.open("a", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            fd, tmp = tempfile.mkstemp(dir=cache_path.parent, prefix=".plane-cache-")
            try:
                os.chmod(tmp, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(doc, fh, sort_keys=True)
                os.replace(tmp, cache_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    except OSError:
        pass


def fetch_plane_index(cache_path: Path, project_prefixes: tuple[str, ...] = ("AGENT",)) -> dict:
    """Fetch lightweight `(key -> {id, project, name, updated_at})` index in parallel with gather().

    Returns `{"index": {key: rec}, "projects": {ident: pid}, "api_key": str|None, "error": str|None}`.
    """
    if not _plane_enabled():
        return {"index": {}, "projects": {}, "api_key": None, "error": None}
    api_key, key_err = _plane_api_key()
    if not api_key:
        return {"index": {}, "projects": {}, "api_key": None, "error": key_err}
    base, workspace = _plane_config()
    parsed = urllib.parse.urlparse(base)
    base_path = parsed.path.rstrip("/")
    cache = load_plane_cache(cache_path)
    projects: dict[str, str] = dict(cache.get("projects") or {})
    headers = {"Accept": "application/json", "X-API-Key": api_key, "Connection": "keep-alive"}
    index: dict[str, dict] = {}
    try:
        conn = _http_conn(parsed, timeout=10.0)
        try:
            missing_projs = [p for p in project_prefixes if p not in projects]
            if missing_projs or not projects:
                st, data = _http_get_json(conn, f"{base_path}/api/v1/workspaces/{urllib.parse.quote(workspace, safe='')}/projects/", headers)
                if st == 200:
                    plist = data.get("results", data) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                    for p in plist:
                        if isinstance(p, dict) and p.get("identifier") and p.get("id"):
                            projects[str(p["identifier"]).upper()] = str(p["id"])
            for ident in project_prefixes:
                pid = projects.get(ident.upper())
                if not pid:
                    continue
                cursor = None
                seen_cursors: set[str] = set()
                while True:
                    q = {"per_page": 1000, "fields": "id,sequence_id,name,updated_at,state"}
                    if cursor:
                        q["cursor"] = cursor
                    path = (
                        f"{base_path}/api/v1/workspaces/{urllib.parse.quote(workspace, safe='')}"
                        f"/projects/{urllib.parse.quote(pid, safe='')}/issues/?{urllib.parse.urlencode(q)}"
                    )
                    st, page = _http_get_json(conn, path, headers)
                    if st != 200 or not isinstance(page, (dict, list)):
                        break
                    rows = page.get("results", []) if isinstance(page, dict) else page
                    for r in rows:
                        if isinstance(r, dict) and r.get("sequence_id") is not None:
                            k = f"{ident.upper()}-{int(r['sequence_id'])}"
                            index[k] = {
                                "id": str(r.get("id") or ""),
                                "project": pid,
                                "name": str(r.get("name") or ""),
                                "updated_at": str(r.get("updated_at") or ""),
                            }
                    nxt = page.get("next_cursor") if isinstance(page, dict) and page.get("next_page_results") else None
                    if not nxt or nxt in seen_cursors:
                        break
                    seen_cursors.add(str(nxt))
                    cursor = str(nxt)
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return {"index": index, "projects": projects, "api_key": api_key, "error": f"Plane index: {clip(str(exc), 140)}"}

    if projects != cache.get("projects"):
        cache["projects"] = projects
        save_plane_cache(cache_path, cache)
    return {"index": index, "projects": projects, "api_key": api_key, "error": None}


def sync_plane_items(
    needed_keys: set[str],
    cache_path: Path,
    prefetched: dict | None = None,
) -> tuple[dict[str, dict], str | None]:
    """Ensure every key in `needed_keys` is up-to-date in `plane-context-cache.json` using keep-alive workers."""
    cache = load_plane_cache(cache_path)
    items_cache: dict[str, dict] = dict(cache.get("items") or {})
    if not _plane_enabled() or not needed_keys:
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, None

    pre = prefetched or {}
    index = pre.get("index") or {}
    err = pre.get("error")
    api_key = pre.get("api_key")
    if not api_key and not err:
        api_key, err = _plane_api_key()
    if not api_key:
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, err

    now_ts = time.time()
    to_fetch: list[str] = []
    for k in sorted(needed_keys):
        cached = items_cache.get(k)
        idx_rec = index.get(k)
        if cached is None:
            to_fetch.append(k)
        elif idx_rec is not None:
            if str(cached.get("updated_at") or "") != str(idx_rec.get("updated_at") or ""):
                to_fetch.append(k)
        else:
            # Key outside pre-indexed projects: refresh if older than 120s
            if now_ts - float(cached.get("fetched_at") or 0.0) > 120.0:
                to_fetch.append(k)

    # Update active titles list in cache for unread-results sync
    if index:
        recent_titles = sorted(
            index.items(),
            key=lambda kv: str(kv[1].get("updated_at") or ""),
            reverse=True,
        )[:80]
        cache["active_titles"] = {k: str(v.get("name") or "") for k, v in recent_titles if v.get("name")}
        if pre.get("projects"):
            cache["projects"] = dict(pre["projects"])

    fetch_errors: list[str] = []
    if to_fetch:
        base, workspace = _plane_config()
        parsed = urllib.parse.urlparse(base)
        base_path = parsed.path.rstrip("/")
        ws_q = urllib.parse.quote(workspace, safe="")
        headers = {"Accept": "application/json", "X-API-Key": api_key, "Connection": "keep-alive"}

        def worker(batch: list[str]) -> tuple[dict[str, dict], list[str]]:
            out: dict[str, dict] = {}
            errs: list[str] = []
            try:
                conn = _http_conn(parsed, timeout=10.0)
            except (OSError, http.client.HTTPException) as exc:
                return out, [f"connect: {clip(str(exc), 100)}"]
            try:
                for k in batch:
                    try:
                        st, it = _http_get_json(conn, f"{base_path}/api/v1/workspaces/{ws_q}/work-items/{urllib.parse.quote(k, safe='')}/", headers)
                        if st == 404:
                            continue
                        if st != 200 or not isinstance(it, dict):
                            errs.append(f"{k}: HTTP {st}")
                            continue
                        desc_html = str(it.get("description_html") or "")
                        upd = str(it.get("updated_at") or "")
                        comments: list[dict] = []
                        # Only fetch comments if description_html has no Said: pointers (legacy items)
                        if not parse_plane_description(desc_html)["asks"] and it.get("project") and it.get("id"):
                            prev = items_cache.get(k) or {}
                            if prev.get("comments_for_updated_at") == upd and isinstance(prev.get("comments"), list):
                                comments = prev["comments"]
                            else:
                                cst, cdata = _http_get_json(
                                    conn,
                                    f"{base_path}/api/v1/workspaces/{ws_q}/projects/{urllib.parse.quote(str(it['project']), safe='')}/issues/{urllib.parse.quote(str(it['id']), safe='')}/comments/",
                                    headers,
                                )
                                if cst == 200:
                                    crows = cdata.get("results", cdata) if isinstance(cdata, dict) else (cdata if isinstance(cdata, list) else [])
                                    comments = [
                                        {"id": str(c.get("id") or ""), "created_at": str(c.get("created_at") or ""), "comment_html": str(c.get("comment_html") or "")}
                                        for c in crows if isinstance(c, dict) and "said:" in str(c.get("comment_html") or "").lower()
                                    ]
                        out[k] = {
                            "key": k,
                            "name": str(it.get("name") or ""),
                            "updated_at": upd,
                            "description_html": desc_html,
                            "comments": comments,
                            "comments_for_updated_at": upd,
                            "fetched_at": now_ts,
                        }
                    except (OSError, http.client.HTTPException, ValueError) as exc:
                        errs.append(f"{k}: {clip(str(exc), 80)}")
                        try:
                            conn.close()
                            conn = _http_conn(parsed, timeout=10.0)
                        except OSError:
                            break
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
            return out, errs

        n_workers = min(4, len(to_fetch))
        batches = [to_fetch[i::n_workers] for i in range(n_workers)]
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            for got, errs in pool.map(worker, batches):
                items_cache.update(got)
                fetch_errors.extend(errs)

    if to_fetch or index:
        cache["items"] = items_cache
        save_plane_cache(cache_path, cache)

    combined_err = "; ".join(x for x in [err, ", ".join(fetch_errors[:3])] if x) or None
    return {k: items_cache[k] for k in needed_keys if k in items_cache}, combined_err


def load_unread_store_and_links(unread_state_path: Path) -> tuple[list[dict], dict[str, dict]]:
    items: list[dict] = []
    links: dict[str, dict] = {}
    try:
        doc = json.loads(unread_state_path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and isinstance(doc.get("items"), list):
            items = [it for it in doc["items"] if isinstance(it, dict)]
    except (OSError, ValueError):
        pass
    links_path = unread_state_path.with_suffix(".links.json")
    try:
        ldoc = json.loads(links_path.read_text(encoding="utf-8"))
        if isinstance(ldoc, dict):
            raw_items = ldoc.get("items") if isinstance(ldoc.get("items"), dict) else ldoc
            if isinstance(raw_items, dict):
                links = {str(k): v for k, v in raw_items.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return items, links


def _read_sign_in_prefix() -> str | None:
    path = Path(os.environ.get("OWNER_SIGN_IN_PATH") or Path.home() / ".config/agent-harness/owner-sign-in")
    try:
        val = path.read_text(encoding="utf-8").strip()
        return f"message:mcp:client%3A{val}:" if val else None
    except OSError:
        return None


def _batch_read_t3(
    db_path: Path,
    msg_ids: set[str],
    thread_ids_for_first_msg: set[str],
    main_thread_id: str | None,
    now: datetime,
) -> tuple[dict[str, dict], dict[str, str], list[dict], dict[str, dict]]:
    """Single read-only SQLite open fetching Said: messages, first thread briefs, and recent Main owner messages."""
    t3_msgs: dict[str, dict] = {}
    thread_first_msg: dict[str, str] = {}
    owner_msgs: list[dict] = []
    cited_asst: dict[str, dict] = {}
    if not db_path.is_file():
        return t3_msgs, thread_first_msg, owner_msgs, cited_asst
    sign_in_prefix = _read_sign_in_prefix()
    try:
        con = fs.connect_ro(db_path)
    except Exception:
        return t3_msgs, thread_first_msg, owner_msgs, cited_asst
    try:
        # 1. Batch fetch Said: message IDs
        if msg_ids:
            id_list = sorted(msg_ids)
            for i in range(0, len(id_list), 400):
                batch = id_list[i : i + 400]
                ph = ",".join("?" for _ in batch)
                for mid, tid, created_at, raw in con.execute(
                    f"SELECT message_id, thread_id, created_at, payload_json FROM orchestration_v2_projection_messages WHERE message_id IN ({ph})",
                    batch,
                ):
                    p = fs.json_object(raw)
                    is_own = p.get("createdBy") == "user" or bool(sign_in_prefix and str(mid).startswith(sign_in_prefix))
                    t3_msgs[str(mid)] = {
                        "message_id": str(mid),
                        "thread_id": str(tid or ""),
                        "created_at": str(created_at or ""),
                        "text": str(p.get("text") or ""),
                        "is_owner": is_own,
                    }
        # 2. First user message for threads without a Plane key in their title
        for tid in sorted(thread_ids_for_first_msg):
            row = con.execute(
                "SELECT json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages "
                "WHERE thread_id = ? AND role = 'user' ORDER BY julianday(created_at) ASC LIMIT 1",
                (tid,),
            ).fetchone()
            if row and row[0]:
                thread_first_msg[tid] = str(row[0])
        # 3. Recent owner messages in Main (last 7 days) + any assistant messages they cite
        if main_thread_id and main_thread_id != "cli":
            since_iso = (now - timedelta(days=7)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cited_ids: set[str] = set()
            for mid, created_at, raw in con.execute(
                "SELECT message_id, created_at, payload_json FROM orchestration_v2_projection_messages "
                "WHERE thread_id = ? AND role = 'user' AND created_at >= ? ORDER BY julianday(created_at) ASC",
                (main_thread_id, since_iso),
            ):
                p = fs.json_object(raw)
                is_owner = p.get("createdBy") == "user" or bool(sign_in_prefix and str(mid).startswith(sign_in_prefix))
                if not is_owner:
                    continue
                txt = str(p.get("text") or "")
                owner_msgs.append({"message_id": str(mid), "created_at": str(created_at or ""), "text": txt})
                for m in CITATION_RE.finditer(txt):
                    raw_id = m.group(2)
                    cited_ids.add(raw_id)
                    cited_ids.add(urllib.parse.unquote(raw_id))
            if cited_ids:
                clist = sorted(cited_ids)
                for i in range(0, len(clist), 400):
                    batch = clist[i : i + 400]
                    ph = ",".join("?" for _ in batch)
                    for mid, created_at, raw in con.execute(
                        f"SELECT message_id, created_at, payload_json FROM orchestration_v2_projection_messages WHERE message_id IN ({ph})",
                        batch,
                    ):
                        p = fs.json_object(raw)
                        cited_asst[str(mid)] = {
                            "message_id": str(mid),
                            "created_at": str(created_at or ""),
                            "text": str(p.get("text") or ""),
                        }
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return t3_msgs, thread_first_msg, owner_msgs, cited_asst


def _load_intent_file(coordinator_state_dir: Path, sha: str) -> dict | None:
    path = coordinator_state_dir / "intents" / f"{sha}.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def resolve_all_context(
    *,
    data: dict,
    view: dict,
    now: datetime,
    state_dir: Path,
    db_path: Path,
    unread_state_path: Path,
    main_thread_id: str | None,
    prev_shot: dict | None = None,
    plane_prefetched: dict | None = None,
) -> dict:
    """Resolve owner ask & Q&A context for every item across all sections of fleet-view."""
    coord_dir = fs.coordinator_dir("FLEET_VIEW_COORDINATOR_DIR")
    unread_items, links_map = load_unread_store_and_links(unread_state_path)
    cache_path = state_dir / "plane-context-cache.json"

    # Map PR (repo, number) -> Plane keys from PR bodies already fetched in gather()
    pr_keys: dict[tuple[str, int], list[str]] = {}
    for pr in (data.get("opened") or []) + (data.get("merged") or []):
        repo = str((pr.get("repository") or {}).get("nameWithOwner") or "")
        num = pr.get("number")
        if repo and isinstance(num, int):
            ks = extract_plane_keys(f"{pr.get('body') or ''} {pr.get('title') or ''}")
            if ks:
                pr_keys[(repo, num)] = ks

    # Map URL -> board keys (from unread-results items that have links & board_items)
    url_to_keys: dict[str, list[str]] = {}
    unread_by_id: dict[str, dict] = {}
    for it in unread_items:
        uid = str(it.get("id") or "")
        if uid:
            unread_by_id[uid] = it
        lrec = links_map.get(uid) or {}
        ks = list(lrec.get("board_items") or [])
        for k in extract_plane_keys(f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}"):
            if k not in ks:
                ks.append(k)
        if ks:
            for u in it.get("links") or []:
                url_to_keys.setdefault(norm_url(u), [])
                for k in ks:
                    if k not in url_to_keys[norm_url(u)]:
                        url_to_keys[norm_url(u)].append(k)

    # Also collect raw entries by runId so `need` can read its original `item`, `card_key`, `intent`, `folded_cards`
    entries_by_run: dict[str, dict] = {}
    for e in data.get("entries") or []:
        if e.get("runId"):
            entries_by_run[str(e["runId"])] = e

    # Determine threads needing first-message lookup for Plane key discovery
    db = data.get("db") or {}
    all_threads = list(db.get("threads") or []) + list(db.get("closed_leads") or [])
    held_text = str(data.get("held") or "")
    held_thread_ids = set(THREAD_ID_BACKTICK_RE.findall(held_text))
    thread_keys: dict[str, list[str]] = {}
    threads_needing_first_msg: set[str] = set()
    for t in all_threads:
        tid = str(t.get("threadId") or "")
        ks = extract_plane_keys(t.get("title") or "")
        if not ks:
            for pr in t.get("pullRequests") or []:
                pks = pr_keys.get((str(pr.get("repository") or ""), pr.get("number")))
                if pks:
                    ks.extend(k for k in pks if k not in ks)
        if ks:
            thread_keys[tid] = ks
        elif tid:
            threads_needing_first_msg.add(tid)
    for htid in held_thread_ids:
        if htid not in thread_keys:
            threads_needing_first_msg.add(htid)

    # Map card short runIds (`card 8baff2cd`) from cached Plane descriptions so legacy cards without `item` resolve to their board item
    cached_plane = load_plane_cache(cache_path)
    card_run_to_keys: dict[str, list[str]] = {}
    for pk, prec in (cached_plane.get("items") or {}).items():
        if not isinstance(prec, dict):
            continue
        desc_plain = " ".join(strip_html_lines(str(prec.get("description_html") or "")))
        for cid in CARD_RUN_REF_RE.findall(desc_plain):
            card_run_to_keys.setdefault(cid.lower(), [])
            if pk not in card_run_to_keys[cid.lower()]:
                card_run_to_keys[cid.lower()].append(pk)
        for u in URL_RE.findall(desc_plain):
            url_to_keys.setdefault(norm_url(u), [])
            if pk not in url_to_keys[norm_url(u)]:
                url_to_keys[norm_url(u)].append(pk)

    # First pass over `needs` (cards/gates) to extract board keys & direct t3 pointers
    need_keys: dict[int, list[str]] = {}
    need_ptrs: dict[int, list[tuple[str, str]]] = {}
    for need in view.get("needs") or []:
        n = int(need["n"])
        raw = entries_by_run.get(str(need.get("runId") or "")) or {}
        ks: list[str] = []
        ptrs: list[tuple[str, str]] = []
        for src in (
            raw.get("item"),
            (raw.get("intent") or {}).get("plane") if isinstance(raw.get("intent"), dict) else None,
            *[fc.get("item") for fc in (raw.get("folded_cards") or []) if isinstance(fc, dict)],
            need.get("question"),
        ):
            for k in extract_plane_keys(src):
                if k not in ks:
                    ks.append(k)
        if not ks and need.get("runId"):
            short_rid = str(need["runId"])[:8].lower()
            for k in card_run_to_keys.get(short_rid, []):
                if k not in ks:
                    ks.append(k)
        # Check land-finding / land-override PR ref in card_key or question
        if not ks:
            for repo, pnum in PR_REF_RE.findall(f"{raw.get('card_key') or ''} {need.get('question') or ''}"):
                for k in pr_keys.get((repo, int(pnum)), []):
                    if k not in ks:
                        ks.append(k)
        # Check intent.source direct t3 pointers (or intents/<sha>.json)
        intent_obj = raw.get("intent") if isinstance(raw.get("intent"), dict) else None
        if intent_obj is None:
            m_li = LAND_INTENT_KEY_RE.search(str(raw.get("card_key") or raw.get("key") or need.get("question") or ""))
            if m_li:
                intent_obj = _load_intent_file(coord_dir, m_li.group(1))
        if isinstance(intent_obj, dict):
            for k in extract_plane_keys(intent_obj.get("plane")):
                if k not in ks:
                    ks.append(k)
            for p in extract_t3_ptrs(intent_obj.get("source")):
                if p not in ptrs:
                    ptrs.append(p)
        # Check URL match against unread-results items (e.g. homelab-photos -> fc5d04a7 -> AGENT-591)
        if not ks:
            for l_str in need.get("links") or []:
                for u in URL_RE.findall(str(l_str)):
                    for k in url_to_keys.get(norm_url(u), []):
                        if k not in ks:
                            ks.append(k)
                    if not ks:
                        # Direct fallback: match unread-results item sharing that exact URL
                        nu = norm_url(u)
                        for it in unread_items:
                            if any(norm_url(iu) == nu for iu in (it.get("links") or [])):
                                am = str(it.get("asked_message_id") or "")
                                if am and main_thread_id and not am.startswith("notice:"):
                                    p = (main_thread_id, am)
                                    if p not in ptrs:
                                        ptrs.append(p)
        need_keys[n] = ks
        need_ptrs[n] = ptrs
        # Register card links into url_to_keys so quote-resolver can match them too
        if ks:
            for l_str in need.get("links") or []:
                for u in URL_RE.findall(str(l_str)):
                    url_to_keys.setdefault(norm_url(u), [])
                    for k in ks:
                        if k not in url_to_keys[norm_url(u)]:
                            url_to_keys[norm_url(u)].append(k)

    # Resolve keys for Coordinator notes
    note_cleaned: list[str] = []
    note_keys: list[list[str]] = []
    note_ptrs: list[list[tuple[str, str]]] = []
    for note in (view.get("groups") or {}).get("Notes from the Coordinator") or []:
        clean_n, ks, ps = strip_note_tags(note)
        note_cleaned.append(clean_n)
        note_keys.append(ks)
        note_ptrs.append(ps)

    # Resolve keys for other group items (by text / PR / intent hash / thread link)
    all_needed_keys: set[str] = set()
    all_direct_ptrs: set[str] = set()
    for ks in need_keys.values():
        all_needed_keys.update(ks)
    for ps in need_ptrs.values():
        all_direct_ptrs.update(mid for _, mid in ps)
    for ks in pr_keys.values():
        all_needed_keys.update(ks)
    for ks in thread_keys.values():
        all_needed_keys.update(ks)
    for ks in note_keys:
        all_needed_keys.update(ks)
    for ps in note_ptrs:
        all_direct_ptrs.update(mid for _, mid in ps)
    for it in unread_items:
        if it.get("status") == "unread" and not it.get("in_backlog"):
            lrec = links_map.get(str(it.get("id") or "")) or {}
            all_needed_keys.update(lrec.get("board_items") or [])
            all_needed_keys.update(extract_plane_keys(f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}"))
            for repo, pnum in PR_REF_RE.findall(f"{it.get('title') or ''} {it.get('result') or ''}"):
                all_needed_keys.update(pr_keys.get((repo, int(pnum)), []))
    # Also scan decisions_ended, refused, alerts, active_runs for explicit keys or land-intent hashes
    for gname, gitems in (view.get("groups") or {}).items():
        if gname == "Notes from the Coordinator":
            continue
        for val in gitems or []:
            all_needed_keys.update(extract_plane_keys(val))
            for repo, pnum in PR_REF_RE.findall(str(val)):
                all_needed_keys.update(pr_keys.get((repo, int(pnum)), []))

    # Pre-read first messages of threads lacking title keys to discover their Plane keys BEFORE Plane sync
    t3_first_only: dict[str, str] = {}
    if threads_needing_first_msg and db_path.is_file():
        _, t3_first_only, _, _ = _batch_read_t3(db_path, set(), threads_needing_first_msg, None, now)
        for tid, txt in t3_first_only.items():
            ks = extract_plane_keys(txt)[:2]
            if ks:
                thread_keys[tid] = ks
                all_needed_keys.update(ks)

    # Fetch/sync Plane items via cache + keep-alive workers
    plane_items, plane_err = sync_plane_items(all_needed_keys, cache_path, prefetched=plane_prefetched)

    # Collect all Said: message IDs across fetched Plane items
    needed_msg_ids: set[str] = set(all_direct_ptrs)
    for pe in plane_items.values():
        parsed = parse_plane_description(str(pe.get("description_html") or ""), pe.get("comments") or [])
        for blk in parsed["asks"]:
            for _tid, mid in blk["ptrs"]:
                needed_msg_ids.add(mid)

    # Single batch T3 SQLite query for all Said: messages + recent Main owner messages + cited assistant messages
    t3_messages, _, owner_msgs, cited_asst = _batch_read_t3(
        db_path, needed_msg_ids, set(), main_thread_id, now
    )

    # Map previous check-in numbers -> board keys for deterministic numbered/quoted follow-ups
    shot_needs_by_num: dict[int, list[str]] = {}
    shot_utc = None
    if isinstance(prev_shot, dict):
        shot_utc = prev_shot.get("utc")
        for sn in prev_shot.get("needs") or []:
            if not isinstance(sn, dict) or not sn.get("n"):
                continue
            s_num = int(sn["n"])
            s_raw = entries_by_run.get(str(sn.get("runId") or "")) or {}
            s_ks: list[str] = []
            for src in (
                s_raw.get("item"),
                (s_raw.get("intent") or {}).get("plane") if isinstance(s_raw.get("intent"), dict) else None,
                sn.get("question"),
            ):
                for k in extract_plane_keys(src):
                    if k not in s_ks:
                        s_ks.append(k)
            if not s_ks:
                for l_str in sn.get("links") or []:
                    for u in URL_RE.findall(str(l_str)):
                        for k in url_to_keys.get(norm_url(u), []):
                            if k not in s_ks:
                                s_ks.append(k)
            if s_ks:
                shot_needs_by_num[s_num] = s_ks

    chat_followups_by_key = extract_chat_followups(
        owner_msgs, cited_asst, shot_utc, shot_needs_by_num, url_to_keys
    )

    # Single fast batch read of assistant messages per referenced thread (last 14 days) + in-memory bisect
    # for BOTH preceding replies (reply-like asks) and following replies (unlinked questions -> "[not linked, judge from these]").
    prev_asst_by_msg: dict[str, list[str]] = {}
    next_asst_by_msg: dict[str, list[dict]] = {}
    reply_lookup_mids: list[tuple[str, str, str]] = []
    next_lookup_mids: list[tuple[str, str, str]] = []
    threads_needed_asst: set[str] = set()
    for pe in plane_items.values():
        parsed_p = parse_plane_description(str(pe.get("description_html") or ""), pe.get("comments") or [])
        for idx_b, blk in enumerate(parsed_p["asks"]):
            if not blk["ptrs"]:
                continue
            mid0 = blk["ptrs"][0][1]
            row0 = t3_messages.get(mid0)
            if not row0:
                continue
            txt0 = blk["excerpt"] or clean_owner_text(str(row0.get("text") or ""))
            tid0 = str(row0.get("thread_id") or blk["ptrs"][0][0] or "")
            ts0 = str(row0.get("created_at") or "")
            if not tid0 or not ts0:
                continue
            if is_reply_like(txt0) and mid0 not in prev_asst_by_msg:
                prev_asst_by_msg[mid0] = []
                reply_lookup_mids.append((mid0, tid0, ts0))
                threads_needed_asst.add(tid0)
            if idx_b >= 1 and is_owner_question(txt0) and mid0 not in next_asst_by_msg:
                next_asst_by_msg[mid0] = []
                next_lookup_mids.append((mid0, tid0, ts0))
                threads_needed_asst.add(tid0)
    for fu_list in chat_followups_by_key.values():
        for fu in fu_list:
            mid_q = fu.get("msg_id") or ""
            ts_q = fu.get("created_at") or ""
            if mid_q and ts_q and main_thread_id and mid_q not in next_asst_by_msg:
                next_asst_by_msg[mid_q] = []
                next_lookup_mids.append((mid_q, main_thread_id, ts_q))
                threads_needed_asst.add(main_thread_id)

    if threads_needed_asst and db_path.is_file():
        asst_by_thread: dict[str, tuple[list[str], list[dict]]] = {}
        min_ts_iso = (now - timedelta(days=14)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            con_a = fs.connect_ro(db_path)
            try:
                for tid_a in sorted(threads_needed_asst):
                    rows_a = con_a.execute(
                        "SELECT created_at, json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages "
                        "WHERE thread_id = ? AND role = 'assistant' AND created_at >= ? ORDER BY created_at ASC",
                        (tid_a, min_ts_iso),
                    ).fetchall()
                    ts_list: list[str] = []
                    rec_list: list[dict] = []
                    for r_ts, r_txt in rows_a:
                        if r_ts and r_txt:
                            ts_list.append(str(r_ts))
                            rec_list.append({"created_at": str(r_ts), "text": str(r_txt)})
                    asst_by_thread[tid_a] = (ts_list, rec_list)
            finally:
                con_a.close()
        except Exception:
            pass
        for mid0, tid0, ts0 in reply_lookup_mids:
            ts_list, rec_list = asst_by_thread.get(tid0, ([], []))
            pos = bisect_left(ts_list, ts0)
            prev_slice = rec_list[max(0, pos - 12) : pos]
            prev_asst_by_msg[mid0] = [r["text"] for r in reversed(prev_slice)]
        for mid_q, tid_q, ts_q in next_lookup_mids:
            ts_list, rec_list = asst_by_thread.get(tid_q, ([], []))
            pos = bisect_right(ts_list, ts_q)
            dt_q = fs.parse_time(ts_q)
            until_iso = (dt_q + timedelta(hours=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt_q else None
            picked = []
            for r in rec_list[pos : pos + 10]:
                if until_iso and r["created_at"] > until_iso:
                    break
                picked.append(r)
            next_asst_by_msg[mid_q] = picked

    # Build ItemContext for every needed board key
    board_contexts: dict[str, dict] = {}
    for k in sorted(all_needed_keys):
        board_contexts[k] = build_board_context(
            k,
            plane_items.get(k),
            t3_messages,
            unread_items,
            links_map,
            chat_followups_by_key.get(k) or [],
            prev_asst_by_msg=prev_asst_by_msg,
            next_asst_by_msg=next_asst_by_msg,
        )

    def contexts_for(keys: list[str], ptrs: list[tuple[str, str]] = ()) -> list[dict]:
        out = [board_contexts[k] for k in keys if k in board_contexts]
        if not out and ptrs:
            direct = build_direct_ptr_context(list(ptrs), t3_messages)
            if direct:
                out.append(direct)
        return out

    return {
        "board_contexts": board_contexts,
        "need_contexts": {n: contexts_for(need_keys.get(n, []), need_ptrs.get(n, [])) for n in need_keys},
        "pr_keys": pr_keys,
        "thread_keys": thread_keys,
        "note_cleaned": note_cleaned,
        "note_contexts": [contexts_for(note_keys[i], note_ptrs[i]) for i in range(len(note_cleaned))],
        "held_contexts": contexts_for([k for tid in sorted(held_thread_ids) for k in thread_keys.get(tid, [])]),
        "unread_by_id": unread_by_id,
        "links_map": links_map,
        "t3_messages": t3_messages,
        "plane_error": plane_err,
        "contexts_for": contexts_for,
        "context_for_text": lambda txt: _context_for_text(txt, thread_keys, pr_keys, contexts_for),
    }


THREAD_LINK_RE = re.compile(r"t3-thread://v2/[^/\s)]+/([^)\s]+)")


def _context_for_text(
    text: str,
    thread_keys: dict[str, list[str]],
    pr_keys: dict[tuple[str, int], list[str]],
    contexts_for,
) -> list[dict]:
    ks: list[str] = []
    for tid in THREAD_LINK_RE.findall(str(text or "")):
        for k in thread_keys.get(tid, []):
            if k not in ks:
                ks.append(k)
    for k in extract_plane_keys(text):
        if k not in ks:
            ks.append(k)
    for repo, pnum in PR_REF_RE.findall(str(text or "")):
        for k in pr_keys.get((repo, int(pnum)), []):
            if k not in ks:
                ks.append(k)
    ptrs = extract_t3_ptrs(text)
    return contexts_for(ks, ptrs)


def enrich_unread_lines(unread_lines: list[str], ctx_bundle: dict) -> list[str]:
    """Attach asked date / [OPEN] / board context lines beneath numbered `[m-xxxx]` entries without altering numbering."""
    if not unread_lines or not ctx_bundle:
        return unread_lines
    unread_by_id = ctx_bundle.get("unread_by_id") or {}
    links_map = ctx_bundle.get("links_map") or {}
    pr_keys = ctx_bundle.get("pr_keys") or {}
    contexts_for = ctx_bundle.get("contexts_for")
    plane_err = ctx_bundle.get("plane_error")

    item_header_re = re.compile(r"^(\d+)\.\s+\[(m-\d+)\]\s+(.*)$")
    out: list[str] = []
    i = 0
    while i < len(unread_lines):
        line = unread_lines[i]
        m = item_header_re.match(line)
        if not m:
            out.append(line)
            i += 1
            continue
        uid = m.group(2)
        it = unread_by_id.get(uid)
        out.append(line)
        i += 1
        # Copy any indented result continuation lines belonging to this item
        while i < len(unread_lines) and unread_lines[i].startswith("   "):
            out.append(unread_lines[i])
            i += 1
        if not it:
            continue
        lrec = links_map.get(uid) or {}
        ks = list(lrec.get("board_items") or [])
        for k in extract_plane_keys(f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}"):
            if k not in ks:
                ks.append(k)
        for repo, pnum in PR_REF_RE.findall(f"{it.get('title') or ''} {it.get('result') or ''}"):
            for k in pr_keys.get((repo, int(pnum)), []):
                if k not in ks:
                    ks.append(k)
        asked_date = fmt_date(it.get("asked_at"))
        is_open = is_unanswered_result(str(it.get("result") or ""), bool(lrec.get("open_question")))
        if ks and contexts_for:
            ctxs = contexts_for(ks)
            if ctxs:
                inline = format_context_inline(ctxs, plane_err).strip()
                if is_open:
                    inline += " | Status: [OPEN — no answer yet]"
                out.append("   " + inline)
                continue
        # No board item: show ask date (or writer-only note for raw saved updates) + [OPEN] if unanswered
        req = flat(it.get("request"))
        if req.lower().startswith("saved update from "):
            out.append("   Owner context (for writer only — none on record; explain in one sentence why he hears of this)")
        else:
            d_part = f"Asked {asked_date}" if asked_date else "Ask date not on record"
            if is_open:
                out.append(f"   Owner context: [OPEN — no answer yet] | {d_part}")
            else:
                out.append(f"   Owner context: {d_part}")
    return out
