#!/usr/bin/env python3
"""Cut one window of a Claude Code session record into small files that a cheap reader agent can read whole. No judgment.

Usage: cut_window.py RECORD.jsonl OUT_DIR (--from ISO --to ISO | --hours N [--end ISO]) [--agent-prefix REGEX ...]
Times are ISO 8601 in any common spelling (`2026-11-27T13:40Z`, `...13:40:00.000+00:00`); a time with no zone is UTC.
`--hours N` takes the N hours before `--end` (default: now). The window is from (inclusive) to to (exclusive).

Writes only into OUT_DIR:
  user-NNN.md   every user-role text turn: the owner, other agents' reports and notices (a reader tells them apart)
  lead-NNN.md   every text the agent wrote in its thread: what the owner could read
  sent-NNN.md   what the agent sent to others: thread messages, child briefs, helper prompts, and the ledger commands it ran
  INDEX.tsv     each chunk file with its first and last time and record line
  STATEMENTS.jsonl  the candidate owner statements: user-role turns that no structural marker shows to be an agent's report
  WINDOW.json   the resolved window and what was counted
Chunks are about 45,000 characters, never split in the middle of a turn unless one turn is larger; lines are wrapped at 1,500 characters so a
reader's line limit cuts nothing. Injected turns (meta turns, compaction summaries, system reminders, command echoes) are left out and counted.
A candidate is a statement of the owner unless an agent wrote it unlabelled: the readers settle that. The markers are structural: a turn
with an `origin` field, or text starting with `Delegated task`, `Coordinator`, `mcp:` or `<task-notification`, or any `--agent-prefix`.
Only the Claude Code record format is read. A Codex or Pi record is refused (exit 2) and named.
Exit codes: 0 cut; 1 nothing in the window; 2 bad input, a record this script cannot read, or an output folder that already holds a cut.
"""
import argparse
import datetime
import json
import os
import re
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
from ledger_join import strings  # noqa: E402
from logged import logged  # noqa: E402

CHUNK = 45000
WRAP = 1500
NOTICE = re.compile(r"^\s*<(system-reminder|command-name|command-message|command-args|local-command-stdout|local-command-caveat)\b")
AGENT = [r"Delegated task\b", r"Coordinator\b", r"mcp:", r"<task-notification"]
LEDGER = re.compile(r"(^|[\s/;&|])ledger\s+(open|decide|owe|owe-done|ask\s+revise|publish-plan|reply|answer|close)\b")
CODEX_TYPES = {"session_meta", "response_item", "turn_context", "event_msg"}


def parse_time(text):
    s = text.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def stamp(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def wrap(text):
    return "\n".join(l if len(l) <= WRAP else "\n".join(textwrap.wrap(l, WRAP, break_long_words=True, replace_whitespace=False)) for l in text.split("\n"))


def texts_of(content):
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return []


def sent_text(block):
    name, inp = block.get("name", ""), block.get("input") or {}
    cmd = inp.get("command", "") if isinstance(inp.get("command", ""), str) else ""
    if name.endswith("t3_thread_send"):
        return f"SENT to thread {inp.get('threadId', '')}:\n{inp.get('message', '')}"
    if name.endswith("delegate_task"):
        return f"STARTED child \"{inp.get('title', '')}\" with this task:\n{inp.get('task', '')}"
    if name.endswith(("t3_thread_launch", "create_threads")) or name == "SendMessage":
        return f"SENT with {name.split('__')[-1]}:\n" + "\n".join(strings(inp))
    if name == "Agent":
        return f"STARTED helper \"{inp.get('description', '')}\" with this prompt:\n{inp.get('prompt', '')}"
    if name == "Bash" and LEDGER.search(cmd):
        return "LEDGER command:\n" + cmd
    return None


def read_record(path, t0, t1, agent_re):
    streams = {"user": [], "lead": [], "sent": []}
    statements = []
    seen = {"claude": 0, "codex": 0, "pi": 0, "lines": 0, "bad": 0, "excluded": 0, "agent": 0}
    with open(path, encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f, 1):
            seen["lines"] += 1
            try:
                d = json.loads(line)
            except ValueError:
                seen["bad"] += 1
                continue
            if not isinstance(d, dict):
                continue
            kind = d.get("type")
            if kind in CODEX_TYPES:
                seen["codex"] += 1
            elif kind == "session" and "message" not in d:
                seen["pi"] += 1
            msg = d.get("message")
            if kind in ("user", "assistant") and isinstance(msg, dict):
                seen["claude"] += 1
            else:
                continue
            try:
                when = parse_time(d.get("timestamp") or "")
            except ValueError:
                continue
            if not (t0 <= when < t1):
                continue
            at = stamp(when)
            content = msg.get("content")
            if kind == "user":
                if d.get("isMeta") or d.get("isCompactSummary"):
                    seen["excluded"] += 1
                    continue
                keep = []
                for x in texts_of(content):
                    if not x.strip():
                        continue
                    if NOTICE.match(x):
                        seen["excluded"] += 1
                        continue
                    keep.append(x)
                for k, x in enumerate(keep):
                    streams["user"].append((i, at, x))
                    if d.get("origin") or agent_re.match(x):
                        seen["agent"] += 1
                    else:
                        statements.append({"id": f"S{i}" if len(keep) == 1 else f"S{i}-{k + 1}", "line": i, "time": at, "text": x})
            elif isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and b.get("text", "").strip():
                        streams["lead"].append((i, at, b["text"]))
                    elif b.get("type") == "tool_use":
                        sent = sent_text(b)
                        if sent is not None:
                            streams["sent"].append((i, at, sent))
    return streams, statements, seen


def write_chunks(out, streams, t0s, t1s):
    index = []
    for name, turns in streams.items():
        state = {"n": 1, "buf": [], "size": 0, "first": None, "last": None}

        def flush():
            if not state["buf"]:
                return
            fname = f"{name}-{state['n']:03d}.md"
            head = f"# {name} stream, chunk {state['n']}, window {t0s} to {t1s}\n\nEach turn starts with \"## line <record line> at <time>\".\n\n"
            with open(os.path.join(out, fname), "w", encoding="utf-8") as fh:
                fh.write(head + "".join(state["buf"]))
            index.append((fname, state["first"][1], state["last"][1], state["first"][0], state["last"][0], state["size"]))
            state.update(n=state["n"] + 1, buf=[], size=0, first=None)

        for i, t, x in turns:
            body = f"## line {i} at {t}\n\n{wrap(x)}\n\n"
            while len(body) > CHUNK:
                flush()
                state["first"] = state["last"] = (i, t)
                state["buf"], state["size"] = [body[:CHUNK] + "\n\n(turn continues in the next chunk)\n"], CHUNK
                flush()
                body = f"## line {i} at {t} (continued)\n\n" + body[CHUNK:]
            if state["size"] + len(body) > CHUNK:
                flush()
            if state["first"] is None:
                state["first"] = (i, t)
            state["last"] = (i, t)
            state["buf"].append(body)
            state["size"] += len(body)
        flush()
    with open(os.path.join(out, "INDEX.tsv"), "w", encoding="utf-8") as f:
        f.write("file\tfirst time\tlast time\tfirst line\tlast line\tcharacters\n")
        for row in index:
            f.write("\t".join(str(v) for v in row) + "\n")
    return len(index)


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="cut_window.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, epilog="Exit codes: 0 cut; 1 nothing in the window; 2 bad input.")
    ap.add_argument("record", help="Claude Code session record (.jsonl)")
    ap.add_argument("out", help="output folder (created; the only place written)")
    ap.add_argument("--from", dest="t0", help="window start, ISO 8601")
    ap.add_argument("--to", dest="t1", help="window end (exclusive), ISO 8601")
    ap.add_argument("--hours", type=float, help="window of the N hours before --end")
    ap.add_argument("--end", help="end of an --hours window (default: now)")
    ap.add_argument("--agent-prefix", action="append", default=[], metavar="REGEX", help="extra start-of-turn pattern that marks an agent's report (repeatable)")
    a = ap.parse_args(argv)
    try:
        if a.hours is not None:
            if a.t0 or a.t1 or a.hours <= 0:
                raise ValueError("--hours takes a positive number and excludes --from and --to")
            end = parse_time(a.end) if a.end else datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            t0, t1 = end - datetime.timedelta(hours=a.hours), end
        elif a.t0 and a.t1:
            t0, t1 = parse_time(a.t0), parse_time(a.t1)
        else:
            raise ValueError("give --from and --to, or --hours")
        if t0 >= t1:
            raise ValueError("the window is empty: --from is not before --to")
        agent_re = re.compile("|".join(f"(?:{p})" for p in AGENT + a.agent_prefix))
    except (ValueError, re.error) as e:
        stats["reason"] = str(e)
        print(f"cut_window.py: {e}", file=sys.stderr)
        return 2
    if not os.path.isfile(a.record):
        stats["reason"] = "no such record"
        print(f"cut_window.py: no such record: {a.record}", file=sys.stderr)
        return 2
    streams, statements, seen = read_record(a.record, t0, t1, agent_re)
    if not seen["claude"]:
        name = "Codex" if seen["codex"] else "Pi" if seen["pi"] else "an unknown"
        stats["reason"] = f"not a Claude Code record ({name} format)"
        print(f"cut_window.py: {a.record} is not a Claude Code session record (it looks like {name} format). Only the Claude Code format is read; cut that record by hand or extend this script.", file=sys.stderr)
        return 2
    if os.path.exists(os.path.join(a.out, "INDEX.tsv")):
        stats["reason"] = "output folder already holds a cut"
        print(f"cut_window.py: {a.out} already holds a cut (INDEX.tsv); give a new folder so no chunk from another window is left beside the new ones", file=sys.stderr)
        return 2
    os.makedirs(a.out, exist_ok=True)
    t0s, t1s = stamp(t0), stamp(t1)
    chunks = write_chunks(a.out, streams, t0s, t1s)
    with open(os.path.join(a.out, "STATEMENTS.jsonl"), "w", encoding="utf-8") as f:
        for s in statements:
            f.write(json.dumps(s) + "\n")
    counts = {"user": len(streams["user"]), "lead": len(streams["lead"]), "sent": len(streams["sent"]), "candidate_statements": len(statements),
              "agent_reports": seen["agent"], "excluded": seen["excluded"], "chunks": chunks}
    with open(os.path.join(a.out, "WINDOW.json"), "w", encoding="utf-8") as f:
        json.dump({"from": t0s, "to": t1s, "record": os.path.abspath(a.record), "cut_at": stamp(datetime.datetime.now(datetime.timezone.utc)), **counts}, f, indent=2)
        f.write("\n")
    stats.update(counts)
    print(f"window {t0s} to {t1s}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 0 if sum(counts[k] for k in ("user", "lead", "sent")) else 1


if __name__ == "__main__":
    sys.exit(logged("cut_window.py", "cut-window", cli, sys.argv[1:]))
