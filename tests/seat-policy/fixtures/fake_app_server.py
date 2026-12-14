#!/usr/bin/env python3
"""Stand-in for `codex app-server` in the launcher tests: newline-delimited JSON-RPC on stdio. It is not Codex and is never pinned.

Usage: fake_app_server.py MODE STATE_ROOT. The state for a seat is STATE_ROOT/<last part of CODEX_HOME>/:
  hooks.json      the hooks as the test wrote them (hooks/list answers with them, for the folder asked about)
  extra.json      optional hooks added for any folder other than CODEX_HOME (a project-level registration)
  writes.jsonl    each config/value/write call, appended
  requests.jsonl  each request (pid, method, folders asked about), appended
A listed hook whose key was written with its current hash is reported trusted.
MODE: normal; hang (never answers); garbage (not JSON-RPC); error (every request fails); nolist (hooks/list data is not a list);
badhooks (a hook list that is not a list); drift (after a write, the second listing carries a changed key).
"""
import json
import os
import signal
import sys


def load_writes(path):
    written = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                for key, value in json.loads(line)["value"].items():
                    written[key] = value["trusted_hash"]
    return written


def listing(state, home, cwd, written, mode):
    with open(os.path.join(state, "hooks.json"), encoding="utf-8") as fh:
        entries = json.load(fh)
    for entry in entries:
        entry["cwd"] = cwd
        if mode == "badhooks":
            entry["hooks"] = "x"
            continue
        for hook in entry.get("hooks", []):
            if written.get(hook.get("key")) == hook.get("currentHash"):
                hook["trustStatus"] = "trusted"
            if mode == "drift" and written:
                hook["key"] = hook["key"] + "-drift"
                hook["trustStatus"] = "trusted"
            if mode == "drifthash" and written:
                hook["currentHash"] = "sha256:" + "9" * 64
                hook["trustStatus"] = "trusted"
        extra = os.path.join(state, "extra.json")
        if os.path.exists(extra) and cwd != home:
            with open(extra, encoding="utf-8") as fh:
                entry["hooks"] = list(entry.get("hooks", [])) + json.load(fh)
    return entries


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
    root = sys.argv[2] if len(sys.argv) > 2 else "."
    home = os.environ.get("CODEX_HOME", "")
    state = os.path.join(root, os.path.basename(home))
    if mode == "hang":
        # The client must kill this process. Bound its lifetime if the client itself exits.
        signal.alarm(600)
        signal.pause()
        return 0
    writes_path = os.path.join(state, "writes.jsonl")
    requests_path = os.path.join(state, "requests.jsonl")
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        params = message.get("params") or {}
        os.makedirs(state, exist_ok=True)
        with open(requests_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": os.getpid(), "method": method, "cwds": params.get("cwds")}) + "\n")
        if mode == "garbage":
            print("not json-rpc", flush=True)
            return 0
        if mode == "error":
            print(json.dumps({"id": message["id"], "error": {"message": "boom"}}), flush=True)
            continue
        if method == "initialize":
            result = {}
        elif method == "hooks/list":
            if mode == "nolist":
                result = {"data": "x"}
            else:
                cwd = (params.get("cwds") or [""])[0]
                result = {"data": listing(state, home, cwd, load_writes(writes_path), mode)}
        elif method == "config/value/write":
            with open(writes_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(params) + "\n")
            result = {"status": "ok"}
        else:
            print(json.dumps({"id": message["id"], "error": {"message": "unknown method"}}), flush=True)
            continue
        print(json.dumps({"id": message["id"], "result": result}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
