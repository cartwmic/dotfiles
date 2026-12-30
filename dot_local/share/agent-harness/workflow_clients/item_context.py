"""Colocate owner context (first ask, later changes, questions, answers or next replies) for fleet-view items.

Pure parsers and formatters sit at the top; read-only adapters for T3 SQLite,
unread-results stores, and cached Plane REST lookups sit below. Never mutates
T3, Plane, or unread-results.json; writes only its own local cache file
(`plane-context-cache.json`, mode 0600).

Scope boundary (what plain code does not do and why):
- Follow-up assignment runs through one path only: the existing `unread-results sync`
  small-model step, which receives recency-ordered `<board_items>`, `<active_decisions>`
  (with saved `board_keys`), and `[quoted under: ...]` headings from `find_citation_heading`.
- No word-overlap guessing for unlinked answers or reply paragraphs. Board questions link
  to `unread-results` answers only via explicit `board_items` tags (or exact `Elsewhere:`
  equality). When no linked answer exists, the next 1-2 chronological assistant replies
  after the owner's message are printed as `[not linked, judge from these]`. `[OPEN — no answer yet]`
  is printed ONLY when the message ID is known, was looked up in T3, and zero replies of Main follow it;
  in every other case `[not linked, judge from these]` is printed with what there is.
- Unlinked unread items whose source message is an owner message > 350 chars report message length
  and opening words rather than slicing prose by keyword in plain code.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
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
PR_URL_RE = re.compile(r"https?://([^/\s]+)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:pull|pulls)/(\d+)\b")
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
LEGACY_TAIL_QUOTE_RE = re.compile(
    r'[\.;]?\s+([^"“\n]{3,160}?):\s*["“]((?:[^"”]|"[^"”]{1,40}"(?=\s+[a-z]))+)["”]',
    re.I,
)
MICHAELS_WORDS_LINE_RE = re.compile(
    r"^(?:Additional\s+)?(?:Michael'?s\s+words|Owner'?s\s+goal)(?:\s*[—–:-]\s*[^(\n]{1,100})?\s*(?=\()",
    re.I,
)
MICHAELS_WORDS_SEG_RE = re.compile(
    r"\(([^)]+)\):\s*[\"“]((?:[^\"”]|\"[^\"”]{1,40}\"(?=\s+[a-z]))+)[\"”](?:\s*\((?:on|to:)\s+([^)]+)\))?",
    re.I,
)
SHARED_SRC_AND_QUOTE_RE = re.compile(
    r'\s+and\s+["“]((?:[^"”]|"[^"”]{1,40}"(?=\s+[a-z]))+)["”](?:\s*\((?:on|to:)\s+([^)]+)\))?',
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
NOT_OWNER_PREFIX_RE = re.compile(
    r"^(?:Not Michael'?s words\b|Seen by the Coordinator\b|Filed by\b|Coordinator task\b)",
    re.I,
)
OFF_T3_AGENT_RE = re.compile(r"^(?:Coordinator|Agent|Lead)\b", re.I)
CITATION_RE = re.compile(
    r"\[Assistant quote\]\(t3-citation://v1/[^/\s]+/([^/\s]+)/([^?\s)]+)\?([^)]*)\)"
)
SIGN_IN_MSG_RE = re.compile(r"(?:message:mcp:)?client(?:%3A|:)[^:\s]+:")
NOTE_TAG_RE = re.compile(
    r"\s*\[(?:([A-Z]{2,12}-\d+)|(t3:[A-Za-z0-9._:-]+/[A-Za-z0-9._:%-]+))\]\s*$"
)
THREAD_ID_BACKTICK_RE = re.compile(r"`((?:mcp:)?[A-Za-z0-9._:-]{12,160})`")
THREAD_LINK_RE = re.compile(r"t3-thread://v2/[^/\s)]+/([^)\s]+)")
FOLDED_SUBJECT_RE = re.compile(r"^-\s+(.+?),\s+(\d+)\s+unread,\s+oldest\s+")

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

MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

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


def _norm_full(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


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
        if proj in IGNORED_KEY_PREFIXES or int(num) <= 0:
            continue
        if allowed_projects and proj not in allowed_projects:
            continue
        key = f"{proj}-{int(num)}"
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


MD_PR_LINK_RE = re.compile(
    r"\[[^\]]*\]\(\s*https?://[^/\s]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:pull|pulls)/\d+[^)]*\)"
)


def extract_pr_refs(text: object) -> list[tuple[str, str, int]]:
    """Extract host-qualified `(host, repo, number)` tuples from `/pull/1` URLs and bare `owner/repo#1` refs."""
    s = str(text or "")
    out: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str, int]] = set()
    non_gh_pairs: set[tuple[str, int]] = set()
    for host, repo, n_str in PR_URL_RE.findall(s):
        h = host.lower()
        n = int(n_str)
        triple = (h, repo, n)
        if h != "github.com":
            non_gh_pairs.add((repo.lower(), n))
        if triple not in seen:
            seen.add(triple)
            out.append(triple)
    # Strip full Markdown PR links `[label](url)` and bare PR URLs before scanning bare `owner/repo#N` refs (2-astra-13)
    bare_s = PR_URL_RE.sub(" ", MD_PR_LINK_RE.sub(" ", s))
    for repo, nums_str in PR_REF_RE.findall(bare_s):
        for n_str in PR_NUM_RE.findall(nums_str):
            n = int(n_str)
            if (repo.lower(), n) in non_gh_pairs:
                continue
            triple = ("github.com", repo, n)
            if triple not in seen:
                seen.add(triple)
                out.append(triple)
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


def clean_owner_text(text: str, *, clip_quote: int = 70) -> str:
    """Turn inline T3 citations into compact `(re: "...")` notes (preserving `comment=`) and scrub sign-in prefixes."""
    raw = str(text or "")

    def repl_citation(m: re.Match[str]) -> str:
        qs = urllib.parse.parse_qs(m.group(3))
        quoted = flat((qs.get("text") or [""])[0])
        comment = flat((qs.get("comment") or [""])[0])
        parts = []
        if quoted:
            q_out = clip(quoted, clip_quote) if clip_quote > 0 else quoted
            parts.append(f'(re: "{q_out}")')
        if comment:
            parts.append(comment)
        return (" ".join(parts) + " ") if parts else ""

    cleaned = CITATION_RE.sub(repl_citation, raw)
    cleaned = SIGN_IN_MSG_RE.sub("[voice]:", cleaned)
    return flat(cleaned)


def clean_owner_text_full(text: str) -> str:
    """Unclipped owner text (preserving full citation quotes) for memo fingerprint hashing (2-astra-10)."""
    return clean_owner_text(text, clip_quote=0)


def fmt_date(iso_or_hint: str | None) -> str:
    """Format an ISO timestamp or written date consistently in UTC (`%-d %b`) so Plane notes and T3 messages agree."""
    if not iso_or_hint:
        return ""
    dt = fs.parse_time(iso_or_hint)
    if dt is not None:
        return dt.astimezone(timezone.utc).strftime("%-d %b")
    m = re.search(r"(\d{1,2})\s+([A-Z][a-z]{2,8})(?:\s+\d{4})?", str(iso_or_hint))
    if m and m.group(2).lower() in MONTH_MAP:
        return f"{int(m.group(1))} {m.group(2)[:3].capitalize()}"
    return ""


def parse_meta_datetime(meta: str) -> tuple[str, str]:
    """Parse `(date_iso, time_iso)` from written Plane metadata like `25 December 2026, about 03:50Z` or ISO timestamps.

    Returns `(YYYY-MM-DD, HH:MM:SS)` when known, or `("", "")` if unparseable (never fabricating a year or noon).
    """
    raw = str(meta or "")
    # 1. Explicit ISO timestamp in metadata
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\b", raw)
    if m_iso:
        dt = fs.parse_time(m_iso.group(0))
        if dt is not None:
            u = dt.astimezone(timezone.utc)
            return u.strftime("%Y-%m-%d"), u.strftime("%H:%M:%S")
    # 2. Written date with explicit year: "25 December 2026"
    m_d = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})\b", raw)
    if not m_d:
        return "", ""
    mon = MONTH_MAP.get(m_d.group(2).lower())
    if not mon:
        return "", ""
    day, year = int(m_d.group(1)), int(m_d.group(3))
    if not (1 <= day <= 31 and 2020 <= year <= 2100):
        return "", ""
    date_part = f"{year:04d}-{mon:02d}-{day:02d}"
    # 3. Optional UTC time: "03:50Z", "about 03:50Z", "03:18:47Z"
    m_t = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*Z\b", raw, re.I)
    if m_t:
        hh, mm, ss = int(m_t.group(1)), int(m_t.group(2)), int(m_t.group(3) or 0)
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return date_part, f"{hh:02d}:{mm:02d}:{ss:02d}"
    return date_part, ""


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


LEGACY_REPLY_HINT_RE = re.compile(
    r"(?:,\s*|\(\s*)(?:on|to:?|re:?)\s+([^()]+?)\s*\)?$",
    re.I,
)


def _extract_legacy_reply_hint(meta: str) -> str:
    s = flat(meta)
    m = LEGACY_REPLY_HINT_RE.search(s)
    if m:
        return flat(m.group(1)).rstrip(".,;:")
    m_paren = re.search(r"\((?:on|to:?|re:?)\s+([^()]+)\)", s, re.I)
    if m_paren:
        return flat(m_paren.group(1)).rstrip(".,;:")
    return ""


def parse_plane_description(description_html: str, comments: list[dict] | None = None) -> dict:
    """Extract ordered owner ask blocks (`Said:` and `Michael, <date>...: "..."`) and `Elsewhere: ... => answered:` notes."""
    asks: list[dict] = []
    answered: list[dict] = []
    seen_blocks: set[tuple[tuple[tuple[str, str], ...], str, str, str]] = set()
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
                if not ptrs:
                    m_u = UUID_RE.search(val)
                    if m_u:
                        ptrs = [("", m_u.group(1))]
                cand_lines = [line_text for x in pending if (line_text := clean_owner_text_full(x))]
                if in_agent_section and len(cand_lines) > 1 and not any(x.startswith("[on:") for x in cand_lines):
                    excerpt = cand_lines[-1]
                else:
                    excerpt = flat(" ".join(cand_lines))
                was_after_agent = in_agent_section
                pending.clear()
                in_agent_section = False
                d_hint_s = fmt_date(val)
                sig = (tuple(ptrs), d_hint_s if not ptrs else "", "", excerpt)
                if sig in seen_blocks:
                    continue
                seen_blocks.add(sig)
                asks.append({
                    "excerpt": excerpt,
                    "pending_lines": cand_lines,
                    "after_agent_section": bool(cand_lines and was_after_agent),
                    "ptrs": ptrs,
                    "said_raw": val,
                    "off_t3": not bool(ptrs),
                    "date_hint": d_hint_s,
                })
                continue
            m_exact = EXACT_SOURCE_RE.match(line)
            if m_exact:
                seg_groups: list[list[tuple[str, str]]] = []
                for seg in m_exact.group(1).split(";"):
                    sptrs = extract_t3_ptrs(seg)
                    if not sptrs:
                        sptrs = [("", u) for u in UUID_RE.findall(seg)]
                    if sptrs:
                        seg_groups.append(sptrs)
                # Attach pointers in order to pointerless explicit legacy quotes above this line
                pointerless = [a for a in asks if a.get("explicit_owner_quote") and not a["ptrs"]]
                attached_ptrs: set[tuple[str, str]] = set()
                if pointerless and seg_groups:
                    for a_blk, sptrs in zip(pointerless, seg_groups):
                        a_blk["ptrs"] = list(sptrs)
                        a_blk["off_t3"] = False
                        attached_ptrs.update(sptrs)
                for sptrs in seg_groups:
                    for p in sptrs:
                        if p in attached_ptrs:
                            continue
                        sig = ((p,), "", "", "")
                        if sig not in seen_blocks and not any(p in blk["ptrs"] for blk in asks):
                            seen_blocks.add(sig)
                            asks.append({
                                "excerpt": "",
                                "pending_lines": [],
                                "after_agent_section": False,
                                "ptrs": [p],
                                "said_raw": m_exact.group(1),
                                "off_t3": False,
                                "date_hint": "",
                            })
                pending.clear()
                in_agent_section = True
                continue
            if not from_comment and MICHAELS_WORDS_LINE_RE.match(line):
                segs = list(MICHAELS_WORDS_SEG_RE.finditer(line))
                if segs:
                    for s_i, m_seg in enumerate(segs):
                        meta = m_seg.group(1).strip()
                        quote = clean_owner_text_full(m_seg.group(2))
                        on_hint = flat(m_seg.group(3) or "")
                        ptrs = extract_t3_ptrs(meta)
                        if not ptrs:
                            m_u = UUID_RE.search(meta)
                            if m_u:
                                ptrs = [("", m_u.group(1))]
                        d_hint = fmt_date(meta)
                        sig = (tuple(ptrs), d_hint if not ptrs else "", on_hint, quote)
                        if sig not in seen_blocks:
                            seen_blocks.add(sig)
                            has_legacy_quotes = True
                            asks.append({
                                "excerpt": quote,
                                "pending_lines": [quote],
                                "after_agent_section": False,
                                "ptrs": ptrs,
                                "said_raw": meta,
                                "off_t3": not bool(ptrs),
                                "date_hint": d_hint,
                                "reply_hint": on_hint,
                                "explicit_owner_quote": True,
                            })
                        # Capture shared-source additional quote joined by `and "..."` before the next `(meta):` segment
                        next_start = segs[s_i + 1].start() if s_i + 1 < len(segs) else len(line)
                        between = line[m_seg.end() : next_start]
                        for m_and in SHARED_SRC_AND_QUOTE_RE.finditer(between):
                            q_and = clean_owner_text_full(m_and.group(1))
                            h_and = flat(m_and.group(2) or "")
                            if not q_and:
                                continue
                            sig_a = (tuple(ptrs), d_hint if not ptrs else "", h_and, q_and)
                            if sig_a not in seen_blocks:
                                seen_blocks.add(sig_a)
                                asks.append({
                                    "excerpt": q_and,
                                    "pending_lines": [q_and],
                                    "after_agent_section": False,
                                    "ptrs": list(ptrs),
                                    "said_raw": meta,
                                    "off_t3": not bool(ptrs),
                                    "date_hint": d_hint,
                                    "reply_hint": h_and,
                                    "explicit_owner_quote": True,
                                })
                    pending.clear()
                    in_agent_section = False
                    continue
            m_legacy = LEGACY_OWNER_QUOTE_RE.match(line)
            if m_legacy and not from_comment:
                meta = m_legacy.group(1).strip()
                quote = clean_owner_text_full(m_legacy.group(2))
                ptrs = extract_t3_ptrs(meta)
                if not ptrs:
                    m_u = UUID_RE.search(meta)
                    if m_u:
                        ptrs = [("", m_u.group(1))]
                prev_date_hint = fmt_date(meta)
                prev_year_m = re.search(r"\b(20\d{2})\b", meta)
                prev_year = prev_year_m.group(1) if prev_year_m else ""
                reply_hint1 = _extract_legacy_reply_hint(meta)
                sig = (tuple(ptrs), meta.lower() if not ptrs else "", reply_hint1.lower(), quote)
                if sig not in seen_blocks:
                    seen_blocks.add(sig)
                    has_legacy_quotes = True
                    asks.append({
                        "excerpt": quote,
                        "pending_lines": [quote],
                        "after_agent_section": False,
                        "ptrs": ptrs,
                        "said_raw": meta,
                        "off_t3": not bool(ptrs),
                        "date_hint": prev_date_hint,
                        "reply_hint": reply_hint1,
                        "explicit_owner_quote": True,
                    })
                # Also capture additional dated/timed quotes on the same line (e.g. `. 07:18Z, on ...: "..."`)
                for m_tail in LEGACY_TAIL_QUOTE_RE.finditer(line[m_legacy.end():]):
                    meta2 = m_tail.group(1).strip()
                    quote2 = clean_owner_text_full(m_tail.group(2))
                    if not quote2:
                        continue
                    has_time = bool(re.search(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*Z?\b", meta2, re.I))
                    has_month = bool(re.search(
                        r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b",
                        meta2, re.I,
                    ))
                    ptrs2 = extract_t3_ptrs(meta2)
                    if not ptrs2:
                        m_u2 = UUID_RE.search(meta2)
                        if m_u2:
                            ptrs2 = [("", m_u2.group(1))]
                    if not (has_time or has_month or ptrs2 or fmt_date(meta2)):
                        continue
                    eff_meta2 = meta2
                    if has_month and not re.search(r"\b20\d{2}\b", eff_meta2) and prev_year:
                        eff_meta2 = f"{eff_meta2} {prev_year}"
                    elif not has_month and not fmt_date(eff_meta2) and prev_date_hint:
                        eff_meta2 = f"{prev_date_hint} {prev_year} {eff_meta2}".strip()
                    d_hint2 = fmt_date(eff_meta2) or prev_date_hint
                    if d_hint2:
                        prev_date_hint = d_hint2
                    reply_hint2 = _extract_legacy_reply_hint(meta2)
                    sig2 = (tuple(ptrs2), eff_meta2.lower() if not ptrs2 else "", reply_hint2.lower(), quote2)
                    if sig2 not in seen_blocks:
                        seen_blocks.add(sig2)
                        asks.append({
                            "excerpt": quote2,
                            "pending_lines": [quote2],
                            "after_agent_section": False,
                            "ptrs": ptrs2,
                            "said_raw": eff_meta2,
                            "off_t3": not bool(ptrs2),
                            "date_hint": d_hint2,
                            "reply_hint": reply_hint2,
                            "explicit_owner_quote": True,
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

    Shared with `unread_results.py`. Checks the quoted line itself for a numbered heading BEFORE scanning
    upward, scans across blank lines for `#` / bold headings, and stops at unnumbered bold headings.
    """
    idx = _locate_quote_in_assistant(assistant_text, quoted_text, start_hint)
    if idx < 0:
        return "", None, ""
    line_start = assistant_text.rfind("\n", 0, idx) + 1
    before_lines = assistant_text[:line_start].splitlines()
    raw_end = min(len(assistant_text), idx + max(len(quoted_text), 1))
    nl_after = assistant_text.find("\n", raw_end)
    quoted_end = nl_after if nl_after >= 0 else len(assistant_text)
    quote_block = assistant_text[line_start:quoted_end]
    q_lines = quote_block.splitlines()
    bounded_q_lines: list[str] = []
    for i_ln, ql in enumerate(q_lines):
        if i_ln > 0 and (not ql.strip() or re.match(r"^(?:#{1,4}\s+|\*\*\d{1,3}\.)", ql.strip())):
            break
        bounded_q_lines.append(ql)
    quote_block = "\n".join(bounded_q_lines)

    # 1. Check the quoted line itself FIRST so quoting heading "16. ..." never climbs upward to "14. ..." (3-astra-1)
    first_q = quote_block.splitlines()[0].strip() if quote_block else ""
    m_qhead = re.match(r"^(?:#{1,4}\s+|\*\*|[-*]\s+\*\*)?(\d{1,3})\.(?:\s|$)", first_q)
    if m_qhead:
        return quote_block.splitlines()[0], int(m_qhead.group(1)), quote_block
    if re.match(r"^(?:#{1,4}\s+|\*\*[^*]+\*\*\s*$)", first_q):
        return quote_block.splitlines()[0], None, quote_block

    # 2. Scan upward across blank lines to the nearest enclosing heading (stopping at unnumbered bold headings too!)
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
        if re.match(r"^#{1,4}\s+", s) or re.match(r"^\*\*[^*]+\*\*\s*$", s):
            heading_line = ln
            break
        if not seen_blank and re.match(r"^[-*]\s+\*\*", s):
            heading_line = ln
            break
    return heading_line, heading_num, quote_block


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
    return qtxt


NUMBERED_ITEM = re.compile(r"^(?:#{1,4}[ \t]+)?(?:[-*][ \t]+)?(?:\*\*)?(\d+)\.(?:\*\*)?[ \t]+", re.M)


def _extract_numbered_item_from_text(asst_text: str, num: int) -> str:
    for match in NUMBERED_ITEM.finditer(asst_text):
        if int(match[1]) != num:
            continue
        body = asst_text[match.end():]
        boundary = re.search(r"^#{1,4}[ \t]+", body, re.M)
        following = NUMBERED_ITEM.search(body)
        end = min((m.start() for m in (following, boundary) if m), default=len(body))
        return _strip_md_emphasis(body[:end])
    return ""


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
        return hint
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


def _chronological_next_replies(
    next_replies: list[dict],
    *,
    after_ts: str | None = None,
    limit: int = 2,
) -> list[dict]:
    """Return the next 1-2 chronological non-`Sources:` assistant replies after a question (no word-overlap guessing)."""
    out: list[dict] = []
    for r in next_replies or []:
        ts = str(r.get("created_at") or "")
        if after_ts and ts and ts <= after_ts:
            continue
        txt = str(r.get("text") or "").strip()
        if not txt or txt.lower().startswith("sources:"):
            continue
        snip = clip(_strip_md_emphasis(txt), 240)
        if not snip:
            continue
        dt = fs.parse_time(ts)
        t_lbl = dt.astimezone(timezone.utc).strftime("%-d %b %H:%MZ") if dt else fmt_date(ts)
        out.append({"time": t_lbl, "ts": ts, "snippet": snip, "full_text": flat(txt)})
        if len(out) >= limit:
            break
    return out


def _sort_asks_chronologically(asks: list[dict]) -> list[dict]:
    """Sort asks by actual date/time when known, preserving board document order when same-day time is unknown."""
    if len(asks) <= 1:
        return asks
    # Stable insertion sort comparing pairs only when both have comparable timestamps/dates
    ordered = list(asks)
    for i in range(1, len(ordered)):
        cur = ordered[i]
        j = i - 1
        while j >= 0:
            prev = ordered[j]
            c_d, c_t = cur.get("sort_date") or "", cur.get("sort_time") or ""
            p_d, p_t = prev.get("sort_date") or "", prev.get("sort_time") or ""
            if not c_d or not p_d:
                break
            if c_d < p_d:
                ordered[j + 1] = prev
                j -= 1
            elif c_d == p_d and c_t and p_t and c_t < p_t:
                ordered[j + 1] = prev
                j -= 1
            else:
                break
        ordered[j + 1] = cur
    return ordered


def _classify_unanswered(
    mid: str,
    next_map: dict[str, list[dict]],
    looked_up_mids: set[str] | None,
    *,
    after_ts: str | None = None,
) -> tuple[bool, bool, list[dict]]:
    """Single rule: `[OPEN — no answer yet]` ONLY when `mid` is known, was looked up in T3, and zero replies of Main follow.
    In every other case returns `(False, True, next_replies)` so the caller prints `[not linked, judge from these]`."""
    if not mid or looked_up_mids is None or mid not in looked_up_mids:
        return False, True, []
    nxt = _chronological_next_replies(next_map.get(mid) or [], after_ts=after_ts)
    if nxt:
        return False, True, nxt
    return True, False, []


def _readable_plane_state(pe: dict | None, states_map: dict[str, str] | None = None) -> tuple[str, str]:
    """Return `(raw_state_id_or_name, human_readable_state_name)`."""
    if not isinstance(pe, dict):
        return "", ""
    raw = pe.get("state")
    if isinstance(raw, dict):
        sid = str(raw.get("id") or raw.get("name") or "")
        sname = flat(raw.get("name") or "")
        return sid, sname
    s_raw = str(raw or "").strip()
    sname = flat(pe.get("state_name") or "")
    if not sname and s_raw and states_map:
        sname = flat(states_map.get(s_raw) or "")
    if not sname and s_raw and not UUID_RE.fullmatch(s_raw):
        sname = s_raw
    return s_raw, sname


def build_board_context(
    key: str,
    plane_entry: dict | None,
    t3_messages: dict[str, dict],
    unread_items: list[dict],
    links_map: dict[str, dict],
    prev_asst_by_msg: dict[str, list[str]] | None = None,
    next_asst_by_msg: dict[str, list[dict]] | None = None,
    looked_up_mids: set[str] | None = None,
    states_map: dict[str, str] | None = None,
    plane_item_error: str = "",
) -> dict:
    """Assemble first ask, all ask changes, and chronological Q&A for one board key (zero word-overlap guessing)."""
    parsed = parse_plane_description(
        str((plane_entry or {}).get("description_html") or ""),
        (plane_entry or {}).get("comments") or [],
    )
    asks = parsed["asks"]
    plane_answered = parsed["answered"]

    # Collect ONLY explicitly linked unread-results items (tagged in links_map or carrying literal `key`)
    linked_ur: list[dict] = []
    for it in unread_items:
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

    # Enrich each Plane Said: block with real author check, exact UTC date/time, and T3 prose filtering
    enriched_owner_asks: list[dict] = []
    agent_filed_notes: list[str] = []
    for block in asks:
        best_ts = ""
        best_mid = ""
        fallback_text = ""
        raw_t3_texts: list[str] = []
        ptr_dates_ordered: list[tuple[str, str]] = []
        any_t3_row = False
        any_t3_owner = False
        for _tid, mid in block["ptrs"]:
            row = t3_messages.get(mid)
            if row:
                any_t3_row = True
                if row.get("is_owner", False):
                    any_t3_owner = True
                ts = str(row.get("created_at") or "")
                d_lbl = fmt_date(ts)
                if d_lbl:
                    ptr_dates_ordered.append((ts, d_lbl))
                rtxt = clean_owner_text_full(str(row.get("text") or ""))
                if rtxt:
                    raw_t3_texts.append(rtxt)
                if not best_ts or (ts and ts < best_ts):
                    best_ts = ts
                    best_mid = mid
                    fallback_text = rtxt
            elif not best_mid:
                best_mid = mid

        # Filter pending lines against T3 message text whenever a T3 message is available (removes agent prose before Said:!)
        raw_excerpt = block["excerpt"]
        if raw_t3_texts and block.get("pending_lines") and not block.get("explicit_owner_quote"):
            joined_t3_norm = _norm_full(" ".join(raw_t3_texts))
            matched_lines = []
            for pl in block["pending_lines"]:
                probe = re.sub(r"^\[on:[^\]]*\]\s*", "", pl).strip() or pl
                pn = _norm_full(probe)
                if pn and (pn[:40] in joined_t3_norm or pl.startswith("[on:")):
                    matched_lines.append(pl)
            if matched_lines:
                raw_excerpt = flat(" ".join(matched_lines))
            elif block.get("after_agent_section") and fallback_text:
                raw_excerpt = fallback_text
        full_excerpt = flat(raw_excerpt or fallback_text)
        if not full_excerpt:
            continue

        # Author check (3-opus-1 / 3-astra-2): never quote agent/Coordinator notes or non-owner T3 messages as Michael's words!
        said_raw = str(block.get("said_raw") or "")
        is_relayed = bool(RELAYED_PREFIX_RE.match(full_excerpt))
        is_not_owner = bool(
            NOT_OWNER_PREFIX_RE.match(full_excerpt)
            or (block.get("off_t3") and OFF_T3_AGENT_RE.match(said_raw))
            or (any_t3_row and not any_t3_owner and not block.get("explicit_owner_quote") and not is_relayed)
        )
        if is_not_owner:
            agent_filed_notes.append(clip(full_excerpt, 240))
            continue

        ptr_dates_ordered.sort(key=lambda x: x[0])
        distinct_dates = list(dict.fromkeys(d for _, d in ptr_dates_ordered))
        date_str = ", ".join(distinct_dates) if distinct_dates else (block.get("date_hint") or "")
        if best_ts:
            dt_b = fs.parse_time(best_ts)
            if dt_b is not None:
                u_b = dt_b.astimezone(timezone.utc)
                s_date, s_time = u_b.strftime("%Y-%m-%d"), u_b.strftime("%H:%M:%S")
            else:
                s_date, s_time = parse_meta_datetime(said_raw)
        else:
            s_date, s_time = parse_meta_datetime(said_raw)

        best_row = t3_messages.get(best_mid) if best_mid else None
        full_excerpt_unclipped = flat(raw_excerpt or (clean_owner_text_full(str(best_row.get("text") or "")) if best_row else fallback_text))
        rec = {
            "date": date_str,
            "ts": best_ts,
            "sort_date": s_date,
            "sort_time": s_time,
            "said_raw": said_raw,
            "msg_id": best_mid,
            "ptrs": [mid for _, mid in block["ptrs"]],
            "full_text": full_excerpt_unclipped,
            "text": clip(full_excerpt, 1500),
            "off_t3": block["off_t3"],
            "reply_hint": block.get("reply_hint") or "",
            "relayed": is_relayed,
        }
        rt = resolve_reply_target(rec, t3_messages, prev_asst_by_msg or {}, board_title=board_title)
        if rt:
            rec["replied_to"] = rt
        enriched_owner_asks.append(rec)

    enriched_asks = _sort_asks_chronologically(enriched_owner_asks)

    first_ask = enriched_asks[0] if enriched_asks else None
    qa_entries: list[dict] = []
    seen_ur_ids: set[str] = set()
    seen_qa_keys: set[tuple[str, str]] = set()
    next_map = next_asst_by_msg or {}

    # Count asks sharing each message ID so a single tagged answer is never stolen by an unrelated ask in the same message
    asks_per_mid: dict[str, int] = {}
    for _a in enriched_asks:
        for _m in set(_a.get("ptrs") or []):
            asks_per_mid[_m] = asks_per_mid.get(_m, 0) + 1

    def _is_multi_part_excerpt(full_t3: str, excerpt: str) -> bool:
        if not full_t3:
            return False
        norm_full = _norm_full(full_t3)
        norm_ex = _norm_full(excerpt)
        if not norm_ex:
            return bool(
                full_t3.count("?") >= 2
                or len([ln for ln in full_t3.splitlines() if ln.strip()]) >= 2
                or re.search(r"[.?!]\s+\S", full_t3)
            )
        if norm_full == norm_ex:
            return False
        # Board quoted a strict subset of a longer/multi-part message (even single-line 'Does X and how big is Y?')
        return bool(
            len(norm_full) > len(norm_ex) + 8
            or full_t3.count("?") >= 2
            or len([ln for ln in full_t3.splitlines() if ln.strip()]) >= 2
            or re.search(r"[.?!]\s+\S", full_t3)
        )

    # Greedy best-overlap pairing for question asks sharing a message ID (or when multiple tagged answers exist, or board quotes a passage of a multi-question message)
    pre_matched_ur: dict[int, dict] = {}
    pair_cands: list[tuple[int, str, int, str, dict]] = []
    for a_idx, ask_rec in enumerate(enriched_asks):
        ask_full = ask_rec.get("full_text") or ask_rec["text"]
        if not is_owner_question(ask_full):
            continue
        ask_kw = _content_tokens(RE_QUOTE_STRIP.sub("", ask_full))
        for mid in ask_rec.get("ptrs") or []:
            cands = linked_ur_by_mid.get(mid) or []
            if not cands:
                continue
            full_t3 = clean_owner_text_full(str((t3_messages.get(mid) or {}).get("text") or ""))
            is_partial_excerpt = _is_multi_part_excerpt(full_t3, ask_full)
            if asks_per_mid.get(mid, 0) > 1 or len(cands) > 1 or is_partial_excerpt:
                for it in cands:
                    ov = len(ask_kw & _content_tokens(f"{it.get('title') or ''} {it.get('request') or ''}"))
                    if ov >= 1:
                        pair_cands.append((ov, str(it.get("updated_at") or ""), a_idx, str(it.get("id") or ""), it))
    # Detect strict top-score ties for the same answer across multiple asks (leave tied answer on its own Q&A line instead of guessing)
    top_by_ur: dict[str, tuple[int, set[int]]] = {}
    for ov, _uts, a_idx, uid, _it in pair_cands:
        prev_top = top_by_ur.get(uid)
        if prev_top is None or ov > prev_top[0]:
            top_by_ur[uid] = (ov, {a_idx})
        elif ov == prev_top[0]:
            prev_top[1].add(a_idx)
    tied_ur_ids = {uid for uid, (_ov, idxs) in top_by_ur.items() if len(idxs) > 1}
    pair_cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
    used_ur_pre: set[str] = set()
    for _ov, _uts, a_idx, uid, it in pair_cands:
        if uid in tied_ur_ids or a_idx in pre_matched_ur or uid in used_ur_pre:
            continue
        pre_matched_ur[a_idx] = it
        used_ur_pre.add(uid)

    def _find_linked_answer(ask_idx: int, ask_rec: dict) -> tuple[str | None, str | None, bool, str | None]:
        """Link ONLY via explicitly tagged `linked_ur` or exact `Elsewhere:` equality (zero word-overlap guessing across boards).
        Returns `(clipped_answer, full_answer, is_open, open_ts)`."""
        ask_full = ask_rec.get("full_text") or ask_rec["text"]
        chosen = pre_matched_ur.get(ask_idx)
        if chosen is not None and str(chosen.get("id") or "") not in seen_ur_ids:
            seen_ur_ids.add(str(chosen.get("id") or ""))
            lrec = links_map.get(str(chosen.get("id") or "")) or {}
            res = flat(chosen.get("result"))
            if is_unanswered_result(res, bool(lrec.get("open_question"))):
                return None, None, True, str(chosen.get("updated_at") or "")
            return clip(res, 420), res, False, None
        for mid in ask_rec.get("ptrs") or []:
            cands = [it for it in (linked_ur_by_mid.get(mid) or []) if str(it.get("id") or "") not in seen_ur_ids]
            if not cands:
                continue
            full_t3 = clean_owner_text_full(str((t3_messages.get(mid) or {}).get("text") or ""))
            is_partial_excerpt = _is_multi_part_excerpt(full_t3, ask_full)
            # Only attach directly when this is the sole ask on this board for `mid`, there is a single tagged candidate, AND it is not a partial excerpt of a multi-question message
            if asks_per_mid.get(mid, 0) == 1 and len(cands) == 1 and not is_partial_excerpt:
                chosen = cands[0]
                seen_ur_ids.add(str(chosen.get("id") or ""))
                lrec = links_map.get(str(chosen.get("id") or "")) or {}
                res = flat(chosen.get("result"))
                if is_unanswered_result(res, bool(lrec.get("open_question"))):
                    return None, None, True, str(chosen.get("updated_at") or "")
                return clip(res, 420), res, False, None
        # Exact normalized equality ONLY for Plane `Elsewhere: <part> => answered: <words>`
        ask_norm = _norm_full(ask_full)
        for ans in plane_answered:
            if _norm_full(ans["part"]) == ask_norm and ask_norm:
                full_a = flat(ans["answer"])
                return clip(full_a, 420), full_a, False, None
        return None, None, True, None

    if first_ask and is_owner_question(first_ask["full_text"]):
        f_ans, f_full_ans, f_open, f_open_ts = _find_linked_answer(0, first_ask)
        if f_ans:
            first_ask = {**first_ask, "answer": f_ans, "full_answer": f_full_ans or f_ans}
        elif f_open:
            f_mid = first_ask.get("msg_id") or ""
            c_open, c_unlinked, f_nxt = _classify_unanswered(f_mid, next_map, looked_up_mids, after_ts=f_open_ts)
            first_ask = {**first_ask, "open": c_open, "unlinked": c_unlinked, "next_replies": f_nxt}

    ask_updates: list[dict] = []
    for a_idx, ask in enumerate(enriched_asks[1:], 1):
        is_question = is_owner_question(ask["full_text"])
        ans_text, full_ans_text, is_open, open_ts = _find_linked_answer(a_idx, ask) if is_question else (None, None, False, None)
        if is_question:
            q_key = (ask.get("msg_id") or "", ask["full_text"])
            if q_key not in seen_qa_keys:
                seen_qa_keys.add(q_key)
                mid_q = ask.get("msg_id") or ""
                if is_open and not ans_text:
                    c_open, c_unlinked, nxt_replies = _classify_unanswered(mid_q, next_map, looked_up_mids, after_ts=open_ts)
                else:
                    c_open, c_unlinked, nxt_replies = False, False, []
                qa_entries.append({
                    "ts": ask.get("ts") or "",
                    "date": ask.get("date") or "",
                    "question": clip(ask["full_text"], 1500),
                    "full_question": ask["full_text"],
                    "answer": ans_text,
                    "full_answer": full_ans_text or ans_text,
                    "next_replies": nxt_replies,
                    "open": c_open,
                    "unlinked": c_unlinked,
                    "msg_id": mid_q,
                })
        else:
            ask_updates.append(ask)

    # Add remaining explicitly linked unread-results Q&A entries (from `unread-results sync`, both unread and seen!)
    for it in sorted(linked_ur, key=lambda x: (str(x.get("asked_at") or ""), str(x.get("id") or ""))):
        uid = str(it.get("id") or "")
        if uid in seen_ur_ids:
            continue
        req = flat(it.get("request"))
        if req.lower().startswith("saved update from "):
            continue
        # Only include as an owner Q&A when the linked item came from an owner message or was explicitly marked as a question
        am = str(it.get("asked_message_id") or "")
        am_row = t3_messages.get(am) if am else None
        if am_row is not None and not am_row.get("is_owner", True):
            continue
        res = flat(it.get("result"))
        lrec = links_map.get(uid) or {}
        is_open = is_unanswered_result(res, bool(lrec.get("open_question")))
        raw_q = req or flat(it.get("title"))
        if first_ask and am and am in (first_ask.get("ptrs") or []) and raw_q == first_ask["full_text"]:
            continue
        q_key = (am, raw_q)
        if q_key in seen_qa_keys:
            continue
        seen_qa_keys.add(q_key)
        seen_ur_ids.add(uid)
        asked_at = str(it.get("asked_at") or "")
        q_txt = clip(raw_q, 600)
        open_ts = str(it.get("updated_at") or "") if is_open else None
        if is_open:
            c_open, c_unlinked, nxt_replies = _classify_unanswered(am, next_map, looked_up_mids, after_ts=open_ts)
        else:
            c_open, c_unlinked, nxt_replies = False, False, []
        qa_entries.append({
            "ts": asked_at,
            "date": fmt_date(asked_at),
            "question": q_txt,
            "full_question": raw_q,
            "answer": None if is_open else clip(res, 420),
            "full_answer": None if is_open else res,
            "next_replies": nxt_replies,
            "open": c_open,
            "unlinked": c_unlinked,
            "msg_id": am,
        })

    qa_entries.sort(key=lambda x: (x.get("ts") or "9999", x.get("msg_id") or ""))

    raw_state, state_name = _readable_plane_state(plane_entry, states_map)
    return {
        "key": key,
        "title": board_title,
        "state": raw_state,
        "state_name": state_name,
        "missing_plane": plane_entry is None,
        "plane_item_error": str(plane_item_error or ""),
        "first_ask": first_ask,
        "ask_updates": ask_updates,
        "agent_filed_note": agent_filed_notes[0] if (not first_ask and agent_filed_notes) else None,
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
            raw_t = str(row.get("text") or "")
            txt = clean_owner_text(raw_t)
            full_txt = clean_owner_text_full(raw_t)
            if txt:
                is_relayed = bool(not row.get("is_owner", True) or RELAYED_PREFIX_RE.match(txt))
                asks.append({
                    "date": fmt_date(row.get("created_at")),
                    "ts": str(row.get("created_at") or ""),
                    "msg_id": mid,
                    "full_text": full_txt,
                    "text": clip(txt, 1500),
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
        "agent_filed_note": None,
        "qa": [],
    }


def _first_ask_status_suffix(first: dict, *, inline: bool = False) -> str:
    if first.get("answer"):
        ans = first.get("full_answer") or first["answer"]
        return f" -> {ans}"
    if first.get("unlinked"):
        replies = first.get("next_replies") or []
        if replies:
            r_bits = "; ".join(f'({r["time"]}) "{r["snippet"]}"' for r in replies)
            if inline:
                return f" [not linked, judge from these: {r_bits}]"
            return f" -> [not linked, judge from these] Main replied after: {r_bits}"
        return " [not linked, judge from these — no message ID looked up]"
    if first.get("open"):
        return " [OPEN — no answer yet]"
    return ""


def _is_duplicate_of_first(first: dict | None, upd: dict) -> bool:
    if not first or (upd.get("full_text") or upd["text"]) != (first.get("full_text") or first["text"]):
        return False
    # Keep distinct-source, distinct-date, distinct-time, or distinct-choice approvals (including pointerless legacy approvals)
    if upd.get("msg_id") and first.get("msg_id") and upd["msg_id"] != first["msg_id"]:
        return False
    if (upd.get("date") or "") != (first.get("date") or ""):
        return False
    if (upd.get("sort_time") or "") != (first.get("sort_time") or ""):
        return False
    if (upd.get("replied_to") or "") != (first.get("replied_to") or ""):
        return False
    if (upd.get("reply_hint") or "").lower() != (first.get("reply_hint") or "").lower():
        return False
    if not upd.get("msg_id") and not first.get("msg_id"):
        if (upd.get("said_raw") or "").lower() != (first.get("said_raw") or "").lower():
            return False
    return True


def format_context_block(
    contexts: list[dict],
    plane_error: str | None = None,
    *,
    seen_keys: set[str] | None = None,
) -> list[str]:
    """Multi-line context block for Waits for the owner (cards & gates) — prints each subject in full once."""
    if not contexts:
        return ["Owner context (for writer only — none on record; explain in one sentence why he hears of this)"]
    lines: list[str] = []
    for ctx in contexts:
        key = ctx.get("key") or ""
        label = f"Owner context ({key}):" if key else "Owner context:"
        if seen_keys is not None and key:
            if key in seen_keys:
                lines.append(f"{label} same subject as above.")
                continue
            seen_keys.add(key)
        if ctx.get("missing_plane"):
            eff_err = ctx.get("plane_item_error") or plane_error
            reason = f"Plane unreachable: {eff_err}" if eff_err else "board item not found in Plane"
            lines.append(f"{label} none on record ({reason}; writer: explain why he hears of this)")
            continue
        state_name = flat(ctx.get("state_name") or "")
        first = ctx.get("first_ask")
        updates = ctx.get("ask_updates") or []
        qa = ctx.get("qa") or []
        if not first and not qa:
            st_bit = f"State: {state_name}; " if state_name else ""
            if ctx.get("agent_filed_note"):
                lines.append(f"{label} {st_bit}none of his words on record (filed by agent: {ctx['agent_filed_note']}; writer: explain why he hears of this)")
            else:
                lines.append(f"{label} {st_bit}none on record (no Said: pointer on board item; writer: explain why he hears of this)")
            continue
        lines.append(label)
        if state_name:
            lines.append(f"- State: {state_name}")
        if first:
            d = f" ({first['date']})" if first.get("date") else ""
            ans_s = _first_ask_status_suffix(first, inline=False)
            if first.get("replied_to"):
                lines.append(f'- In reply to: "{first["replied_to"]}"')
            if first.get("relayed"):
                lines.append(f'- Relayed ask{d} (not his own typed words): {first.get("full_text") or first["text"]}{ans_s}')
            else:
                lines.append(f'- First ask{d}: "{first.get("full_text") or first["text"]}"{ans_s}')
        for upd in updates:
            if _is_duplicate_of_first(first, upd):
                continue
            d = f" ({upd['date']})" if upd.get("date") else ""
            if upd.get("replied_to"):
                lines.append(f'- Updated ask{d} (in reply to "{upd["replied_to"]}"): "{upd.get("full_text") or upd["text"]}"')
            else:
                lines.append(f'- Updated ask{d}: "{upd.get("full_text") or upd["text"]}"')
        open_qs = [q for q in qa if q.get("open") and not q.get("answer")]
        unlinked_qs = [q for q in qa if q.get("unlinked") and not q.get("answer")]
        ans_qs = [q for q in qa if q.get("answer")]
        for q in open_qs:
            d = f" {q['date']}" if q.get("date") else ""
            lines.append(f'- [OPEN — no answer yet] Asked{d}: "{q.get("full_question") or q["question"]}"')
        for q in unlinked_qs:
            d = f" {q['date']}" if q.get("date") else ""
            replies = q.get("next_replies") or []
            if replies:
                r_bits = "; ".join(f'({r["time"]}) "{r["snippet"]}"' for r in replies)
                lines.append(f'- [not linked, judge from these] Asked{d}: "{q.get("full_question") or q["question"]}" -> Main replied after: {r_bits}')
            else:
                lines.append(f'- [not linked, judge from these — no message ID looked up] Asked{d}: "{q.get("full_question") or q["question"]}"')
        for q in ans_qs:
            d = f" {q['date']}" if q.get("date") else ""
            lines.append(f'- Asked{d}: "{q.get("full_question") or q["question"]}" -> {q.get("full_answer") or q["answer"]}')
    return lines


def format_context_inline(
    contexts: list[dict],
    plane_error: str | None = None,
    *,
    seen_keys: set[str] | None = None,
) -> str:
    """One indented line for bullet items (PRs, threads, jobs, notes, unread items) — prints each subject in full once."""
    if not contexts:
        return "  Owner context (for writer only — none on record; explain in one sentence why he hears of this)"
    parts: list[str] = []
    for ctx in contexts:
        key = ctx.get("key") or ""
        tag = f"({key})" if key else ""
        if seen_keys is not None and key:
            if key in seen_keys:
                parts.append(f"{tag} same subject as above.".strip())
                continue
            seen_keys.add(key)
        if ctx.get("missing_plane"):
            eff_err = ctx.get("plane_item_error") or plane_error
            reason = "Plane unreachable" if eff_err else "not found in Plane"
            parts.append(f"{tag} none on record ({reason}; writer: explain why he hears of this)".strip())
            continue
        state_name = flat(ctx.get("state_name") or "")
        first = ctx.get("first_ask")
        updates = ctx.get("ask_updates") or []
        qa = ctx.get("qa") or []
        if not first and not qa:
            st_bit = f"State: {state_name}; " if state_name else ""
            if ctx.get("agent_filed_note"):
                parts.append(f"{tag} {st_bit}none of his words on record (filed by agent: {ctx['agent_filed_note']}; writer: explain why he hears of this)".strip())
            else:
                parts.append(f"{tag} {st_bit}none on record (no Said: pointer; writer: explain why he hears of this)".strip())
            continue
        segs: list[str] = []
        if state_name:
            segs.append(f"State: {state_name}")
        if first:
            d = f" ({first['date']})" if first.get("date") else ""
            rt = f' (in reply to "{first["replied_to"]}")' if first.get("replied_to") else ""
            st_s = _first_ask_status_suffix(first, inline=True)
            if first.get("relayed"):
                segs.append(f'Relayed ask{d}: {first.get("full_text") or first["text"]}{st_s}')
            else:
                segs.append(f'First ask{d}{rt}: "{first.get("full_text") or first["text"]}"{st_s}')
        for upd in updates:
            if _is_duplicate_of_first(first, upd):
                continue
            d = f" ({upd['date']})" if upd.get("date") else ""
            rt_u = f' (in reply to "{upd["replied_to"]}")' if upd.get("replied_to") else ""
            segs.append(f'Updated{d}{rt_u}: "{upd.get("full_text") or upd["text"]}"')
        if qa:
            open_qs = [q for q in qa if q.get("open") and not q.get("answer")]
            unlinked_qs = [q for q in qa if q.get("unlinked") and not q.get("answer")]
            ans_qs = [q for q in qa if q.get("answer")]
            qa_bits = []
            for q in open_qs + unlinked_qs + ans_qs:
                d = f"{q['date']} " if q.get("date") else ""
                if q.get("open") and not q.get("answer"):
                    qa_bits.append(f'[OPEN {d}"{q.get("full_question") or q["question"]}"]')
                elif q.get("unlinked") and not q.get("answer"):
                    replies = q.get("next_replies") or []
                    if replies:
                        r_bits = "; ".join(
                            f'({r["time"]}) "{r["snippet"]}"'
                            for r in replies
                        )
                        qa_bits.append(f'[not linked, judge from these: {d}"{q.get("full_question") or q["question"]}" -> {r_bits}]')
                    else:
                        qa_bits.append(f'[not linked, judge from these — no message ID looked up: {d}"{q.get("full_question") or q["question"]}"]')
                else:
                    qa_bits.append(f'[{d}"{q.get("full_question") or q["question"]}" -> {q.get("full_answer") or q["answer"]}]')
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
    """Bulk-fetch `(id, sequence_id, name, updated_at, description_html)` for indexed projects in ONE request per project."""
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
    states_map: dict[str, str] = dict(cache.get("states") or {})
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
                    if not states_map:
                        sst, sdata, _sra = _http_get_json(
                            conn,
                            f"{base_path}/api/v1/workspaces/{urllib.parse.quote(workspace, safe='')}/projects/{urllib.parse.quote(pid, safe='')}/states/",
                            headers,
                        )
                        if sst == 200:
                            srows = sdata.get("results", sdata) if isinstance(sdata, dict) else (sdata if isinstance(sdata, list) else [])
                            for sr in srows:
                                if isinstance(sr, dict) and sr.get("id") and sr.get("name"):
                                    states_map[str(sr["id"])] = str(sr["name"])
                    cursor = None
                    seen_cursors: set[str] = set()
                    while True:
                        q = {"per_page": 1000, "fields": "id,sequence_id,name,updated_at,state,description_html"}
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
                            raw_st = r.get("state")
                            if isinstance(raw_st, dict):
                                state_val = str(raw_st.get("id") or raw_st.get("name") or "")
                                state_name = str(raw_st.get("name") or "")
                            else:
                                state_val = str(raw_st or "")
                                state_name = states_map.get(state_val, "") if state_val else ""
                            has_desc = "description_html" in r
                            index[k] = {"id": iid, "project": pid, "name": name, "updated_at": upd, "state": state_val, "state_name": state_name, "has_desc": has_desc}
                            if has_desc:
                                prev = items_cache.get(k) if isinstance(items_cache.get(k), dict) else {}
                                prev_comments = prev.get("comments") if prev.get("comments_for_updated_at") == upd else None
                                items_cache[k] = {
                                    "key": k,
                                    "id": iid,
                                    "project": pid,
                                    "name": name,
                                    "updated_at": upd,
                                    "state": state_val,
                                    "state_name": state_name,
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

    if index or projects != cache.get("projects") or states_map != cache.get("states"):
        cache["projects"] = projects
        if states_map:
            cache["states"] = states_map
        cache["items"] = items_cache
        if index:
            cache["active_titles"] = _build_active_titles_list(index, limit=100)
            cache["fetched_at"] = now_ts
        save_err = save_plane_cache(cache_path, cache)
        if save_err:
            errors.append(save_err)

    return {
        "index": index,
        "projects": projects,
        "states": states_map,
        "api_key": api_key,
        "error": "; ".join(errors) or None,
        "rate_limited": rate_limited,
    }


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


def save_active_decisions_to_cache(
    cache_path: Path,
    prev_shot: dict | None,
    entries: list[dict] | None,
) -> str | None:
    """Persist previous check-in's decision-number -> board-key map (using saved `board_keys` first, clearing when empty) for `unread-results sync`."""
    if not isinstance(prev_shot, dict):
        return None
    cache, load_err = load_plane_cache(cache_path)
    entries_by_run = {str(e["runId"]): e for e in (entries or []) if isinstance(e, dict) and e.get("runId")}
    allowed_projects = set((cache.get("projects") or {}).keys()) or None
    card_run_to_keys, url_to_keys = _index_cached_plane_refs(cache.get("items") or {})
    decisions: list[dict] = []
    for sn in prev_shot.get("needs") or []:
        if not isinstance(sn, dict) or not sn.get("n"):
            continue
        s_num = int(sn["n"])
        # Prefer board_keys saved directly on the check-in need (works even after the card closes!)
        s_ks: list[str] = [str(k) for k in (sn.get("board_keys") or []) if k]
        if not s_ks:
            s_raw = entries_by_run.get(str(sn.get("runId") or "")) or {}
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
            decisions.append({
                "n": s_num,
                "keys": s_ks,
                "text": clip(flat(sn.get("text") or sn.get("question")), 100),
            })
    if not decisions and not cache_path.is_file():
        return None
    cache["active_decisions"] = decisions
    errs: list[str] = [load_err] if load_err else []
    save_err = save_plane_cache(cache_path, cache)
    if save_err:
        errs.append(save_err)
    return "; ".join(errs) or None


def sync_plane_items(
    needed_keys: set[str],
    cache_path: Path,
    prefetched: dict | None = None,
    priority_keys: set[str] | None = None,
    *,
    item_errors_out: dict[str, str] | None = None,
    global_errors_out: list[str] | None = None,
) -> tuple[dict[str, dict], str | None]:
    """Ensure `needed_keys` are up-to-date in `plane-context-cache.json` without exceeding Plane's 60 req/min limit."""
    cache, cache_err = load_plane_cache(cache_path)
    items_cache: dict[str, dict] = dict(cache.get("items") or {})
    states_map: dict[str, str] = dict((prefetched or {}).get("states") or cache.get("states") or {})
    if not _plane_enabled() or not needed_keys:
        if cache_err and global_errors_out is not None:
            global_errors_out.append(cache_err)
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, cache_err

    pre = prefetched or {}
    index = pre.get("index") or {}
    err = "; ".join(x for x in (cache_err, pre.get("error")) if x) or None
    if err and global_errors_out is not None:
        global_errors_out.append(err)
    if pre.get("rate_limited"):
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, err
    api_key = pre.get("api_key")
    if not api_key and not pre.get("error"):
        api_key, key_err = _plane_api_key()
        if key_err:
            err = "; ".join(x for x in (err, key_err) if x) or None
            if global_errors_out is not None:
                global_errors_out.append(key_err)
    if not api_key:
        return {k: items_cache[k] for k in needed_keys if k in items_cache}, err

    known_projects = set((pre.get("projects") or cache.get("projects") or {}).keys())
    now_ts = time.time()
    prio = priority_keys or set()
    need_work_item: list[str] = []
    need_comments: list[str] = []
    for k in sorted(needed_keys, key=lambda x: (0 if x in prio else 1, x)):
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
        elif now_ts - float(cached.get("fetched_at") or 0.0) > 120.0:
            need_work_item.append(k)

    max_extra_calls = 20
    work_batch = need_work_item[:max_extra_calls]
    comment_batch = need_comments[: max(0, max_extra_calls - len(work_batch))]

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
            c_msg = f"connect: {clip(str(exc), 100)}"
            fetch_errors.append(c_msg)
            if global_errors_out is not None:
                global_errors_out.append(c_msg)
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
                            m429 = f"Plane HTTP 429 rate-limited{ra}"
                            fetch_errors.append(m429)
                            if global_errors_out is not None:
                                global_errors_out.append(m429)
                            break
                        if st != 200 or not isinstance(it, dict):
                            kerr = f"{k}: HTTP {st}"
                            fetch_errors.append(kerr)
                            if item_errors_out is not None:
                                item_errors_out[k] = kerr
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
                                    m429 = f"Plane HTTP 429 rate-limited{ra}"
                                    fetch_errors.append(m429)
                                    if global_errors_out is not None:
                                        global_errors_out.append(m429)
                                elif cst == 200:
                                    crows = cdata.get("results", cdata) if isinstance(cdata, dict) else (cdata if isinstance(cdata, list) else [])
                                    comments = [
                                        {"id": str(c.get("id") or ""), "created_at": str(c.get("created_at") or ""), "comment_html": str(c.get("comment_html") or "")}
                                        for c in crows if isinstance(c, dict) and "said:" in str(c.get("comment_html") or "").lower()
                                    ]
                                    comments_checked_for = upd
                        raw_st = it.get("state")
                        if isinstance(raw_st, dict):
                            st_val = str(raw_st.get("id") or raw_st.get("name") or "")
                            st_name = str(raw_st.get("name") or "")
                        else:
                            st_val = str(raw_st or "")
                            st_name = states_map.get(st_val, "") if st_val else ""
                        items_cache[k] = {
                            "key": k,
                            "id": str(it.get("id") or ""),
                            "project": str(it.get("project") or ""),
                            "name": str(it.get("name") or ""),
                            "updated_at": upd,
                            "state": st_val,
                            "state_name": st_name,
                            "description_html": desc_html,
                            "comments": comments,
                            "comments_for_updated_at": comments_checked_for or upd,
                            "fetched_at": now_ts,
                        }
                    except (OSError, http.client.HTTPException, ValueError) as exc:
                        kerr = f"{k}: {clip(str(exc), 80)}"
                        fetch_errors.append(kerr)
                        if item_errors_out is not None:
                            item_errors_out[k] = kerr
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
        if not fetch_errors:
            cache["fetched_at"] = now_ts
        save_err = save_plane_cache(cache_path, cache)
        if save_err:
            fetch_errors.append(save_err)

    combined_err = "; ".join(x for x in [err, ", ".join(fetch_errors[:3])] if x) or None
    return {k: items_cache[k] for k in needed_keys if k in items_cache}, combined_err


def load_unread_store_and_links(unread_state_path: Path) -> tuple[list[dict], dict[str, dict], list[str]]:
    """Load unread-results store + sibling `.links.json`, surfacing read/parse errors."""
    items: list[dict] = []
    links: dict[str, dict] = {}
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
            else:
                errors.append(f"{links_path.name}: invalid schema")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        errors.append(f"{links_path.name}: {exc}")
    return items, links, errors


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
) -> tuple[dict[str, dict], dict[str, str], str | None]:
    """Single read-only SQLite open fetching Said:/unread messages and first thread briefs."""
    t3_msgs: dict[str, dict] = {}
    thread_first_msg: dict[str, str] = {}
    if not db_path.is_file() or (not msg_ids and not thread_ids_for_first_msg):
        return t3_msgs, thread_first_msg, None
    sign_in_prefix = _read_sign_in_prefix()
    try:
        con = fs.connect_ro(db_path)
    except Exception as exc:
        return t3_msgs, thread_first_msg, f"T3 DB open: {exc}"
    db_err: str | None = None
    try:
        if msg_ids:
            id_list = sorted(msg_ids)
            for i in range(0, len(id_list), 400):
                batch = id_list[i : i + 400]
                ph = ",".join("?" for _ in batch)
                for mid, tid, role, created_at, raw in con.execute(
                    f"SELECT message_id, thread_id, role, created_at, payload_json FROM orchestration_v2_projection_messages WHERE message_id IN ({ph})",
                    batch,
                ):
                    p = fs.json_object(raw)
                    is_own = str(role or "") == "user" and (
                        p.get("createdBy") == "user" or bool(sign_in_prefix and str(mid).startswith(sign_in_prefix))
                    )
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
    except sqlite3.Error as exc:
        db_err = f"T3 DB read: {exc}"
    finally:
        con.close()
    return t3_msgs, thread_first_msg, db_err


def _load_intent_file(coordinator_state_dir: Path, sha: str) -> dict | None:
    path = coordinator_state_dir / "intents" / f"{sha}.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _parse_pr_cache_key(ck: str) -> tuple[str, str, int] | None:
    s = str(ck or "")
    if "#" not in s:
        return None
    left, n_part = s.rsplit("#", 1)
    if not n_part.isdigit():
        return None
    parts = left.split("/")
    if len(parts) >= 3:
        return parts[0].lower(), "/".join(parts[1:]), int(n_part)
    if len(parts) == 2:
        return "github.com", left, int(n_part)
    return None


def _fmt_pr_cache_key(host: str, repo: str, num: int) -> str:
    return f"{host.lower()}/{repo}#{num}"


def _pr_host_of(pr: dict) -> str:
    url = str(pr.get("url") or "")
    m = PR_URL_RE.search(url)
    return m.group(1).lower() if m else "github.com"


def _item_pr_refs(it: dict) -> list[tuple[str, str, int]]:
    return extract_pr_refs(
        f"{it.get('title') or ''} {it.get('result') or ''} {' '.join(it.get('links') or [])}"
    )


def resolve_all_context(
    *,
    data: dict,
    view: dict,
    now: datetime,
    state_dir: Path,
    db_path: Path,
    unread_state_path: Path,
    main_thread_id: str | None,
    plane_prefetched: dict | None = None,
) -> dict:
    """Resolve owner ask & Q&A context for every item across all sections of fleet-view."""
    t0_ctx = time.monotonic()
    coord_dir = fs.coordinator_dir("FLEET_VIEW_COORDINATOR_DIR")
    unread_items, links_map, load_errors = load_unread_store_and_links(unread_state_path)
    context_errors: list[str] = list(load_errors)
    cache_path = state_dir / "plane-context-cache.json"

    cached_plane, cache_load_err = load_plane_cache(cache_path)
    if cache_load_err:
        context_errors.append(cache_load_err)
    cache_age_seconds: int | None = None
    fetched_ts = cached_plane.get("fetched_at")
    if isinstance(fetched_ts, (int, float)) and fetched_ts > 0:
        cache_age_seconds = max(0, int(time.time() - float(fetched_ts)))
    elif isinstance(cached_plane.get("items"), dict) and cached_plane["items"]:
        item_ts = [
            float(v.get("fetched_at") or 0.0)
            for v in cached_plane["items"].values()
            if isinstance(v, dict) and isinstance(v.get("fetched_at"), (int, float)) and v.get("fetched_at")
        ]
        if item_ts:
            cache_age_seconds = max(0, int(time.time() - max(item_ts)))
    known_projects_map = (plane_prefetched or {}).get("projects") or cached_plane.get("projects") or {}
    allowed_projects = set(known_projects_map.keys()) or None

    # Map host-qualified PR (host, repo, number) -> Plane keys from PR bodies already fetched in gather() + cached PR lookups
    pr_keys: dict[tuple[str, str, int], list[str]] = {}
    cached_pr_map = cached_plane.get("pr_keys") if isinstance(cached_plane.get("pr_keys"), dict) else {}
    for ck, cvals in cached_pr_map.items():
        parsed_ck = _parse_pr_cache_key(str(ck))
        if parsed_ck and isinstance(cvals, list):
            ks_c = [str(x) for x in cvals if x]
            if ks_c:
                pr_keys[parsed_ck] = ks_c
    for pr in (data.get("opened") or []) + (data.get("merged") or []):
        repo = str((pr.get("repository") or {}).get("nameWithOwner") or "")
        num = pr.get("number")
        if repo and isinstance(num, int):
            ks = extract_plane_keys(f"{pr.get('body') or ''} {pr.get('title') or ''}", allowed_projects=allowed_projects)
            if ks:
                pr_keys[(_pr_host_of(pr), repo, num)] = ks

    # Look up uncached GitHub PRs ONLY for refused merges, jobs, unread items, or threads that still lack a board key
    db = data.get("db") or {}
    missing_pr_refs: list[tuple[str, str, int]] = []
    seen_missing_prs: set[tuple[str, str, int]] = set()

    def _note_pr_ref(host: str, repo: str, num: int) -> None:
        h = str(host or "").lower()
        # Never send non-GitHub (e.g. Gitea) repository names to `gh pr view`
        if h != "github.com":
            return
        triple = (h, repo, num)
        cache_k = _fmt_pr_cache_key(h, repo, num)
        legacy_k = f"{repo}#{num}"
        if (
            not repo
            or num <= 0
            or triple in pr_keys
            or triple in seen_missing_prs
            or cache_k in cached_pr_map
            or legacy_k in cached_pr_map
        ):
            return
        seen_missing_prs.add(triple)
        missing_pr_refs.append(triple)

    for it in unread_items:
        if it.get("status") != "unread" or it.get("in_backlog"):
            continue
        txt_u = f"{it.get('title') or ''} {it.get('result') or ''} {' '.join(it.get('links') or [])}"
        if extract_plane_keys(txt_u, allowed_projects=allowed_projects):
            continue
        for host, repo, pnum in extract_pr_refs(txt_u):
            _note_pr_ref(host, repo, pnum)
    for rec in data.get("refused") or []:
        if isinstance(rec, dict) and isinstance(rec.get("repo"), str):
            for pnum in rec.get("prs") or []:
                if isinstance(pnum, int):
                    _note_pr_ref("github.com", rec["repo"], pnum)
    for run in list(db.get("active_runs") or []) + list(db.get("failed_runs") or []):
        if isinstance(run, dict) and isinstance(run.get("repo"), str):
            if extract_plane_keys(run.get("title") or "", allowed_projects=allowed_projects):
                continue
            for pnum in run.get("prs") or []:
                if isinstance(pnum, int):
                    _note_pr_ref("github.com", run["repo"], pnum)
    for t in list(db.get("threads") or []) + list(db.get("closed_leads") or []):
        if extract_plane_keys(t.get("title") or "", allowed_projects=allowed_projects):
            continue
        for pr in t.get("pullRequests") or []:
            if isinstance(pr, dict) and isinstance(pr.get("repository"), str) and isinstance(pr.get("number"), int):
                _note_pr_ref(_pr_host_of(pr), pr["repository"], pr["number"])

    if missing_pr_refs and _plane_enabled():
        def _fetch_one_pr(triple: tuple[str, str, int]) -> tuple[tuple[str, str, int], list[str] | None, str | None]:
            _host, repo, num = triple
            try:
                done = subprocess.run(
                    ["gh", "pr", "view", str(num), "--repo", repo, "--json", "title,body"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
                )
                if done.returncode != 0 or not done.stdout.strip():
                    err_low = (done.stderr or "").lower()
                    if "could not resolve to a repository" in err_low or "could not resolve to a pullrequest" in err_low:
                        return triple, [], None
                    return triple, None, f"gh pr view {repo}#{num} exit {done.returncode}"
                pdoc = json.loads(done.stdout)
                if isinstance(pdoc, dict):
                    ks = extract_plane_keys(
                        f"{pdoc.get('body') or ''} {pdoc.get('title') or ''}",
                        allowed_projects=allowed_projects,
                    )
                    return triple, ks, None
                return triple, None, f"gh pr view {repo}#{num}: bad JSON"
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                return triple, None, f"gh pr view {repo}#{num}: {type(exc).__name__}"

        new_pr_cache: dict[str, list[str]] = {}
        pr_lookup_errs: list[str] = []
        with ThreadPoolExecutor(max_workers=min(6, len(missing_pr_refs))) as pool:
            for (host, repo, num), ks, perr in pool.map(_fetch_one_pr, missing_pr_refs[:40]):
                if ks is not None:
                    new_pr_cache[_fmt_pr_cache_key(host, repo, num)] = ks
                    if ks:
                        pr_keys[(host, repo, num)] = ks
                elif perr:
                    pr_lookup_errs.append(perr)
        if pr_lookup_errs:
            context_errors.append("; ".join(pr_lookup_errs[:3]))
        if new_pr_cache:
            merged_pr_cache = dict(cached_pr_map)
            merged_pr_cache.update(new_pr_cache)
            cached_plane["pr_keys"] = merged_pr_cache
            save_err = save_plane_cache(cache_path, cached_plane)
            if save_err:
                context_errors.append(save_err)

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
                    for k in pr_keys.get(("github.com", repo, pnum), []):
                        if k not in ks:
                            ks.append(k)
        for k in extract_plane_keys(run.get("title") or "", allowed_projects=allowed_projects):
            if k not in ks:
                ks.append(k)
        if rid and ks:
            run_keys[rid] = ks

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
                pks = pr_keys.get((_pr_host_of(pr), str(pr.get("repository") or ""), pr.get("number")))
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
            for host, repo, pnum in extract_pr_refs(f"{raw.get('card_key') or ''} {need.get('question') or ''}"):
                for k in pr_keys.get((host, repo, pnum), []):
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

    note_cleaned: list[str] = []
    note_keys: list[list[str]] = []
    note_ptrs: list[list[tuple[str, str]]] = []
    for note in (view.get("groups") or {}).get("Notes from the Coordinator") or []:
        clean_n, ks, ps = strip_note_tags(note, allowed_projects=allowed_projects)
        note_cleaned.append(clean_n)
        note_keys.append(ks)
        note_ptrs.append(ps)
        priority_keys.update(ks)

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

    # Pre-resolve unread items' board keys (explicit tags, literal keys, PR refs in title/result/links, URLs)
    unread_resolved_keys: dict[str, list[str]] = {}
    unread_asked_mids: set[str] = set()
    for it in unread_items:
        am = str(it.get("asked_message_id") or "")
        if am and not am.startswith("notice:"):
            unread_asked_mids.add(am)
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
        for host, repo, pnum in _item_pr_refs(it):
            for k in pr_keys.get((host, repo, pnum), []):
                if k not in ks:
                    ks.append(k)
        if not ks:
            for u in it.get("links") or []:
                for k in url_to_keys.get(norm_url(u), []):
                    if k not in ks:
                        ks.append(k)
        if uid and ks:
            unread_resolved_keys[uid] = ks
            all_needed_keys.update(ks)
            priority_keys.update(ks)

    for gname, gitems in (view.get("groups") or {}).items():
        if gname == "Notes from the Coordinator":
            continue
        for val in gitems or []:
            all_needed_keys.update(extract_plane_keys(val, allowed_projects=allowed_projects))
            for host, repo, pnum in extract_pr_refs(val):
                all_needed_keys.update(pr_keys.get((host, repo, pnum), []))

    # Pre-read first messages of threads lacking title keys + unread asked_message_ids (to follow explicit board keys in deliveries like m-0307 -> AGENT-717)
    pre_t3_msgs, t3_first_only, pre_db_err = _batch_read_t3(db_path, unread_asked_mids, threads_needing_first_msg)
    if pre_db_err:
        context_errors.append(pre_db_err)
    for tid, txt in t3_first_only.items():
        ks = extract_plane_keys(txt, allowed_projects=allowed_projects)[:2]
        if ks:
            thread_keys[tid] = ks
            all_needed_keys.update(ks)
            priority_keys.update(ks)
    # Follow explicit board keys inside delivery/source messages for unlinked unread items (3-astra-3)
    for it in unread_items:
        if it.get("status") != "unread" or it.get("in_backlog"):
            continue
        uid = str(it.get("id") or "")
        if uid in unread_resolved_keys:
            continue
        am = str(it.get("asked_message_id") or "")
        row = pre_t3_msgs.get(am) if am else None
        if row and not row.get("is_owner", True):
            ks = extract_plane_keys(row.get("text") or "", allowed_projects=allowed_projects)
            if ks:
                unread_resolved_keys[uid] = ks
                all_needed_keys.update(ks)
                priority_keys.update(ks)

    # Build related live state per board key (open/merged PRs, running/failed jobs, helper failures, threads, refused merges) so memo hashes invalidate when live status changes!
    related_state_by_key: dict[str, dict] = {}

    def _rel_bucket(bk: str) -> dict:
        return related_state_by_key.setdefault(
            bk,
            {"open_prs": [], "merged_prs": [], "active_runs": [], "failed_runs": [], "failures": [], "threads": [], "refused": []},
        )

    for pr in data.get("opened") or []:
        repo = str((pr.get("repository") or {}).get("nameWithOwner") or "")
        num = pr.get("number")
        if repo and isinstance(num, int):
            rec_p = [repo, num, bool(pr.get("isDraft")), flat(pr.get("title")), flat(pr.get("body"))]
            for bk in pr_keys.get((_pr_host_of(pr), repo, num), []):
                _rel_bucket(bk)["open_prs"].append(rec_p)
    for pr in data.get("merged") or []:
        repo = str((pr.get("repository") or {}).get("nameWithOwner") or "")
        num = pr.get("number")
        if repo and isinstance(num, int):
            rec_m = [repo, num, str(pr.get("closedAt") or "")]
            for bk in pr_keys.get((_pr_host_of(pr), repo, num), []):
                _rel_bucket(bk)["merged_prs"].append(rec_m)
    for run in db.get("active_runs") or []:
        if isinstance(run, dict):
            rid = str(run.get("runId") or "")
            rec_r = [rid, str(run.get("workflow") or ""), str(run.get("status") or ""), flat(run.get("detail"))]
            for bk in run_keys.get(rid, []):
                _rel_bucket(bk)["active_runs"].append(rec_r)
    for run in db.get("failed_runs") or []:
        if isinstance(run, dict):
            rid = str(run.get("runId") or "")
            rec_f = [rid, str(run.get("workflow") or ""), str(run.get("status") or ""), str(run.get("endedAt") or "")]
            for bk in run_keys.get(rid, []):
                _rel_bucket(bk)["failed_runs"].append(rec_f)
    for fail_txt in db.get("failures") or []:
        ft = flat(fail_txt)
        if not ft:
            continue
        f_ks: list[str] = []
        for tid in THREAD_LINK_RE.findall(ft):
            for bk in thread_keys.get(tid, []):
                if bk not in f_ks:
                    f_ks.append(bk)
        if not f_ks:
            head_t = flat(ft.split(":", 1)[0])
            for bk in thread_title_keys.get(head_t, []):
                if bk not in f_ks:
                    f_ks.append(bk)
        for bk in extract_plane_keys(ft, allowed_projects=allowed_projects):
            if bk not in f_ks:
                f_ks.append(bk)
        for host, repo, pnum in extract_pr_refs(ft):
            for bk in pr_keys.get((host, repo, pnum), []):
                if bk not in f_ks:
                    f_ks.append(bk)
        for bk in f_ks:
            _rel_bucket(bk)["failures"].append(ft)
    last_msgs_map = db.get("last_messages") if isinstance(db.get("last_messages"), dict) else {}
    for t in all_threads:
        tid = str(t.get("threadId") or "")
        rec_t = [tid, str(t.get("status") or ""), str(t.get("settledAt") or ""), flat(last_msgs_map.get(tid) or "")]
        for bk in thread_keys.get(tid, []):
            _rel_bucket(bk)["threads"].append(rec_t)
    for rec in data.get("refused") or []:
        if isinstance(rec, dict) and isinstance(rec.get("repo"), str):
            r_ks: list[str] = []
            for pnum in rec.get("prs") or []:
                if isinstance(pnum, int):
                    for bk in pr_keys.get(("github.com", rec["repo"], pnum), []):
                        if bk not in r_ks:
                            r_ks.append(bk)
            rec_ref = [rec["repo"], list(rec.get("prs") or []), str(rec.get("failed_stage") or "")]
            for bk in r_ks:
                _rel_bucket(bk)["refused"].append(rec_ref)
    for bk, bkt in related_state_by_key.items():
        for fld in bkt:
            bkt[fld].sort()

    # Fetch/sync Plane items via cache + paced REST (bulk `AGENT` descriptions already cached!)
    plane_item_errors: dict[str, str] = {}
    plane_global_errors: list[str] = []
    plane_items, plane_err = sync_plane_items(
        all_needed_keys, cache_path, prefetched=plane_prefetched, priority_keys=priority_keys,
        item_errors_out=plane_item_errors, global_errors_out=plane_global_errors,
    )
    plane_global_err = "; ".join(dict.fromkeys(e for e in plane_global_errors if e)) or None
    states_map = dict((plane_prefetched or {}).get("states") or cached_plane.get("states") or {})
    if (plane_prefetched or {}).get("index"):
        cache_age_seconds = 0

    # Deterministic existing-unread backfill (1-neon-3 / 1-astra-16 / 1-astra-17 / 2-astra-12 / 2-astra-15):
    # Scan the FULL cached Plane items map (not just already-selected plane_items) so old unread answers whose
    # card/thread closed still link to their Plane board item. Also propagate ALL `unread_resolved_keys` (e.g.
    # PR-URL links) into `effective_links_map` so board Q&A and unread groups share one unified link map!
    all_known_plane: dict[str, dict] = {}
    if isinstance(cached_plane.get("items"), dict):
        for bk, rec_c in cached_plane["items"].items():
            if isinstance(rec_c, dict):
                all_known_plane[str(bk)] = rec_c
    all_known_plane.update(plane_items)

    mid_to_boards: dict[str, list[tuple[str, str]]] = {}
    for bkey, pe in all_known_plane.items():
        parsed_b = parse_plane_description(str(pe.get("description_html") or ""), pe.get("comments") or [])
        for blk in parsed_b["asks"]:
            ex = blk.get("excerpt") or ""
            for _ptid, pmid in blk["ptrs"]:
                mid_to_boards.setdefault(pmid, []).append((bkey, ex))
    effective_links_map: dict[str, dict] = {k: dict(v) for k, v in links_map.items()}
    # Unify PR-URL / delivery-resolved keys into effective_links_map so build_board_context sees them too (2-astra-15)
    for uid_r, ks_r in unread_resolved_keys.items():
        if not ks_r:
            continue
        prev_l = effective_links_map.get(uid_r) or {}
        merged_bks = list(dict.fromkeys(list(prev_l.get("board_items") or []) + list(ks_r)))
        effective_links_map[uid_r] = {**prev_l, "board_items": merged_bks}

    for it in unread_items:
        uid = str(it.get("id") or "")
        if not uid:
            continue
        existing_ks = list(unread_resolved_keys.get(uid) or [])
        lrec = effective_links_map.get(uid) or {}
        if existing_ks or lrec.get("board_items"):
            continue
        am = str(it.get("asked_message_id") or "")
        if not am or am not in mid_to_boards:
            continue
        row = pre_t3_msgs.get(am)
        if not row or not row.get("is_owner", False):
            continue
        full_msg = clean_owner_text(str(row.get("text") or ""))
        full_norm = _norm_full(full_msg)
        req_norm = _norm_full(clean_owner_text(str(it.get("request") or "")))
        cands = mid_to_boards[am]
        matched_bks: list[str] = []
        # Exact match on either full owner message OR the unread item's specific request against a board quote (2-astra-12)
        for bkey, ex in cands:
            ex_norm = _norm_full(ex)
            if ex_norm and ((full_norm and ex_norm == full_norm) or (req_norm and ex_norm == req_norm)):
                if bkey not in matched_bks:
                    matched_bks.append(bkey)
        if not matched_bks:
            uniq_bks = list(dict.fromkeys(bkey for bkey, _ in cands))
            has_any_quote = any(bool(_norm_full(ex)) for _bk, ex in cands)
            non_empty_lines = [ln for ln in str(row.get("text") or "").splitlines() if ln.strip()]
            has_multi_sentence = bool(re.search(r"[.?!]\s+\S", full_msg))
            is_single_part = (
                full_msg.count("?") < 2
                and len(non_empty_lines) < 2
                and not has_multi_sentence
            )
            # Only use the <=350-char fallback when the board has a bare pointer with no quote (2-neon-2 / 2-astra-12)
            if len(uniq_bks) == 1 and len(full_msg) <= 350 and not has_any_quote and is_single_part:
                matched_bks = uniq_bks
        if matched_bks:
            unread_resolved_keys[uid] = matched_bks
            effective_links_map[uid] = {**lrec, "board_items": matched_bks}
            all_needed_keys.update(matched_bks)
            for bk in matched_bks:
                if bk not in plane_items and bk in all_known_plane:
                    plane_items[bk] = all_known_plane[bk]

    needed_msg_ids: set[str] = set(all_direct_ptrs)
    for pe in plane_items.values():
        parsed = parse_plane_description(str(pe.get("description_html") or ""), pe.get("comments") or [])
        for blk in parsed["asks"]:
            for _tid, mid in blk["ptrs"]:
                if mid not in pre_t3_msgs:
                    needed_msg_ids.add(mid)

    t3_messages = dict(pre_t3_msgs)
    if needed_msg_ids:
        more_t3, _, main_db_err = _batch_read_t3(db_path, needed_msg_ids, set())
        if main_db_err:
            context_errors.append(main_db_err)
        t3_messages.update(more_t3)

    # Single fast batch read of assistant messages per referenced thread + in-memory bisect
    prev_asst_by_msg: dict[str, list[str]] = {}
    next_asst_by_msg: dict[str, list[dict]] = {}
    looked_up_mids: set[str] = set()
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
            # Pick the earliest pointer present in T3 (matching build_board_context)
            best_mid, best_tid, best_ts, best_row = "", "", "", None
            for ptid, pmid in blk["ptrs"]:
                prow = t3_messages.get(pmid)
                if not prow:
                    continue
                pts = str(prow.get("created_at") or "")
                if not best_row or (pts and (not best_ts or pts < best_ts)):
                    best_mid = pmid
                    best_tid = str(prow.get("thread_id") or ptid or "")
                    best_ts = pts
                    best_row = prow
            if not best_row or not best_tid or not best_ts:
                continue
            txt0 = blk["excerpt"] or clean_owner_text(str(best_row.get("text") or ""))
            if is_reply_like(txt0) and best_mid not in prev_asst_by_msg:
                prev_asst_by_msg[best_mid] = []
                reply_lookup_mids.append((best_mid, best_tid, best_ts))
                threads_needed_asst.add(best_tid)
                _track_ts(best_ts)
            if is_owner_question(txt0) and best_mid not in next_asst_by_msg:
                next_asst_by_msg[best_mid] = []
                next_lookup_mids.append((best_mid, best_tid, best_ts))
                threads_needed_asst.add(best_tid)
                _track_ts(best_ts)

    # Also look up Main's next replies for open unread-results items (fixes chat-only sync-linked questions!)
    for it in unread_items:
        uid = str(it.get("id") or "")
        lrec = effective_links_map.get(uid) or {}
        if not is_unanswered_result(str(it.get("result") or ""), bool(lrec.get("open_question"))):
            continue
        am = str(it.get("asked_message_id") or "")
        if not am or am in next_asst_by_msg:
            continue
        arow = t3_messages.get(am)
        if not arow:
            continue
        atid = str(arow.get("thread_id") or "")
        ats = str(arow.get("created_at") or "")
        if not atid or not ats:
            continue
        next_asst_by_msg[am] = []
        next_lookup_mids.append((am, atid, ats))
        threads_needed_asst.add(atid)
        _track_ts(ats)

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
            if tid_q not in asst_by_thread or ts_q < min_ts_iso:
                continue
            ts_list, rec_list = asst_by_thread[tid_q]
            pos = bisect_right(ts_list, ts_q)
            next_asst_by_msg[mid_q] = rec_list[pos : pos + 10]
            looked_up_mids.add(mid_q)

    board_contexts: dict[str, dict] = {}
    for k in sorted(all_needed_keys):
        board_contexts[k] = build_board_context(
            k,
            plane_items.get(k),
            t3_messages,
            unread_items,
            effective_links_map,
            prev_asst_by_msg=prev_asst_by_msg,
            next_asst_by_msg=next_asst_by_msg,
            looked_up_mids=looked_up_mids,
            states_map=states_map,
            plane_item_error=plane_item_errors.get(k, ""),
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
        "related_state_by_key": related_state_by_key,
        "need_keys": need_keys,
        "need_contexts": {n: contexts_for(need_keys.get(n, []), need_ptrs.get(n, [])) for n in need_keys},
        "pr_keys": pr_keys,
        "run_keys": run_keys,
        "thread_keys": thread_keys,
        "note_cleaned": note_cleaned,
        "note_keys": note_keys,
        "note_contexts": [contexts_for(note_keys[i], note_ptrs[i]) for i in range(len(note_cleaned))],
        "held_contexts": contexts_for([k for tid in sorted(held_thread_ids) for k in thread_keys.get(tid, [])]),
        "unread_items": unread_items,
        "unread_by_id": unread_by_id,
        "unread_resolved_keys": unread_resolved_keys,
        "links_map": effective_links_map,
        "t3_messages": t3_messages,
        "next_asst_by_msg": next_asst_by_msg,
        "looked_up_mids": looked_up_mids,
        "plane_error": plane_err,
        "plane_global_error": plane_global_err,
        "context_error": "; ".join(dict.fromkeys(context_errors)) or None,
        "cache_age_seconds": cache_age_seconds,
        "elapsed_ms": round((time.monotonic() - t0_ctx) * 1000, 1),
        "allowed_projects": allowed_projects,
        "contexts_for": contexts_for,
        "context_for_text": lambda txt: _context_for_text(txt, thread_keys, thread_title_keys, pr_keys, run_keys, allowed_projects, contexts_for),
    }


def _context_for_text(
    text: str,
    thread_keys: dict[str, list[str]],
    thread_title_keys: dict[str, list[str]],
    pr_keys: dict[tuple[str, str, int], list[str]],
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
    for host, repo, pnum in extract_pr_refs(text):
        for k in pr_keys.get((host, repo, pnum), []):
            if k not in ks:
                ks.append(k)
    for rid, rks in run_keys.items():
        if rid and rid in str(text or ""):
            for k in rks:
                if k not in ks:
                    ks.append(k)
    ptrs = extract_t3_ptrs(text)
    return contexts_for(ks, ptrs)


def _owner_ask_from_t3(it: dict, t3_messages: dict[str, dict], *, full: bool = False) -> tuple[str, str]:
    """Return `(owner_words, date_str)` ONLY when `asked_message_id` points to a real owner/voice message in T3."""
    am = str(it.get("asked_message_id") or "")
    if not am or am.startswith("notice:"):
        return "", ""
    row = t3_messages.get(am)
    if not row or not row.get("is_owner"):
        return "", ""
    raw = str(row.get("text") or "")
    txt = clean_owner_text_full(raw) if full else clean_owner_text(raw)
    if not txt:
        return "", ""
    return txt, fmt_date(row.get("created_at"))


def _format_open_status_tag(
    it: dict,
    next_asst_by_msg: dict[str, list[dict]] | None,
    looked_up_mids: set[str] | None,
    *,
    prefix: str = " | Status: ",
) -> str:
    """Format open/unlinked status for an unread item using the exact same single rule as board contexts."""
    am = str(it.get("asked_message_id") or "")
    after_ts = str(it.get("updated_at") or "") or None
    c_open, _c_unlinked, nxt = _classify_unanswered(am, next_asst_by_msg or {}, looked_up_mids, after_ts=after_ts)
    if c_open:
        return f"{prefix}[OPEN — no answer yet]"
    if nxt:
        r_bits = "; ".join(f'({r["time"]}) "{r["snippet"]}"' for r in nxt)
        return f"{prefix}[not linked, judge from these: {r_bits}]"
    return f"{prefix}[not linked, judge from these — no message ID looked up]"


def _format_unlinked_unread_context(it: dict, t3_messages: dict[str, dict]) -> str:
    """Honest owner context for an unlinked unread item: short owner message, long message with a warning, or writer-only none on record."""
    owner_txt, owner_date = _owner_ask_from_t3(it, t3_messages, full=True)
    if not owner_txt:
        return "Owner context (for writer only — none on record; explain in one sentence why he hears of this)"
    d_part = f" ({owner_date})" if owner_date else ""
    if len(owner_txt) > 350:
        return f'Owner context: Owner message{d_part} is long ({len(owner_txt)} chars); check which part applies: "{owner_txt}"'
    return f'Owner context: First ask{d_part}: "{owner_txt}"'


# ---- item-level catch-up memoization, one-entry-per-subject consolidation, and single-item chat lookup ----


MEMO_FILENAME = "catchup-memo.json"
MEMO_TTL_DAYS = 30
MEMO_BATCH_HEADER_RE = re.compile(r"^===\s*([A-Za-z0-9._:/-]+)@([0-9a-f]{8,64})\s*===\s*$")
MERGED_PREFIX_RE = re.compile(r"^Merged\s+", re.I)

# Relative-time phrases forbidden inside stored memo paragraphs (they go stale tomorrow).
RELATIVE_TIME_RE = re.compile(
    r"\b(?:"
    r"less\s+than\s+an?\s+(?:hour|minute|day)\s+old"
    r"|today|tonight|yesterday|tomorrow"
    r"|this\s+(?:morning|afternoon|evening)"
    r"|running\s+now|right\s+now|just\s+now"
    r"|\d+\s+(?:seconds?|minutes?|mins?|hours?|hrs?|days?|weeks?)\s+(?:ago|old)"
    r"|(?:an?|one|two|three|four|five|six|several|a\s+few)\s+(?:minutes?|hours?|days?)\s+(?:ago|old)"
    r")\b",
    re.I,
)
_QUOTED_SPAN_RE = re.compile(r'"[^"\n]*"|“[^”\n]*”')


def find_relative_time_wording(text: str) -> list[tuple[str, str]]:
    """Return `[(matched_phrase, containing_sentence)]` for unquoted relative-time words that would go stale in memoized text."""
    hits: list[tuple[str, str]] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for sent in re.split(r"(?<=[.!?])\s+", line):
            s = sent.strip()
            if not s:
                continue
            unquoted = _QUOTED_SPAN_RE.sub(" ", s)
            m = RELATIVE_TIME_RE.search(unquoted)
            if m:
                hits.append((m.group(0), clip(s, 200)))
    return hits


def memo_path(state_dir: Path) -> Path:
    return state_dir / MEMO_FILENAME


def load_memo_store(state_dir: Path) -> tuple[dict, str | None]:
    """Read `catchup-memo.json`. Never raises; returns `(store_dict, error_or_none)`."""
    p = memo_path(state_dir)
    if not p.is_file():
        return {"version": 1, "entries": {}}, None
    try:
        raw = p.read_text(encoding="utf-8")
        if not raw.strip():
            return {"version": 1, "entries": {}}, None
        doc = json.loads(raw)
        if not isinstance(doc, dict) or not isinstance(doc.get("entries"), dict):
            return {"version": 1, "entries": {}}, f"invalid catch-up memo schema in {p.name}"
        return doc, None
    except (OSError, ValueError) as exc:
        return {"version": 1, "entries": {}}, f"catch-up memo read failed: {type(exc).__name__}"


def save_memo_entries(
    state_dir: Path,
    updates: dict[str, tuple[str, str]],
    *,
    thread: str = "",
    now: datetime | None = None,
) -> tuple[int, str | None]:
    """Atomically store `{subject_id: (fingerprint_hash, finished_text)}` in `catchup-memo.json` (mode 0600)."""
    if not updates:
        return 0, None
    # Reject relative-time wording before touching catchup-memo.json so stored text never goes stale tomorrow.
    bad_msgs: list[str] = []
    for sid, (_fp, txt) in updates.items():
        hits = find_relative_time_wording(str(txt or ""))
        for phrase, sent in hits:
            bad_msgs.append(f'{sid}: "{phrase}" in "{sent}"')
    if bad_msgs:
        return 0, (
            "refused relative-time wording in stored catch-up text (use exact dates/times; relative ages stay outside): "
            + "; ".join(bad_msgs[:5])
        )
    ts_now = now or datetime.now(timezone.utc)
    now_iso = ts_now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff_iso = (ts_now - timedelta(days=MEMO_TTL_DAYS)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    p = memo_path(state_dir)
    lock_path = p.with_suffix(".lock")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            doc, _ = load_memo_store(state_dir)
            entries = doc.setdefault("entries", {})
            # Prune expired entries only when BOTH saved_at and last_used_at are older than MEMO_TTL_DAYS
            for ek in [
                k for k, v in entries.items()
                if isinstance(v, dict) and max(str(v.get("saved_at") or ""), str(v.get("last_used_at") or "")) < cutoff_iso
            ]:
                entries.pop(ek, None)
            saved = 0
            for sid, (fp, txt) in updates.items():
                clean_txt = str(txt or "").strip()
                clean_fp = str(fp or "").strip().lower()
                if not sid or not clean_fp or not clean_txt:
                    continue
                entries[str(sid)] = {
                    "hash": clean_fp,
                    "text": clean_txt,
                    "saved_at": now_iso,
                    "last_used_at": now_iso,
                    "thread": thread,
                }
                saved += 1
            fd, tmp_name = tempfile.mkstemp(prefix=".catchup-memo-", suffix=".tmp", dir=str(p.parent))
            try:
                os.chmod(tmp_name, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"version": 1, "entries": entries}, f, indent=2, sort_keys=True, ensure_ascii=False)
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, p)
                os.chmod(p, 0o600)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return saved, None
    except OSError as exc:
        return 0, f"catch-up memo save failed: {exc}"


def touch_memo_hits(
    state_dir: Path,
    hit_ids: list[str],
    *,
    now: datetime | None = None,
) -> str | None:
    """Refresh `last_used_at` for active memo hits so long-standing open items are never pruned while still shown."""
    ids = [str(x) for x in hit_ids if x]
    if not ids:
        return None
    p = memo_path(state_dir)
    if not p.is_file():
        return None
    ts_now = now or datetime.now(timezone.utc)
    now_iso = ts_now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lock_path = p.with_suffix(".lock")
    try:
        with lock_path.open("a", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            doc, err = load_memo_store(state_dir)
            if err:
                return err
            entries = doc.get("entries")
            if not isinstance(entries, dict):
                return None
            changed = False
            for sid in ids:
                rec = entries.get(sid)
                if isinstance(rec, dict) and str(rec.get("last_used_at") or "") != now_iso:
                    rec["last_used_at"] = now_iso
                    changed = True
            if not changed:
                return None
            fd, tmp_name = tempfile.mkstemp(prefix=".catchup-memo-", suffix=".tmp", dir=str(p.parent))
            try:
                os.chmod(tmp_name, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"version": 1, "entries": entries}, f, indent=2, sort_keys=True, ensure_ascii=False)
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, p)
                os.chmod(p, 0o600)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return None
    except OSError as exc:
        return f"catch-up memo touch failed: {exc}"


def parse_memo_batch(raw_text: str) -> dict[str, tuple[str, str]]:
    """Parse either JSON (`{key: {hash, text}}` / `[{key, hash, text}]`) or `=== KEY@HASH ===\\n<text>` blocks."""
    s = str(raw_text or "").strip()
    if not s:
        return {}
    if s.startswith("{") or s.startswith("["):
        try:
            obj = json.loads(s)
            out: dict[str, tuple[str, str]] = {}
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if isinstance(v, dict) and v.get("hash") and v.get("text"):
                        out[str(k)] = (str(v["hash"]), str(v["text"]).strip())
            elif isinstance(obj, list):
                for rec in obj:
                    if isinstance(rec, dict) and rec.get("key") and rec.get("hash") and rec.get("text"):
                        out[str(rec["key"])] = (str(rec["hash"]), str(rec["text"]).strip())
            if out:
                return out
        except ValueError:
            pass
    out = {}
    cur_key: str | None = None
    cur_hash: str | None = None
    buf: list[str] = []
    for line in s.splitlines():
        m = MEMO_BATCH_HEADER_RE.match(line.strip())
        if m:
            if cur_key and cur_hash and "\n".join(buf).strip():
                out[cur_key] = (cur_hash, "\n".join(buf).strip())
            cur_key, cur_hash, buf = m.group(1), m.group(2).lower(), []
        elif cur_key is not None:
            buf.append(line)
    if cur_key and cur_hash and "\n".join(buf).strip():
        out[cur_key] = (cur_hash, "\n".join(buf).strip())
    return out


def compute_subject_fingerprint(payload: object) -> str:
    """Canonical SHA-256 prefix (16 hex chars) over every fact used to write an item."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _scoped_plane_error(contexts: list[dict], plane_global_error: str | None) -> str:
    """Return only errors that actually affect `contexts` (never leak another board's HTTP 500 onto a 404 card, 2-astra-11)."""
    errs: list[str] = []
    for c in contexts:
        i_err = str(c.get("plane_item_error") or "")
        if i_err and i_err not in errs:
            errs.append(i_err)
        elif c.get("missing_plane") and plane_global_error and plane_global_error not in errs:
            errs.append(str(plane_global_error))
    return " | ".join(sorted(errs))


def _canonical_context_facts(contexts: list[dict]) -> list[dict]:
    out = []
    for c in contexts:
        first = c.get("first_ask")
        out.append({
            "key": c.get("key") or "",
            "title": c.get("title") or "",
            "state": c.get("state") or "",
            "state_name": c.get("state_name") or "",
            "missing_plane": bool(c.get("missing_plane")),
            "agent_filed_note": c.get("agent_filed_note") or "",
            "first_ask": {
                "date": first.get("date") or "",
                "text": first.get("full_text") or first.get("text") or "",
                "replied_to": first.get("replied_to") or "",
                "relayed": bool(first.get("relayed")),
                "answer": first.get("full_answer") or first.get("answer") or "",
                "open": bool(first.get("open")),
                "unlinked": bool(first.get("unlinked")),
                "next_replies": [
                    {"time": r.get("time") or "", "text": r.get("full_text") or r.get("snippet") or ""}
                    for r in (first.get("next_replies") or [])
                ],
            } if isinstance(first, dict) else None,
            "ask_updates": [
                {
                    "date": u.get("date") or "",
                    "text": u.get("full_text") or u.get("text") or "",
                    "msg_id": u.get("msg_id") or "",
                    "replied_to": u.get("replied_to") or "",
                }
                for u in (c.get("ask_updates") or [])
            ],
            "qa": [
                {
                    "date": q.get("date") or "",
                    "question": q.get("full_question") or q.get("question") or "",
                    "answer": q.get("full_answer") or q.get("answer") or "",
                    "open": bool(q.get("open")),
                    "unlinked": bool(q.get("unlinked")),
                    "next_replies": [
                        {"time": r.get("time") or "", "text": r.get("full_text") or r.get("snippet") or ""}
                        for r in (q.get("next_replies") or [])
                    ],
                }
                for q in (c.get("qa") or [])
            ],
        })
    return out


def related_state_for_keys(ctx_bundle: dict | None, keys: list[str]) -> dict:
    """Return canonical live state (open/merged PRs, jobs, threads, refused merges) for `keys`."""
    rel_map = (ctx_bundle or {}).get("related_state_by_key")
    if not isinstance(rel_map, dict) or not keys:
        return {}
    return {k: rel_map[k] for k in sorted(set(str(x) for x in keys if x)) if k in rel_map}


def build_need_memo_key_and_hash(
    need: dict,
    contexts: list[dict],
    *,
    plane_error: str | None = None,
    related_state: dict | None = None,
) -> tuple[str, str]:
    """Stable memo ID + canonical fingerprint for one open card/gate (excludes transient list number `n` and ticking age)."""
    run_id = str(need.get("runId") or "")
    board_ks = sorted(str(k) for k in (need.get("board_keys") or []) if k)
    memo_id = f"card:{run_id[:16]}" if run_id else (f"card:{board_ks[0]}" if board_ks else f"card:{compute_subject_fingerprint(need.get('question') or '')}")
    req = need.get("request")
    req_canon = {
        "lines": list(req.get("lines") or []),
        "exclusions": list(req.get("exclusions") or []),
        "examples": list(req.get("examples") or []),
        "repo": str(req.get("repo") or ""),
        "exceptions": list(req.get("exceptions") or []),
    } if isinstance(req, dict) else None
    scoped_plane_err = _scoped_plane_error(contexts, plane_error)
    payload = {
        "kind": "need",
        "runId": run_id,
        "name": str(need.get("name") or ""),
        "type": str(need.get("kind") or ""),
        "question": str(need.get("question") or ""),
        "request": req_canon,
        "background": need.get("background", []),
        "recommendation": str(need.get("recommendation") or need.get("rec") or ""),
        "missing": str(need.get("missing") or ""),
        "also": list(need.get("also") or []),
        "choices": need.get("choices") or [],
        "links": list(need.get("links") or []),
        "mover": str(need.get("mover") or ""),
        "owner": str(need.get("owner") or ""),
        "askedAt": str(need.get("askedAt") or "")[:10],
        "plane_error": scoped_plane_err,
        "related_state": related_state or {},
        "contexts": _canonical_context_facts(contexts),
    }
    return memo_id, compute_subject_fingerprint(payload)


TICKING_AGE_RE = re.compile(r",\s+(?:less than an hour|\d+\s+(?:hours?|days?))\s+old\b", re.I)


def build_section_item_memo_key_and_hash(
    section: str,
    item_text: str,
    contexts: list[dict],
    *,
    plane_error: str | None = None,
    related_state: dict | None = None,
    stable_id: str = "",
) -> tuple[str, str]:
    """Stable memo ID + canonical fingerprint for any bullet/section item (PRs, jobs, threads, chat questions, refused merges, held threads)."""
    clean_text = TICKING_AGE_RE.sub("", flat(item_text))
    sec_slug = _slugify_subject(section)
    if stable_id:
        safe_id = re.sub(r"[^A-Za-z0-9._:/-]+", "-", str(stable_id)).strip("-")[:64]
        memo_id = f"{sec_slug}:{safe_id}" if safe_id else f"{sec_slug}:{compute_subject_fingerprint(clean_text)}"
    else:
        memo_id = f"{sec_slug}:{compute_subject_fingerprint(clean_text)}"
    scoped_plane_err = _scoped_plane_error(contexts, plane_error)
    payload = {
        "kind": "section_item",
        "section": section,
        "text": clean_text,
        "plane_error": scoped_plane_err,
        "related_state": related_state or {},
        "contexts": _canonical_context_facts(contexts),
    }
    return memo_id, compute_subject_fingerprint(payload)


def build_note_memo_key_and_hash(
    note_text: str,
    contexts: list[dict],
    *,
    plane_error: str | None = None,
    related_state: dict | None = None,
) -> tuple[str, str]:
    """Stable memo ID + canonical fingerprint for one Coordinator FYI note."""
    clean_note = flat(note_text)
    memo_id = f"note:{compute_subject_fingerprint(clean_note)}"
    scoped_plane_err = _scoped_plane_error(contexts, plane_error)
    payload = {
        "kind": "note",
        "text": clean_note,
        "plane_error": scoped_plane_err,
        "related_state": related_state or {},
        "contexts": _canonical_context_facts(contexts),
    }
    return memo_id, compute_subject_fingerprint(payload)


def _slugify_subject(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return s[:48] or "general"


def _saved_news_clause_prefix(it: dict) -> str:
    """Extract a leading topic clause before `:` or `,` (3..45 chars) for generic Saved news grouping."""
    title = flat(it.get("title") or it.get("result") or "")
    if not title or MERGED_PREFIX_RE.match(title):
        return ""
    m = re.match(r"^([^:,\n]{3,45})[:,]\s+", title)
    if not m:
        return ""
    cand = m.group(1).strip()
    low = cand.lower()
    if low.startswith(("http", "note", "warning", "correction", "fyi", "update", "two ", "one ", "three ")):
        return ""
    return cand


def _saved_news_shared_prefixes(items: list[dict]) -> dict[str, str]:
    """Group unlinked Saved news items that share an explicit leading topic clause (`Topic: ...` / `Topic, ...`)
    or a >=5-word common opening phrase. Purely structural — no hardcoded topic names."""
    unlinked = [
        it for it in items
        if flat(it.get("subject") or "") == "Saved news"
        and not MERGED_PREFIX_RE.match(flat(it.get("title") or it.get("result") or ""))
    ]
    if len(unlinked) < 2:
        return {}
    by_clause: dict[str, list[tuple[str, str]]] = {}
    for it in unlinked:
        uid = str(it.get("id") or "")
        pref = _saved_news_clause_prefix(it)
        if uid and pref:
            by_clause.setdefault(pref.lower(), []).append((uid, pref))
    assigned: dict[str, str] = {}
    for entries in by_clause.values():
        if len(entries) >= 2:
            label = entries[0][1]
            for uid, _ in entries:
                assigned[uid] = label
    # For remaining unlinked Saved news items, group pairs sharing >=5 leading words
    rem = [(str(it.get("id") or ""), flat(it.get("title") or "").split()) for it in unlinked if str(it.get("id") or "") not in assigned]
    by_w5: dict[str, list[tuple[str, list[str]]]] = {}
    for uid, words in rem:
        if uid and len(words) >= 5:
            key5 = " ".join(w.lower().strip(",.:;\"'") for w in words[:5])
            by_w5.setdefault(key5, []).append((uid, words))
    for entries in by_w5.values():
        if len(entries) >= 2:
            # Find longest common word prefix (up to 9 words)
            common = list(entries[0][1])
            for _, ws in entries[1:]:
                n = 0
                while n < len(common) and n < len(ws) and common[n].lower() == ws[n].lower():
                    n += 1
                common = common[:n]
            label = " ".join(common[:9]).rstrip(",.:;-")
            if label:
                for uid, _ in entries:
                    assigned[uid] = label
    return assigned


def _extra_links(item: dict, result: str) -> list[str]:
    """Keep each link with its own result, including distinct case-sensitive paths."""
    present = {url.rstrip(".,;)") for url in URL_RE.findall(result)}
    return list(dict.fromkeys(str(url) for url in item.get("links") or [] if url and str(url) not in present))


def _unread_result(item: dict) -> str:
    result = flat(item.get("result"))
    note = item.get("background")
    return f"{note} {result}" if note and note not in result else result


_MONTH_NUM = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _date_sort_key(entry: dict) -> tuple[int, int, int, str]:
    """Chronological sort key for a first_ask dict (prefers ISO sort_date/ts, then parsed day/month)."""
    for k in ("sort_date", "ts", "created_at"):
        raw = str(entry.get(k) or "").strip()
        m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
        if m_iso:
            return (int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)), raw)
    disp = str(entry.get("date") or "").strip()
    first_tok = disp.split(",", 1)[0].strip()
    m_dm = re.match(r"^(\d{1,2})\s+([A-Za-z]{3,9})(?:\s+(\d{4}))?", first_tok)
    if m_dm:
        day = int(m_dm.group(1))
        mon = _MONTH_NUM.get(m_dm.group(2)[:3].lower(), 99)
        yr = int(m_dm.group(3)) if m_dm.group(3) else 0
        return (yr, mon, day, first_tok)
    return (9999, 99, 99, disp)


def read_proof_by_board_key(coordinator_state_dir: Path | None = None) -> tuple[dict[str, str], list[str]]:
    """Read conservative structured proof status per Plane board key from coordinator intents + closeouts.

    Reads `<sha>.json.new.json` before `<sha>.json` to match land-io.ts.
    Returns `(proof_by_key, errors)` where a board key is labeled only when every intent for that
    key has a complete closeout (no non-empty `not_done` lines/examples, no empty installation
    observation, and no unreadable intent/closeout file):
      - 'seen in real use (installed)' when every intent has a non-empty installation observation;
      - 'seen in real use' when every intent has a non-empty use or installation observation;
      - 'checked by fresh reader' when every intent has a non-empty instructions observation;
      - omitted (callers render 'no evidence found') otherwise.
    """
    base = coordinator_state_dir
    if base is None:
        xdg = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        base = xdg / "coordinator"
    intents_dir = base / "intents"
    closeouts_dir = base / "closeouts"
    errors: list[str] = []
    if not intents_dir.is_dir() or not closeouts_dir.is_dir():
        return {}, errors
    try:
        intent_files = sorted(intents_dir.glob("*.json"))
    except OSError as exc:
        return {}, [f"intents dir: {exc}"]

    by_plane: dict[str, list[str]] = {}
    unreadable_intents = False
    for p in intent_files:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{p.name}: {exc}")
            unreadable_intents = True
            continue
        if not isinstance(doc, dict):
            errors.append(f"{p.name}: not a JSON object")
            unreadable_intents = True
            continue
        planes = extract_plane_keys(str(doc.get("plane") or ""))
        sha = str(doc.get("sha256") or p.stem).strip()
        if not planes or not sha:
            continue
        for plane in planes:
            shas = by_plane.setdefault(plane, [])
            if sha not in shas:
                shas.append(sha)

    if unreadable_intents:
        return {}, errors

    out: dict[str, str] = {}
    for plane, shas in by_plane.items():
        all_installed_clean = True
        all_have_use_or_inst = True
        all_have_instructions = True
        for sha in shas:
            cp_new = closeouts_dir / f"{sha}.json.new.json"
            cp_old = closeouts_dir / f"{sha}.json"
            cp = cp_new if cp_new.is_file() else (cp_old if cp_old.is_file() else None)
            if cp is None:
                all_installed_clean = all_have_use_or_inst = all_have_instructions = False
                break
            try:
                cd = json.loads(cp.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                errors.append(f"{cp.name}: {exc}")
                all_installed_clean = all_have_use_or_inst = all_have_instructions = False
                break
            if not isinstance(cd, dict):
                errors.append(f"{cp.name}: not a JSON object")
                all_installed_clean = all_have_use_or_inst = all_have_instructions = False
                break
            has_not_done = any(
                isinstance(entry, dict) and str(entry.get("not_done") or "").strip()
                for sec in ("lines", "examples")
                for entry in (cd.get(sec) or [])
            )
            obs = cd.get("observations")
            if has_not_done or not isinstance(obs, dict) or not obs:
                all_installed_clean = all_have_use_or_inst = all_have_instructions = False
                break
            has_nonempty_inst = False
            has_empty_inst = False
            has_use_or_inst = False
            has_instructions = False
            for rec in obs.values():
                if not isinstance(rec, dict):
                    continue
                kind = str(rec.get("kind") or "").strip().lower()
                res = str(rec.get("result") or "").strip()
                if kind == "installation":
                    if res:
                        has_nonempty_inst = True
                        has_use_or_inst = True
                    else:
                        has_empty_inst = True
                elif kind == "use" and res:
                    has_use_or_inst = True
                elif kind == "instructions" and res:
                    has_instructions = True
            if not has_nonempty_inst or has_empty_inst:
                all_installed_clean = False
            if not has_use_or_inst:
                all_have_use_or_inst = False
            if not (has_instructions or has_use_or_inst):
                all_have_instructions = False
        if all_installed_clean:
            out[plane] = "seen in real use (installed)"
        elif all_have_use_or_inst:
            out[plane] = "seen in real use"
        elif all_have_instructions:
            out[plane] = "checked by fresh reader"
    return out, errors


def consolidate_unread_lines(
    unread_lines: list[str],
    ctx_bundle: dict,
    *,
    seen_keys: set[str] | None = None,
    memo_store: dict | None = None,
    use_memo: bool = True,
    ending_for=None,
    proof_by_key: dict[str, str] | None = None,
) -> tuple[list[str], set[tuple[str, str, int]], set[str], dict]:
    """Consolidate `# Unread results and answers` into one entry per subject with newest state, links, Q&A,
    and item-level memoization. Never drops or hides any unacknowledged item or merge receipt!

    Returns `(out_lines, covered_pr_refs, covered_board_keys, memo_stats)`.
    """
    if not unread_lines or not ctx_bundle:
        return unread_lines, set(), set(), {"hits": 0, "misses": 0, "hit_ids": []}

    unread_items = ctx_bundle.get("unread_items") or []
    unread_by_id = ctx_bundle.get("unread_by_id") or {}
    unread_resolved_keys = ctx_bundle.get("unread_resolved_keys") or {}
    links_map = ctx_bundle.get("links_map") or {}
    t3_messages = ctx_bundle.get("t3_messages") or {}
    next_asst_by_msg = ctx_bundle.get("next_asst_by_msg") or {}
    looked_up_mids = ctx_bundle.get("looked_up_mids")
    pr_keys = ctx_bundle.get("pr_keys") or {}
    allowed_projects = ctx_bundle.get("allowed_projects")
    contexts_for = ctx_bundle.get("contexts_for")
    plane_err = ctx_bundle.get("plane_error")
    memo_entries = (memo_store or {}).get("entries") if isinstance(memo_store, dict) else {}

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
        for host, repo, pnum in _item_pr_refs(it):
            for k in pr_keys.get((host, repo, pnum), []):
                if k not in ks:
                    ks.append(k)
        return ks

    def _is_open_item(it: dict) -> bool:
        uid = str(it.get("id") or "")
        return is_unanswered_result(
            flat(it.get("result")),
            bool((links_map.get(uid) or {}).get("open_question")),
        )

    # 1. Extract numbered items (`N. [m-xxxx] ...`), folded subjects, and preserve preamble/footer/unrecognized lines
    item_header_re = re.compile(r"^(\d+)\.\s+\[(m-\d+)\]\s+(.*)$")
    num_by_id: dict[str, int] = {}
    ordered_active_ids: list[str] = []
    seen_active_ids: set[str] = set()
    preamble_lines: list[str] = []
    footer_lines: list[str] = []
    unrecognized_lines: list[str] = []

    i = 0
    while i < len(unread_lines):
        line = unread_lines[i]
        m = item_header_re.match(line)
        if m:
            num, uid = int(m.group(1)), m.group(2)
            num_by_id[uid] = num
            if uid not in seen_active_ids:
                seen_active_ids.add(uid)
                ordered_active_ids.append(uid)
            i += 1
            while i < len(unread_lines) and unread_lines[i].startswith("   "):
                i += 1
            continue
        m_fold = FOLDED_SUBJECT_RE.match(line)
        if m_fold:
            subj = m_fold.group(1).strip()
            matched_fold = False
            for fit in unread_items:
                if (
                    fit.get("status") == "unread"
                    and not fit.get("in_backlog")
                    and str(fit.get("subject") or "") == subj
                ):
                    matched_fold = True
                    fid = str(fit.get("id") or "")
                    if fid and fid not in seen_active_ids:
                        seen_active_ids.add(fid)
                        ordered_active_ids.append(fid)
            if not matched_fold:
                unrecognized_lines.append(line)
            i += 1
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("Older unread by subject"):
            i += 1
            continue
        if line.startswith(("Note:", "Warning:", "Error:", "Could not ")):
            preamble_lines.append(line)
        elif any(p in line.lower() for p in ("backlog", "older unread items", "all unread results", "nothing unread", "see all", "say \"seen", "say 'seen")):
            footer_lines.append(line)
        else:
            unrecognized_lines.append(line)
        i += 1

    active_items = [unread_by_id[uid] for uid in ordered_active_ids if uid in unread_by_id]
    if not active_items:
        return unread_lines, set(), set(), {"hits": 0, "misses": 0, "hit_ids": []}

    # 2. Group active unread items into one entry per subject (primary board key first, else Saved news prefix / subject)
    groups: dict[str, dict] = {}
    group_order: list[str] = []
    covered_pr_refs: set[tuple[str, str, int]] = set()
    covered_board_keys: set[str] = set()
    unlinked_news_items = [it for it in active_items if not _keys_for_unread(it)]
    news_shared_prefixes = _saved_news_shared_prefixes(unlinked_news_items)

    for it in active_items:
        uid = str(it.get("id") or "")
        ks = _keys_for_unread(it)
        if ks:
            primary_k = ks[0]
            covered_board_keys.update(ks)
            gkey = f"board:{primary_k}"
            b_ctx = (ctx_bundle.get("board_contexts") or {}).get(primary_k)
            gtitle = (b_ctx.get("title") if b_ctx else "") or flat(it.get("subject") or primary_k)
            g_board_keys = list(ks)
        else:
            subj = flat(it.get("subject") or "General")
            if subj == "Saved news":
                pref = news_shared_prefixes.get(uid) or ""
                if pref:
                    gkey = f"news:{_slugify_subject(pref)}"
                    gtitle = pref
                else:
                    gkey = f"unread:{uid}"
                    gtitle = clip(flat(it.get("title") or subj), 90)
            else:
                gkey = f"subject:{_slugify_subject(subj)}"
                gtitle = subj
            g_board_keys = []

        if gkey not in groups:
            groups[gkey] = {"id": gkey, "title": gtitle, "board_keys": list(g_board_keys), "items": []}
            group_order.append(gkey)
        else:
            for k in g_board_keys:
                if k not in groups[gkey]["board_keys"]:
                    groups[gkey]["board_keys"].append(k)
        groups[gkey]["items"].append(it)

    # Sort subjects newest-first by their newest item timestamp
    def _item_ts(it: dict) -> str:
        return str(it.get("updated_at") or it.get("recorded_at") or it.get("asked_at") or "")

    group_order.sort(key=lambda gk: max((_item_ts(x) for x in groups[gk]["items"]), default=""), reverse=True)

    # 3. Render one consolidated entry per subject (keeping every unread answer AND every merge receipt; nothing is suppressed!)
    out: list[str] = list(preamble_lines)
    memo_stats: dict = {"hits": 0, "misses": 0, "hit_ids": []}

    for gk in group_order:
        grp = groups[gk]
        gitems = sorted(grp["items"], key=_item_ts, reverse=True)
        g_board_keys = grp["board_keys"]
        kept_items = list(gitems)

        newest = kept_items[0]
        newest_ts = _item_ts(newest)
        newest_date = fmt_date(newest_ts)
        ctxs = contexts_for(g_board_keys) if (g_board_keys and contexts_for) else []

        # Build clear-command hint covering EVERY item in this subject
        all_group_ids = [str(it.get("id") or "") for it in gitems if it.get("id")]
        numbered_tokens = [str(num_by_id[uid]) for uid in all_group_ids if uid in num_by_id]
        unnumbered_ids = [uid for uid in all_group_ids if uid not in num_by_id]
        clear_parts = []
        if numbered_tokens:
            clear_parts.append(f"unread-results seen {' '.join(numbered_tokens)}")
        if unnumbered_ids:
            clear_parts.append(f"unread-results seen --id {','.join(unnumbered_ids)}")
        clear_hint = " ; ".join(clear_parts)

        # Compute deterministic fingerprint over EVERY unclipped fact in this subject entry
        newest_open_flag = _is_open_item(newest)
        # The result line already carries its status and any unlinked reply previews.
        unlinked_ctx_text = "" if ctxs else _format_unlinked_unread_context(newest, t3_messages)
        memo_id = f"unread:{g_board_keys[0]}" if g_board_keys else gk
        scoped_plane_err = _scoped_plane_error(ctxs, ctx_bundle.get("plane_global_error"))
        rel_state = related_state_for_keys(ctx_bundle, g_board_keys)
        fp_items = []
        item_endings: dict[str, tuple[str, str]] = {}
        for it in kept_items:
            uid_i = str(it.get("id") or "")
            it_ks = _keys_for_unread(it)
            it_text = f"{it.get('title') or ''} {it.get('request') or ''} {it.get('result') or ''}"
            it_end_disp, it_end_fp = ending_for(it_ks, it_text) if callable(ending_for) else ("", "")
            item_endings[uid_i] = (it_end_disp, it_end_fp)
            am = str(it.get("asked_message_id") or "")
            owner_txt_i, owner_date_i = _owner_ask_from_t3(it, t3_messages, full=True)
            it_open = _is_open_item(it)
            unlinked_replies_full = []
            if it_open:
                c_o, _c_u, nxt_r = _classify_unanswered(
                    am, next_asst_by_msg, looked_up_mids, after_ts=str(it.get("updated_at") or "") or None
                )
                unlinked_replies_full = [
                    {"open": c_o, "time": r.get("time") or "", "text": r.get("full_text") or r.get("snippet") or ""}
                    for r in nxt_r
                ] if nxt_r else [{"open": c_o}]
            fp_items.append({
                "id": uid_i,
                "updated_at": _item_ts(it),
                "kind": str(it.get("kind") or ""),
                "title": flat(it.get("title")),
                "request": flat(it.get("request")),
                "result": flat(it.get("result")),
                **({"background": it["background"]} if it.get("background") else {}),
                "links": list(it.get("links") or []),
                "owner_message_id": am,
                "owner_message_date": owner_date_i,
                "owner_message_text": owner_txt_i,
                "open": it_open,
                "unlinked_replies": unlinked_replies_full,
                "ending": it_end_fp,
            })
        newest_ending_display = item_endings.get(str(newest.get("id") or ""), ("", ""))[0]
        ctx_first_asks = [
            c["first_ask"]
            for c in ctxs
            if isinstance(c, dict) and isinstance(c.get("first_ask"), dict) and (c["first_ask"].get("date") or c["first_ask"].get("sort_date"))
        ]
        if ctx_first_asks:
            earliest_fa = min(ctx_first_asks, key=_date_sort_key)
            first_date_str = str(earliest_fa.get("date") or "").split(",", 1)[0].strip()
            first_asked_label = f"First asked: {first_date_str}" if first_date_str else ""
        else:
            verified_owner_dates = []
            for x in kept_items:
                _o_txt, o_date = _owner_ask_from_t3(x, t3_messages, full=False)
                if o_date:
                    verified_owner_dates.append({"date": o_date, "ts": str(x.get("asked_at") or "")})
            if verified_owner_dates:
                earliest_vo = min(verified_owner_dates, key=_date_sort_key)
                first_asked_label = f"First asked: {earliest_vo['date']}"
            else:
                first_asked_label = ""
        proof_label = ""
        if g_board_keys:
            key_statuses = [
                str((proof_by_key or {}).get(str(bk).upper()) or "no evidence found")
                for bk in g_board_keys
            ]
            if all(s == "seen in real use (installed)" for s in key_statuses):
                proof_label = "seen in real use (installed)"
            elif all(s in ("seen in real use", "seen in real use (installed)") for s in key_statuses):
                proof_label = "seen in real use"
            elif all(s in ("checked by fresh reader", "seen in real use", "seen in real use (installed)") for s in key_statuses):
                proof_label = "checked by fresh reader"
            else:
                proof_label = "no evidence found"
        fp_payload = {
            "kind": "unread_subject",
            "id": memo_id,
            "title": grp["title"],
            "plane_error": scoped_plane_err,
            "related_state": rel_state,
            "contexts": _canonical_context_facts(ctxs),
            "unlinked_context": unlinked_ctx_text,
            "first_asked": first_asked_label,
            "proof": proof_label,
            "items": fp_items,
        }
        fp_hash = compute_subject_fingerprint(fp_payload)

        cached = memo_entries.get(memo_id) if (use_memo and isinstance(memo_entries, dict)) else None
        key_label = f" ({', '.join(g_board_keys)})" if g_board_keys else ""
        if isinstance(cached, dict) and str(cached.get("hash") or "") == fp_hash and str(cached.get("text") or "").strip():
            memo_stats["hits"] += 1
            memo_stats["hit_ids"].append(memo_id)
            d_s = f"; newest {newest_date}" if newest_date else ""
            out.append(f"### {grp['title']}{key_label} — [CACHED — check against full item{d_s}; key={memo_id}@{fp_hash}]")
            out.append(str(cached["text"]).strip())
        else:
            memo_stats["misses"] += 1
            d_s = f", newest {newest_date}" if newest_date else ""
            out.append(f"### {grp['title']}{key_label} — {len(kept_items)} unread{d_s} [WRITE NEW — save as === {memo_id}@{fp_hash} ===]")
        if ctxs:
            out.extend(format_context_block(ctxs, plane_err, seen_keys=seen_keys))
        else:
            out.append(unlinked_ctx_text)

        newest_id = str(newest.get("id") or "")
        newest_num = f"#{num_by_id[newest_id]} " if newest_id in num_by_id else ""
        newest_title = flat(newest.get("title"))
        newest_res = _unread_result(newest)
        newest_req = flat(newest.get("request"))
        newest_tag = _format_open_status_tag(newest, next_asst_by_msg, looked_up_mids, prefix=" ") if newest_open_flag else ""
        req_bit = (
            f' [Asked: "{newest_req}"]'
            if newest_req and not newest_req.lower().startswith("saved update from ") and newest_req.lower() != newest_title.lower()
            else ""
        )
        # A saved notice often uses the opening words of its own body as the title.
        prefix = "" if newest_res.startswith(newest_title) and not req_bit else f"{newest_title}{req_bit} — "
        out.append(f"Newest state ({newest_num}[{newest_id}], {newest_date or 'recent'}): {prefix}{newest_res}{newest_tag}")
        if first_asked_label:
            out.append(first_asked_label)
        if proof_label:
            out.append(f"Proof: {proof_label}")
        if newest_ending_display:
            out.append(f"Ending: {newest_ending_display}")
        links = _extra_links(newest, newest_res)
        if links:
            out.append("Links: " + " | ".join(links))

        if len(kept_items) > 1:
            newest_am = str(newest.get("asked_message_id") or "")
            out.append(f"Earlier unread in this subject ({len(kept_items) - 1} older):")
            for old_it in kept_items[1:]:
                oid = str(old_it.get("id") or "")
                onum = f"#{num_by_id[oid]} " if oid in num_by_id else ""
                odate = fmt_date(_item_ts(old_it))
                otitle = flat(old_it.get("title"))
                ores = _unread_result(old_it)
                oreq = flat(old_it.get("request"))
                oopen = _is_open_item(old_it)
                otag = _format_open_status_tag(old_it, next_asst_by_msg, looked_up_mids, prefix=" ") if oopen else ""
                links = _extra_links(old_it, ores)
                olinks = f" ({', '.join(links)})" if links else ""
                oreq_bit = ""
                if oreq and not oreq.lower().startswith("saved update from ") and oreq.lower() != otitle.lower():
                    oreq_bit = f' [Asked: "{oreq}"]'
                old_end_disp = item_endings.get(oid, ("", ""))[0]
                end_bit = f" — Ending: {old_end_disp}" if old_end_disp else ""
                prefix = "" if ores.startswith(otitle) and not oreq_bit else f"{otitle}{oreq_bit}: "
                out.append(f"- {onum}[{oid}] ({odate}) {prefix}{ores}{olinks}{otag}{end_bit}")
                if not ctxs:
                    old_am = str(old_it.get("asked_message_id") or "")
                    if old_am and old_am != newest_am:
                        o_ctx = _format_unlinked_unread_context(old_it, t3_messages)
                        if "none on record" not in o_ctx:
                            out.append(f"  {o_ctx}")

        out.append(f"To clear: {clear_hint}")
        out.append("")

    if unrecognized_lines:
        out.extend(unrecognized_lines)
    if footer_lines:
        out.extend(footer_lines)
    return out, covered_pr_refs, covered_board_keys, memo_stats


def fmt_time(iso_str: str | None) -> str:
    dt = fs.parse_time(iso_str) if iso_str else None
    if dt is None:
        return str(iso_str or "")[:16]
    u = dt.astimezone(timezone.utc)
    return f"{u.day} {u.strftime('%b %H:%M')}Z"


def format_chat_for_query(
    query: str,
    *,
    db_path: Path,
    main_thread_id: str,
    state_dir: Path,
    now: datetime,
    days: int = 14,
    errors_out: list[str] | None = None,
) -> list[str]:
    """Return raw Main chat messages (and Main's next replies) for ONE board item or search query on demand."""
    q = str(query or "").strip()
    if not q:
        return ["No item or query given for --chat-for."]
    if not db_path.is_file():
        msg = f"Could not read T3 database at {db_path}."
        if errors_out is not None:
            errors_out.append(msg)
        return [msg]

    owner_prefix = fs.owner_message_prefix()

    def _who_and_safe_mid(mid_val: object, role_val: object, payload_obj: dict) -> tuple[str, str]:
        raw_mid = str(mid_val or "")
        safe_mid = SIGN_IN_MSG_RE.sub("[voice]:", raw_mid)
        if role_val == "user" and payload_obj.get("createdBy") == "user":
            return "Owner", safe_mid
        if role_val == "user" and owner_prefix and raw_mid.startswith(owner_prefix):
            return "Owner (voice)", safe_mid
        if role_val == "assistant":
            return "Main", safe_mid
        return "Agent", safe_mid

    cache_path = state_dir / "plane-context-cache.json"
    cached_plane, _ = load_plane_cache(cache_path)
    items_map = cached_plane.get("items") if isinstance(cached_plane.get("items"), dict) else {}
    upper_q = q.upper()
    target_mids: list[str] = []
    search_terms: list[str] = [q.lower()]
    header = f"# Chat history for {q}"

    if upper_q in items_map and isinstance(items_map[upper_q], dict):
        pe = items_map[upper_q]
        header = f"# Chat history for {upper_q}: {flat(pe.get('name'))}"
        parsed = parse_plane_description(str(pe.get("description_html") or ""), pe.get("comments") or [])
        for blk in parsed["asks"]:
            for _tid, mid in blk["ptrs"]:
                if mid not in target_mids:
                    target_mids.append(mid)
        search_terms.append(upper_q.lower())

    out = [header, ""]
    shown_mids: set[str] = set()
    min_ts = (now - timedelta(days=days)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        con = fs.connect_ro(db_path)
        try:
            # 1. Exact board-cited messages + Main's next 2 replies after each
            if target_mids:
                ph = ",".join("?" for _ in target_mids)
                cited_rows = con.execute(
                    f"SELECT message_id, thread_id, role, created_at, payload_json FROM orchestration_v2_projection_messages "
                    f"WHERE message_id IN ({ph}) ORDER BY created_at ASC",
                    target_mids,
                ).fetchall()
                for mid, tid, role, ts, raw in cited_rows:
                    shown_mids.add(str(mid))
                    try:
                        p = json.loads(raw or "{}")
                    except ValueError:
                        p = {}
                    who, safe_mid = _who_and_safe_mid(mid, role, p)
                    out.append(f"[{fmt_time(ts)}] {who} ({safe_mid}):")
                    out.append(clean_owner_text(str(p.get("text") or ""))[:1500])
                    replies = con.execute(
                        "SELECT message_id, created_at, json_extract(payload_json, '$.text') "
                        "FROM orchestration_v2_projection_messages "
                        "WHERE thread_id = ? AND role = 'assistant' AND created_at > ? ORDER BY created_at ASC LIMIT 2",
                        (tid, ts),
                    ).fetchall()
                    for rmid, rts, rtxt in replies:
                        if rtxt:
                            shown_mids.add(str(rmid))
                            out.append(f"  -> Main ({fmt_time(rts)}): {clip(flat(rtxt), 600)}")
                    out.append("")

            # 2. Recent Main messages matching the query string directly
            rows = con.execute(
                "SELECT message_id, role, created_at, payload_json FROM orchestration_v2_projection_messages "
                "WHERE thread_id = ? AND created_at >= ? ORDER BY created_at DESC LIMIT 800",
                (main_thread_id, min_ts),
            ).fetchall()
            hits = []
            for mid, role, ts, raw in reversed(rows):
                if str(mid) in shown_mids:
                    continue
                try:
                    p = json.loads(raw or "{}")
                except ValueError:
                    continue
                txt = str(p.get("text") or "")
                low = txt.lower()
                if any(term in low for term in search_terms):
                    who, safe_mid = _who_and_safe_mid(mid, role, p)
                    hits.append((ts, who, safe_mid, clean_owner_text(txt)[:1000]))
            if hits:
                out.append(f"## Recent Main messages matching {q!r} ({len(hits[-20:])} shown of {len(hits)})")
                for ts, who, safe_mid, txt in hits[-20:]:
                    out.append(f"[{fmt_time(ts)}] {who} ({safe_mid}): {txt}")
                    out.append("")
        finally:
            con.close()
    except sqlite3.Error as exc:
        msg = f"Could not read chat history: {exc}"
        if errors_out is not None:
            errors_out.append(msg)
        out.append(msg)

    if len(out) <= 2:
        out.append(f"No chat messages found for {q!r} in the last {days} days.")
    return out
