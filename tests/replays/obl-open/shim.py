#!/usr/bin/env python3
"""Remap Main and capture scratch CLI traffic. Inject only the requested fault."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

env = os.environ
cli = env["SCRATCH_REAL_T3"]
args = sys.argv[1:]
if args == ["workflow", "show", "scratch-paused", "--json"]:
    print(json.dumps({"run": {"runId": "scratch-paused", "status": "paused"},
                      "steps": [dict(name="constructed", status="paused", attempts=1, detail="paused")]}))
    sys.exit(0)
if args[:2] not in (["thread", "send"], ["thread", "show"]):
    os.execv(cli, [cli, *args])


def append(path, *words):
    with open(path, "a") as f:
        print(*words, file=f)


def output(data):
    print(json.dumps(data))
    sys.exit(0)


def real():
    return json.loads(subprocess.check_output([cli, *args]))


def error(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def target():
    it = iter(args[2:])
    for arg in it:
        if arg in {"--messages", "--base-dir", "--output-schema"}:
            next(it)
        elif not arg.startswith("-"):
            return arg
    raise ValueError("thread id missing")


original = target()
main = Path(env["SCRATCH_MAIN_FILE"]).read_text().strip()
mapped = main if original == env["SCRATCH_MAIN_PUBLIC"] else original
args = [mapped if arg == original else arg for arg in args]
fault = Path(env["SCRATCH_FAULT_FILE"])
mode, _, arg = (fault.read_text().strip() if fault.exists() else "").partition(" ")
who, _, token = arg.partition(" ")
events = env["SCRATCH_EVENT_LOG"]
sends = env["SCRATCH_SEND_LOG"]
n = int(args[args.index("--messages") + 1]) if "--messages" in args else 0


def event(kind, verdict="hit", detail="-"):
    append(events, kind, verdict, original, mapped, detail)


if args[1] == "send":
    if mode == "send-fail" and (not who or original == who):
        if token == "clear-pin":
            pin = fault.with_name("coordinator-thread-id")
            assert pin.read_text().strip() == who
            pin.write_text("")
        append(sends + ".faulted", "faulted", original)
        event(mode)
        error("scratch fault: send refused")
    if mode == "alias-suggest" and original == who:
        mapped = token
        event(mode)
        error(f"Did you mean `{token}`?")
    with tempfile.NamedTemporaryFile(dir=env["SCRATCH_SEND_DIR"], delete=False) as f:
        body = sys.stdin.buffer.read()
        f.write(body)
    # Exit 130 faults apply only to a direct card notice to the named thread. Any other send passes through below.
    if mode.startswith("exit130-") and len(args) == 4 and original == who and b"wd-watchdog-alert-" in body:
        if mode == "exit130-before":
            # Not delivered: nothing reaches the thread. The fault is logged only in the .faulted file.
            append(sends + ".faulted", "faulted", original)
            event(mode)
            print("t3: interrupted", file=sys.stderr)
            sys.exit(130)
        if mode == "exit130-wrong":
            # Delivered to scratch Main instead, then exits 130 with a suggestion that points at Main.
            mapped = main
            args = ["thread", "send", main, "-"]
        with open(f.name, "rb") as stream:
            subprocess.run([cli, *args], stdin=stream, check=True)
        append(sends, f.name, original, mapped)
        event(mode)
        print(f"t3: interrupted. Did you mean `{main}`?" if mode == "exit130-wrong" else "t3: interrupted", file=sys.stderr)
        sys.exit(130)
    rerouted = Path(sends + ".rerouted")
    if mode == "wrong-thread" and len(args) == 4 and not rerouted.exists() and arg.encode() in body:
        rerouted.touch()
        mapped = main
        event(mode)
        args = ["thread", "send", main, "-"]
    append(sends, f.name, original, mapped)
    event("send", "pass")
    with open(f.name, "rb") as stream:
        os.dup2(stream.fileno(), 0)
    os.execv(cli, [cli, *args])

if mode == "alias-suggest" and original == who:
    mapped = token
    args = [mapped if a == original else a for a in args]
append(env["SCRATCH_READ_LOG"], original, mapped)
if mode == "read-fail" or (mode == "pre-send-read-fail" and n == 1):
    event(mode, detail=n)
    error("scratch fault: read refused")
if mode == "read-garbage":
    event(mode, detail=n)
    print("scratch fault: not json")
    sys.exit(0)
if original == who and n > 1:
    if mode == "thread-gone":
        event("read-gone", detail=n)
        error("thread is no longer available")
    if mode == "thread-state":
        event("read-state", detail=n)
        output({**real(), "messages": []})
    if mode in {"read-truncate", "drop-marker", "drop-once"}:
        event(mode, detail=n)
        data = real()
        messages = data["messages"]
        if mode in {"drop-marker", "drop-once"}:
            keep = [m for m in messages if token not in m["text"]]
            if mode == "drop-once" and len(keep) < len(messages):
                # The next receipt may need this same message as its boundary.
                fault.unlink()
            append(events, "drop-count", f"dropped={len(messages) - len(keep)}")
            output({**data, "messages": keep})
        index = next((i for i, m in enumerate(messages) if token in m["text"]), None)
        omitted = messages.pop(index - 1) if index else None
        pad = [{"role": "system", "runId": "pad", "text": "pad"}] * max(0, n - len(messages))
        page = (pad + messages)[-n:]
        append(events, "truncate-window", f"n={n} returned={len(page)} kept={len(messages)} pad={len(pad)}",
               "marker=yes" if index is not None else "marker=no")
        if omitted:
            append(events, "truncate-omit", hashlib.sha256(omitted["text"].encode()).hexdigest(), omitted.get("runId") or "-")
        output({**data, "messages": page})

event("read", "pass", n)
if mode == "alias-suggest" and original == token and n == 1:
    data = real()
    data["thread"]["activeRunId"] = "scratch-active-turn"
    output({**data, "messages": [{"role": "assistant", "runId": "scratch-active-turn", "text": "partial reply"}]})
canned = Path(env["SCRATCH_CANNED_FILE"])
if canned.exists():
    hit = json.loads(canned.read_text()).get(original)
    if hit:
        if hit.get("gone"):
            error("thread is no longer available")
        if hit.get("error"):
            error("scratch fault: thread read refused")
        output({"thread": hit["thread"], "messages": []})
os.execv(cli, [cli, *args])
