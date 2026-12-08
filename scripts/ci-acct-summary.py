#!/usr/bin/env python3
"""Turn `lastcomm` output (BSD process accounting) into one table: command, how many times it started, CPU seconds, share of all CPU.

usage: lastcomm -f /var/log/account/pacct | scripts/ci-acct-summary.py [--top N]

Each lastcomm line starts with the command name and holds "<n.nn> secs" (CPU time). Lines that hold neither are ignored. The counts are exact; the CPU is rounded to 10 ms by the
kernel, so a command that starts thousands of times for a few ms each reads as less than it costs. Used by the CI workflow's `profile` input (manual runs only).
"""
import re
import sys

LINE = re.compile(r"^(\S+)\s.*?\s([\d.]+) secs")


def summarise(lines):
    rows = {}
    for line in lines:
        m = LINE.match(line)
        if m:
            n, cpu = rows.get(m.group(1), (0, 0.0))
            rows[m.group(1)] = (n + 1, cpu + float(m.group(2)))
    return rows


def table(rows, top=25):
    total = sum(c for _, c in rows.values()) or 1.0
    out = [f"| command | starts | cpu-s | share |", "|---|---:|---:|---:|"]
    for name, (n, cpu) in sorted(rows.items(), key=lambda kv: -kv[1][1])[:top]:
        out.append(f"| {name} | {n} | {cpu:.2f} | {100 * cpu / total:.1f}% |")
    out.append(f"| (all {len(rows)} commands) | {sum(n for n, _ in rows.values())} | {total:.2f} | 100% |")
    return "\n".join(out)


def main(argv):
    top = int(argv[argv.index("--top") + 1]) if "--top" in argv else 25
    print(table(summarise(sys.stdin), top))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
