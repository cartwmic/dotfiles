#!/usr/bin/env python3
"""Summarise one pair pool's output for the job log (relock 13): per command, PAIRCMD <side> <n> <cpu>\t<command>, then
PAIR <side> <n> cpu=<pool cpu> ran=<tests> failed=<FAIL/ERROR lines>. Usage: pairsum.py SIDE N POOL_OUTPUT"""
import re
import sys

side, n, path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
t = open(path, errors="replace").read()
cmds = re.findall(r"(?m)^(?:##\[group\]|::group::)?(.*?) \(exit -?\d+, \d+ s, cpu (\d+) s\)$", t)
for cmd, cpu in cmds:
    print("PAIRCMD %s %d %s\t%s" % (side, n, cpu, cmd.strip()))
print("PAIR %s %d cpu=%d ran=%d failed=%d" % (side, n, sum(int(c) for _, c in cmds), sum(int(x) for x in re.findall(r"(?m)^Ran (\d+) tests? in", t)),
                                            len(re.findall(r"(?m)^(?:FAIL|ERROR): ", t))))
