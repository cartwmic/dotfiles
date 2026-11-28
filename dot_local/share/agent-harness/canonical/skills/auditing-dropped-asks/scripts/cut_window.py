#!/usr/bin/env python3
"""Cut one window of a session record into small files that a cheap reader agent can read whole. No judgment.

Usage: cut_window.py RECORD.jsonl OUT_DIR (--from ISO --to ISO | --hours N [--end ISO] | --whole-session) [--kind KIND] [--agent-prefix REGEX ...] [--t3-thread ID [--t3-home DIR] [--t3-timeout SECONDS]]
Reads five kinds of record: claude (Claude Code), codex, pi, cursor, antigravity. The kind is found from the record's own lines; `--kind` overrides it.
A file no reader claims, or two readers claim, is refused (exit 2) with the list of kinds. The readers are in `readers/`, one small module each;
`references/sources.md` says where each kind's records live and what each reader was proven on.
Times are ISO 8601 in any common spelling (`2026-11-27T13:40Z`, `...13:40:00.000+00:00`); a time with no zone is UTC.
`--hours N` takes the N hours before `--end` (default: now). The window is from (inclusive) to to (exclusive).
`--whole-session` cuts the whole file whatever its times, and is the only way to cut a record that has no times (Cursor's common shape): the headings then say `no time`.

Writes only into OUT_DIR, first removing the files an earlier cut left there (a cut again with a corrected window or prefix replaces it whole):
  user-NNN.md   every user-role text turn, each starting with a line `[written by: owner|agent|cannot tell]` (see Who wrote a turn)
  lead-NNN.md   every text the agent wrote in its thread: what the owner could read
  sent-NNN.md   what the agent sent to others: thread messages, child briefs, helper prompts, and the ledger commands it ran
  INDEX.tsv     each chunk file with its first and last time and record line
  STATEMENTS.jsonl  the candidate statements: user-role turns that no structural marker shows to be an agent's report, each with an `author`
  WINDOW.json   the resolved window, the kind, and what was counted (refused entries per reader, lines left out by label, the author counts and their source)
  REFUSED.tsv   only when a reader refused lines: the line number and the reason of each
Chunks are about 45,000 characters, never split in the middle of a turn unless one turn is larger; lines are wrapped at 1,500 characters so a
reader's line limit cuts nothing. Injected turns (meta turns, compaction summaries, system reminders, command echoes) are left out and counted.
A line a reader cannot read is refused by number and reason and the cut goes on; the count of refused lines covers the whole file, not only the window.
Who wrote a turn. A turn the record marks as an agent's report is `agent`: it has an `origin` field, or text starting with `Delegated task`,
`Coordinator`, `mcp:` or `<task-notification`, or any `--agent-prefix`. No session record says more: in a session an agent host drives, the owner's turn
and a builder's report have the same fields. So any other turn is `cannot_tell`, listed and counted apart and never counted as the owner's, unless a
source says: `--t3-thread ID` reads that T3 thread's user messages (who created each) from T3's store, read-only, in one query limited to
`--t3-timeout` seconds (default 5), in the folder `--t3-home`, `$T3CODE_HOME` or `~/.t3`. A turn is matched to a message by exact text and used once.
If the store, its table or a field is missing, or the query times out, one line on stderr says what, and every unmarked turn is `cannot_tell`.
Exit codes: 0 cut; 1 nothing in the window; 2 bad input, a file of no known kind, a record with no times and no --whole-session, or a format no reader understood.
"""
import argparse
import collections
import datetime
import json
import os
import re
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import authors  # noqa: E402
import readers  # noqa: E402
from ledger_join import strings  # noqa: E402
from logged import logged  # noqa: E402

CHUNK = 45000
WRAP = 1500
NOTICE = re.compile(r"^\s*<(system-reminder|command-name|command-message|command-args|local-command-stdout|local-command-caveat)\b")
AGENT = [r"Delegated task\b", r"Coordinator\b", r"mcp:", r"<task-notification"]
LEDGER = re.compile(r"(^|[\s/;&|])ledger\s+(open|decide|owe|owe-done|ask\s+revise|publish-plan|reply|answer|close)\b")
NO_TIME = "no time"


parse_time = readers.shape.parse_time


def stamp(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def wrap(text):
    return "\n".join(l if len(l) <= WRAP else "\n".join(textwrap.wrap(l, WRAP, break_long_words=True, replace_whitespace=False)) for l in text.split("\n"))


def tag(author):
    return author.replace("_", " ")


def sent_text(name, inp):
    cmd = inp.get("command", "") if isinstance(inp.get("command", ""), str) else ""
    if name.endswith("t3_thread_send"):
        return f"SENT to thread {inp.get('threadId', '')}:\n{inp.get('message', '')}"
    if name.endswith("delegate_task"):
        return f"STARTED child \"{inp.get('title', '')}\" with this task:\n{inp.get('task', '')}"
    if name.endswith(("t3_thread_launch", "create_threads")) or name == "SendMessage":
        return f"SENT with {name.split('__')[-1]}:\n" + "\n".join(strings(inp))
    if name == "helper":
        return f"STARTED helper \"{inp.get('description', '')}\" with this prompt:\n{inp.get('prompt', '')}"
    if name == "shell" and LEDGER.search(cmd):
        return "LEDGER command:\n" + cmd
    return None


def read_record(path, reader, t0, t1, agent_re, whole, attribution):
    streams = {"user": [], "lead": [], "sent": []}
    users = []
    seen = {"excluded": 0, "agent": 0, "untimed": 0, "read": 0}
    refused, left_out = [], collections.Counter()
    for e in reader.read(path):
        if e.kind == "refused":
            refused.append((e.line, e.text))
            continue
        if e.kind == "other":
            left_out[e.label] += 1
            continue
        seen["read"] += 1
        if e.time is None:
            seen["untimed"] += 1
        author = None
        if e.kind == "user":
            author = authors.AGENT if e.marked or agent_re.match(e.text) else attribution.who(e.text, e.time) if attribution else authors.CANNOT_TELL
        if not whole:
            if e.time is None or not (t0 <= e.time < t1):
                continue
        at = stamp(e.time) if e.time else NO_TIME
        if e.kind == "injected":
            seen["excluded"] += 1
        elif e.kind == "user":
            streams["user"].append((e.line, at, e.text, f"[written by: {tag(author)}]\n\n"))
            users.append((e, at, author))
        elif e.kind == "agent":
            streams["lead"].append((e.line, at, e.text, ""))
        elif e.kind == "tool":
            sent = sent_text(e.name, e.args)
            if sent is not None:
                streams["sent"].append((e.line, at, sent, ""))
    statements = []
    per_line = collections.Counter(e.line for e, _, _ in users)
    index = collections.Counter()
    for e, at, author in users:
        index[e.line] += 1
        if e.marked or agent_re.match(e.text):
            seen["agent"] += 1
        else:
            seen["agent"] += author == authors.AGENT
            sid = f"S{e.line}" if per_line[e.line] == 1 else f"S{e.line}-{index[e.line]}"
            statements.append({"id": sid, "line": e.line, "time": at, "text": e.text, "author": author})
    return streams, statements, seen, refused, left_out


def clear_earlier_cut(out):
    if os.path.isdir(out):
        for name in os.listdir(out):
            if re.fullmatch(r"(user|lead|sent)-\d{3,}\.md|INDEX\.tsv|STATEMENTS\.jsonl|WINDOW\.json|REFUSED\.tsv", name):
                os.remove(os.path.join(out, name))


def write_chunks(out, streams, window):
    index = []
    for name, turns in streams.items():
        state = {"n": 1, "buf": [], "size": 0, "first": None, "last": None}

        def flush():
            if not state["buf"]:
                return
            fname = f"{name}-{state['n']:03d}.md"
            head = f"# {name} stream, chunk {state['n']}, window {window}\n\nEach turn starts with \"## line <record line> at <time>\".\n\n"
            with open(os.path.join(out, fname), "w", encoding="utf-8") as fh:
                fh.write(head + "".join(state["buf"]))
            index.append((fname, state["first"][1], state["last"][1], state["first"][0], state["last"][0], state["size"]))
            state.update(n=state["n"] + 1, buf=[], size=0, first=None)

        for i, t, x, by in turns:
            body = f"## line {i} at {t}\n\n{by}{wrap(x)}\n\n"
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


def refuse(stats, why, extra=""):
    stats["reason"] = why
    print(f"cut_window.py: {why}{extra}", file=sys.stderr)
    return 2


def cli(argv, stats):
    ap = argparse.ArgumentParser(prog="cut_window.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("record", help="session record (.jsonl) of any kind named below")
    ap.add_argument("out", help="output folder (created; the only place written)")
    ap.add_argument("--from", dest="t0", help="window start, ISO 8601")
    ap.add_argument("--to", dest="t1", help="window end (exclusive), ISO 8601")
    ap.add_argument("--hours", type=float, help="window of the N hours before --end")
    ap.add_argument("--end", help="end of an --hours window (default: now)")
    ap.add_argument("--whole-session", action="store_true", help="cut the whole file, whatever its times (needed for a record with no times)")
    ap.add_argument("--kind", metavar="KIND", help="read the record as this kind instead of finding it: " + ", ".join(readers.KINDS))
    ap.add_argument("--t3-thread", metavar="ID", help="the T3 thread this session ran in: its messages say who wrote each turn")
    ap.add_argument("--t3-home", metavar="DIR", help="T3's home folder (default: $T3CODE_HOME, else ~/.t3)")
    ap.add_argument("--t3-timeout", type=float, default=5, metavar="SECONDS", help="time limit of the one store query (default 5)")
    ap.add_argument("--agent-prefix", action="append", default=[], metavar="REGEX", help="extra start-of-turn pattern that marks an agent's report (repeatable)")
    a = ap.parse_args(argv)
    stats["whole_session"] = a.whole_session
    t0 = t1 = None
    try:
        if a.whole_session:
            if a.t0 or a.t1 or a.hours is not None:
                raise ValueError("--whole-session excludes --from, --to and --hours")
        elif a.hours is not None:
            if a.t0 or a.t1 or a.hours <= 0:
                raise ValueError("--hours takes a positive number and excludes --from and --to")
            end = parse_time(a.end) if a.end else datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            t0, t1 = end - datetime.timedelta(hours=a.hours), end
        elif a.t0 and a.t1:
            t0, t1 = parse_time(a.t0), parse_time(a.t1)
        else:
            raise ValueError("give --from and --to, --hours, or --whole-session")
        if t0 is not None and t0 >= t1:
            raise ValueError("the window is empty: --from is not before --to")
        agent_re = re.compile("|".join(f"(?:{p})" for p in AGENT + a.agent_prefix))
    except (ValueError, re.error) as e:
        return refuse(stats, str(e))
    if not os.path.isfile(a.record):
        return refuse(stats, f"no such record: {a.record}")
    known = f". Known kinds: {', '.join(readers.KINDS)}"
    try:
        reader = readers.by_kind(a.kind) if a.kind else readers.detect(a.record)
    except readers.Unclassified as e:
        return refuse(stats, str(e), known)
    stats["kind"] = reader.kind
    attribution, source = None, {"authors_source": "none"}
    if a.t3_thread:
        source["authors_source"] = f"t3:{a.t3_thread}"
        try:
            messages, took = authors.read_t3(a.t3_thread, a.t3_home, a.t3_timeout)
            attribution = authors.Attribution(messages)
            source.update(authors_read_seconds=took, authors_messages=len(messages))
        except authors.Unavailable as e:
            source["authors_error"] = str(e)
            print(f"cut_window.py: no author can be read, so every unmarked turn is cannot_tell: {e}", file=sys.stderr)
    streams, statements, seen, refused, left_out = read_record(a.record, reader, t0, t1, agent_re, a.whole_session, attribution)
    stats["refused"] = len(refused)
    if not seen["read"] and not left_out:
        why = f"the format of {a.record} was not understood: every line was refused as a {reader.kind} entry" if refused else f"{a.record} has no lines"
        return refuse(stats, why, (f" (first: line {refused[0][0]}, {refused[0][1]})" if refused else "") + known)
    if seen["untimed"] and not a.whole_session:
        return refuse(stats, f"{a.record} ({reader.kind}) has {seen['untimed']} entries with no time, so a window cannot be cut from it", "; use --whole-session to cut the whole file")
    clear_earlier_cut(a.out)
    os.makedirs(a.out, exist_ok=True)
    t0s, t1s = (stamp(t0), stamp(t1)) if t0 else ("whole session", "")
    chunks = write_chunks(a.out, streams, f"{t0s} to {t1s}" if t0 else t0s)
    with open(os.path.join(a.out, "STATEMENTS.jsonl"), "w", encoding="utf-8") as f:
        for s in statements:
            f.write(json.dumps(s) + "\n")
    if refused:
        with open(os.path.join(a.out, "REFUSED.tsv"), "w", encoding="utf-8") as f:
            f.write("line\treason\n" + "".join(f"{n}\t{why}\n" for n, why in refused))
        for n, why in refused[:10]:
            print(f"cut_window.py: refused line {n} ({reader.kind}): {why}", file=sys.stderr)
        if len(refused) > 10:
            print(f"cut_window.py: and {len(refused) - 10} more refused lines, all in REFUSED.tsv", file=sys.stderr)
    by = collections.Counter(s["author"] for s in statements)
    counts = {"user": len(streams["user"]), "lead": len(streams["lead"]), "sent": len(streams["sent"]), "candidate_statements": len(statements),
              "agent_reports": seen["agent"], "excluded": seen["excluded"], "chunks": chunks}
    with open(os.path.join(a.out, "WINDOW.json"), "w", encoding="utf-8") as f:
        json.dump({"from": t0s, "to": t1s or t0s, "record": os.path.abspath(a.record), "cut_at": stamp(datetime.datetime.now(datetime.timezone.utc)), **counts,
                   "kind": reader.kind, "whole_session": a.whole_session, "refused": {reader.kind: len(refused)}, "left_out": dict(sorted(left_out.items())),
                   "authors": {k: by[k] for k in (authors.OWNER, authors.AGENT, authors.CANNOT_TELL)}, **source}, f, indent=2)
        f.write("\n")
    stats.update(counts, owner=by[authors.OWNER], agent=by[authors.AGENT], cannot_tell=by[authors.CANNOT_TELL], authors_source=source["authors_source"])
    print((f"window {t0s} to {t1s}" if t0 else "window whole session") + f" [{reader.kind}]: " + ", ".join(f"{k} {v}" for k, v in counts.items()) + f", refused {len(refused)}, authors: owner {by[authors.OWNER]}, agent {by[authors.AGENT]}, cannot tell {by[authors.CANNOT_TELL]} ({source['authors_source']})")
    return 0 if sum(counts[k] for k in ("user", "lead", "sent")) else 1


if __name__ == "__main__":
    sys.exit(logged("cut_window.py", "cut-window", cli, sys.argv[1:]))
