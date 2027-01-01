"""Filesystem state, routing loader, and append-only JSONL log adapters for agent-check."""
from __future__ import annotations

import json
import os
import runpy
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from agent_check.usecases.utility_sample import recent_refusals, retries, Refusal, Retry
from agent_check.domain.models import ALL_RULES, LEGACY_CHURN_OSCILLATE_QUESTION, LEGACY_MODE_KEYS, CheckMode
from agent_check.domain.routing import (
    RETIRED_ROLES,
    RoutingConfig,
    default_routing_config,
    parse_routing_config,
    routing_config_to_dict,
    with_serial_rollback_limits,
)


def _default_state_dir() -> Path:
    env = os.environ.get("AGENT_OPS_STATE_DIR")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))
    return Path(xdg) / "agent-ops"


def _default_action_log() -> Path:
    env = os.environ.get("AGENT_OPS_LOG")
    if env:
        return Path(env)
    return _default_state_dir() / "agent-check.jsonl"


def _default_guard_log() -> Path:
    env = os.environ.get("AGENT_HARNESS_GUARD_LOG")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))
    return Path(xdg) / "agent-harness/guard.jsonl"


def default_routing_path() -> Path:
    env = os.environ.get("AGENT_CHECK_ROUTING_FILE")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    return Path(xdg) / "agent-harness/system1-routing.json"


def rollback_routing_path(routing_path: Optional[Path] = None) -> Path:
    live = routing_path or default_routing_path()
    return live.with_name(live.name + ".rollback")


def _no_duplicate_keys(pairs: List[Tuple[str, object]]) -> dict:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("routing: duplicate JSON key")
    return dict(pairs)


def _no_nonfinite(name: str) -> object:
    raise ValueError(f"routing: non-finite JSON constant {name}")


def load_routing_config(routing_path: Optional[Path] = None) -> RoutingConfig:
    """Read and validate the System One routing config once per invocation."""
    explicit_env = bool(os.environ.get("AGENT_CHECK_ROUTING_FILE"))
    explicit = routing_path is not None or explicit_env
    path = routing_path or default_routing_path()
    if not path.exists() and not path.is_symlink():
        if explicit:
            raise ValueError(f"routing file not found: {path}")
        return default_routing_config()
    try:
        raw_text = path.read_text(encoding="utf-8")
        raw = json.loads(raw_text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_nonfinite)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"invalid routing file {path}: {exc}") from exc
    return parse_routing_config(raw)


def prepare_serial_rollback(routing_path: Optional[Path] = None) -> Tuple[Path, Path]:
    """Validate the current routing config and atomically write a batch_limit=1 rollback copy beside it."""
    live = routing_path or default_routing_path()
    config = load_routing_config(routing_path)
    serial_cfg = with_serial_rollback_limits(config)
    payload = routing_config_to_dict(serial_cfg)
    parse_routing_config(payload)
    kept = json.loads(live.read_text(encoding="utf-8"))["roles"] if live.exists() else {}
    payload["roles"].update({name: kept[name] for name in RETIRED_ROLES & kept.keys()})
    if "churn" in payload["roles"]:
        kept_churn = kept.get("churn")
        osc = kept_churn.get("questions", {}).get("oscillate") if isinstance(kept_churn, dict) else None
        payload["roles"]["churn"]["questions"]["oscillate"] = osc or {
            "instructions": LEGACY_CHURN_OSCILLATE_QUESTION.instructions,
            "criteria": {
                "true": LEGACY_CHURN_OSCILLATE_QUESTION.criteria_true,
                "false": LEGACY_CHURN_OSCILLATE_QUESTION.criteria_false,
            },
        }
    text = json.dumps(payload, indent=2) + "\n"

    rollback = rollback_routing_path(routing_path)
    rollback.parent.mkdir(parents=True, exist_ok=True)
    mode = (live.stat().st_mode & 0o777) if live.exists() else 0o600
    fd, tmp_name = tempfile.mkstemp(dir=rollback.parent, prefix=f".{rollback.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, rollback)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return live, rollback


class FileStateAdapter:
    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = state_dir or _default_state_dir()
        self.modes_path = self.state_dir / "modes.json"
        self.seen_path = self.state_dir / "seen-refusals.json"

    def _read_json(self, path: Path) -> Dict:
        if not path.exists() and not path.is_symlink():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_json(self, path: Path, data: Dict, *, mode: int = 0o644) -> None:
        """Write atomically: a unique temp file in the same directory, then os.replace. A reader (every harness hook reads modes.json) sees the
        old file or the new one, never half of one, and a failed write leaves the old file and no temp file behind."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def is_coordinator(self, thread: str) -> bool:
        coordinator = os.environ.get("AGENT_COORDINATOR_THREAD_ID")
        if not coordinator:
            try:
                coordinator = (self.state_dir / "coordinator-thread-id").read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                return False
        return bool(thread) and thread == coordinator.strip()

    def set_reply_split(self, enabled: bool) -> None:
        path = default_routing_path()
        if path.is_symlink():
            raise ValueError("Edit the routing file at its original path")
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_keys,
                              parse_constant=_no_nonfinite)
            parse_routing_config(data)
        else:
            data = routing_config_to_dict(load_routing_config())
        split = {"main": "count", "coordinator": "once"}
        if "reply_chats" in data and data["reply_chats"] != split:
            raise ValueError("Custom reply_chats found. Edit those settings directly.")
        if enabled:
            data["reply_chats"] = split
        elif data.pop("reply_chats", None) is None:
            return
        self._write_json(path, data, mode=path.stat().st_mode & 0o777 if path.exists() else 0o600)

    def _stored_mode(self, data: Dict, rule: str) -> object:
        """The mode saved for `rule`, else the one saved under its old name (a rename must not undo a kill switch)."""
        raw = data.get(rule)
        legacy = LEGACY_MODE_KEYS.get(rule)
        return data.get(legacy) if raw is None and legacy else raw

    def get_mode(self, rule: str, default: CheckMode) -> CheckMode:
        raw = self._stored_mode(self._read_json(self.modes_path), rule)
        try:
            return CheckMode(raw) if isinstance(raw, str) else default
        except ValueError:
            return default

    def set_mode(self, rule: str, mode: CheckMode) -> None:
        data = self._read_json(self.modes_path)
        data[rule] = mode.value
        self._write_json(self.modes_path, data)

    def clear_mode(self, rule: str) -> bool:
        """Remove the saved mode for `rule` and the one saved under its old name (LEGACY_MODE_KEYS), in one atomic write.
        A missing file or key is a no-op: nothing is written, so a reset never creates modes.json."""
        data = self._read_json(self.modes_path)
        keys = [k for k in (rule, LEGACY_MODE_KEYS.get(rule)) if k and k in data]
        if not keys:
            return False
        for k in keys:
            del data[k]
        self._write_json(self.modes_path, data)
        return True

    def all_modes(self) -> Dict[str, CheckMode]:
        data = self._read_json(self.modes_path)
        out: Dict[str, CheckMode] = {}
        for name, spec in ALL_RULES.items():
            raw = self._stored_mode(data, name)
            try:
                out[name] = CheckMode(raw) if isinstance(raw, str) else spec.default_mode
            except ValueError:
                out[name] = spec.default_mode
        return out

    def has_seen_refusal(self, key: str) -> bool:
        return bool(self._read_json(self.seen_path).get(key))

    def mark_refusal_seen(self, key: str) -> None:
        data = self._read_json(self.seen_path)
        data[key] = True
        self._write_json(self.seen_path, data)


def _named_seat(brief: str) -> str:
    reader = Path(__file__).resolve().parents[2] / "canonical/skills/auditing-obligations/scripts/thread_seats.py"
    return runpy.run_path(str(reader))["named_seat"](brief.lstrip().partition("\n")[0])


def _resolve_session_thread_id(conn: sqlite3.Connection, session_id: str) -> str:
    """Resolve a native provider session_id (e.g. Codex shared app-server) to its T3 thread_id."""
    indexed = (
        "SELECT thread_id FROM orchestration_v2_projection_provider_threads "
        "WHERE driver = ? AND provider_instance_id = ? "
        "AND (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END) = ? LIMIT 1"
    )
    row = conn.execute(indexed, ("codex", "codex", session_id)).fetchone()
    if row and row[0]:
        return str(row[0])
    fallback = (
        "SELECT thread_id FROM orchestration_v2_projection_provider_threads "
        "WHERE (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END) = ? "
        "ORDER BY updated_at DESC LIMIT 1"
    )
    row = conn.execute(fallback, (session_id,)).fetchone()
    return str(row[0]) if row and row[0] else ""


def _classify_thread_skip(conn: sqlite3.Connection, thread_id: str, seen: set[str]) -> Optional[str]:
    if thread_id in seen:
        return None
    seen.add(thread_id)
    trow = conn.execute(
        "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?",
        (thread_id,),
    ).fetchone()
    thread = json.loads(trow[0]) if trow and trow[0] else {}
    run = thread.get("workflowRun")
    if isinstance(run, dict) and str(run.get("workflow") or "") == "review":
        return "skipped-reviewer"
    mrow = conn.execute(
        "SELECT payload_json FROM orchestration_v2_projection_messages "
        "WHERE thread_id = ? AND role = 'user' ORDER BY created_at, message_id LIMIT 1",
        (thread_id,),
    ).fetchone()
    first = json.loads(mrow[0]) if mrow and mrow[0] else {}
    if _named_seat(first.get("text") or "") == "reviewer":
        return "skipped-reviewer"
    if thread_id.startswith("thread:subagent:"):
        parent = (thread.get("lineage") or {}).get("parentThreadId")
        if isinstance(parent, str) and parent:
            return _classify_thread_skip(conn, parent, seen)
    return None


def stop_thread(thread_id: Optional[str], session_id: Optional[str]) -> Tuple[str, Optional[str]]:
    tid = (thread_id or "").strip()
    sid = (session_id or "").strip()
    if not tid and not sid:
        return tid, None
    db = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3") / "userdata/statev2.sqlite"
    if not db.is_file():
        return tid, None
    try:
        with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
            if not tid:
                tid = _resolve_session_thread_id(conn, sid)
                if not tid:
                    return tid, None
            return tid, _classify_thread_skip(conn, tid, set())
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return tid, None


class JsonlLogAdapter:
    def __init__(
        self,
        *,
        action_log: Path | None = None,
        guard_log: Path | None = None,
        by_hand: bool = False,
    ) -> None:
        self.action_log = action_log or _default_action_log()
        self.guard_log = guard_log or _default_guard_log()
        # A run by hand refuses nobody: its rows say so, and the log of live refusals gets none, unless the environment names a log for it.
        self.by_hand = by_hand
        self.logs_refusals = bool(not by_hand or guard_log or os.environ.get("AGENT_HARNESS_GUARD_LOG"))

    def _append(self, path: Path, obj: Dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(obj, separators=(",", ":")) + "\n")
        except Exception:
            pass

    def record_action(
        self,
        *,
        action_id: str,
        utc: str,
        action: str,
        rule: str,
        playbook_id: str,
        model: str,
        mode: str,
        outcome: str,
        confidence: Optional[float],
        duration_ms: int,
        session: Optional[str],
        error: Optional[str] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        requirement_index: Optional[int] = None,
        requirement_score: Optional[float] = None,
        kind: Optional[str] = None,
        returned_model: Optional[str] = None,
        returned_model_omitted: Optional[bool] = None,
        retries: Optional[int] = None,
        invocation_id: Optional[str] = None,
        attempts: Optional[int] = None,
        detail: Optional[str] = None,
    ) -> None:
        row = {
            "action_id": action_id,
            "utc": utc,
            "action": action,
            "rule": rule,
            "playbook_id": playbook_id,
            "model": model,
            "mode": mode,
            "outcome": outcome,
            "confidence": confidence,
            "duration_ms": duration_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "session": session,
            "error": error,
        }
        # Only when set, so every other row stays byte for byte as it was. Never the requirement's text: only its number and score.
        for key, val in (
            ("requirement_index", requirement_index),
            ("requirement_score", requirement_score),
            ("kind", kind),
            ("returned_model", returned_model),
            ("retries", retries),
            ("invocation_id", invocation_id),
            ("attempts", attempts),
            ("detail", detail),
        ):
            if val is not None:
                row[key] = val
        # The flag is written only as true: its absence means the response named no model (or the row predates this field).
        if returned_model_omitted:
            row["returned_model_omitted"] = True
        if self.by_hand:
            row["by_hand"] = True
        if action == "stop" and outcome == "refused" and os.environ.get("CODEX_THREAD_ID"):
            # The public session is the T3 thread when present. Codex names the local transcript separately.
            row["codex_session"] = os.environ["CODEX_THREAD_ID"]
        self._append(self.action_log, row)

    def record_refusal(
        self,
        *,
        utc: str,
        rule: str,
        reason: str,
        exit_code: int,
        session: Optional[str],
    ) -> None:
        if not self.logs_refusals:
            return
        # Matches dot_local/bin/executable_agent-refuse guard.jsonl schema verbatim.
        self._append(
            self.guard_log,
            {
                "ts": utc,
                "action": "refuse",
                "rule": rule,
                "tool": "agent-check",
                "cwd": None,
                "matched": None,
                "reason": reason,
                "exit": exit_code,
                "session": session,
            },
        )


def _json_rows(path: Path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue  # a writer can be partway through the last row
            if isinstance(row, dict):
                yield row


def _session_files(sessions: set[str]):
    """Resolve logged T3 threads to local provider IDs, also accepting native sessions directly."""
    home = Path.home()
    t3 = Path(os.environ.get("T3CODE_HOME") or home / ".t3") / "userdata"
    owners = {session: {session} for session in sessions}
    db = t3 / "statev2.sqlite"
    if db.is_file():
        try:
            with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)) as store:
                for session in sessions:
                    for (native,) in store.execute(
                        "SELECT json_extract(payload_json, '$.nativeThreadRef.nativeId') "
                        "FROM orchestration_v2_projection_provider_threads WHERE thread_id = ?", (session,)
                    ):
                        if isinstance(native, str) and native:
                            owners.setdefault(native, set()).add(session)
        except sqlite3.Error:
            pass  # A missing or incompatible T3 store leaves native session matching available.

    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    pi = Path(os.environ.get("PI_CODING_AGENT_DIR") or home / ".pi/agent")
    for path in codex.glob("sessions/**/rollout-*.jsonl"):
        native = path.stem[-36:]  # rollout-<local timestamp>-<UUID>.jsonl
        if native in owners:
            yield owners[native], path
    for path in claude.glob("projects/*/*.jsonl"):
        if path.stem in owners:
            yield owners[path.stem], path
    for path in pi.glob("sessions/*/*.jsonl"):
        native = path.stem.rsplit("_", 1)[-1]  # <timestamp>_<session>.jsonl
        if native in owners:
            yield owners[native], path
    brains = [home / ".gemini" / name / "brain" for name in ("antigravity", "antigravity-cli", "antigravity-ide")]
    brains.extend(t3.glob("providers/antigravity/*/antigravity-acp/brain"))
    for brain in brains:
        for folder in brain.glob("*"):
            if folder.name in owners:
                logs = folder / ".system_generated/logs"
                full = logs / "transcript_full.jsonl"
                yield owners[folder.name], full if full.is_file() else logs / "transcript.jsonl"


def utility_evidence(log: Path, now: datetime) -> List[Tuple[Refusal, Optional[Retry]]]:
    """Read only the rollouts named by recent refusals. Unmatched turns stay visible in coverage."""
    if not log.exists():
        return []
    records = list(recent_refusals(_json_rows(log), now))
    sessions = {row.session for row in records if isinstance(row.session, str) and row.session}
    by_session = {session: [] for session in sessions}
    if sessions:
        for owners, path in _session_files(sessions):
            try:
                found = list(retries(_json_rows(path)))
            except (OSError, UnicodeError):
                continue
            for session in owners:
                by_session[session].extend(found)
    pairs = []
    for row in records:
        matched = [retry for retry in by_session.get(row.session, ()) if retry.matches(row)]
        pairs.append((row, matched[0] if len(matched) == 1 else None))
    return pairs
