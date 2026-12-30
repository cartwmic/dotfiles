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

OWNER_MOVERS = frozenset({None, "", "unknown", "owner", "both", "owner-or-agent"})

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
_RANGE_RE = re.compile(r"\b(\d+)\s*(?:[-–—]|to|through)\s*(\d+)\b", re.I)
_INT_RE = re.compile(r"(?<![A-Za-z0-9_])#?(\d+)(?![A-Za-z0-9_]|\.\d)")

# Leading writer-only metadata lines emitted by `fleet-view --card N` that Main may omit or replace with a heading.
_WRITER_HEADER_RE = re.compile(r"^\*\*\d+\.\s+(?:Question|Request|Approval|Gate)\b.*\*\*\s*$")
_WRITER_MARKER_RE = re.compile(r"^\[(?:VERBATIM|WRITE NEW)\b.*\]\s*$")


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
        if 0 < hi - lo <= 100:
            for n in range(lo, hi + 1):
                if n in open_numbers:
                    found.add(n)
    for m in _INT_RE.finditer(cleaned):
        n = int(m.group(1))
        if n in open_numbers:
            found.add(n)
    return sorted(found)


def has_finished_card_text(reply_text: str, rendered_card: str) -> bool:
    """Return True iff `reply_text` contains the card's finished owner-facing text word for word (ignoring whitespace)."""
    expected = normalize_ws(owner_facing_card_text(rendered_card))
    if not expected:
        return False
    return expected in normalize_ws(reply_text)


def find_missing_cards(
    reply_text: str,
    open_numbers: set[int],
    render_fn,
) -> tuple[list[int], list[int], dict[int, str], dict[str, str]]:
    """Return `(mentioned, missing, rendered_by_num, render_errors)` for `reply_text`.

    When a referenced card's finished text IS present in `reply_text`, its matched text is removed before
    checking whether other open numbers (such as inline `1.` / `2.` steps inside that pasted card) were
    independently referenced outside the pasted card.
    """
    initial = extract_referenced_open_numbers(reply_text, open_numbers)
    if not initial:
        return [], [], {}, {}
    rendered: dict[int, str] = {}
    render_errors: dict[str, str] = {}
    matched_texts: list[str] = []
    present: set[int] = set()
    norm_reply = normalize_ws(reply_text)
    for n in initial:
        paste, err = render_fn(n)
        if err:
            render_errors[str(n)] = err
            continue
        rendered[n] = paste
        expected = normalize_ws(owner_facing_card_text(paste))
        if expected and expected in norm_reply:
            present.add(n)
            matched_texts.append(expected)
    # Remove matched pasted cards from the normalized reply so inline numbers inside a pasted card
    # (e.g. "1. It only stops..." inside card 107) do not falsely trigger unrelated open cards.
    remainder = norm_reply
    for txt in matched_texts:
        remainder = remainder.replace(txt, " ")
    outside_refs = set(extract_referenced_open_numbers(remainder, open_numbers))
    mentioned = sorted(present | outside_refs)
    missing = [n for n in mentioned if n not in present]
    render_errors = {k: v for k, v in render_errors.items() if int(k) in missing}
    return mentioned, missing, rendered, render_errors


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
    """Load currently open decision cards AND owner gates (including folded card numbers) keyed by fixed numbers.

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
    oi_bin = os.environ.get("MAIN_REPLY_GUARD_OPEN_ITEMS_BIN") or str(Path.home() / ".local/bin/open-items")
    try:
        res = subprocess.run(
            [oi_bin, "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
        )
        # open-items exits 2 when gate-movers.json is missing while still emitting the valid JSON array on stdout.
        if res.returncode not in (0, 2):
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
        entry = {
            "runId": rid,
            "title": str(row.get("question") or ""),
        }
        nums_for_row: list[int] = []
        if rid in by_run and isinstance(by_run[rid], int) and by_run[rid] >= 1:
            nums_for_row.append(by_run[rid])
        for fc in (row.get("folded_cards") or []):
            fid = str(fc.get("runId") or "").strip() if isinstance(fc, dict) else (fc.strip() if isinstance(fc, str) else "")
            if fid and fid in by_run and isinstance(by_run[fid], int) and by_run[fid] >= 1:
                nums_for_row.append(by_run[fid])
        for n in nums_for_row:
            out[n] = entry
    return out, None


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

    Returns a continuation instruction string (prefixed with `agent-check [main-reply-guard / playbook: AGENT-736]:`
    and including the ready-to-paste finished card text or `fleet-view --card N` command) if any referenced open
    card is missing its finished text on a first stop, or None when the reply passes, is a retry, or is not from Main.
    """
    started = time.monotonic()
    if not is_main_thread(thread_id=thread_id, state_dir=state_dir):
        return None
    open_cards, load_err = load_open_cards(state_dir=state_dir)
    if load_err:
        log_guard_event({
            "outcome": "error-open-items",
            "error": load_err,
            "session": session,
            "is_retry": is_retry,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "reply_len": len(reply_text or ""),
        })
        return None
    if not open_cards:
        log_guard_event({
            "outcome": "skip-no-open-cards",
            "session": session,
            "is_retry": is_retry,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "open_count": 0,
            "reply_len": len(reply_text or ""),
        })
        return None
    mentioned, missing, rendered, render_errors = find_missing_cards(
        reply_text, set(open_cards.keys()), render_card_paste,
    )
    if not missing:
        log_guard_event({
            "outcome": "pass-retry" if is_retry else "pass",
            "session": session,
            "is_retry": is_retry,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "open_count": len(open_cards),
            "mentioned": mentioned,
            "missing": [],
            "reply_len": len(reply_text or ""),
        })
        return None
    if is_retry:
        log_guard_event({
            "outcome": "retry-still-missing",
            "session": session,
            "is_retry": True,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "open_count": len(open_cards),
            "mentioned": mentioned,
            "missing": missing,
            "render_errors": render_errors,
            "reply_len": len(reply_text or ""),
        })
        return None
    blocks: list[str] = []
    for n in missing:
        paste = owner_facing_card_text(rendered.get(n, ""))
        if paste:
            blocks.append(f"## {n}.\n{paste}")
        else:
            blocks.append(f"Card {n} could not be rendered automatically — run `fleet-view --card {n}` and paste its finished text.")
    log_guard_event({
        "outcome": "continue",
        "session": session,
        "is_retry": False,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "open_count": len(open_cards),
        "mentioned": mentioned,
        "missing": missing,
        "render_errors": render_errors,
        "reply_len": len(reply_text or ""),
    })
    nums_str = ", ".join(str(n) for n in missing)
    return (
        f"agent-check [main-reply-guard / playbook: AGENT-736]: Your reply mentioned open question(s) {nums_str} "
        f"without their finished text. Per the owner's standing rule, assume he has not read earlier messages and "
        f"post the full text below word for word now:\n\n"
        + "\n\n---\n\n".join(blocks)
    )
