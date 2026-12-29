#!/usr/bin/env python3
"""Exercise fleet-view with the original readers behind the source command protocol."""
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/workflow_clients"))
import fleet_sources as fs


def encode(value):
    if isinstance(value, datetime):
        return fs.utc_stamp(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, Path):
        return str(value)
    raise TypeError(type(value).__name__)


def read(request):
    name, args, kwargs = request["function"], request["args"], request["kwargs"]
    if name in {"coordinator_thread_id", "load_steward_ids", "read_board_handoffs", "read_threads_db",
                "read_talk", "read_actions", "read_workflow_alerts"}:
        args[0] = Path(args[0])
    times = {"read_threads_db": (1, 2), "read_talk": (2,), "read_actions": (1,),
             "read_workflow_alerts": (1, 2), "format_in_flight_lines": (1,)}
    for i in times.get(name, ()):
        args[i] = fs.parse_time(args[i])
    for key in ("now", "closed_since", "since", "until"):
        if key in kwargs:
            kwargs[key] = fs.parse_time(kwargs[key])
    if name == "resolve_endings":
        queries = kwargs.pop("queries")
        resolve = fs.build_ending_resolver(**kwargs)
        return [resolve(keys, text) for keys, text in queries]
    if name == "build_in_flight":
        kwargs["pr_keys_map"] = {tuple(ref): keys for ref, keys in kwargs["pr_keys_map"]}
    allowed = {*times, "coordinator_thread_id", "load_steward_ids", "read_board_handoffs",
               "read_pace_check", "read_state_fyis", "build_in_flight"}
    if name not in allowed:
        raise ValueError(name)
    return getattr(fs, name)(*args, **kwargs)


if __name__ == "__main__":
    try:
        json.dump(read(json.load(sys.stdin)), sys.stdout, default=encode, separators=(",", ":"))
        print()
    except Exception as error:
        sys.exit(str(error))
