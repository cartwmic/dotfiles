#!/usr/bin/env python3
"""workflows_view.py: a stop-gap view of the workflow runs, for the status page, until the agent kit's own `workflows view --json` is installed. No model, no standard input.

It runs the installed `workflows --database FILE list` (a read: it changes no run and marks none as looked at) and prints one snapshot {view, title, read_at, ok, error?, lines}
on standard output, always with exit 0: a command that fails, is missing, times out or prints something else is `ok: false` with the reason and no lines, so the page shows one
red line and never an earlier answer. The lines carry the same keys, kinds and work-area names as the kit's view (`workflows:<run id>`), so the swap is one line in views.json.

A run that is going is `running` (the list does not say whether it waits for an event, and asking `show` would mark the run as looked at, so no run is shown as `waiting`). A run
that finished as completed is `done`; a run that finished any other way is `corrected`; a run that was ended early is `corrected` and red. The list gives no times, so every line is
timed at this read and says so; to keep the page short it shows every run that is going and the 10 newest runs that are not (the list is oldest first).

Settings, from the environment: WORKFLOWS_DATABASE (default ~/.local/share/workflows/catalog.db) and AGENT_KIT (the kit's folder, default ~/.local/share/agent-kit; its bin/workflows is run).
"""
import datetime
import hashlib
import json
import os
import subprocess
import sys

COMMAND_SECONDS = 6  # the feed gives a view 8 seconds
FINISHED_SHOWN = 10  # the newest runs that are not going
LIFECYCLES = ("active", "final", "terminated")


def digest(*parts):
    return hashlib.sha1(json.dumps(parts).encode("utf-8")).hexdigest()[:12]


def listing(program, database):
    """The runs the catalog lists, oldest first. Raises ValueError with the reason when they cannot be had."""
    if not os.path.exists(database):  # `workflows` would make an empty catalog there and answer with no runs: a missing file is a fault, not an empty list
        raise ValueError(f"there is no workflows catalog at {database}")
    try:
        r = subprocess.run([program, "--database", database, "list"], capture_output=True, text=True, timeout=COMMAND_SECONDS, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ValueError(f"the workflows command took over {COMMAND_SECONDS} seconds") from None
    except OSError as e:
        raise ValueError(f"the workflows command could not start: {e.strerror or type(e).__name__}") from None
    if r.returncode != 0:
        raise ValueError(f"the workflows command exited {r.returncode}: {' '.join((r.stderr or r.stdout).split())[:200]}")
    try:
        answer = json.loads(r.stdout)
        if answer["status"] != "completed":
            raise ValueError(f"the workflows command said {answer['status']}: {str(answer.get('message') or '')[:200]}")
        runs = answer["result"]
        if not isinstance(runs, list) or not all(isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"] and x.get("lifecycle") in LIFECYCLES
                                                 and isinstance(x.get("workflow_id"), str) and isinstance(x.get("current_state"), str) for x in runs):
            raise ValueError("the workflows command listed runs in a shape this view does not know")
        return runs
    except (KeyError, TypeError, AttributeError):
        raise ValueError("the workflows command printed something that is not a run list") from None
    except json.JSONDecodeError:
        raise ValueError("the workflows command printed something that is not JSON") from None


def line(run, clock):
    key, wf, state = f"workflows:{run['id']}", run["workflow_id"], run["current_state"]
    named = f"Run {run['id']} of {wf}"
    if run["lifecycle"] == "active":
        kind, check, title, detail = "running", None, f"{named} is at {state}", "In progress."
    elif run["lifecycle"] == "terminated":
        kind, check, title, detail = "corrected", "failed", f"{named} was ended early at {state}", "Ended before it finished."
    elif run.get("completion_mode") == "completed":
        kind, check, title, detail = "done", None, f"{named} finished at {state}", ""
    else:
        kind, check, title, detail = "corrected", None, f"{named} finished at {state}", f"It did not complete: {run.get('completion_mode') or 'no completion mode given'}."
    if run.get("label"):
        detail = (detail + f' Label: "{run["label"]}".').strip()
    out = {"key": key, "kind": kind, "ws": wf, "time": clock, "title": title, "detail": detail, "tag": "seen",
           "source": f"Workflows catalog, run {run['id']}, read {clock} UTC; the list gives no time, so the line is timed at this read", "rev": digest("workflows", key, kind, title, detail, check)}
    if check:
        out["check"] = check
    return out


def snapshot(program, database, now):
    head = {"view": "workflows", "title": "Workflows", "read_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        runs = listing(program, database)
    except ValueError as e:
        return {**head, "ok": False, "error": str(e), "lines": []}
    clock = now.strftime("%H:%M")
    going = [r for r in reversed(runs) if r["lifecycle"] == "active"]
    ended = [r for r in reversed(runs) if r["lifecycle"] != "active"][:FINISHED_SHOWN]
    return {**head, "ok": True, "lines": [line(r, clock) for r in going + ended]}


def main():
    home = os.path.expanduser("~")
    database = os.environ.get("WORKFLOWS_DATABASE") or os.path.join(home, ".local", "share", "workflows", "catalog.db")
    program = os.path.join(os.environ.get("AGENT_KIT") or os.path.join(home, ".local", "share", "agent-kit"), "bin", "workflows")
    print(json.dumps(snapshot(program, database, datetime.datetime.now(datetime.timezone.utc)), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
