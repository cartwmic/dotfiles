"""Filesystem state, routing loader, and append-only JSONL log adapters for agent-check."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from agent_check.domain.models import ALL_RULES, LEGACY_MODE_KEYS, CheckMode
from agent_check.domain.routing import (
    RoutingConfig,
    default_routing_config,
    parse_routing_config,
    serialize_routing_config,
    to_rollback_config,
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
    if not path.is_file():
        if explicit:
            raise ValueError(f"routing file not found: {path}")
        return default_routing_config()
    try:
        raw_text = path.read_text(encoding="utf-8")
        raw = json.loads(raw_text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_nonfinite)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"invalid routing file {path}: {exc}") from exc
    return parse_routing_config(raw)


def prepare_routing_rollback(routing_path: Optional[Path] = None) -> Path:
    """Validate effective routing config and atomically write `<routing_path>.rollback` with batched roles set to batch_limit=1."""
    path = routing_path or default_routing_path()
    cfg = load_routing_config(routing_path=routing_path)
    rb_cfg = to_rollback_config(cfg)
    raw = serialize_routing_config(rb_cfg)
    parse_routing_config(raw)
    rollback_path = path.with_name(path.name + ".rollback")
    rollback_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=rollback_path.parent, prefix=f".{rollback_path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(raw, indent=2) + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, rollback_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return rollback_path


class FileStateAdapter:
    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = state_dir or _default_state_dir()
        self.modes_path = self.state_dir / "modes.json"
        self.seen_path = self.state_dir / "seen-refusals.json"

    def _read_json(self, path: Path) -> Dict:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_json(self, path: Path, data: Dict) -> None:
        """Write atomically: a unique temp file in the same directory, then os.replace. A reader (every harness hook reads modes.json) sees the
        old file or the new one, never half of one, and a failed write leaves the old file and no temp file behind."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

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

    def clear_mode(self, rule: str) -> None:
        """Remove the saved mode for `rule` and the one saved under its old name (LEGACY_MODE_KEYS), in one atomic write.
        A missing file or key is a no-op: nothing is written, so a reset never creates modes.json."""
        data = self._read_json(self.modes_path)
        keys = [k for k in (rule, LEGACY_MODE_KEYS.get(rule)) if k and k in data]
        if not keys:
            return
        for k in keys:
            del data[k]
        self._write_json(self.modes_path, data)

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


class JsonlLogAdapter:
    def __init__(
        self,
        *,
        action_log: Path | None = None,
        guard_log: Path | None = None,
    ) -> None:
        self.action_log = action_log or _default_action_log()
        self.guard_log = guard_log or _default_guard_log()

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
        patch_encoding: Optional[dict] = None,
        retries: Optional[int] = None,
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
        ):
            if val is not None:
                row[key] = val
        # The flag is written only as true: its absence means the response named no model (or the row predates this field).
        if returned_model_omitted:
            row["returned_model_omitted"] = True
        # Safe metrics of a golden edit encoding only (encoding, sizes, edit count and hash): never anything from the records. Only when set.
        if patch_encoding is not None:
            row["patch_encoding"] = patch_encoding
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
