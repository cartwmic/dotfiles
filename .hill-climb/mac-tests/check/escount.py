#!/usr/bin/env python3
"""Count the process work of one process tree from an eslogger capture (`eslogger exec fork`), macOS: the climb's score (relock 16).

escount.py CAPTURE ROOT_PID [COSTS.json]
Keeps only events of ROOT_PID and its descendants (followed through fork events and the ppid of exec events), and prints:
    ESCOUNT forks=N execs=M
    ESEXEC <tool> <n>          (one line per tool: the basename of the exec'd file, chezmoi split by its subcommand)
    ESWEIGHT <cpu-ms>           (with COSTS: sum of n x cost per tool, plus forks x cost of "fork"; a tool not in the table costs "other")
The weights are fixed (costs.json), so the score is a count of the work, steady across VMs: it sees every process start and fork, inside scripts
too, but not work done inside one process. The timed job stays the holdout for that.
"""
import collections
import json
import os
import sys

CHEZMOI_SUBCOMMANDS = {"apply", "execute-template", "managed", "cat", "diff", "status", "dump-config", "source-path", "data", "init", "add",
                       "target-path", "ignored", "verify", "doctor", "--version"}


def tool(path, args):
    name = os.path.basename(path or "?")
    if os.path.basename(os.path.dirname(path or "")) == "ci-offline":
        return "ci-offline"  # the offline guard in front of chezmoi (scripts/ci-offline), not chezmoi: a C build of it is one small exec
    if name == "chezmoi":
        sub = next((a for a in (args or [])[1:] if a in CHEZMOI_SUBCOMMANDS), "other")
        return "chezmoi_" + sub  # the key in costs.json (relock 22: with a space it matched no key, so chezmoi cost "other")
    return name


def pid_of(proc):
    return (proc or {}).get("audit_token", {}).get("pid")


def main():
    capture, root = sys.argv[1], int(sys.argv[2])
    costs = json.load(open(sys.argv[3])) if len(sys.argv) > 3 else None
    events = []
    with open(capture, errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.startswith("{"):
                try:
                    events.append(json.loads(line))
                except ValueError:
                    pass
    events.sort(key=lambda e: e.get("global_seq_num", 0))
    # the count step starts this marker after the pool and stops eslogger once it is written; without it the tail of the pool is missing
    marker = [i for i, e in enumerate(events) if "climb-count-end-marker" in ((e.get("event") or {}).get("exec") or {}).get("args", [])]
    print("ESEND marker=%d" % len(marker))
    if not marker:
        print("ESEND the end marker is not in the capture: eslogger was stopped before it wrote the pool's last events, so no weight")
        sys.exit(1)
    events = events[:marker[0] + 1]
    # ES numbers the messages it means for this client; a gap is messages dropped (the client fell behind), so the count is short by about that
    seqs = [e.get("global_seq_num") for e in events if isinstance(e.get("global_seq_num"), int)]
    gaps = (seqs[-1] - seqs[0] + 1 - len(seqs)) if seqs else 0
    print("ESGAPS dropped=%d of %d" % (gaps, (seqs[-1] - seqs[0] + 1) if seqs else 0))
    # Membership by ancestry, not by event order: a child's own fork or exec can reach the client before its parent's fork event does (they
    # run on other cores), so a walk in event order lost whole subtrees (relock 18: tests/mise counted 846 and 2297 on two runs). First every
    # parent link (fork: child -> parent; exec: pid -> ppid), then each event counts when its process descends from ROOT. pids are not reused
    # within one pool (about 25,000 forks against a pid space of 99,999), so a pid names one process here.
    parent = {}
    for e in events:
        proc = e.get("process") or {}
        ev = e.get("event") or {}
        if "fork" in ev:
            parent[pid_of(ev["fork"].get("child"))] = pid_of(proc)
        elif "exec" in ev and pid_of(proc) not in parent and proc.get("ppid") is not None:
            parent[pid_of(proc)] = proc.get("ppid")
    memo = {root: True}

    def inside(pid):
        chain = []
        while pid not in memo:
            chain.append(pid)
            nxt = parent.get(pid)
            if nxt is None or nxt in chain or len(chain) > 200:
                pid = None
                break
            pid = nxt
        ok = memo.get(pid, False)
        for c in chain:
            memo[c] = ok
        return ok

    forks, execs = 0, collections.Counter()
    # each fork and exec is also put down to its pool command (the `unittest discover ...` process it descends from), so two runs can be
    # compared command by command (ESLINE)
    label, lines = {}, collections.defaultdict(collections.Counter)
    for e in events:
        ev = e.get("event") or {}
        if "exec" in ev:
            pid = pid_of(e.get("process"))
            args = ev["exec"].get("args") or []
            if "discover" in args and inside(pid):
                label[pid] = " ".join(args[args.index("discover") + 1:])[:120]

    def line_of(pid):
        seen = 0
        while pid is not None and pid != root and seen < 200:
            if pid in label:
                return label[pid]
            pid, seen = parent.get(pid), seen + 1
        return "(runner)"

    for e in events:
        proc = e.get("process") or {}
        ev = e.get("event") or {}
        if "fork" in ev:
            pid = pid_of(proc)
            if inside(pid):
                forks += 1
                lines[line_of(pid)]["fork"] += 1
        elif "exec" in ev:
            pid = pid_of(proc)
            if inside(pid):
                ex = ev["exec"]
                target = ex.get("target") or {}
                name = tool((target.get("executable") or {}).get("path"), ex.get("args"))
                execs[name] += 1
                lines[line_of(pid)][name] += 1
    print("ESCOUNT forks=%d execs=%d" % (forks, sum(execs.values())))
    for name, n in sorted(execs.items(), key=lambda x: -x[1]):
        print("ESEXEC %s %d" % (name.replace(" ", "_"), n))
    if costs is not None:
        unpriced = sorted(n for n in execs if n.startswith("chezmoi") and n not in costs)
        if unpriced:
            print("ESCOST no cost for %s in costs.json, so no weight" % ", ".join(unpriced))
            sys.exit(1)
        w = forks * costs["fork"] + sum(n * costs.get(name, costs["other"]) for name, n in execs.items())
        for line, c in sorted(lines.items(), key=lambda kv: kv[0]):
            lw = c["fork"] * costs["fork"] + sum(n * costs.get(k, costs["other"]) for k, n in c.items() if k != "fork")
            print("ESLINE %.0f %d %s" % (lw, sum(c.values()), line))
        print("ESWEIGHT %.0f" % w)


if __name__ == "__main__":
    main()
