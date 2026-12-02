"""Freeze the redesign's mutant sample: mutgen.py REPO OUTDIR [N=120] [SEED=20261202]

Picks N one-line mutants over the files the macOS suites test (the holdout's file -> suite map), spread across suites in proportion to each
suite's share of the count score (relock 20, run 46769619363), at least 2 per suite. Within a suite, files take turns; within a file a seeded
random choice among every line one of the operators below changes. Writes OUTDIR/vNNN-<file>.patch (git format, applies with git apply at the
repo root) and OUTDIR/index.tsv in the holdout's format: id, file, suite, what changed. Deterministic for one REPO commit, N and SEED.
"""
import collections
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

WEIGHT = {"tests/work-mac-instances": 29164, "tests/t3-hub": 28374, "tests/agent-browser": 16596, "tests/hub": 5176, "tests/mise": 3240,
          "tests/instances": 2813, "tests/profiles": 2532, "tests/agent-events": 2260, "tests/agent-scratch": 1348, "tests/launchd-reload": 1284,
          "tests/spotlight-workshop": 118, "tests/agent-docker": 110, "tests/pnpm-store": 39}
EXTRA = {"tests/t3-hub": ["dot_local/user_scripts/executable_refresh_seat_files.sh", "dot_local/user_scripts/executable_apply_harness_config.sh"],
         "tests/hub": ["dot_local/user_scripts/executable_op_read_cached.sh"]}

# (name, pattern, replacement); applied to the first match on the line
OPS = [
    ("exit-code", r"\bexit [1-9]\d*\b", "exit 0"),
    ("return-code", r"\breturn [1-9]\b", "return 0"),
    ("eq-ne", r" -eq ", " -ne "), ("ne-eq", r" -ne ", " -eq "),
    ("lt-le", r" -lt ", " -le "), ("gt-ge", r" -gt ", " -ge "),
    ("z-n", r"\[ -z ", "[ -n "), ("n-z", r"\[ -n ", "[ -z "),
    ("file-test-negated", r"\[ -([efdLxrs]) ", r"[ ! -\1 "),
    ("str-eq-ne", r"(\[ [^]]*) = ", r"\1 != "), ("str-ne-eq", r"(\[ [^]]*) != ", r"\1 = "),
    ("and-or", r" && ", " || "), ("or-and", r" \|\| ", " && "),
    ("py-eq-ne", r" == ", " != "), ("py-ne-eq", r" != ", " == "),
    ("py-true-false", r"\bTrue\b", "False"), ("py-false-true", r"\bFalse\b", "True"),
    ("py-not-dropped", r"\bif not ", "if "),
    ("tmpl-eq-ne", r"\{\{-? *if eq ", lambda m: m.group(0).replace("eq ", "ne ")),
    ("tmpl-if-negated", r"\{\{-? *if (?!not|eq|ne)", lambda m: m.group(0) + "not "),
    ("number-off-by-one", r"(?<![\w.$-])([2-9]|[1-9]\d)(?![\w.])", lambda m: str(int(m.group(1)) + 1)),
]
SKIP_LINE = re.compile(r"^\s*(#|//|$)|^\s*(fi|done|esac|else|then|do|\}|\{|;;|\)|end)\s*$")
DELETABLE = re.compile(r"^\s*([\w-]+ *[:=] *\S|\w+=|[a-z_][\w-]*\s|mkdir |rm |ln |cp |mv |chmod |printf |echo |fail |info |warn |launchctl |defaults |plutil )")


def holdout_map(repo):
    files = collections.defaultdict(list)
    for row in (repo / ".hill-climb/mac-tests/holdout/index.tsv").read_text().splitlines():
        _, f, suite, *_ = row.split("\t")
        if f not in files[suite] and (repo / f).is_file():
            files[suite].append(f)
    for suite, fs in EXTRA.items():
        files[suite] += [f for f in fs if (repo / f).is_file() and f not in files[suite]]
    return files


def candidates(text):
    out = []
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if SKIP_LINE.match(line) or len(line) > 400:
            continue
        for name, pat, rep in OPS:
            new = re.sub(pat, rep, line, count=1)
            if new != line:
                out.append((i, name, new))
        if DELETABLE.match(line) and not line.rstrip().endswith(("\\", "{", "(", "|")):
            out.append((i, "line-deleted", None))
    return out


def quotas(n, suites):
    q = {s: 2 for s in suites}
    rest = n - sum(q.values())
    tot = sum(WEIGHT.get(s, 0) for s in suites)
    exact = {s: rest * WEIGHT.get(s, 0) / tot for s in suites}
    for s in suites:
        q[s] += int(exact[s])
    for s in sorted(suites, key=lambda s: -(exact[s] - int(exact[s])))[: n - sum(q.values())]:
        q[s] += 1
    return q


def main():
    repo, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 120
    rng = random.Random(int(sys.argv[4]) if len(sys.argv) > 4 else 20261202)
    out.mkdir(parents=True)
    files = holdout_map(repo)
    q = quotas(n, sorted(files))
    for suite in files:
        cap = sum(len(candidates((repo / f).read_text())) for f in files[suite])
        if cap < q[suite]:
            heavy = max(files, key=lambda x: WEIGHT.get(x, 0))
            q[heavy] += q[suite] - cap
            q[suite] = cap
    rows, k = [], 0
    for suite in sorted(files):
        pools = {}
        for f in files[suite]:
            # operator first, then a line: otherwise line deletion (the commonest candidate) takes most of the sample
            by_op = collections.defaultdict(list)
            for c in candidates((repo / f).read_text()):
                by_op[c[1]].append(c)
            order = []
            for name in by_op:
                rng.shuffle(by_op[name])
            names = sorted(by_op)
            while any(by_op.values()):
                live = [x for x in names if by_op[x]]
                order.append(by_op[rng.choice(live)].pop())
            pools[f] = order[::-1]
        taken, used = 0, set()
        while taken < q[suite] and any(pools.values()):
            for f in files[suite]:
                if taken >= q[suite] or not pools[f]:
                    continue
                i, name, new = pools[f].pop()
                if (f, i) in used:
                    continue
                used.add((f, i))
                lines = (repo / f).read_text().split("\n")
                old = lines[i]
                if new is None:
                    del lines[i]
                else:
                    lines[i] = new
                k += 1
                mid = "v%03d" % k
                scratch = out / ".work" / mid / f
                scratch.parent.mkdir(parents=True)
                scratch.write_text("\n".join(lines))
                shutil.copymode(repo / f, scratch)  # same mode: a patch that also drops the exec bit kills by "permission denied" (first sample)
                d = subprocess.run(["git", "diff", "--no-index", "--", str(repo / f), str(scratch)], capture_output=True, text=True).stdout
                d = d.replace(str(repo) + "/", "").replace(str(out / ".work" / mid) + "/", "")
                d = re.sub(r"^diff --git \S+ \S+", "diff --git a/%s b/%s" % (f, f), d, flags=re.M)
                d = re.sub(r"^--- \S+", "--- a/" + f, d, flags=re.M)
                d = re.sub(r"^\+\+\+ \S+", "+++ b/" + f, d, flags=re.M)
                slug = re.sub(r"[^a-z0-9]+", "-", Path(f).name.lower()).strip("-")[:40]
                (out / ("%s-%s.patch" % (mid, slug))).write_text(d)
                what = "line %d %s: %s" % (i + 1, name, old.strip()[:100].replace("\t", " "))
                rows.append("\t".join([mid, f, suite, what]))
                taken += 1
    subprocess.run(["rm", "-rf", str(out / ".work")])
    (out / "index.tsv").write_text("\n".join(rows) + "\n")
    print("wrote %d mutants" % len(rows))
    for s in sorted(files):
        print(" %3d %s (%d files)" % (sum(1 for r in rows if r.split("\t")[2] == s), s, len(files[s])))


if __name__ == "__main__":
    main()
