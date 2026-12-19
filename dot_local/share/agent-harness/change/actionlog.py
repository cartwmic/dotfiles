"""The change action log. See ACTIONLOG-CONTRACT.md."""
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from sys import float_info

UTC = re.compile(r"\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", re.ASCII)


def _key_order(key):
    # JavaScript enumerates array indices first, then other keys in insertion order.
    if re.fullmatch(r"0|[1-9][0-9]{0,9}", key):
        return min(int(key), 2**32 - 1)
    return 2**32 - 1


def _json(value):
    """Compact UTF-8 JSON with the same number spelling as JSON.stringify."""
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise ValueError("expected string field names")
        return "{" + ",".join(_json(k) + ":" + _json(value[k]) for k in sorted(value, key=_key_order)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_json, value)) + "]"
    if type(value) is int or (type(value) is float and value.is_integer()):
        if abs(value) > 2**53 - 1:
            raise ValueError("expected a safe integer")
        return str(int(value))
    if type(value) is float:
        if not -float_info.max <= value <= float_info.max:
            raise ValueError("expected a finite number")
        if abs(value) >= 1e-6:
            return format(Decimal(str(value)), "f")
        return str(value).replace("e-0", "e-")
    if isinstance(value, str) and re.search(r"[\ud800-\udfff]", value):
        raise ValueError("expected a Unicode string")
    if value is None or isinstance(value, (str, bool)):
        return json.dumps(value, ensure_ascii=False)
    raise ValueError("expected a JSON value")


def format_action(record):
    if not isinstance(record, dict):
        raise ValueError("expected an action object")
    for key in ("action", "outcome", "change_id"):
        if not isinstance(record.get(key), str) or not record[key].strip():
            raise ValueError(f"expected nonblank {key}")
    ts = record.get("ts")
    if not isinstance(ts, str) or not UTC.fullmatch(ts):
        raise ValueError("expected UTC ts")
    datetime.fromisoformat(ts[:19])
    ms = record.get("duration_ms")
    if type(ms) not in (int, float) or not 0 <= ms <= float_info.max:
        raise ValueError("expected finite nonnegative duration_ms")
    return _json(record) + "\n"


def validate_action(record):
    format_action(record)


def append_action(record, path=None):
    line = format_action(record).encode("utf-8")
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    target = Path(path) if path is not None else Path(state) / "coordinator/actions.jsonl"
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        if os.write(fd, line) != len(line):
            raise OSError("short action log write")
    finally:
        os.close(fd)
