#!/usr/bin/env python3
"""Pointer-only private capture and on-demand lookup for owner corrections to Main.

Stores ONLY authenticated message pointers (message_id, thread_id, reply_ids, timestamps)
in a private chmod-600 JSONL file keyed by message_id. Never copies message text,
passages, verdicts, or later evidence into the candidate store or logs.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import urllib.parse

DEFAULT_DB = Path.home() / ".t3/userdata/statev2.sqlite"
DEFAULT_SIGN_IN = Path.home() / ".config/agent-harness/owner-sign-in"
CITE_TARGET_RE = re.compile(r"t3-citation://v1/[^/\s]+/([^/\s]+)/([^?\s)]+)")
SIGN_IN_ID_RE = re.compile(r"message:mcp:client%3A[^\s:'\"]+:?")


class CandidateError(Exception):
    def __init__(self, message: str, code: int = 1, reason: str = "error"):
        super().__init__(message)
        self.code = code
        self.reason = reason


class CandidateRejected(CandidateError):
    """Permanent validation rejection (e.g. non-owner message, missing message, no prior reply)."""

    def __init__(self, message: str, reason: str):
        super().__init__(message, code=2, reason=reason)


class CandidateIOError(CandidateError):
    """Transient/storage failure (e.g. T3 DB unavailable or store write failed); must not advance cursors."""

    def __init__(self, message: str, reason: str = "io_error"):
        super().__init__(message, code=1, reason=reason)


def now_utc_str() -> str:
    override = (os.environ.get("UNREAD_RESULTS_NOW") or os.environ.get("UNREAD_RESULTS_NOW_UTC") or "").strip()
    if override:
        return override
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scrub_id(text: str) -> str:
    return SIGN_IN_ID_RE.sub("mcp-client:", text)


def default_state_dir() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    fleet = os.environ.get("FLEET_VIEW_STATE", "").strip()
    if fleet:
        return Path(fleet).expanduser()
    ops = os.environ.get("AGENT_OPS_STATE_DIR", "").strip()
    if ops:
        return Path(ops).expanduser()
    return root / "agent-ops"


def resolve_candidates_path(given: str | None = None, state_path: Path | None = None) -> Path:
    if given:
        return Path(given).expanduser()
    env = os.environ.get("CORRECTION_CANDIDATES_PATH", "").strip()
    if env:
        return Path(env).expanduser()
    if state_path is not None:
        return state_path.parent / "correction-candidates.jsonl"
    ur_state = os.environ.get("UNREAD_RESULTS_STATE", "").strip()
    if ur_state:
        return Path(ur_state).expanduser().parent / "correction-candidates.jsonl"
    return default_state_dir() / "correction-candidates.jsonl"


def read_sign_in_prefix(sign_in_path: Path) -> str | None:
    try:
        val = sign_in_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return f"message:mcp:client%3A{val}:" if val else None


@contextmanager
def _candidates_lock(path: Path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise CandidateIOError(f"cannot open candidate lock beside {path}: {exc}", "lock_error") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _open_db_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise CandidateIOError(f"T3 database missing at {db_path}", "db_missing")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=0.5)
        con.execute("PRAGMA query_only=1")
        con.execute("PRAGMA busy_timeout=500")
        return con
    except sqlite3.Error as exc:
        raise CandidateIOError(f"cannot read T3 database {db_path}: {exc}", "db_error") from exc


def _is_owner_row(message_id: str, role: str, payload_raw: str | None, prefix: str | None) -> tuple[bool, str]:
    if role != "user":
        return False, ""
    try:
        payload = json.loads(payload_raw or "{}")
    except ValueError:
        return False, ""
    text = str(payload.get("text") or "").strip()
    if not text:
        return False, ""
    created_by = payload.get("createdBy")
    is_owner = (created_by == "user") or bool(prefix and message_id.startswith(prefix))
    return is_owner, text


def extract_cited_reply_ids(con: sqlite3.Connection, owner_created_at: str, raw_text: str) -> list[tuple[str, str]]:
    """Return [(created_at, message_id)] for explicit t3-citation targets strictly before owner_created_at.

    Supports both same-thread and cross-thread citations (e.g. quoting an earlier Main chat).
    """
    found: dict[str, str] = {}
    for match in CITE_TARGET_RE.finditer(raw_text or ""):
        cited_thread = urllib.parse.unquote(match.group(1))
        encoded_mid = match.group(2)
        once = urllib.parse.unquote(encoded_mid)
        twice = urllib.parse.unquote(once)
        candidates = [once] if twice == once else [once, twice]
        for cid in candidates:
            row = con.execute(
                "SELECT message_id, thread_id, created_at, role FROM orchestration_v2_projection_messages "
                "WHERE message_id = ?",
                (cid,),
            ).fetchone()
            if not row:
                continue
            row_mid, row_tid, row_ts, row_role = str(row[0]), str(row[1] or ""), str(row[2] or ""), str(row[3] or "")
            if cited_thread and row_tid and row_tid != cited_thread:
                continue
            if row_role == "assistant" and row_ts < owner_created_at:
                found[row_mid] = row_ts
                break
    return sorted(((ts, mid) for mid, ts in found.items()), key=lambda x: (x[0], x[1]))


def _find_prev_owner_timestamp(
    con: sqlite3.Connection,
    thread_id: str,
    owner_created_at: str,
    sign_in_prefix: str | None,
) -> str:
    """Find the most recent authenticated owner message strictly before owner_created_at (no arbitrary row cap)."""
    cur = con.execute(
        "SELECT message_id, role, created_at, payload_json FROM orchestration_v2_projection_messages "
        "WHERE thread_id = ? AND role = 'user' AND created_at < ? "
        "ORDER BY created_at DESC",
        (thread_id, owner_created_at),
    )
    for umid, urole, uts, upayload in cur:
        ok, _ = _is_owner_row(str(umid), str(urole), upayload, sign_in_prefix)
        if ok:
            return str(uts or "")
    return ""


def resolve_reply_ids(
    con: sqlite3.Connection,
    thread_id: str,
    owner_created_at: str,
    raw_text: str,
    sign_in_prefix: str | None,
) -> list[str]:
    """Resolve prior assistant reply_ids for an authenticated owner correction.

    1. When explicit t3-citation:// targets resolve to valid prior assistant replies (same or earlier thread),
       return ONLY those cited replies so unrelated later intervening replies do not pollute earlier evidence.
    2. Otherwise, return all intervening assistant replies since the previous authenticated owner message
       in the same thread (falling back to the single nearest preceding assistant reply if none exist).
    """
    cited = extract_cited_reply_ids(con, owner_created_at, raw_text)
    if cited:
        return [mid for _, mid in cited]

    resolved: dict[str, str] = {}
    prev_owner_at = _find_prev_owner_timestamp(con, thread_id, owner_created_at, sign_in_prefix)

    if prev_owner_at:
        intervening = con.execute(
            "SELECT message_id, created_at FROM orchestration_v2_projection_messages "
            "WHERE thread_id = ? AND role = 'assistant' AND created_at > ? AND created_at < ? "
            "ORDER BY created_at ASC, message_id ASC",
            (thread_id, prev_owner_at, owner_created_at),
        ).fetchall()
    else:
        intervening = con.execute(
            "SELECT message_id, created_at FROM orchestration_v2_projection_messages "
            "WHERE thread_id = ? AND role = 'assistant' AND created_at < ? "
            "ORDER BY created_at DESC, message_id DESC LIMIT 1",
            (thread_id, owner_created_at),
        ).fetchall()

    for amid, ats in intervening:
        resolved[str(amid)] = str(ats or "")

    if not resolved:
        nearest = con.execute(
            "SELECT message_id, created_at FROM orchestration_v2_projection_messages "
            "WHERE thread_id = ? AND role = 'assistant' AND created_at < ? "
            "ORDER BY created_at DESC, message_id DESC LIMIT 1",
            (thread_id, owner_created_at),
        ).fetchone()
        if nearest:
            resolved[str(nearest[0])] = str(nearest[1] or "")

    return [mid for mid, _ in sorted(resolved.items(), key=lambda kv: (kv[1], kv[0]))]


def _load_rows_unlocked(path: Path) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    if not path.is_file():
        return rows
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CandidateIOError(f"cannot read candidate store {path}: {exc}", "store_read_error") from exc
    for line in text.splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        mid = str(rec.get("message_id") or "")
        if mid:
            rows[mid] = rec
    return rows


def _write_rows_unlocked(path: Path, rows: dict[str, dict]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".correction-candidates-", suffix=".tmp", dir=str(path.parent))
    except OSError as exc:
        raise CandidateIOError(f"cannot create temp file beside {path}: {exc}", "store_write_error") from exc
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for rec in rows.values():
                fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except OSError as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise CandidateIOError(f"cannot write candidate store {path}: {exc}", "store_write_error") from exc


def capture_candidate(
    message_id: str,
    *,
    db_path: Path = DEFAULT_DB,
    sign_in_path: Path = DEFAULT_SIGN_IN,
    candidates_path: Path | None = None,
    expected_thread: str = "",
    source: str = "manual",
) -> dict:
    """Authenticate an owner correction message and upsert one pointer-only row keyed by message_id."""
    if not message_id or not message_id.strip():
        raise CandidateRejected("message_id is required", "empty_id")
    safe_id = scrub_id(message_id)
    prefix = read_sign_in_prefix(sign_in_path)
    con = _open_db_ro(db_path)
    try:
        try:
            row = con.execute(
                "SELECT thread_id, role, created_at, payload_json FROM orchestration_v2_projection_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise CandidateIOError(f"cannot query T3 database {db_path}: {exc}", "db_error") from exc
        if row is None:
            raise CandidateRejected(f"message {safe_id} not found in T3 database", "not_found")
        thread_id, role, created_at, raw = row
        thread_id = str(thread_id or "")
        created_at = str(created_at or "")
        if expected_thread and thread_id and thread_id != expected_thread:
            raise CandidateRejected(f"message {safe_id} belongs to a different thread", "wrong_thread")
        is_owner, text = _is_owner_row(message_id, str(role), raw, prefix)
        if not is_owner:
            raise CandidateRejected(f"message {safe_id} is not an authenticated owner message", "not_owner")
        if not created_at:
            raise CandidateRejected(f"message {safe_id} has no created_at timestamp", "missing_timestamp")
        try:
            reply_ids = resolve_reply_ids(con, thread_id, created_at, text, prefix)
        except sqlite3.Error as exc:
            raise CandidateIOError(f"cannot resolve replies in T3 database {db_path}: {exc}", "db_error") from exc
        if not reply_ids:
            raise CandidateRejected(f"message {safe_id} has no prior assistant reply", "no_prior_reply")
    finally:
        con.close()

    store_path = candidates_path or resolve_candidates_path()
    now_ts = now_utc_str()
    with _candidates_lock(store_path):
        rows = _load_rows_unlocked(store_path)
        existing = rows.get(message_id)
        if existing is not None:
            merged_replies = list(existing.get("reply_ids") or [])
            for rid in reply_ids:
                if rid not in merged_replies:
                    merged_replies.append(rid)
            existing_sources = list(existing.get("sources") or [])
            if source not in existing_sources:
                existing_sources.append(source)
            rec = {
                "message_id": message_id,
                "thread_id": existing.get("thread_id") or thread_id,
                "reply_ids": merged_replies,
                "created_at": existing.get("created_at") or created_at,
                "captured_at": existing.get("captured_at") or now_ts,
                "sources": sorted(existing_sources),
            }
            created = False
        else:
            rec = {
                "message_id": message_id,
                "thread_id": thread_id,
                "reply_ids": reply_ids,
                "created_at": created_at,
                "captured_at": now_ts,
                "sources": [source],
            }
            created = True
        rows[message_id] = rec
        _write_rows_unlocked(store_path, rows)

    return {"created": created, "record": rec, "path": str(store_path)}


def capture_batch(
    message_ids: list[str],
    *,
    db_path: Path = DEFAULT_DB,
    sign_in_path: Path = DEFAULT_SIGN_IN,
    candidates_path: Path | None = None,
    expected_thread: str = "",
    source: str = "auto",
) -> dict:
    """Capture multiple owner correction IDs.

    Permanent validation rejections (non-owner, not found, no prior reply) are counted by reason.
    Transient storage/DB errors (CandidateIOError) propagate so sync never advances cursors past lost work.
    """
    captured = 0
    existing = 0
    rejected = 0
    rejected_reasons: dict[str, int] = {}
    seen: set[str] = set()
    for mid in message_ids:
        if not isinstance(mid, str) or not mid.strip() or mid in seen:
            continue
        seen.add(mid)
        try:
            res = capture_candidate(
                mid,
                db_path=db_path,
                sign_in_path=sign_in_path,
                candidates_path=candidates_path,
                expected_thread=expected_thread,
                source=source,
            )
            if res["created"]:
                captured += 1
            else:
                existing += 1
        except CandidateRejected as exc:
            rejected += 1
            rejected_reasons[exc.reason] = rejected_reasons.get(exc.reason, 0) + 1
    return {
        "captured": captured,
        "existing": existing,
        "rejected": rejected,
        "rejected_reasons": rejected_reasons,
    }


def list_candidates(candidates_path: Path | None = None) -> list[dict]:
    store_path = candidates_path or resolve_candidates_path()
    if not store_path.is_file():
        return []
    with _candidates_lock(store_path):
        return list(_load_rows_unlocked(store_path).values())


def lookup_candidate(
    message_id: str,
    *,
    db_path: Path = DEFAULT_DB,
    candidates_path: Path | None = None,
) -> dict:
    """Look up a stored candidate's live exchange from T3 SQLite.

    Strictly returns only earlier assistant replies with created_at < owner_created_at
    AND (if updated_at is recorded) updated_at < owner_created_at, so the correction
    itself and any post-correction edits or replies stay out of the test input.
    """
    store_path = candidates_path or resolve_candidates_path()
    with _candidates_lock(store_path):
        rows = _load_rows_unlocked(store_path)
    rec = rows.get(message_id)
    if rec is None:
        raise CandidateRejected(f"candidate {scrub_id(message_id)} not found in {store_path}", "candidate_not_found")

    con = _open_db_ro(db_path)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(orchestration_v2_projection_messages)").fetchall()}
        has_updated_at = "updated_at" in cols
        orow = con.execute(
            "SELECT thread_id, created_at, payload_json FROM orchestration_v2_projection_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        if orow is None:
            raise CandidateRejected(f"owner message {scrub_id(message_id)} missing from T3 database", "not_found")
        owner_created_at = str(orow[1] or rec["created_at"])
        owner_payload = json.loads(orow[2] or "{}")
        owner_text = str(owner_payload.get("text") or "")

        earlier_replies = []
        missing_reply_ids = []
        post_correction_edited_reply_ids = []
        select_cols = "message_id, role, created_at, updated_at, payload_json" if has_updated_at else "message_id, role, created_at, NULL, payload_json"
        for rid in rec.get("reply_ids") or []:
            rrow = con.execute(
                f"SELECT {select_cols} FROM orchestration_v2_projection_messages WHERE message_id = ?",
                (rid,),
            ).fetchone()
            if rrow is None:
                missing_reply_ids.append(rid)
                continue
            r_mid, r_role, r_created_at, r_updated_at, r_payload_raw = (
                str(rrow[0]),
                str(rrow[1] or ""),
                str(rrow[2] or ""),
                str(rrow[3] or ""),
                rrow[4],
            )
            if r_role != "assistant" or r_created_at >= owner_created_at:
                continue
            if r_updated_at and r_updated_at >= owner_created_at:
                post_correction_edited_reply_ids.append(r_mid)
                continue
            r_payload = json.loads(r_payload_raw or "{}")
            earlier_replies.append({
                "message_id": r_mid,
                "created_at": r_created_at,
                "text": str(r_payload.get("text") or ""),
            })
    except sqlite3.Error as exc:
        raise CandidateIOError(f"cannot read T3 database {db_path}: {exc}", "db_error") from exc
    finally:
        con.close()

    return {
        "message_id": message_id,
        "thread_id": rec.get("thread_id") or "",
        "owner_created_at": owner_created_at,
        "owner_text": owner_text,
        "earlier_replies": earlier_replies,
        "missing_reply_ids": missing_reply_ids,
        "post_correction_edited_reply_ids": post_correction_edited_reply_ids,
        "captured_at": rec.get("captured_at") or "",
        "sources": rec.get("sources") or [],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-cases", description="Pointer-only correction candidate store.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cap = sub.add_parser("capture", help="Capture an authenticated owner correction as a pointer-only candidate.")
    p_cap.add_argument("--message-id", required=True)
    p_cap.add_argument("--thread", default="")
    p_cap.add_argument("--db", default=str(DEFAULT_DB))
    p_cap.add_argument("--sign-in", default=str(DEFAULT_SIGN_IN))
    p_cap.add_argument("--candidates", default=None)

    p_list = sub.add_parser("candidates", help="List stored pointer-only correction candidates (IDs and timestamps only).")
    p_list.add_argument("--candidates", default=None)

    p_lkp = sub.add_parser("candidate-lookup", help="Look up a stored candidate's live exchange from T3 SQLite.")
    p_lkp.add_argument("--message-id", required=True)
    p_lkp.add_argument("--db", default=str(DEFAULT_DB))
    p_lkp.add_argument("--candidates", default=None)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "capture":
            res = capture_candidate(
                args.message_id,
                db_path=Path(args.db),
                sign_in_path=Path(args.sign_in),
                candidates_path=resolve_candidates_path(args.candidates),
                expected_thread=args.thread,
                source="manual",
            )
            sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
            return 0
        if args.cmd == "candidates":
            items = list_candidates(resolve_candidates_path(args.candidates))
            sys.stdout.write(json.dumps({"count": len(items), "candidates": items}, ensure_ascii=False) + "\n")
            return 0
        if args.cmd == "candidate-lookup":
            res = lookup_candidate(
                args.message_id,
                db_path=Path(args.db),
                candidates_path=resolve_candidates_path(args.candidates),
            )
            sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
            return 0
    except CandidateError as exc:
        sys.stderr.write(f"error ({exc.reason}): {exc}\n")
        return exc.code
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
