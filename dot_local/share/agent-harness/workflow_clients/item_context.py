"""Colocate owner context (first ask, later changes, questions, answers or open status) for fleet-view items.

Pure parsers and formatters sit at the top; read-only adapters for T3 SQLite,
unread-results stores, and cached Plane REST lookups sit below. Never mutates
T3, Plane, or unread-results.json; writes only its own local cache file
(`plane-context-cache.json`, mode 0600) and resolved follow-up links inside
`unread-results.links.json` (mode 0600).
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
PR_REF_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s*(#\d+(?:\s*,?\s*#\d+)*)\b")
PR_NUM_RE = re.compile(r"#(\d+)")
LAND_INTENT_KEY_RE = re.compile(r"\bland-intent-([0-9a-f]{64})\b")
URL_RE = re.compile(r"https?://[^\s<>)\"']+")
SAID_LINE_RE = re.compile(r"^Said:\s*(.+)$", re.I)
ELSEWHERE_ANSWERED_RE = re.compile(r"^Elsewhere:\s*(.+?)\s*=>\s*answered:\s*(.+)$", re.I)
EXACT_SOURCE_RE = re.compile(r"^Exact source of quoted words:\s*(.+)$", re.I)
LEGACY_OWNER_QUOTE_RE = re.compile(
    r'^(?:Michael|Owner),\s*([^"“\n]{4,320}?):\s*["“]((?:[^"”]|"[^"”]{1,40}"(?=\s+[a-z]))+)["”]',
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
THREAD_LINK_RE = re.compile(r"t3-thread://v2/[^/\s)]+/([^)\s]+)")
FOLDED_SUBJECT_RE = re.compile(r"^-\s+([^,]+),\s+(\d+)\s+unread,\s+oldest\s+")

METADATA_PREFIXES = (
    "finished when",
    "start from",
    "limits",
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
    r"(?:^|[.!;\n]\s*)(?:(?:\d{1,3}[.:)]?\s+)|(?:(?:also|and|but|so)\s+))?(?:why|where|how|what|when|which|who|is it|is there|is this|is the|are we|are there|"
    r"do we|do you|does |did |can we|can you|could we|would |will it|will we|has this|have we|any update|clarify )\b|"
    r"\b(?:i'?m curious why|curious why|wondering (?:if|why|how|what|whether)|need (?:a bit )?more context|"
    r"where'?s my answer|has this been tried|tell me if|let me know if)\b",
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


# ---- pure parsers & formatters (no I/O) -------------------------------------


def flat(text: object) -> str:
    return " ".join(str(text or "").split())


def clip(text: str, limit: int) -> str:
    """Clip cleanly at a sentence or word boundary (never mid-word), always marking truncation with `…`."""
    line = flat(text)
    if len(line) <= limit:
        return line
    cut = line[: max(1, limit - 2)]
    for sep in (". ", "? ", "! "):
        pos = cut.rfind(sep)
        if pos >= limit // 2:
            return cut[: pos + 1].rstrip() + " …"
    sp = cut.rfind(" ")
    if sp >= limit // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:-") + "…"


def clip_keep_question(text: str, limit: int) -> str:
    """Clip to `limit`, but never cut off a question sentence that appears later in a long message."""
    line = flat(text)
    if len(line) <= limit:
        return line
    front = clip(line, limit)
    # Split into sentence-like segments (also breaking before `[on:` multi-quote blocks)
    segs = [s.strip() for s in re.split(r"(?=\[on:)|(?<=[.!?])\s+", line) if s.strip()]
    q_segs = [s for s in segs if "?" in URL_RE.sub("", s) or is_owner_question(s)]
    if not q_segs:
        return front
    missing_qs = [s for s in q_segs if s.lower() not in front.lower()]
    if not missing_qs:
        return front
    tail = " ".join(missing_qs)
    if len(tail) >= limit - 20:
        return "… " + tail
    head_budget = max(40, limit - len(tail) - 4)
    head = clip(line, head_budget).rstrip("… ").rstrip(" ,;:-")
    return f"{head} … {tail}"


def _norm_full(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _norm_q(text: str) -> str:
    return _norm_full(text)[:120]


def is_owner_question(text: str) -> bool:
    """True when the owner's own words ask a question (ignoring quoted assistant text and URL query strings)."""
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


def extract_pr_refs(text: object) -> list[tuple[str, int]]:
    """Extract `(repo, number)` pairs from `owner/repo#1`, `owner/repo #1`, and `owner/repo #1, #2`."""
    out: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for repo, nums_str in PR_REF_RE.findall(str(text or "")):
        for n_str in PR_NUM_RE.findall(nums_str):
            pair = (repo, int(n_str))
            if pair not in seen:
                seen.add(pair)
                out.append(pair)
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
    """Turn inline T3 citations into compact `(re: "...")` notes (preserving `comment=`) and scrub sign-in prefixes."""
    raw = str(text or "")

    def repl_citation(m: re.Match[str]) -> str:
        qs = urllib.parse.parse_qs(m.group(3))
        quoted = flat((qs.get("text") or [""])[0])
        comment = flat((qs.get("comment") or [""])[0])
        parts = []
        if quoted:
            parts.append(f'(re: "{clip(quoted, 70)}")')
        if comment:
            parts.append(comment)
        return (" ".join(parts) + " ") if parts else ""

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
    """Extract ordered owner ask blocks (`Said:` and `Michael, <date>...: "..."`) and `Elsewhere: ... => answered:` notes."""
    asks: list[dict] = []
    answered: list[dict] = []
    seen_blocks: set[tuple[tuple[tuple[str, str], ...], str]] = set()
    has_legacy_quotes = False

    def process_lines(lines: list[str], from_comment: bool = False) -> None:
        nonlocal has_legacy_quotes
        pending: list[str] = []
        in_agent_section = False
        for line in lines:
            m_ans = ELSEWHERE_ANSWERED_RE.match(line)
            if m_ans:
                answered.append({"part": flat(m_ans.group(1)), "answer": flat(m_ans.group(2))})
                pending.clear()
                in_agent_section = True
                continue
            m_said = SAID_LINE_RE.match(line)
            if m_said:
                val = m_said.group(1).strip()
                ptrs = extract_t3_ptrs(val)
                cand_lines = [clean_owner_text(x) for x in pending if clean_owner_text(x)]
                # If we crossed an agent section heading (`Finished when`, `Start from`, `Limits`), keep raw lines
                # separately so build_board_context can filter out agent prose against the real T3 message (or take last line)
                if in_agent_section and len(cand_lines) > 1 and not any(x.startswith("[on:") for x in cand_lines):
                    excerpt = cand_lines[-1]
                else:
                    excerpt = flat(" ".join(cand_lines))
                was_after_agent = in_agent_section
                pending.clear()
                in_agent_section = False
                sig = (tuple(ptrs), _norm_q(excerpt))
                if sig in seen_blocks:
                    continue
                seen_blocks.add(sig)
                asks.append({
                    "excerpt": excerpt,
                    "pending_lines": cand_lines,
                    "after_agent_section": bool(cand_lines and was_after_agent),
                    "ptrs": ptrs,
                    "off_t3": not bool(ptrs),
                    "date_hint": fmt_date(val) if not ptrs else "",
                })
                continue
            m_exact = EXACT_SOURCE_RE.match(line)
            if m_exact:
                if not has_legacy_quotes:
                    for p in extract_t3_ptrs(m_exact.group(1)):
                        sig = ((p,), "")
                        if sig not in seen_blocks and not any(p in blk["ptrs"] for blk in asks):
                            seen_blocks.add(sig)
                            asks.append({
                                "excerpt": "",
                                "pending_lines": [],
                                "after_agent_section": False,
                                "ptrs": [p],
                                "off_t3": False,
                                "date_hint": "",
                            })
                pending.clear()
                in_agent_section = True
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
                sig = (tuple(ptrs), _norm_q(quote))
                if sig not in seen_blocks:
                    seen_blocks.add(sig)
                    has_legacy_quotes = True
                    asks.append({
                        "excerpt": quote,
                        "pending_lines": [quote],
                        "after_agent_section": False,
                        "ptrs": ptrs,
                        "off_t3": not bool(ptrs),
                        "date_hint": fmt_date(meta),
                        "reply_hint": on_hint,
                    })
                pending.clear()
                in_agent_section = False
                continue
            m_legacy = LEGACY_OWNER_QUOTE_RE.match(line)
            if m_legacy and not from_comment:
                meta = m_legacy.group(1).strip()
                quote = clean_owner_text(m_legacy.group(2))
                ptrs = extract_t3_ptrs(meta)
                if not ptrs:
                    m_u = UUID_RE.search(meta)
                    if m_u:
                        ptrs = [("", m_u.group(1))]
                sig = (tuple(ptrs), _norm_q(quote))
                if sig not in seen_blocks:
                    seen_blocks.add(sig)
                    has_legacy_quotes = True
                    asks.append({
                        "excerpt": quote,
                        "pending_lines": [quote],
                        "after_agent_section": False,
                        "ptrs": ptrs,
                        "off_t3": not bool(ptrs),
                        "date_hint": fmt_date(meta),
                    })
                pending.clear()
                in_agent_section = False
                continue
            if _is_metadata_line(line):
                pending.clear()
                in_agent_section = True
                continue
            if not from_comment:
                pending.append(line)

    process_lines(strip_html_lines(description_html), from_comment=False)
    for c in comments or []:
        c_html = c.get("comment_html") or c.get("text") or ""
        if "said:" in str(c_html).lower():
            process_lines(strip_html_lines(str(c_html)), from_comment=True)

    return {"asks": asks, "answered": answered}


def strip_note_tags(note: str, allowed_projects: set[str] | None = None) -> tuple[str, list[str], list[tuple[str, str]]]:
    """Strip optional trailing `[AGENT-123]` or `[t3:...]` tags from a STATE.md note."""
    keys: list[str] = []
    ptrs: list[tuple[str, str]] = []
    text = str(note or "").strip()
    while True:
        m = NOTE_TAG_RE.search(text)
        if not m:
            break
        if m.group(1):
            for k in extract_plane_keys(m.group(1), allowed_projects=allowed_projects):
                if k not in keys:
                    keys.append(k)
        elif m.group(2):
            ptrs.extend(extract_t3_ptrs(m.group(2)))
        text = text[: m.start()].rstrip()
    for k in extract_plane_keys(text, allowed_projects=allowed_projects):
        if k not in keys:
            keys.append(k)
    for p in extract_t3_ptrs(text):
        if p not in ptrs:
            ptrs.append(p)
    return text, keys, ptrs


def _locate_quote_in_assistant(assistant_text: str, quoted_text: str, start_hint: int | None) -> int:
    """Locate `quoted_text` in `assistant_text`, preferring text match over rendered-DOM `start_hint`."""
    if not assistant_text:
        return -1
    if quoted_text:
        first_line = next((ln.strip() for ln in quoted_text.splitlines() if ln.strip()), "")
        for probe in (quoted_text[:60], first_line[:60], quoted_text[:35], first_line[:35]):
            if not probe:
                continue
            idx = assistant_text.find(probe)
            if idx >= 0:
                return idx
            idx = assistant_text.lower().find(probe.lower())
            if idx >= 0:
                return idx
    if start_hint is not None and 0 <= start_hint < len(assistant_text):
        return start_hint
    return -1


def find_citation_heading(assistant_text: str, quoted_text: str, start_hint: int | None) -> tuple[str, int | None, str]:
    """Return `(heading_line, heading_num, bounded_quote_block)` for a quoted passage in `assistant_text`.

    Shared by both `item_context.py` and `unread_results.py`. Never crosses a blank line or the next heading.
    """
    idx = _locate_quote_in_assistant(assistant_text, quoted_text, start_hint)
    if idx < 0:
        return "", None, ""
    line_start = assistant_text.rfind("\n", 0, idx) + 1
    before_lines = assistant_text[:line_start].splitlines()
    # Bound quote_block to the quoted text span extended only to the end of its last line (never crossing the next heading)
    raw_end = min(len(assistant_text), idx + max(len(quoted_text), 1))
    nl_after = assistant_text.find("\n", raw_end)
    quoted_end = nl_after if nl_after >= 0 else len(assistant_text)
    quote_block = assistant_text[line_start:quoted_end]
    # Stop quote_block before any blank line or new section heading that starts after the first line
    q_lines = quote_block.splitlines()
    bounded_q_lines: list[str] = []
    for i_ln, ql in enumerate(q_lines):
        if i_ln > 0 and (not ql.strip() or re.match(r"^(?:#{1,4}\s+|\*\*\d{1,3}\.)", ql.strip())):
            break
        bounded_q_lines.append(ql)
    quote_block = "\n".join(bounded_q_lines)

    heading_line = ""
    heading_num: int | None = None
    seen_blank = False
    for ln in reversed(before_lines):
        s = ln.strip()
        if not s:
            seen_blank = True
            continue
        m_head = re.match(r"^(?:#{1,4}\s+|\*\*|[-*]\s+\*\*)(\d{1,3})\.(?:\s|$)", s)
        if m_head:
            heading_line = ln
            heading_num = int(m_head.group(1))
            break
        if re.match(r"^#{1,4}\s+", s):
            heading_line = ln
            break
        if not seen_blank and re.match(r"^[-*]\s+\*\*", s):
            heading_line = ln
            break
    if heading_num is None:
        m_qhead = re.match(r"^(?:#{1,4}\s+|\*\*|[-*]\s+\*\*)?(\d{1,3})\.(?:\s|$)", quote_block.strip())
        if m_qhead:
            heading_num = int(m_qhead.group(1))
            if not heading_line:
                heading_line = quote_block.splitlines()[0] if quote_block else ""
    return heading_line, heading_num, quote_block


def resolve_citation_section(
    assistant_text: str,
    quoted_text: str,
    start_hint: int | None,
    shot_needs_by_num: dict[int, list[str]],
    url_to_keys: dict[str, list[str]],
    use_shot_numbers: bool = False,
    allowed_projects: set[str] | None = None,
) -> list[str]:
    """Find which board item key(s) a quoted passage in an assistant message stood under."""
    heading_line, heading_num, quote_block = find_citation_heading(assistant_text, quoted_text, start_hint)
    if not heading_line and not quote_block:
        return []
    block = "\n".join(x for x in (heading_line, quote_block) if x)
    keys = extract_plane_keys(block, allowed_projects=allowed_projects)
    if keys:
        return keys
    for u in URL_RE.findall(block):
        matched = url_to_keys.get(norm_url(u))
        if matched:
            return list(matched)
    if use_shot_numbers and heading_num is not None and heading_num in shot_needs_by_num:
        return list(shot_needs_by_num[heading_num])
    return []


def extract_chat_followups(
    owner_messages: list[dict],
    assistant_by_id: dict[str, dict],
    shot_utc: str | None,
    shot_needs_by_num: dict[int, list[str]],
    url_to_keys: dict[str, list[str]],
    allowed_projects: set[str] | None = None,
) -> dict[str, list[dict]]:
    """Deterministically link quoted (including `comment=`) or numbered owner follow-up questions in Main chat to board keys."""
    by_key: dict[str, list[dict]] = {}
    shot_dt = fs.parse_time(shot_utc) if shot_utc else None

    for msg in owner_messages:
        text = str(msg.get("text") or "").strip()
        if not text:
            continue
        mid = str(msg.get("message_id") or "")
        created_at = str(msg.get("created_at") or "")
        msg_dt = fs.parse_time(created_at)

        # 1. Inline [Assistant quote](t3-citation://...) segments (including `comment=` param!)
        matches = list(CITATION_RE.finditer(text))
        for i, m in enumerate(matches):
            cited_mid = urllib.parse.unquote(m.group(2))
            qs = urllib.parse.parse_qs(m.group(3))
            quoted = (qs.get("text") or [""])[0]
            comment = flat((qs.get("comment") or [""])[0])
            start_raw = (qs.get("start") or [None])[0]
            start_hint = int(start_raw) if start_raw and str(start_raw).isdigit() else None
            after_start = m.end()
            after_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            raw_after = text[after_start:after_end]
            # Stop quoted reply before a separately numbered reply line (e.g. "\n9 where is my context?")
            m_next_num = re.search(r"\n\s*\d{1,3}[.:)]?\s+\S", raw_after)
            if m_next_num:
                raw_after = raw_after[: m_next_num.start()]
            after_seg = flat(raw_after)
            reply_seg = flat(" ".join(x for x in (comment, after_seg) if x))
            if not reply_seg or BARE_VOTE_RE.fullmatch(reply_seg):
                continue
            if not is_owner_question(reply_seg):
                continue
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
                allowed_projects=allowed_projects,
            )
            for k in keys:
                by_key.setdefault(k, []).append({
                    "msg_id": mid,
                    "created_at": created_at,
                    "date": fmt_date(created_at),
                    "question": clip_keep_question(reply_seg, 2000),
                })

        # 2. Numbered follow-ups after the current saved check-in (e.g. "9 where...", "9. why...", "9: why...")
        if shot_dt and msg_dt and msg_dt >= shot_dt and shot_needs_by_num:
            plain_no_quotes = CITATION_RE.sub("\n", text)
            for line in plain_no_quotes.splitlines():
                ln = line.strip()
                m_num = re.match(r"^(\d{1,3})[.:)]?\s+(.+)$", ln)
                if not m_num:
                    continue
                num = int(m_num.group(1))
                rest = flat(m_num.group(2))
                if num not in shot_needs_by_num or not rest or BARE_VOTE_RE.fullmatch(rest):
                    continue
                if not is_owner_question(rest):
                    continue
                q_norm = _norm_q(rest)
                for k in shot_needs_by_num[num]:
                    existing_sigs = {(x["msg_id"], _norm_q(x.get("question") or "")) for x in by_key.get(k, [])}
                    if (mid, q_norm) in existing_sigs:
                        continue
                    by_key.setdefault(k, []).append({
                        "msg_id": mid,
                        "created_at": created_at,
                        "date": fmt_date(created_at),
                        "question": clip_keep_question(rest, 2000),
                    })

    return by_key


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
    text = ask_rec.get("full_text") or ask_rec.get("text") or ""
    if not is_reply_like(text):
        return ""
    hint = flat(ask_rec.get("reply_hint") or "")
    if hint:
        return clip(hint, 180)
    mid = ask_rec.get("msg_id") or ""
    row = t3_messages.get(mid) if mid else None
    raw_t3 = str((row or {}).get("text") or "")
    m_num = LEADING_NUM_RE.match(flat(RE_QUOTE_STRIP.sub("", text)))
    if m_num and mid in prev_asst_by_msg:
        num = int(m_num.group(1))
        for asst_txt in prev_asst_by_msg[mid]:
            found = _extract_numbered_item_from_text(asst_txt, num)
            if found:
                return found
    q_before = _extract_quote_before_excerpt(raw_t3, text, board_title=board_title)
    if q_before:
        return q_before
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
            if len(p) < 70 and i + 1 < len(paras) and not paras[i + 1].lower().startswith("sources:"):
                best_para = f"{p} {paras[i + 1]}"
            else:
                best_para = p
    return max(0, best_score), clip(_strip_md_emphasis(best_para), limit)


def _select_next_replies(
    next_replies: list[dict],
    question_text: str,
    board_kw: set[str],
    *,
    after_ts: str | None = None,
) -> list[dict]:
    """Pick up to 2 topically-overlapping assistant replies after an unlinked question (never zero-overlap unrelated replies)."""
    if not next_replies:
        return []
    q_only_kw = _content_tokens(RE_QUOTE_STRIP.sub("", question_text))
    q_kw = q_only_kw | board_kw
    min_ov = 1 if len(q_kw) <= 3 else 2
    candidates = []
    for idx, r in enumerate(next_replies):
        ts = str(r.get("created_at") or "")
        if after_ts and ts and ts <= after_ts:
            continue
        txt = str(r.get("text") or "").strip()
        if not txt or txt.lower().startswith("sources:"):
            continue
        sc, snip = _best_reply_snippet(txt, q_kw, limit=240)
        if snip and sc >= min_ov:
            candidates.append((sc, -idx, idx, ts, snip))
    if not candidates:
        return []
    picked = sorted(candidates, key=lambda x: (x[0], x[1]), reverse=True)[:2]
    picked.sort(key=lambda x: x[2])
    out = []
    for _sc, _neg, _idx, ts, snip in picked:
        dt = fs.parse_time(ts)
        t_lbl = dt.astimezone().strftime("%-d %b %H:%M") if dt else fmt_date(ts)
        out.append({"time": t_lbl, "ts": ts, "snippet": snip})
    return out


def _unlinked_item_matches_ask(
    it: dict,
    key: str,
    ask_kw: set[str],
    board_kw: set[str],
    links_map: dict[str, dict],
) -> int:
    """Strict topical-match score between an unlinked unread-results item and a board ask (0 = reject).

    Matches ONLY against `title` + `request` (never arbitrary `result` prose), rejects items tagged to
    another board key, and requires board-subject alignment when `board_kw` is present.
    """
    uid = str(it.get("id") or "")
    lrec = links_map.get(uid) or {}
    tagged = list(lrec.get("board_items") or [])
    for k in extract_plane_keys(f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}"):
        if k not in tagged:
            tagged.append(k)
    if tagged and key not in tagged:
        return 0
    req_kw = _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''}")
    if not req_kw or not ask_kw:
        return 0
    ask_ov = len(ask_kw & req_kw)
    board_ov = len(board_kw & req_kw)
    comb_ov = len((ask_kw | board_kw) & req_kw)
    if (board_ov >= 1 and ask_ov >= 2) or ask_ov >= 3 or (ask_ov >= 2 and ask_ov * 2 >= len(ask_kw)):
        return ask_ov * 2 + board_ov * 5 + comb_ov
    return 0


def _date_hint_sort_iso(date_hint: str) -> str:
    """Convert a short date hint like `25 Dec` to a sortable pseudo-ISO key for chronological ask ordering."""
    m = re.match(r"^(\d{1,2})\s+([A-Z][a-z]{2})$", str(date_hint or "").strip())
    if not m:
        return ""
    months = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6, "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
    mon = months.get(m.group(2))
    if not mon:
        return ""
    return f"2026-{mon:02d}-{int(m.group(1)):02d}T12:00:00Z"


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
    """Assemble first ask, all ask changes, and chronological Q&A (with [OPEN] / [not linked]) for one board key."""
    parsed = parse_plane_description(
        str((plane_entry or {}).get("description_html") or ""),
        (plane_entry or {}).get("comments") or [],
    )
    asks = parsed["asks"]
    plane_answered = parsed["answered"]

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

    board_title = flat((plane_entry or {}).get("name"))
    board_kw = _content_tokens(board_title)

    # Enrich each Plane Said: block with ALL pointer dates & unclipped full_text (filtering out agent prose)
    enriched_asks: list[dict] = []
    for block in asks:
        best_ts = ""
        best_mid = ""
        fallback_text = ""
        raw_t3_texts: list[str] = []
        ptr_dates_ordered: list[tuple[str, str]] = []
        for _tid, mid in block["ptrs"]:
            row = t3_messages.get(mid)
            if row:
                ts = str(row.get("created_at") or "")
                d_lbl = fmt_date(ts)
                if d_lbl:
                    ptr_dates_ordered.append((ts, d_lbl))
                rtxt = clean_owner_text(str(row.get("text") or ""))
                if rtxt:
                    raw_t3_texts.append(rtxt)
                if not best_ts or (ts and ts < best_ts):
                    best_ts = ts
                    best_mid = mid
                    fallback_text = rtxt
            elif not best_mid:
                best_mid = mid
        # When `Said:` followed an agent section (`Finished when` / `Limits`), keep only pending lines that actually match
        # the owner's T3 message (never agent prose!)
        raw_excerpt = block["excerpt"]
        if block.get("after_agent_section") and raw_t3_texts and block.get("pending_lines"):
            joined_t3_norm = _norm_full(" ".join(raw_t3_texts))
            matched_lines = []
            for pl in block["pending_lines"]:
                probe = re.sub(r"^\[on:[^\]]*\]\s*", "", pl).strip() or pl
                pn = _norm_full(probe)
                if pn and (pn[:40] in joined_t3_norm or pl.startswith("[on:")):
                    matched_lines.append(pl)
            if matched_lines:
                raw_excerpt = flat(" ".join(matched_lines))
            elif fallback_text:
                raw_excerpt = fallback_text
        full_excerpt = flat(raw_excerpt or fallback_text)
        if not full_excerpt:
            continue
        ptr_dates_ordered.sort(key=lambda x: x[0])
        distinct_dates = list(dict.fromkeys(d for _, d in ptr_dates_ordered))
        date_str = ", ".join(distinct_dates) if distinct_dates else (block.get("date_hint") or "")
        is_relayed = bool(
            (best_mid and best_mid in t3_messages and not t3_messages[best_mid].get("is_owner", True))
            or RELAYED_PREFIX_RE.match(full_excerpt)
        )
        rec = {
            "date": date_str,
            "ts": best_ts,
            "sort_ts": best_ts or _date_hint_sort_iso(date_str),
            "msg_id": best_mid,
            "ptrs": [mid for _, mid in block["ptrs"]],
            "full_text": full_excerpt,
            "text": clip_keep_question(full_excerpt, 900),
            "off_t3": block["off_t3"],
            "reply_hint": block.get("reply_hint") or "",
            "relayed": is_relayed,
        }
        rt = resolve_reply_target(rec, t3_messages, prev_asst_by_msg or {}, board_title=board_title)
        if rt:
            rec["replied_to"] = rt
        enriched_asks.append(rec)

    # Sort asks chronologically by actual message timestamp (or parsed date hint), keeping document order for undated ties
    if len(enriched_asks) > 1 and any(a.get("sort_ts") for a in enriched_asks):
        last_ts = ""
        keyed_asks = []
        for orig_i, a in enumerate(enriched_asks):
            eff_ts = a.get("sort_ts") or last_ts or "9999-12-31T23:59:59Z"
            if a.get("sort_ts"):
                last_ts = a["sort_ts"]
            keyed_asks.append((eff_ts, orig_i, a))
        keyed_asks.sort(key=lambda x: (x[0], x[1]))
        enriched_asks = [x[2] for x in keyed_asks]

    first_ask = enriched_asks[0] if enriched_asks else None
    qa_entries: list[dict] = []
    seen_ur_ids: set[str] = set()
    seen_qa_keys: set[tuple[str, str]] = set()
    next_map = next_asst_by_msg or {}

    def _find_answer_for_ask(ask_rec: dict, *, allow_unlinked: bool = True) -> tuple[str | None, bool, str | None]:
        """Return `(answer_text, is_open, explicit_open_ts)`.

        When multiple unread-results items share a message ID, pick the one with the strongest topical overlap
        against this specific ask's wording (not just newest timestamp).
        """
        ask_full = ask_rec.get("full_text") or ask_rec["text"]
        ask_kw = _content_tokens(RE_QUOTE_STRIP.sub("", ask_full))
        for mid in ask_rec.get("ptrs") or []:
            linked_cands = [it for it in (linked_ur_by_mid.get(mid) or []) if str(it.get("id") or "") not in seen_ur_ids]
            scored: list[tuple[int, str, dict]] = []
            for it in linked_cands:
                req_kw = _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''}")
                ov = len(ask_kw & req_kw) * 2 + len(board_kw & req_kw)
                scored.append((ov, str(it.get("updated_at") or ""), it))
            if not scored and allow_unlinked:
                for it in by_asked_mid.get(mid) or []:
                    if str(it.get("id") or "") in seen_ur_ids:
                        continue
                    sc = _unlinked_item_matches_ask(it, key, ask_kw, board_kw, links_map)
                    if sc > 0:
                        scored.append((sc, str(it.get("updated_at") or ""), it))
            if scored:
                scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                best = scored[0][2]
                seen_ur_ids.add(str(best.get("id") or ""))
                lrec = links_map.get(str(best.get("id") or "")) or {}
                res = flat(best.get("result"))
                if is_unanswered_result(res, bool(lrec.get("open_question"))):
                    return None, True, str(best.get("updated_at") or "")
                return clip(res, 420), False, None
        # 2. Plane Elsewhere: <part> => answered: <words> — require full normalized match (never 1-word/short false match!)
        ask_norm = _norm_full(ask_full)
        for ans in plane_answered:
            part_norm = _norm_full(ans["part"])
            if not part_norm:
                continue
            if part_norm == ask_norm or (len(part_norm) >= 15 and len(part_norm.split()) >= 3 and part_norm in ask_norm):
                return clip(ans["answer"], 420), False, None
        return None, True, None

    # If the first ask itself contains a question, attach its answer, unlinked Main replies, or open marker
    if first_ask and is_owner_question(first_ask["full_text"]):
        f_ans, f_open, f_open_ts = _find_answer_for_ask(first_ask, allow_unlinked=True)
        if f_ans:
            first_ask = {**first_ask, "answer": f_ans}
        elif f_open:
            f_mid = first_ask.get("msg_id") or ""
            f_nxt = _select_next_replies(
                next_map.get(f_mid) or [], first_ask["full_text"], board_kw, after_ts=f_open_ts
            )
            if f_nxt:
                first_ask = {**first_ask, "unlinked": True, "next_replies": f_nxt}
            else:
                first_ask = {**first_ask, "open": True}

    # Process later Plane Said: blocks (index >= 1) — evaluate is_owner_question on UNCLIPPED full_text!
    ask_updates: list[dict] = []
    for ask in enriched_asks[1:]:
        is_question = is_owner_question(ask["full_text"])
        ans_text, is_open, open_ts = _find_answer_for_ask(ask, allow_unlinked=is_question)
        if is_question or ans_text is not None:
            q_key = (ask.get("msg_id") or "", _norm_q(ask["full_text"]))
            if q_key not in seen_qa_keys:
                seen_qa_keys.add(q_key)
                mid_q = ask.get("msg_id") or ""
                nxt_replies = (
                    _select_next_replies(next_map.get(mid_q) or [], ask["full_text"], board_kw, after_ts=open_ts)
                    if (is_open and not ans_text) else []
                )
                qa_entries.append({
                    "ts": ask.get("ts") or "",
                    "date": ask.get("date") or "",
                    "question": clip_keep_question(ask["full_text"], 900),
                    "full_question": ask["full_text"],
                    "answer": ans_text,
                    "next_replies": nxt_replies,
                    "open": bool(is_open and not nxt_replies),
                    "unlinked": bool(is_open and nxt_replies),
                    "msg_id": mid_q,
                })
        else:
            ask_updates.append(ask)

    # Add deterministic T3 quote/number follow-up questions FIRST so owner's exact wording takes priority over a model summary
    first_sig = (first_ask.get("msg_id") or "", _norm_q(first_ask.get("full_text") or "")) if first_ask else None
    for fu in chat_followups:
        mid = fu.get("msg_id") or ""
        fu_q = fu.get("question") or ""
        q_key = (mid, _norm_q(fu_q))
        if q_key in seen_qa_keys or (first_sig and q_key == first_sig):
            continue
        fu_norm = _norm_full(fu_q)
        if mid and fu_norm and any(
            q.get("msg_id") == mid and (fu_norm in _norm_full(q.get("full_question") or q.get("question") or "") or _norm_full(q.get("full_question") or q.get("question") or "") in fu_norm)
            for q in qa_entries
        ):
            continue
        ans_text, is_open, open_ts = None, True, None
        fu_kw = _content_tokens(fu_q)
        linked_fu = [it for it in (linked_ur_by_mid.get(mid) or []) if str(it.get("id") or "") not in seen_ur_ids]
        scored_fu = [
            (len(fu_kw & _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''}")) * 2 + len(board_kw & _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''}")), str(it.get("updated_at") or ""), it)
            for it in linked_fu
        ]
        if not scored_fu:
            for it in by_asked_mid.get(mid) or []:
                if str(it.get("id") or "") in seen_ur_ids:
                    continue
                sc = _unlinked_item_matches_ask(it, key, fu_kw, board_kw, links_map)
                if sc > 0:
                    scored_fu.append((sc, str(it.get("updated_at") or ""), it))
        if scored_fu:
            scored_fu.sort(key=lambda x: (x[0], x[1]), reverse=True)
            best = scored_fu[0][2]
            seen_ur_ids.add(str(best.get("id") or ""))
            lrec = links_map.get(str(best.get("id") or "")) or {}
            res = flat(best.get("result"))
            if is_unanswered_result(res, bool(lrec.get("open_question"))):
                open_ts = str(best.get("updated_at") or "")
            else:
                ans_text, is_open = clip(res, 420), False
        seen_qa_keys.add(q_key)
        q_fu = clip_keep_question(fu_q, 900)
        nxt_replies = (
            _select_next_replies(next_map.get(mid) or [], fu_q, board_kw, after_ts=open_ts)
            if (is_open and not ans_text) else []
        )
        qa_entries.append({
            "ts": fu.get("created_at") or "",
            "date": fu.get("date") or "",
            "question": q_fu,
            "full_question": fu_q,
            "answer": ans_text,
            "next_replies": nxt_replies,
            "open": bool(is_open and not nxt_replies),
            "unlinked": bool(is_open and nxt_replies),
            "msg_id": mid,
        })

    # Add remaining linked unread-results Q&A entries (both unread and seen!)
    for it in sorted(linked_ur, key=lambda x: (str(x.get("asked_at") or ""), str(x.get("id") or ""))):
        uid = str(it.get("id") or "")
        if uid in seen_ur_ids:
            continue
        req = flat(it.get("request"))
        if req.lower().startswith("saved update from "):
            continue
        res = flat(it.get("result"))
        lrec = links_map.get(uid) or {}
        is_open = is_unanswered_result(res, bool(lrec.get("open_question")))
        am = str(it.get("asked_message_id") or "")
        if first_ask and am and am in (first_ask.get("ptrs") or []):
            if (not is_open and first_ask.get("answer") == clip(res, 420)) or _norm_q(req) == _norm_q(first_ask["full_text"]):
                continue
        q_key = (am, _norm_q(req))
        if q_key in seen_qa_keys:
            continue
        seen_qa_keys.add(q_key)
        seen_ur_ids.add(uid)
        asked_at = str(it.get("asked_at") or "")
        q_txt = clip_keep_question(req or flat(it.get("title")), 460)
        open_ts = str(it.get("updated_at") or "") if is_open else None
        nxt_replies = _select_next_replies(next_map.get(am) or [], q_txt, board_kw, after_ts=open_ts) if is_open else []
        qa_entries.append({
            "ts": asked_at,
            "date": fmt_date(asked_at),
            "question": q_txt,
            "full_question": req or flat(it.get("title")),
            "answer": None if is_open else clip(res, 420),
            "next_replies": nxt_replies,
            "open": bool(is_open and not nxt_replies),
            "unlinked": bool(is_open and nxt_replies),
            "msg_id": am,
        })

    qa_entries.sort(key=lambda x: (x.get("ts") or "9999", x.get("msg_id") or ""))

    return {
        "key": key,
        "title": board_title,
        "missing_plane": plane_entry is None,
        "first_ask": first_ask,
        "ask_updates": ask_updates,
        "latest_change": ask_updates[-1] if ask_updates else None,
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
                    "full_text": txt,
                    "text": clip(txt, 500),
                    "relayed": is_relayed,
                })
    if not asks:
        return None
    asks.sort(key=lambda x: x["ts"])
    updates = asks[1:]
    return {
        "key": "",
        "title": "",
        "missing_plane": False,
        "first_ask": asks[0],
        "ask_updates": updates,
        "latest_change": updates[-1] if updates else None,
        "qa": [],
    }


def _first_ask_status_suffix(first: dict, *, inline: bool = False) -> str:
    if first.get("answer"):
        ans = clip(first["answer"], 260) if inline else first["answer"]
        return f" -> {ans}"
    if first.get("unlinked") and first.get("next_replies"):
        if inline:
            r0 = first["next_replies"][0]
            t0 = f"({r0['time']}) " if r0.get("time") else ""
            return f' [not linked, judge from these -> {t0}"{clip(r0.get("snippet", ""), 180)}"]'
        r_bits = "; ".join(f'({r["time"]}) "{r["snippet"]}"' for r in first["next_replies"])
        return f" -> [not linked, judge from these] Main replied after: {r_bits}"
    if first.get("open"):
        return " [OPEN — no answer yet]"
    return ""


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
        updates = ctx.get("ask_updates") or ([ctx["latest_change"]] if ctx.get("latest_change") else [])
        qa = ctx.get("qa") or []
        if not first and not qa:
            lines.append(f"{label} none on record (no Said: pointer on board item; writer: explain why he hears of this)")
            continue
        lines.append(label)
        if first:
            d = f" ({first['date']})" if first.get("date") else ""
            ans_s = _first_ask_status_suffix(first, inline=False)
            if first.get("replied_to"):
                lines.append(f'- In reply to: "{first["replied_to"]}"')
            if first.get("relayed"):
                lines.append(f'- Relayed ask{d} (not his own typed words): {first["text"]}{ans_s}')
            else:
                lines.append(f'- First ask{d}: "{first["text"]}"{ans_s}')
        for upd in updates:
            if first and upd["text"] == first["text"]:
                continue
            d = f" ({upd['date']})" if upd.get("date") else ""
            if upd.get("replied_to"):
                lines.append(f'- Updated ask{d} (in reply to "{clip(upd["replied_to"], 140)}"): "{upd["text"]}"')
            else:
                lines.append(f'- Updated ask{d}: "{upd["text"]}"')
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
    """One indented line for bullet items (PRs, threads, jobs, notes, unread items) — all linked subjects & all Q&A."""
    if not contexts:
        return "  Owner context (for writer only — none on record; explain in one sentence why he hears of this)"
    parts: list[str] = []
    for ctx in contexts:
        tag = f"({ctx['key']})" if ctx.get("key") else ""
        if ctx.get("missing_plane"):
            reason = "Plane unreachable" if plane_error else "not found in Plane"
            parts.append(f"{tag} none on record ({reason}; writer: explain why he hears of this)".strip())
            continue
        first = ctx.get("first_ask")
        updates = ctx.get("ask_updates") or ([ctx["latest_change"]] if ctx.get("latest_change") else [])
        qa = ctx.get("qa") or []
        if not first and not qa:
            parts.append(f"{tag} none on record (no Said: pointer; writer: explain why he hears of this)".strip())
            continue
        segs: list[str] = []
        if first:
            d = f" ({first['date']})" if first.get("date") else ""
            rt = f' (in reply to "{clip(first["replied_to"], 140)}")' if first.get("replied_to") else ""
            st_s = _first_ask_status_suffix(first, inline=True)
            first_src = first.get("full_text") or first["text"]
            if first.get("relayed"):
                segs.append(f'Relayed ask{d}: {clip_keep_question(first_src, 450)}{st_s}')
            else:
                segs.append(f'First ask{d}{rt}: "{clip_keep_question(first_src, 450)}"{st_s}')
        for upd in updates:
            if first and upd["text"] == first["text"]:
                continue
            d = f" ({upd['date']})" if upd.get("date") else ""
            segs.append(f'Updated{d}: "{clip_keep_question(upd.get("full_text") or upd["text"], 400)}"')
        if qa:
            open_qs = [q for q in qa if q.get("open") and not q.get("answer")]
            unlinked_qs = [q for q in qa if q.get("unlinked") and not q.get("answer")]
            ans_qs = [q for q in qa if q.get("answer")]
            qa_bits = []
            for q in open_qs + unlinked_qs + ans_qs:
                d = f"{q['date']} " if q.get("date") else ""
                q_src = q.get("full_question") or q["question"]
                if q.get("open") and not q.get("answer"):
                    qa_bits.append(f'[OPEN {d}"{clip_keep_question(q_src, 420)}"]')
                elif q.get("unlinked") and not q.get("answer"):
                    r_bits = "; ".join(
                        f'({r["time"]}) "{clip(r.get("snippet", ""), 200)}"'
                        for r in (q.get("next_replies") or [])
                    )
                    qa_bits.append(f'[not linked, judge from these: {d}"{clip_keep_question(q_src, 420)}" -> {r_bits}]')
                else:
                    qa_bits.append(f'[{d}"{clip_keep_question(q_src, 420)}" -> {clip(q["answer"], 280)}]')
            segs.append("Q&A: " + "; ".join(qa_bits))
        prefix = f"{tag} " if tag else ""
        parts.append(prefix + " | ".join(segs))
    return "  Owner context: " + " || ".join(parts)


# ---- thin I/O adapters (Plane bulk cache + paced REST, read-only SQLite) ----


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


def _http_get_json(conn: http.client.HTTPConnection, path: str, headers: dict[str, str]) -> tuple[int, object, str | None]:
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    retry_after = resp.getheader("Retry-After")
    if resp.status != 200:
        return resp.status, None, retry_after
    try:
        return resp.status, json.loads(raw), retry_after
    except ValueError:
        return resp.status, None, retry_after


def load_plane_cache(cache_path: Path) -> tuple[dict, str | None]:
    try:
        raw = cache_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": 1, "projects": {}, "items": {}, "active_titles": []}, None
    except OSError as exc:
        return {"version": 1, "projects": {}, "items": {}, "active_titles": []}, f"plane-context-cache.json: {exc}"
    try:
        doc = json.loads(raw)
        if isinstance(doc, dict):
            doc.setdefault("projects", {})
            doc.setdefault("items", {})
            doc.setdefault("active_titles", [])
            return doc, None
        return {"version": 1, "projects": {}, "items": {}, "active_titles": []}, "plane-context-cache.json: root is not an object"
    except ValueError as exc:
        return {"version": 1, "projects": {}, "items": {}, "active_titles": []}, f"plane-context-cache.json: {exc}"


def save_plane_cache(cache_path: Path, doc: dict) -> str | None:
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
        return None
    except OSError as exc:
        return f"plane-context-cache.json save: {exc}"


def _build_active_titles_list(index: dict[str, dict], limit: int = 100) -> list[dict]:
    """Newest-updated board items first as a JSON list (immune to `sort_keys=True`)."""
    ordered = sorted(
        index.items(),
        key=lambda kv: str(kv[1].get("updated_at") or ""),
        reverse=True,
    )[:limit]
    return [
        {"key": k, "name": str(v.get("name") or ""), "updated_at": str(v.get("updated_at") or "")}
        for k, v in ordered if v.get("name")
    ]


def fetch_plane_index(cache_path: Path, project_prefixes: tuple[str, ...] = ("AGENT",)) -> dict:
    """Bulk-fetch `(id, sequence_id, name, updated_at, description_html)` for indexed projects in ONE request per project.

    Persists `active_titles` (recency-ordered list), `projects`, and bulk `items` into `plane-context-cache.json`
    immediately so `unread-results sync` (running right after `gather()`) always sees the newest board items even on a cold cache.
    """
    if not _plane_enabled():
        return {"index": {}, "projects": {}, "api_key": None, "error": None, "rate_limited": False}
    api_key, key_err = _plane_api_key()
    if not api_key:
        return {"index": {}, "projects": {}, "api_key": None, "error": key_err, "rate_limited": False}
    base, workspace = _plane_config()
    parsed = urllib.parse.urlparse(base)
    base_path = parsed.path.rstrip("/")
    cache, cache_err = load_plane_cache(cache_path)
    projects: dict[str, str] = dict(cache.get("projects") or {})
    items_cache: dict[str, dict] = dict(cache.get("items") or {})
    headers = {"Accept": "application/json", "X-API-Key": api_key, "Connection": "keep-alive"}
    index: dict[str, dict] = {}
    errors: list[str] = [cache_err] if cache_err else []
    rate_limited = False
    now_ts = time.time()
    try:
        conn = _http_conn(parsed, timeout=15.0)
        try:
            missing_projs = [p for p in project_prefixes if p not in projects]
            if missing_projs or not projects:
                st, data, retry_after = _http_get_json(
                    conn, f"{base_path}/api/v1/workspaces/{urllib.parse.quote(workspace, safe='')}/projects/", headers
                )
                if st == 200:
                    plist = data.get("results", data) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                    for p in plist:
                        if isinstance(p, dict) and p.get("identifier") and p.get("id"):
                            projects[str(p["identifier"]).upper()] = str(p["id"])
                else:
                    if st == 429:
                        rate_limited = True
                    ra = f" (Retry-After {retry_after}s)" if retry_after else ""
                    errors.append(f"Plane projects HTTP {st}{ra}")
            if not rate_limited:
                for ident in project_prefixes:
                    pid = projects.get(ident.upper())
                    if not pid:
                        continue
                    cursor = None
                    seen_cursors: set[str] = set()
                    while True:
                        q = {"per_page": 1000, "fields": "id,sequence_id,name,updated_at,description_html"}
                        if cursor:
                            q["cursor"] = cursor
                        path = (
                            f"{base_path}/api/v1/workspaces/{urllib.parse.quote(workspace, safe='')}"
                            f"/projects/{urllib.parse.quote(pid, safe='')}/issues/?{urllib.parse.urlencode(q)}"
                        )
                        st, page, retry_after = _http_get_json(conn, path, headers)
                        if st != 200 or not isinstance(page, (dict, list)):
                            if st == 429:
                                rate_limited = True
                            ra = f" (Retry-After {retry_after}s)" if retry_after else ""
                            errors.append(f"Plane {ident} index HTTP {st}{ra}")
                            break
                        rows = page.get("results", []) if isinstance(page, dict) else page
                        for r in rows:
                            if not isinstance(r, dict) or r.get("sequence_id") is None:
                                continue
                            k = f"{ident.upper()}-{int(r['sequence_id'])}"
                            upd = str(r.get("updated_at") or "")
                            name = str(r.get("name") or "")
                            iid = str(r.get("id") or "")
                            has_desc = "description_html" in r
                            index[k] = {
                                "id": iid,
                                "project": pid,
                                "name": name,
                                "updated_at": upd,
                                "has_desc": has_desc,
                            }
                            if has_desc:
                                prev = items_cache.get(k) if isinstance(items_cache.get(k), dict) else {}
                                prev_comments = prev.get("comments") if prev.get("comments_for_updated_at") == upd else None
                                items_cache[k] = {
                                    "key": k,
                                    "id": iid,
                                    "project": pid,
                                    "name": name,
                                    "updated_at": upd,
                                    "description_html": str(r.get("description_html") or ""),
                                    "comments": prev_comments if isinstance(prev_comments, list) else [],
                                    "comments_for_updated_at": upd if prev_comments is not None else "",
                                    "fetched_at": now_ts,
                                }
                        nxt = page.get("next_cursor") if isinstance(page, dict) and page.get("next_page_results") else None
                        if not nxt or nxt in seen_cursors:
                            break
                        seen_cursors.add(str(nxt))
                        cursor = str(nxt)
                    if rate_limited:
                        break
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError) as exc:
        errors.append(f"Plane index: {clip(str(exc), 140)}")

    if index or projects != cache.get("projects"):
        cache["projects"] = projects
        cache["items"] = items_cache
        if index:
            cache["active_titles"] = _build_active_titles_list(index, limit=100)
        save_err = save_plane_cache(cache_path, cache)
        if save_err:
            errors.append(save_err)

    return {
        "index": index,
        "projects": projects,
        "api_key": api_key,
        "error": "; ".join(errors) or None,
        "rate_limited": rate_limited,
    }


def save_active_decisions_to_cache(
    cache_path: Path,
    prev_shot: dict | None,
    entries: list[dict] | None,
    *,
    db_path: Path | None = None,
    unread_state_path: Path | None = None,
    main_thread_id: str | None = None,
    now: datetime | None = None,
    persist_followups: bool = False,
) -> str | None:
    """Persist previous check-in's decision-number -> board-key map (clearing when empty) and pre-resolve numbered/quoted follow-ups before sync."""
    if not isinstance(prev_shot, dict):
        return None
    cache, load_err = load_plane_cache(cache_path)
    entries_by_run = {str(e["runId"]): e for e in (entries or []) if isinstance(e, dict) and e.get("runId")}
    allowed_projects = set((cache.get("projects") or {}).keys()) or None
    card_run_to_keys, url_to_keys = _index_cached_plane_refs(cache.get("items") or {})
    decisions: list[dict] = []
    shot_needs_by_num: dict[int, list[str]] = {}
    for sn in prev_shot.get("needs") or []:
        if not isinstance(sn, dict) or not sn.get("n"):
            continue
        s_num = int(sn["n"])
        s_raw = entries_by_run.get(str(sn.get("runId") or "")) or {}
        s_ks: list[str] = []
        for src in (
            s_raw.get("item"),
            (s_raw.get("intent") or {}).get("plane") if isinstance(s_raw.get("intent"), dict) else None,
            *[fc.get("item") for fc in (s_raw.get("folded_cards") or []) if isinstance(fc, dict)],
            sn.get("question"),
        ):
            for k in extract_plane_keys(src, allowed_projects=allowed_projects):
                if k not in s_ks:
                    s_ks.append(k)
        if not s_ks and sn.get("runId"):
            for k in card_run_to_keys.get(str(sn["runId"])[:8].lower(), []):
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
            decisions.append({
                "n": s_num,
                "keys": s_ks,
                "text": clip(flat(sn.get("text") or sn.get("question")), 100),
            })
    cache["active_decisions"] = decisions
    errs: list[str] = [load_err] if load_err else []
    save_err = save_plane_cache(cache_path, cache)
    if save_err:
        errs.append(save_err)
    # Deterministically resolve & persist numbered/quoted follow-ups BEFORE unread-results sync runs (2-astra-15)
    if persist_followups and db_path and unread_state_path and main_thread_id and now and shot_needs_by_num:
        _, _, owner_msgs, cited_asst, db_err = _batch_read_t3(db_path, set(), set(), main_thread_id, now)
        if db_err:
            errs.append(db_err)
        else:
            pre_fus = extract_chat_followups(
                owner_msgs, cited_asst, prev_shot.get("utc"), shot_needs_by_num, url_to_keys, allowed_projects=allowed_projects
            )
            if pre_fus:
                fu_err = persist_chat_followups(unread_state_path, pre_fus)
                if fu_err:
                    errs.append(fu_err)
    return "; ".join(errs) or None


def _index_cached_plane_refs(items_map: dict) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    card_run_to_keys: dict[str, list[str]] = {}
    url_to_keys: dict[str, list[str]] = {}
    for pk, prec in (items_map or {}).items():
        if not isinstance(prec, dict):
            continue
        desc_plain = " ".join(strip_html_lines(str(prec.get("description_html") or "")))
        for cid in CARD_RUN_REF_RE.findall(desc_plain):
            card_run_to_keys.setdefault(cid.lower(), [])
            if pk not in card_run_to_keys[cid.lower()]:
                card_run_to_keys[cid.lower()].append(pk)
        for u in URL_RE.findall(desc_plain):
            nu = norm_url(u)
            url_to_keys.setdefault(nu, [])
            if pk not in url_to_keys[nu]:
                url_to_keys[nu].append(pk)
    return card_run_to_keys, url_to_keys


def sync_plane_items(
    needed_keys: set[str],
    cache_path: Path,
    prefetched: dict | None = None,
    priority_keys: set[str] | None = None,
) -> tuple[dict[str, dict], str | None]:
    """Ensure `needed_keys` are up-to-date in `plane-context-cache.json` without exceeding Plane's 60 req/min limit.

    Indexed projects (`AGENT`) already carry full `description_html` from the single bulk fetch in `fetch_plane_index`,
    so only missing non-indexed items or legacy items lacking `Said:` in `description_html` need individual REST calls,
    capped to 20 paced requests per run and stopping immediately on HTTP 429.
    """
    cache, cache_err = load_plane_cache(cache_path)
    items_cache: dict[str, dict] = dict(cache.get("items") or {})
    if not _plane_enabled() or not needed_keys:
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, cache_err

    pre = prefetched or {}
    index = pre.get("index") or {}
    err = "; ".join(x for x in (cache_err, pre.get("error")) if x) or None
    if pre.get("rate_limited"):
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, err
    api_key = pre.get("api_key")
    if not api_key and not pre.get("error"):
        api_key, key_err = _plane_api_key()
        if key_err:
            err = "; ".join(x for x in (err, key_err) if x) or None
    if not api_key:
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, err

    known_projects = set((pre.get("projects") or cache.get("projects") or {}).keys())
    now_ts = time.time()
    prio = priority_keys or set()

    # Separate items needing full `/work-items/` fetch vs items that already have `description_html` and only need `/comments/`
    need_work_item: list[str] = []
    need_comments: list[str] = []
    ordered_keys = sorted(needed_keys, key=lambda k: (0 if k in prio else 1, k))
    for k in ordered_keys:
        proj_prefix = k.split("-", 1)[0]
        if known_projects and proj_prefix not in known_projects:
            continue
        cached = items_cache.get(k)
        idx_rec = index.get(k)
        if cached is None:
            need_work_item.append(k)
        elif idx_rec is not None:
            if str(cached.get("updated_at") or "") != str(idx_rec.get("updated_at") or ""):
                need_work_item.append(k)
            elif (
                k in prio
                and cached.get("id")
                and cached.get("project")
                and cached.get("comments_for_updated_at") != str(cached.get("updated_at") or "")
                and not parse_plane_description(str(cached.get("description_html") or ""))["asks"]
            ):
                need_comments.append(k)
        else:
            if now_ts - float(cached.get("fetched_at") or 0.0) > 120.0:
                need_work_item.append(k)

    # Cap per-run individual REST calls so a catch-up can NEVER blow Plane's 60 req/min limit
    max_extra_calls = 20
    work_batch = need_work_item[:max_extra_calls]
    rem_budget = max(0, max_extra_calls - len(work_batch))
    comment_batch = need_comments[:rem_budget]

    fetch_errors: list[str] = []
    if work_batch or comment_batch:
        base, workspace = _plane_config()
        parsed = urllib.parse.urlparse(base)
        base_path = parsed.path.rstrip("/")
        ws_q = urllib.parse.quote(workspace, safe="")
        headers = {"Accept": "application/json", "X-API-Key": api_key, "Connection": "keep-alive"}
        stop_429 = False

        try:
            conn = _http_conn(parsed, timeout=10.0)
        except (OSError, http.client.HTTPException) as exc:
            fetch_errors.append(f"connect: {clip(str(exc), 100)}")
            conn = None
        if conn is not None:
            try:
                for k in work_batch:
                    if stop_429:
                        break
                    try:
                        st, it, retry_after = _http_get_json(
                            conn, f"{base_path}/api/v1/workspaces/{ws_q}/work-items/{urllib.parse.quote(k, safe='')}/", headers
                        )
                        if st == 404:
                            continue
                        if st == 429:
                            stop_429 = True
                            ra = f" (Retry-After {retry_after}s)" if retry_after else ""
                            fetch_errors.append(f"Plane HTTP 429 rate-limited{ra}")
                            break
                        if st != 200 or not isinstance(it, dict):
                            fetch_errors.append(f"{k}: HTTP {st}")
                            continue
                        desc_html = str(it.get("description_html") or "")
                        upd = str(it.get("updated_at") or "")
                        comments: list[dict] = []
                        comments_checked_for = ""
                        if not parse_plane_description(desc_html)["asks"] and it.get("project") and it.get("id"):
                            prev = items_cache.get(k) or {}
                            if prev.get("comments_for_updated_at") == upd and isinstance(prev.get("comments"), list):
                                comments = prev["comments"]
                                comments_checked_for = upd
                            else:
                                cst, cdata, cra = _http_get_json(
                                    conn,
                                    f"{base_path}/api/v1/workspaces/{ws_q}/projects/{urllib.parse.quote(str(it['project']), safe='')}/issues/{urllib.parse.quote(str(it['id']), safe='')}/comments/",
                                    headers,
                                )
                                if cst == 429:
                                    stop_429 = True
                                    ra = f" (Retry-After {cra}s)" if cra else ""
                                    fetch_errors.append(f"Plane HTTP 429 rate-limited{ra}")
                                elif cst == 200:
                                    crows = cdata.get("results", cdata) if isinstance(cdata, dict) else (cdata if isinstance(cdata, list) else [])
                                    comments = [
                                        {"id": str(c.get("id") or ""), "created_at": str(c.get("created_at") or ""), "comment_html": str(c.get("comment_html") or "")}
                                        for c in crows if isinstance(c, dict) and "said:" in str(c.get("comment_html") or "").lower()
                                    ]
                                    comments_checked_for = upd
                        items_cache[k] = {
                            "key": k,
                            "id": str(it.get("id") or ""),
                            "project": str(it.get("project") or ""),
                            "name": str(it.get("name") or ""),
                            "updated_at": upd,
                            "description_html": desc_html,
                            "comments": comments,
                            "comments_for_updated_at": comments_checked_for or upd,
                            "fetched_at": now_ts,
                        }
                    except (OSError, http.client.HTTPException, ValueError) as exc:
                        fetch_errors.append(f"{k}: {clip(str(exc), 80)}")
                        try:
                            conn.close()
                            conn = _http_conn(parsed, timeout=10.0)
                        except OSError:
                            break

                for k in comment_batch:
                    if stop_429:
                        break
                    cached = items_cache.get(k)
                    if not cached or not cached.get("project") or not cached.get("id"):
                        continue
                    try:
                        cst, cdata, cra = _http_get_json(
                            conn,
                            f"{base_path}/api/v1/workspaces/{ws_q}/projects/{urllib.parse.quote(str(cached['project']), safe='')}/issues/{urllib.parse.quote(str(cached['id']), safe='')}/comments/",
                            headers,
                        )
                        if cst == 429:
                            stop_429 = True
                            ra = f" (Retry-After {cra}s)" if cra else ""
                            fetch_errors.append(f"Plane HTTP 429 rate-limited{ra}")
                            break
                        if cst == 200:
                            crows = cdata.get("results", cdata) if isinstance(cdata, dict) else (cdata if isinstance(cdata, list) else [])
                            cached["comments"] = [
                                {"id": str(c.get("id") or ""), "created_at": str(c.get("created_at") or ""), "comment_html": str(c.get("comment_html") or "")}
                                for c in crows if isinstance(c, dict) and "said:" in str(c.get("comment_html") or "").lower()
                            ]
                            cached["comments_for_updated_at"] = str(cached.get("updated_at") or "")
                        elif cst != 404:
                            fetch_errors.append(f"{k} comments: HTTP {cst}")
                    except (OSError, http.client.HTTPException, ValueError) as exc:
                        fetch_errors.append(f"{k} comments: {clip(str(exc), 80)}")
                        break
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        cache["items"] = items_cache
        if index:
            cache["active_titles"] = _build_active_titles_list(index, limit=100)
        if pre.get("projects"):
            cache["projects"] = dict(pre["projects"])
        save_err = save_plane_cache(cache_path, cache)
        if save_err:
            fetch_errors.append(save_err)

    combined_err = "; ".join(x for x in [err, ", ".join(fetch_errors[:3])] if x) or None
    return {k: items_cache[k] for k in needed_keys if k in items_cache}, combined_err


def load_unread_store_and_links(unread_state_path: Path) -> tuple[list[dict], dict[str, dict], dict[str, dict], list[str]]:
    """Load unread-results store + sibling `.links.json` (items + persisted chat followups), surfacing read/parse errors."""
    items: list[dict] = []
    links: dict[str, dict] = {}
    followups: dict[str, dict] = {}
    errors: list[str] = []
    try:
        raw = unread_state_path.read_text(encoding="utf-8")
        if raw.strip():
            doc = json.loads(raw)
            if isinstance(doc, dict) and isinstance(doc.get("items"), list):
                items = [it for it in doc["items"] if isinstance(it, dict)]
            else:
                errors.append(f"{unread_state_path.name}: invalid schema")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        errors.append(f"{unread_state_path.name}: {exc}")

    links_path = unread_state_path.with_suffix(".links.json")
    try:
        raw_l = links_path.read_text(encoding="utf-8")
        if raw_l.strip():
            ldoc = json.loads(raw_l)
            if isinstance(ldoc, dict):
                raw_items = ldoc.get("items") if isinstance(ldoc.get("items"), dict) else {}
                links = {str(k): v for k, v in raw_items.items() if isinstance(v, dict)}
                raw_fu = ldoc.get("followups") if isinstance(ldoc.get("followups"), dict) else {}
                followups = {str(k): v for k, v in raw_fu.items() if isinstance(v, dict)}
            else:
                errors.append(f"{links_path.name}: invalid schema")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        errors.append(f"{links_path.name}: {exc}")
    return items, links, followups, errors


def persist_chat_followups(unread_state_path: Path, followups_by_key: dict[str, list[dict]]) -> str | None:
    """Persist resolved deterministic numbered/quoted chat follow-ups keyed by `(msg_id, board_key, norm_q)`."""
    to_store: dict[str, dict] = {}
    for k, fus in followups_by_key.items():
        for fu in fus:
            mid = str(fu.get("msg_id") or "")
            q = str(fu.get("question") or "")
            if not mid or not q:
                continue
            entry_key = f"{mid}|{k}|{_norm_q(q)}"
            to_store[entry_key] = {
                "msg_id": mid,
                "board_key": k,
                "created_at": str(fu.get("created_at") or ""),
                "question": q,
            }
    if not to_store:
        return None
    links_path = unread_state_path.with_suffix(".links.json")
    lock_path = Path(str(unread_state_path) + ".lock")
    try:
        links_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with lock_path.open("a", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            doc: dict = {"version": 1, "items": {}, "followups": {}}
            if links_path.exists():
                raw = links_path.read_text(encoding="utf-8")
                if raw.strip():
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict):
                        doc = loaded
                        doc.setdefault("version", 1)
                        doc.setdefault("items", {})
                        doc.setdefault("followups", {})
            fus_map = doc.setdefault("followups", {})
            changed = False
            for ekey, rec in to_store.items():
                if fus_map.get(ekey) != rec:
                    fus_map[ekey] = rec
                    changed = True
            if changed:
                fd, tmp = tempfile.mkstemp(dir=links_path.parent, prefix=".unread-links-")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(doc, fh, indent=2, ensure_ascii=True, sort_keys=True)
                        fh.write("\n")
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, links_path)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
        return None
    except (OSError, ValueError) as exc:
        return f"{links_path.name} followup save: {exc}"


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
) -> tuple[dict[str, dict], dict[str, str], list[dict], dict[str, dict], str | None]:
    """Single read-only SQLite open fetching Said: messages, first thread briefs, and recent Main owner messages."""
    t3_msgs: dict[str, dict] = {}
    thread_first_msg: dict[str, str] = {}
    owner_msgs: list[dict] = []
    cited_asst: dict[str, dict] = {}
    if not db_path.is_file():
        return t3_msgs, thread_first_msg, owner_msgs, cited_asst, None
    sign_in_prefix = _read_sign_in_prefix()
    try:
        con = fs.connect_ro(db_path)
    except Exception as exc:
        return t3_msgs, thread_first_msg, owner_msgs, cited_asst, f"T3 DB open: {exc}"
    db_err: str | None = None
    try:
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
        for tid in sorted(thread_ids_for_first_msg):
            row = con.execute(
                "SELECT json_extract(payload_json, '$.text') FROM orchestration_v2_projection_messages "
                "WHERE thread_id = ? AND role = 'user' ORDER BY julianday(created_at) ASC LIMIT 1",
                (tid,),
            ).fetchone()
            if row and row[0]:
                thread_first_msg[tid] = str(row[0])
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
    except sqlite3.Error as exc:
        db_err = f"T3 DB read: {exc}"
    finally:
        con.close()
    return t3_msgs, thread_first_msg, owner_msgs, cited_asst, db_err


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
    persist_followups: bool = True,
) -> dict:
    """Resolve owner ask & Q&A context for every item across all sections of fleet-view."""
    coord_dir = fs.coordinator_dir("FLEET_VIEW_COORDINATOR_DIR")
    unread_items, links_map, persisted_followups, load_errors = load_unread_store_and_links(unread_state_path)
    context_errors: list[str] = list(load_errors)
    cache_path = state_dir / "plane-context-cache.json"

    cached_plane, cache_load_err = load_plane_cache(cache_path)
    if cache_load_err:
        context_errors.append(cache_load_err)
    known_projects_map = (plane_prefetched or {}).get("projects") or cached_plane.get("projects") or {}
    allowed_projects = set(known_projects_map.keys()) or None

    # Map PR (repo, number) -> Plane keys from PR bodies already fetched in gather() + cached PR lookups
    pr_keys: dict[tuple[str, int], list[str]] = {}
    cached_pr_map = cached_plane.get("pr_keys") if isinstance(cached_plane.get("pr_keys"), dict) else {}
    for ck, cvals in cached_pr_map.items():
        if "#" in str(ck) and isinstance(cvals, list):
            r_part, n_part = str(ck).rsplit("#", 1)
            if n_part.isdigit():
                ks_c = [str(x) for x in cvals if x]
                if ks_c:
                    pr_keys[(r_part, int(n_part))] = ks_c
    for pr in (data.get("opened") or []) + (data.get("merged") or []):
        repo = str((pr.get("repository") or {}).get("nameWithOwner") or "")
        num = pr.get("number")
        if repo and isinstance(num, int):
            ks = extract_plane_keys(f"{pr.get('body') or ''} {pr.get('title') or ''}", allowed_projects=allowed_projects)
            if ks:
                pr_keys[(repo, num)] = ks

    # Look up any uncached PRs referenced by refused merges, active/failed jobs, or threads outside opened+merged
    db = data.get("db") or {}
    missing_pr_refs: list[tuple[str, int]] = []
    seen_missing_prs: set[tuple[str, int]] = set()

    def _note_pr_ref(repo: str, num: int) -> None:
        pair = (repo, num)
        if not repo or num <= 0 or pair in pr_keys or pair in seen_missing_prs:
            return
        if f"{repo}#{num}" in cached_pr_map:
            return
        seen_missing_prs.add(pair)
        missing_pr_refs.append(pair)

    for rec in data.get("refused") or []:
        if isinstance(rec, dict) and isinstance(rec.get("repo"), str):
            for pnum in rec.get("prs") or []:
                if isinstance(pnum, int):
                    _note_pr_ref(rec["repo"], pnum)
    for run in list(db.get("active_runs") or []) + list(db.get("failed_runs") or []):
        if isinstance(run, dict) and isinstance(run.get("repo"), str):
            for pnum in run.get("prs") or []:
                if isinstance(pnum, int):
                    _note_pr_ref(run["repo"], pnum)
    for t in list(db.get("threads") or []) + list(db.get("closed_leads") or []):
        for pr in t.get("pullRequests") or []:
            if isinstance(pr, dict) and isinstance(pr.get("repository"), str) and isinstance(pr.get("number"), int):
                _note_pr_ref(pr["repository"], pr["number"])

    if missing_pr_refs and _plane_enabled():
        new_pr_cache: dict[str, list[str]] = {}
        for repo, num in missing_pr_refs[:10]:
            try:
                done = subprocess.run(
                    ["gh", "pr", "view", str(num), "--repo", repo, "--json", "title,body"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
                )
                if done.returncode == 0 and done.stdout.strip():
                    pdoc = json.loads(done.stdout)
                    if isinstance(pdoc, dict):
                        ks = extract_plane_keys(
                            f"{pdoc.get('body') or ''} {pdoc.get('title') or ''}",
                            allowed_projects=allowed_projects,
                        )
                        new_pr_cache[f"{repo}#{num}"] = ks
                        if ks:
                            pr_keys[(repo, num)] = ks
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
        if new_pr_cache:
            merged_pr_cache = dict(cached_pr_map)
            merged_pr_cache.update(new_pr_cache)
            cached_plane["pr_keys"] = merged_pr_cache
            save_plane_cache(cache_path, cached_plane)

    # Map structured active/failed workflow runId -> Plane keys via run["repo"] + run["prs"]
    run_keys: dict[str, list[str]] = {}
    for run in list(db.get("active_runs") or []) + list(db.get("failed_runs") or []):
        if not isinstance(run, dict):
            continue
        rid = str(run.get("runId") or "")
        repo = run.get("repo")
        prs = run.get("prs")
        ks: list[str] = []
        if isinstance(repo, str) and isinstance(prs, list):
            for pnum in prs:
                if isinstance(pnum, int):
                    for k in pr_keys.get((repo, pnum), []):
                        if k not in ks:
                            ks.append(k)
        for k in extract_plane_keys(run.get("title") or "", allowed_projects=allowed_projects):
            if k not in ks:
                ks.append(k)
        if rid and ks:
            run_keys[rid] = ks

    # Map URL -> board keys & card short runId -> board keys from cached Plane descriptions (including fresh bulk fetch!)
    card_run_to_keys, url_to_keys = _index_cached_plane_refs(cached_plane.get("items") or {})
    unread_by_id: dict[str, dict] = {}
    for it in unread_items:
        uid = str(it.get("id") or "")
        if uid:
            unread_by_id[uid] = it
        lrec = links_map.get(uid) or {}
        ks = list(lrec.get("board_items") or [])
        for k in extract_plane_keys(
            f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}",
            allowed_projects=allowed_projects,
        ):
            if k not in ks:
                ks.append(k)
        if ks:
            for u in it.get("links") or []:
                nu = norm_url(u)
                url_to_keys.setdefault(nu, [])
                for k in ks:
                    if k not in url_to_keys[nu]:
                        url_to_keys[nu].append(k)

    entries_by_run: dict[str, dict] = {}
    for e in data.get("entries") or []:
        if e.get("runId"):
            entries_by_run[str(e["runId"])] = e

    all_threads = list(db.get("threads") or []) + list(db.get("closed_leads") or [])
    held_text = str(data.get("held") or "")
    held_thread_ids = set(THREAD_ID_BACKTICK_RE.findall(held_text))
    thread_keys: dict[str, list[str]] = {}
    thread_title_keys: dict[str, list[str]] = {}
    threads_needing_first_msg: set[str] = set()
    for t in all_threads:
        tid = str(t.get("threadId") or "")
        ks = extract_plane_keys(t.get("title") or "", allowed_projects=allowed_projects)
        if not ks:
            for pr in t.get("pullRequests") or []:
                pks = pr_keys.get((str(pr.get("repository") or ""), pr.get("number")))
                if pks:
                    ks.extend(k for k in pks if k not in ks)
        if ks:
            thread_keys[tid] = ks
            tt = flat(t.get("title") or "")
            if tt:
                thread_title_keys.setdefault(tt, [])
                for k in ks:
                    if k not in thread_title_keys[tt]:
                        thread_title_keys[tt].append(k)
        elif tid:
            threads_needing_first_msg.add(tid)
    for htid in held_thread_ids:
        if htid not in thread_keys:
            threads_needing_first_msg.add(htid)

    # First pass over `needs` (cards/gates) to extract board keys & direct t3 pointers
    need_keys: dict[int, list[str]] = {}
    need_ptrs: dict[int, list[tuple[str, str]]] = {}
    priority_keys: set[str] = set()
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
            for k in extract_plane_keys(src, allowed_projects=allowed_projects):
                if k not in ks:
                    ks.append(k)
        if not ks and need.get("runId"):
            short_rid = str(need["runId"])[:8].lower()
            for k in card_run_to_keys.get(short_rid, []):
                if k not in ks:
                    ks.append(k)
        if not ks:
            for repo, pnum in extract_pr_refs(f"{raw.get('card_key') or ''} {need.get('question') or ''}"):
                for k in pr_keys.get((repo, pnum), []):
                    if k not in ks:
                        ks.append(k)
        intent_obj = raw.get("intent") if isinstance(raw.get("intent"), dict) else None
        if intent_obj is None:
            m_li = LAND_INTENT_KEY_RE.search(str(raw.get("card_key") or raw.get("key") or need.get("question") or ""))
            if m_li:
                intent_obj = _load_intent_file(coord_dir, m_li.group(1))
        if isinstance(intent_obj, dict):
            for k in extract_plane_keys(intent_obj.get("plane"), allowed_projects=allowed_projects):
                if k not in ks:
                    ks.append(k)
            for p in extract_t3_ptrs(intent_obj.get("source")):
                if p not in ptrs:
                    ptrs.append(p)
        if not ks:
            for l_str in need.get("links") or []:
                for u in URL_RE.findall(str(l_str)):
                    for k in url_to_keys.get(norm_url(u), []):
                        if k not in ks:
                            ks.append(k)
                    if not ks:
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
        priority_keys.update(ks)
        if ks:
            for l_str in need.get("links") or []:
                for u in URL_RE.findall(str(l_str)):
                    nu = norm_url(u)
                    url_to_keys.setdefault(nu, [])
                    for k in ks:
                        if k not in url_to_keys[nu]:
                            url_to_keys[nu].append(k)

    # Resolve keys for Coordinator notes
    note_cleaned: list[str] = []
    note_keys: list[list[str]] = []
    note_ptrs: list[list[tuple[str, str]]] = []
    for note in (view.get("groups") or {}).get("Notes from the Coordinator") or []:
        clean_n, ks, ps = strip_note_tags(note, allowed_projects=allowed_projects)
        note_cleaned.append(clean_n)
        note_keys.append(ks)
        note_ptrs.append(ps)
        priority_keys.update(ks)

    # Build reverse index `msg_id -> [(board_key, excerpt_text)]` from cached Plane descriptions so unread items sharing
    # a Said: pointer match ONLY the relevant excerpt/subject (never cross-contaminating multi-subject messages!)
    msg_to_board_excerpts: dict[str, list[tuple[str, str]]] = {}
    for pk, prec in (cached_plane.get("items") or {}).items():
        if not isinstance(prec, dict):
            continue
        parsed_c = parse_plane_description(str(prec.get("description_html") or ""), prec.get("comments") or [])
        for blk in parsed_c["asks"]:
            for _tid, mid in blk["ptrs"]:
                msg_to_board_excerpts.setdefault(mid, []).append((pk, blk["excerpt"]))

    all_needed_keys: set[str] = set()
    all_direct_ptrs: set[str] = set()
    for ks in need_keys.values():
        all_needed_keys.update(ks)
    for ps in need_ptrs.values():
        all_direct_ptrs.update(mid for _, mid in ps)
    for ks in pr_keys.values():
        all_needed_keys.update(ks)
    for ks in run_keys.values():
        all_needed_keys.update(ks)
        priority_keys.update(ks)
    for ks in thread_keys.values():
        all_needed_keys.update(ks)
        priority_keys.update(ks)
    for ks in note_keys:
        all_needed_keys.update(ks)
    for ps in note_ptrs:
        all_direct_ptrs.update(mid for _, mid in ps)

    # Pre-resolve unread items' board keys (explicit, literal, PR ref, URL, and Said: reverse lookup)
    unread_resolved_keys: dict[str, list[str]] = {}
    unread_asked_mids: set[str] = set()
    for it in unread_items:
        if it.get("status") != "unread" or it.get("in_backlog"):
            continue
        uid = str(it.get("id") or "")
        lrec = links_map.get(uid) or {}
        ks = list(lrec.get("board_items") or [])
        for k in extract_plane_keys(
            f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}",
            allowed_projects=allowed_projects,
        ):
            if k not in ks:
                ks.append(k)
        for repo, pnum in extract_pr_refs(f"{it.get('title') or ''} {it.get('result') or ''}"):
            for k in pr_keys.get((repo, pnum), []):
                if k not in ks:
                    ks.append(k)
        if not ks:
            for u in it.get("links") or []:
                for k in url_to_keys.get(norm_url(u), []):
                    if k not in ks:
                        ks.append(k)
        am = str(it.get("asked_message_id") or "")
        if am and not am.startswith("notice:"):
            unread_asked_mids.add(am)
        if not ks and am and am in msg_to_board_excerpts:
            it_kw = _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''}")
            best_matches: list[tuple[int, str]] = []
            seen_ck: set[str] = set()
            for ck, ex_txt in msg_to_board_excerpts[am]:
                if ck in seen_ck:
                    continue
                prec = (cached_plane.get("items") or {}).get(ck) or {}
                title_kw = _content_tokens(str(prec.get("name") or ""))
                ex_kw = _content_tokens(ex_txt)
                t_ov = len(it_kw & title_kw)
                e_ov = len(it_kw & ex_kw)
                comb = len(it_kw & (title_kw | ex_kw))
                if comb >= 2 and (t_ov >= 1 or e_ov >= 2):
                    seen_ck.add(ck)
                    best_matches.append((t_ov * 3 + comb, ck))
            if best_matches:
                best_matches.sort(reverse=True)
                ks.append(best_matches[0][1])
        if uid and ks:
            unread_resolved_keys[uid] = ks
            all_needed_keys.update(ks)
            priority_keys.update(ks)

    for gname, gitems in (view.get("groups") or {}).items():
        if gname == "Notes from the Coordinator":
            continue
        for val in gitems or []:
            all_needed_keys.update(extract_plane_keys(val, allowed_projects=allowed_projects))
            for repo, pnum in extract_pr_refs(val):
                all_needed_keys.update(pr_keys.get((repo, pnum), []))

    # Pre-read first messages of threads lacking title keys to discover their Plane keys BEFORE Plane sync
    if threads_needing_first_msg and db_path.is_file():
        _, t3_first_only, _, _, first_db_err = _batch_read_t3(db_path, set(), threads_needing_first_msg, None, now)
        if first_db_err:
            context_errors.append(first_db_err)
        for tid, txt in t3_first_only.items():
            ks = extract_plane_keys(txt, allowed_projects=allowed_projects)[:2]
            if ks:
                thread_keys[tid] = ks
                all_needed_keys.update(ks)
                priority_keys.update(ks)

    # Fetch/sync Plane items via cache + paced REST (bulk `AGENT` descriptions already cached!)
    plane_items, plane_err = sync_plane_items(
        all_needed_keys, cache_path, prefetched=plane_prefetched, priority_keys=priority_keys
    )

    # Collect all Said: message IDs across fetched Plane items + unread asked_message_ids
    needed_msg_ids: set[str] = set(all_direct_ptrs) | unread_asked_mids
    for pe in plane_items.values():
        parsed = parse_plane_description(str(pe.get("description_html") or ""), pe.get("comments") or [])
        for blk in parsed["asks"]:
            for _tid, mid in blk["ptrs"]:
                needed_msg_ids.add(mid)

    t3_messages, _, owner_msgs, cited_asst, main_db_err = _batch_read_t3(
        db_path, needed_msg_ids, set(), main_thread_id, now
    )
    if main_db_err:
        context_errors.append(main_db_err)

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
                *[fc.get("item") for fc in (s_raw.get("folded_cards") or []) if isinstance(fc, dict)],
                sn.get("question"),
            ):
                for k in extract_plane_keys(src, allowed_projects=allowed_projects):
                    if k not in s_ks:
                        s_ks.append(k)
            if not s_ks and sn.get("runId"):
                for k in card_run_to_keys.get(str(sn["runId"])[:8].lower(), []):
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
        owner_msgs, cited_asst, shot_utc, shot_needs_by_num, url_to_keys, allowed_projects=allowed_projects
    )

    # Persist newly resolved follow-ups and merge any previously persisted follow-ups so they NEVER vanish on subsequent catch-ups
    followup_save_failed = False
    if persist_followups and chat_followups_by_key:
        fu_err = persist_chat_followups(unread_state_path, chat_followups_by_key)
        if fu_err:
            context_errors.append(fu_err)
            followup_save_failed = True

    for p_key, p_rec in persisted_followups.items():
        if not isinstance(p_rec, dict):
            continue
        p_ts = str(p_rec.get("created_at") or "")
        p_q = str(p_rec.get("question") or "")
        if not p_q:
            continue
        p_mid = str(p_rec.get("msg_id") or (p_key.split("|", 1)[0] if "|" in p_key else p_key))
        p_ks = [str(p_rec["board_key"])] if p_rec.get("board_key") else list(p_rec.get("board_items") or [])
        q_norm = _norm_q(p_q)
        for pk in p_ks:
            existing_sigs = {(x.get("msg_id"), _norm_q(x.get("question") or "")) for x in chat_followups_by_key.get(pk, [])}
            if (p_mid, q_norm) not in existing_sigs:
                chat_followups_by_key.setdefault(pk, []).append({
                    "msg_id": p_mid,
                    "created_at": p_ts,
                    "date": fmt_date(p_ts),
                    "question": p_q,
                })

    # Single fast batch read of assistant messages per referenced thread + in-memory bisect
    prev_asst_by_msg: dict[str, list[str]] = {}
    next_asst_by_msg: dict[str, list[dict]] = {}
    reply_lookup_mids: list[tuple[str, str, str]] = []
    next_lookup_mids: list[tuple[str, str, str]] = []
    threads_needed_asst: set[str] = set()
    earliest_needed_ts: str | None = None

    def _track_ts(ts: str) -> None:
        nonlocal earliest_needed_ts
        if ts and (earliest_needed_ts is None or ts < earliest_needed_ts):
            earliest_needed_ts = ts

    for pe in plane_items.values():
        parsed_p = parse_plane_description(str(pe.get("description_html") or ""), pe.get("comments") or [])
        for blk in parsed_p["asks"]:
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
                _track_ts(ts0)
            if is_owner_question(txt0) and mid0 not in next_asst_by_msg:
                next_asst_by_msg[mid0] = []
                next_lookup_mids.append((mid0, tid0, ts0))
                threads_needed_asst.add(tid0)
                _track_ts(ts0)
    for fu_list in chat_followups_by_key.values():
        for fu in fu_list:
            mid_q = fu.get("msg_id") or ""
            ts_q = fu.get("created_at") or ""
            if mid_q and ts_q and main_thread_id and mid_q not in next_asst_by_msg:
                next_asst_by_msg[mid_q] = []
                next_lookup_mids.append((mid_q, main_thread_id, ts_q))
                threads_needed_asst.add(main_thread_id)
                _track_ts(ts_q)

    if threads_needed_asst and db_path.is_file():
        asst_by_thread: dict[str, tuple[list[str], list[dict]]] = {}
        min_dt = now - timedelta(days=14)
        if earliest_needed_ts:
            edt = fs.parse_time(earliest_needed_ts)
            if edt and edt - timedelta(days=1) < min_dt:
                min_dt = max(now - timedelta(days=35), edt - timedelta(days=1))
        min_ts_iso = min_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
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
        except Exception as exc:
            context_errors.append(f"T3 assistant lookup: {exc}")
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
        "run_keys": run_keys,
        "thread_keys": thread_keys,
        "note_cleaned": note_cleaned,
        "note_contexts": [contexts_for(note_keys[i], note_ptrs[i]) for i in range(len(note_cleaned))],
        "held_contexts": contexts_for([k for tid in sorted(held_thread_ids) for k in thread_keys.get(tid, [])]),
        "unread_items": unread_items,
        "unread_by_id": unread_by_id,
        "unread_resolved_keys": unread_resolved_keys,
        "links_map": links_map,
        "t3_messages": t3_messages,
        "plane_error": plane_err,
        "context_error": "; ".join(dict.fromkeys(context_errors)) or None,
        "followup_save_failed": followup_save_failed,
        "allowed_projects": allowed_projects,
        "contexts_for": contexts_for,
        "context_for_text": lambda txt: _context_for_text(txt, thread_keys, thread_title_keys, pr_keys, run_keys, allowed_projects, contexts_for),
    }


def _context_for_text(
    text: str,
    thread_keys: dict[str, list[str]],
    thread_title_keys: dict[str, list[str]],
    pr_keys: dict[tuple[str, int], list[str]],
    run_keys: dict[str, list[str]],
    allowed_projects: set[str] | None,
    contexts_for,
) -> list[dict]:
    ks: list[str] = []
    for tid in THREAD_LINK_RE.findall(str(text or "")):
        for k in thread_keys.get(tid, []):
            if k not in ks:
                ks.append(k)
    if not ks:
        head_title = flat(str(text or "").split(":", 1)[0])
        for k in thread_title_keys.get(head_title, []):
            if k not in ks:
                ks.append(k)
    for k in extract_plane_keys(text, allowed_projects=allowed_projects):
        if k not in ks:
            ks.append(k)
    for repo, pnum in extract_pr_refs(text):
        for k in pr_keys.get((repo, pnum), []):
            if k not in ks:
                ks.append(k)
    for rid, rks in run_keys.items():
        if rid and rid in str(text or ""):
            for k in rks:
                if k not in ks:
                    ks.append(k)
    ptrs = extract_t3_ptrs(text)
    return contexts_for(ks, ptrs)


def _owner_ask_from_t3(it: dict, t3_messages: dict[str, dict]) -> tuple[str, str]:
    """Return `(owner_words, date_str)` ONLY when `asked_message_id` points to a real owner/voice message in T3."""
    am = str(it.get("asked_message_id") or "")
    if not am or am.startswith("notice:"):
        return "", ""
    row = t3_messages.get(am)
    if not row or not row.get("is_owner"):
        return "", ""
    txt = clean_owner_text(str(row.get("text") or ""))
    if not txt:
        return "", ""
    return txt, fmt_date(row.get("created_at"))


def _format_unlinked_unread_context(it: dict, t3_messages: dict[str, dict], is_open: bool) -> str:
    """Honest owner context for an unread item with no board item: owner's own T3 words, or writer-only none on record."""
    owner_txt, owner_date = _owner_ask_from_t3(it, t3_messages)
    if not owner_txt:
        return "Owner context (for writer only — none on record; explain in one sentence why he hears of this)"
    d_part = f" ({owner_date})" if owner_date else ""
    open_s = " | Status: [OPEN — no answer yet]" if is_open else ""
    return f'Owner context: First ask{d_part}: "{clip_keep_question(owner_txt, 260)}"{open_s}'


def enrich_unread_lines(unread_lines: list[str], ctx_bundle: dict) -> list[str]:
    """Attach owner context beneath numbered `[m-xxxx]` entries AND folded subject groups without altering numbering."""
    if not unread_lines or not ctx_bundle:
        return unread_lines
    unread_items = ctx_bundle.get("unread_items") or []
    unread_by_id = ctx_bundle.get("unread_by_id") or {}
    unread_resolved_keys = ctx_bundle.get("unread_resolved_keys") or {}
    links_map = ctx_bundle.get("links_map") or {}
    t3_messages = ctx_bundle.get("t3_messages") or {}
    pr_keys = ctx_bundle.get("pr_keys") or {}
    allowed_projects = ctx_bundle.get("allowed_projects")
    contexts_for = ctx_bundle.get("contexts_for")
    plane_err = ctx_bundle.get("plane_error")

    def _keys_for_unread(it: dict) -> list[str]:
        uid = str(it.get("id") or "")
        ks = list(unread_resolved_keys.get(uid) or [])
        if ks:
            return ks
        lrec = links_map.get(uid) or {}
        ks = list(lrec.get("board_items") or [])
        for k in extract_plane_keys(
            f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}",
            allowed_projects=allowed_projects,
        ):
            if k not in ks:
                ks.append(k)
        for repo, pnum in extract_pr_refs(f"{it.get('title') or ''} {it.get('result') or ''}"):
            for k in pr_keys.get((repo, pnum), []):
                if k not in ks:
                    ks.append(k)
        return ks

    item_header_re = re.compile(r"^(\d+)\.\s+\[(m-\d+)\]\s+(.*)$")
    printed_ids: set[str] = set()
    out: list[str] = []
    i = 0
    while i < len(unread_lines):
        line = unread_lines[i]
        m = item_header_re.match(line)
        if m:
            uid = m.group(2)
            printed_ids.add(uid)
            it = unread_by_id.get(uid)
            out.append(line)
            i += 1
            while i < len(unread_lines) and unread_lines[i].startswith("   "):
                out.append(unread_lines[i])
                i += 1
            if not it:
                continue
            lrec = links_map.get(uid) or {}
            ks = _keys_for_unread(it)
            is_open = is_unanswered_result(str(it.get("result") or ""), bool(lrec.get("open_question")))
            if ks and contexts_for:
                ctxs = contexts_for(ks)
                if ctxs:
                    inline = format_context_inline(ctxs, plane_err).strip()
                    if is_open:
                        inline += " | Status: [OPEN — no answer yet]"
                    out.append("   " + inline)
                    continue
            out.append("   " + _format_unlinked_unread_context(it, t3_messages, is_open))
            continue

        # Enrich folded subject summary lines (`- <Subject>, N unread, oldest ...`) so older unread answers carry full context too
        m_fold = FOLDED_SUBJECT_RE.match(line)
        if m_fold:
            subj = m_fold.group(1).strip()
            out.append(line)
            i += 1
            folded_items = [
                it for it in unread_items
                if it.get("status") == "unread"
                and not it.get("in_backlog")
                and str(it.get("subject") or "") == subj
                and str(it.get("id") or "") not in printed_ids
            ]
            if folded_items:
                subj_keys: list[str] = []
                for fit in folded_items:
                    for k in _keys_for_unread(fit):
                        if k not in subj_keys:
                            subj_keys.append(k)
                if subj_keys and contexts_for:
                    ctxs = contexts_for(subj_keys)
                    if ctxs:
                        out.append(format_context_inline(ctxs, plane_err))
                for fit in folded_items:
                    fid = str(fit.get("id") or "")
                    ftitle = flat(fit.get("title"))
                    fres = clip(flat(fit.get("result")), 220)
                    flrec = links_map.get(fid) or {}
                    fopen = is_unanswered_result(flat(fit.get("result")), bool(flrec.get("open_question")))
                    open_tag = " [OPEN — no answer yet]" if fopen else ""
                    owner_txt, owner_date = _owner_ask_from_t3(fit, t3_messages)
                    if owner_txt:
                        ask_s = (
                            f'owner asked {owner_date}: "{clip_keep_question(owner_txt, 180)}"'
                            if owner_date else f'owner asked: "{clip_keep_question(owner_txt, 180)}"'
                        )
                    else:
                        ask_s = "no owner message on record"
                    out.append(f"  - [{fid}] {ftitle} ({ask_s}) -> {fres}{open_tag}")
            continue

        out.append(line)
        i += 1
    return out
