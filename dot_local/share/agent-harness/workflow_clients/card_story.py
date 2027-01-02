"""Shared story fields, validation, formatting, and single-store persistence for decision cards.

Every new decision card carries five required fields:
  - what: what the thing is and does for the owner
  - happened: what happened and when
  - his_words: the owner's own words with a message link (t3-citation:// or t3-thread://),
    or "he has not said anything on this" after a real look
  - today: what is true today
  - choices: the choices (non-empty list)

Stories for both new cards and imported already-open cards are stored in one place:
`<state_dir>/card-paragraphs.json`, keyed by full workflow run ID.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import sqlite3

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)
from plain_sentence import first_sentence as _first_sentence

STORY_FIELDS = ("what", "happened", "his_words", "today")
NO_SAID_LOOKED_RE = re.compile(r"^he has not said anything on this\b.*?\blooked in\s+(.+)$", re.I)
MSG_LINK_RE = re.compile(r"(?:t3-citation|t3-thread)://\S+", re.I)
ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
ORIGIN_NOT_FOUND_RE = re.compile(r"^origin not found in the records,\s*looked in\s+(.+)$", re.I)

FILLER_PATTERNS = (
    re.compile(r"^(?:\d{4}-\d{2}-\d{2}\s+)?(?:the\s+)?review(?:\s+of\s+change\s+\d+(?:\s+in\s+\S+)?)?\s+left\s+(?:one|\d+)\s+issues?\s+unresolved\.?(?:\s+the\s+lead\s+needs\s+your\s+decision\s+before\s+the\s+change\s+can\s+go\s+ahead\.?)?$", re.I),
    re.compile(r"^(?:\d{4}-\d{2}-\d{2}\s+)?the\s+lead\s+needs\s+your\s+decision\s+before\s+the\s+change\s+can\s+go\s+ahead\.?$", re.I),
    re.compile(r"^(?:\d{4}-\d{2}-\d{2}\s+)?the\s+release\s+check\s+for\s+change\s+\d+\s+needs\s+your\s+decision\.?$", re.I),
    re.compile(r"^(?:\d{4}-\d{2}-\d{2}\s+)?check\s+the\s+numbered\s+lines(?:\s+and\s+exclusions)?(?:\s+against\s+the\s+original\s+request)?\.?$", re.I),
    re.compile(r"^(?:tbd|todo|n/?a|none|see above|as before|same as before|unknown)\.?$", re.I),
)

_STORY_HEADING_RE = re.compile(r"^###\s+(.+?)\s*<!--\s*([0-9a-f]{8,64})\s*-->\s*$")


def _clean_line(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip()


def extract_story(payload: dict) -> dict[str, str]:
    """Extract the four text story fields from either payload['story'] or top-level keys."""
    nested = payload.get("story") if isinstance(payload.get("story"), dict) else {}
    out: dict[str, str] = {}
    for field in STORY_FIELDS:
        raw = nested.get(field) if field in nested else payload.get(field)
        out[field] = _clean_line(raw)
    return out


def is_filler(text: str) -> bool:
    s = _clean_line(text)
    if not s:
        return True
    return any(pat.match(s) for pat in FILLER_PATTERNS)


def _invalid_calendar_date(text: str) -> str | None:
    for m in ISO_DATE_RE.finditer(text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            datetime.date(y, mo, d)
        except ValueError:
            return m.group(0)
    return None


def his_words_ok(text: str) -> bool:
    s = _clean_line(text)
    if not s:
        return False
    for pat in (NO_SAID_LOOKED_RE, ORIGIN_NOT_FOUND_RE):
        m = pat.match(s)
        if m:
            tail = m.group(1).strip(" .…)")
            return bool(tail) and not is_filler(tail)
    if MSG_LINK_RE.search(s):
        words = re.sub(r"[\[\]()\"'.,;:!?-]+", " ", MSG_LINK_RE.sub(" ", s)).strip()
        return bool(words) and not is_filler(words)
    return False


def story_problem(payload: dict, *, require_choices: bool = True) -> str | None:
    """Return a plain error naming every missing or invalid story field, or None when valid."""
    story = extract_story(payload)
    missing = [f for f in STORY_FIELDS if not story[f]]
    if require_choices:
        choices = payload.get("choices")
        if not isinstance(choices, list) or len(choices) == 0:
            missing.append("choices")
    if missing:
        return (
            "missing required story field(s): "
            + ", ".join(missing)
            + '. Supply what (what it is and does), happened (what happened and when), '
            + 'his_words (his words with a t3-citation:// or t3-thread:// link, or "he has not said anything on this"), '
            + "today (what is true today), and top-level choices."
        )
    for field in ("what", "happened", "today"):
        if is_filler(story[field]):
            return (
                f'story field "{field}" is generic filler and does not tell the story: '
                f'"{story[field][:120]}". Write the real plain-English facts for this item.'
            )
    if not ISO_DATE_RE.search(story["happened"]):
        return 'story field "happened" must include a real YYYY-MM-DD date saying when it happened.'
    bad_date = _invalid_calendar_date(story["happened"])
    if bad_date:
        return f'story field "happened" has an invalid calendar date "{bad_date}". Use a real YYYY-MM-DD date.'
    event_body = _clean_line(ISO_DATE_RE.sub(" ", story["happened"])).strip(" .:-—–")
    if not event_body or is_filler(event_body):
        return 'story field "happened" must describe what happened in addition to the YYYY-MM-DD date.'
    if not his_words_ok(story["his_words"]):
        return (
            'story field "his_words" must include the owner\'s words with a message link (t3-citation:// or t3-thread://), '
            'or say "he has not said anything on this" / "Origin not found in the records, looked in <places>" after checking.'
        )
    return None


def _ensure_sentence(text: str) -> str:
    s = _clean_line(text)
    if not s:
        return ""
    return s if s[-1] in ".?!\"'”’)" else s + "."


def format_story(payload_or_story: dict, *, decision: str = "") -> str:
    """Assemble the finished plain-English story from the four text story fields (and optional question heading)."""
    story = extract_story(payload_or_story) if "story" in payload_or_story or any(k in payload_or_story for k in STORY_FIELDS) else {}
    parts = [_ensure_sentence(story.get(f, "")) for f in STORY_FIELDS if story.get(f)]
    body = " ".join(parts)
    q = _clean_line(decision or (payload_or_story.get("decision") if isinstance(payload_or_story, dict) else ""))
    if q and body:
        return f"{q}\n\n{body}"
    return body or q


def stories_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / "card-paragraphs.json"


def save_card_story(state_dir: str | Path, run_id: str, story_text: str) -> Path:
    """Atomically store `story_text` under `run_id` in `<state_dir>/card-paragraphs.json` (mode 0600, flock-protected)."""
    rid = str(run_id or "").strip()
    text = str(story_text or "").strip()
    if not rid or not text:
        raise ValueError("run_id and story_text must be non-empty")
    path = stories_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_file = path.parent / ".card-store.lock"
    with open(lock_file, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            data: dict[str, str] = {}
            if path.exists():
                raw_text = path.read_text(encoding="utf-8")
                if not raw_text.strip():
                    raise ValueError(f"{path} is empty or corrupt")
                loaded = json.loads(raw_text)
                if not isinstance(loaded, dict):
                    raise ValueError(f"{path} must contain a JSON object")
                data = {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}
            data[rid] = text
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".card-paragraphs-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, indent=2, ensure_ascii=False)
                    handle.write("\n")
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    return path


def parse_stories_markdown(md_text: str) -> list[tuple[str, str, str]]:
    """Parse `### <Title> <!-- <hex> -->` sections into `(prefix, title, body)` tuples."""
    entries: list[tuple[str, str, str]] = []
    cur_prefix: str | None = None
    cur_title = ""
    cur_lines: list[str] = []

    def _flush() -> None:
        if cur_prefix is not None:
            body = "\n".join(cur_lines).strip()
            if body:
                entries.append((cur_prefix.lower(), cur_title.strip(), body))

    for raw_line in md_text.splitlines():
        m = _STORY_HEADING_RE.match(raw_line.strip())
        if m:
            _flush()
            cur_title, cur_prefix = m.group(1).strip(), m.group(2).strip()
            cur_lines = []
        elif raw_line.startswith("## ") and cur_prefix is not None:
            _flush()
            cur_prefix = None
            cur_title = ""
            cur_lines = []
        elif cur_prefix is not None:
            cur_lines.append(raw_line.rstrip())
    _flush()
    return entries


def decision_by_key(db, key):
    row = db.execute("""SELECT run_id, status, result_json FROM workflow_runs
                        WHERE workflow='decision' AND idempotency_key=?""", (key,)).fetchone()
    if row:
        return {"runId": row[0], "status": row[1], "result": json.loads(row[2] or "{}")}


def existing_decision(key):
    path = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3") / "userdata/statev2.sqlite"
    if not path.is_file():
        return None
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return decision_by_key(db, key)
    finally:
        db.close()


def imported_question(text: str) -> str | None:
    if "\n- **Advice:**" not in text or "[Full record](" not in text:
        return None
    _, sep, rest = text.partition("\n\n")
    if sep and rest.startswith("**"):
        _, q_sep, after_q = rest.partition("\n\n")
        if q_sep and not after_q.startswith("- **"):
            return rest
    return text if question_heading(text) else None


def resolve_story_imports(md_text: str, run_ids: list[str]) -> tuple[dict[str, str], list[str]]:
    """Resolve markdown story prefixes against full `run_ids`. Returns `(mapping, errors)`."""
    parsed = parse_stories_markdown(md_text)
    if not parsed:
        return {}, ["no story sections found (expected '### Title <!-- 8hex -->')"]
    mapping: dict[str, str] = {}
    errors: list[str] = []
    clean_ids = [str(r).strip() for r in run_ids if str(r).strip()]
    for prefix, title, body in parsed:
        matches = [r for r in clean_ids if r.lower().startswith(prefix)]
        if len(matches) == 1:
            mapping[matches[0]] = imported_question(body) or f"{title}\n\n{body}"
        elif len(matches) == 0:
            errors.append(f"no open decision card matches prefix {prefix} ({title})")
        else:
            errors.append(f"ambiguous prefix {prefix} ({title}): matches {', '.join(matches)}")
    return mapping, errors


def load_card_stories(state_dir: str | Path) -> dict[str, str]:
    """Read `<state_dir>/card-paragraphs.json` safely, returning `{}` if missing or invalid."""
    path = stories_path(state_dir)
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
        if isinstance(loaded, dict):
            return {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}
    except (OSError, ValueError):
        pass
    return {}


CARD_NUMBER_MIN = 201


def numbers_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / "card-numbers.json"


def assign_card_numbers(state_dir: str | Path, ordered_run_ids: list[str], *, prune: bool = False) -> dict[str, int]:
    """Assign each open run ID a persistent fixed number (new questions start at 201+; existing 1-19 stay until answered)."""
    clean_ids = [str(r).strip() for r in ordered_run_ids if str(r).strip()]
    path = numbers_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_file = path.parent / ".card-store.lock"
    with open(lock_file, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            nxt = CARD_NUMBER_MIN
            by_run: dict[str, int] = {}
            if path.exists():
                raw_text = path.read_text(encoding="utf-8")
                if not raw_text.strip():
                    raise ValueError(f"{path} is empty or corrupt")
                loaded = json.loads(raw_text)
                if not isinstance(loaded, dict):
                    raise ValueError(f"{path} must contain a JSON object")
                if isinstance(loaded.get("next"), int) and loaded["next"] >= CARD_NUMBER_MIN:
                    nxt = loaded["next"]
                raw_map = loaded.get("by_run")
                if isinstance(raw_map, dict):
                    for k, v in raw_map.items():
                        if isinstance(k, str) and isinstance(v, int) and v >= 1:
                            by_run[k] = v
                            if v >= nxt:
                                nxt = v + 1
            open_set = set(clean_ids)
            active: dict[str, int] = {k: v for k, v in by_run.items() if (k in open_set or not prune)}
            changed = len(active) != len(by_run)
            for rid in clean_ids:
                if rid not in active:
                    active[rid] = nxt
                    nxt += 1
                    changed = True
            if changed or not path.exists():
                fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".card-numbers-")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump({"next": nxt, "by_run": active}, handle, indent=2, sort_keys=True)
                        handle.write("\n")
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, path)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            return active
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


CHOICE_LABELS = {"approve": "Yes", "yes": "Yes", "reject": "No", "no": "No"}
CORRECTION_NOTE = "Correction (previous wording is in the Full record)."
CORRECTION_NO_ORIGINAL = "Correction (original not given)."

_SENTENCE_SPLIT_RE = re.compile(r"(?<!\b[A-Z]\.)(?<=[.!?])\s+(?=[A-Z0-9\"'`(])")
_BOLD_LINE_RE = re.compile(r"^\*\*[^*\n].*\*\*$")
_ACTION_CHOICE_VALUES = frozenset({"yes", "approve", "done"})


def correction_note(original: str | None, *, has_record: bool = True) -> str:
    """Return the visible correction line matching whether original text and a Full record link exist."""
    orig = (original or "").strip()
    if not orig:
        return CORRECTION_NO_ORIGINAL
    if has_record:
        return CORRECTION_NOTE
    return f"Correction. Original: {orig}"


def question_heading(text: str) -> str:
    """Return the bold question line from a formatted card (whether first or after background), or ''."""
    for line in str(text or "").splitlines():
        s = line.strip()
        if _BOLD_LINE_RE.match(s):
            return s
    return ""


def _split_sentences(text: str) -> list[str]:
    flat = " ".join(str(text or "").split()).strip()
    if not flat:
        return []
    raw = [p.strip() for p in _SENTENCE_SPLIT_RE.split(flat) if p.strip()]
    out: list[str] = []
    for part in raw:
        if out and re.fullmatch(r"\d+\.", out[-1]):
            out[-1] = out[-1] + " " + part
        else:
            out.append(part)
    return out


def _sentence_key(text: str) -> str:
    return re.sub(r"(?:[\s.,;:!?\"'“”‘’…()\[\]{}—–]|(?<!\S)-(?!\d)|-(?=\s|$))+", " ", text.casefold()).strip()


def _format_paragraphs(groups: list[list[str]]) -> str:
    """Join background sentence groups into short scannable paragraphs without adding words."""
    paras: list[str] = []
    for group in groups:
        if not group:
            continue
        words = sum(len(s.split()) for s in group)
        if words > 95 and len(group) >= 5:
            half = words // 2
            cur: list[str] = []
            acc = 0
            for i, s in enumerate(group):
                cur.append(s)
                acc += len(s.split())
                if acc >= half and i < len(group) - 1:
                    paras.append(" ".join(cur))
                    cur = []
                    acc = 0
            if cur:
                paras.append(" ".join(cur))
        else:
            paras.append(" ".join(group))
    return "\n\n".join(paras)


_HEADING_SPLIT_RE = re.compile(
    r"(?<!\b[A-Z]\.)(?<!\bvs\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\betc\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bNo\.)"
    r"(?<=[.!?])\s+(?=[A-Z0-9\"'`(])"
)


def _split_heading(raw_question: str) -> tuple[str, str, str]:
    """Split a question into (one_sentence_heading, moved_steps, extra_prose)."""
    flat = " ".join(str(raw_question or "").split()).strip()
    parts = [p.strip() for p in _HEADING_SPLIT_RE.split(flat) if p.strip()]
    if not parts:
        return flat, "", ""
    # Rejoin standalone numbered markers like "1." with the following text.
    sents: list[str] = []
    for part in parts:
        if sents and re.fullmatch(r"\d+\.", sents[-1]):
            sents[-1] = sents[-1] + " " + part
        else:
            sents.append(part)
    head = sents[0]
    tail = " ".join(sents[1:]).strip()
    if not tail:
        return head, "", ""
    m = re.match(r"^(?:Steps:\s*)?(1\.\s+.+)$", tail, re.I)
    if m:
        body = m.group(1)
        expected = 1
        for sm in re.finditer(r"(?:^|\s)(\d+)\.\s+", body):
            if int(sm.group(1)) == expected:
                expected += 1
        if expected >= 3:
            return head, body, ""
    if not head.endswith("?"):
        q_idx = next((i for i, s in enumerate(sents) if s.endswith("?")), -1)
        if q_idx > 0:
            head = sents[q_idx]
            prose = " ".join(sents[:q_idx] + sents[q_idx + 1:]).strip()
            return head, "", prose
    return head, "", tail


def reader_text(payload: dict) -> str:
    """Build the visible decision once: what it is + what happened, bold one-sentence question, choices, advice."""
    digest = payload["digest"]
    if not isinstance(digest, dict):
        raise ValueError("digest needs a question and context")

    def sentence(value, field):
        if not isinstance(value, str) or not value.strip() or is_filler(value):
            raise ValueError(f"Give a plain {field} for the reader")
        return " ".join(value.split())

    raw_question = sentence(digest.get("question", payload.get("decision")), "question")
    context = sentence(digest.get("context"), "background with the current situation and evidence")
    q_head, q_steps, q_prose = _split_heading(raw_question)

    labels = CHOICE_LABELS
    custom = digest.get("labels", {})
    if not isinstance(custom, dict) or custom.keys() & labels.keys():
        raise ValueError("Use custom labels only for choices other than yes and no")
    options: list[list[str]] = []
    for choice in payload["choices"]:
        value = choice if isinstance(choice, str) else choice["value"]
        if value in ("dismissed", "other"):
            continue
        label = sentence(custom.get(value) or labels.get(value) or value.replace("-", " ").capitalize(), "choice label")
        if not isinstance(choice, dict):
            raise ValueError(f"Give a plain consequence for {label} for the reader")
        meaning = sentence(choice.get("description"), f"consequence for {label}")
        meaning = re.sub(r"\s*I advise this\.$", "", meaning).strip() or meaning
        if choice.get("requireReason") and not re.search(r"(?:give a reason|in the note)\.?$", meaning, re.I):
            meaning += " Give a reason."
        options.append([label, meaning, value])
    if not options or len({label.casefold() for label, _, _ in options}) != len(options):
        raise ValueError("Give each choice a different label")
    if {label for label, _, _ in options} == {"Yes", "No"}:
        options.sort(key=lambda item: item[0], reverse=True)
    unattached_steps = ""
    if q_steps:
        attached = False
        for opt in options:
            if opt[2].casefold() in _ACTION_CHOICE_VALUES:
                opt[1] = f"{opt[1]} Steps: {q_steps}"
                attached = True
                break
        if not attached:
            unattached_steps = f"Steps: {q_steps}"

    advice = sentence(payload.get("recommendation"), "recommendation and reason")

    seen_keys: set[str] = set()
    first_group: list[str] = []
    story = extract_story(payload)
    if story.get("what") and not is_filler(story["what"]):
        what_one = _ensure_sentence(_first_sentence(story["what"]))
        if what_one:
            first_group.append(what_one)
            seen_keys.add(_sentence_key(what_one))

    groups: list[list[str]] = [first_group]
    blocks = (q_prose, context) if q_prose else (context,)
    for idx, raw_block in enumerate(blocks):
        target = groups[0] if idx == 0 else []
        for s in _split_sentences(raw_block):
            s_clean = s.strip()
            key = _sentence_key(s_clean)
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            target.append(s_clean)
        if idx > 0 and target:
            groups.append(target)
    if unattached_steps:
        groups.append([unattached_steps])

    background = _format_paragraphs(groups) or context
    bullets = "\n".join(f"- **{label}:** {meaning}" for label, meaning, _ in options) + f"\n- **Advice:** {advice}"
    return f"{background}\n\n**{q_head}**\n\n{bullets}"


def with_record(body: str, record_url: str) -> str:
    return f"{body}\n\n[Full record]({record_url})"
