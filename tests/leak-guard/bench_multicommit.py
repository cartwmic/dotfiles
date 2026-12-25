#!/usr/bin/env python3
"""Measure-only (AGENT-219): time the leak guard's own pre-push collection and layer 1 on a push of many commits, each one changing lines of
tests/golden-effects/work-mode.jsonl. Made-up terms only; prints counts and seconds, never a term. Layer 2 is not called: its chunk count
(from the guard's own chunk_prompts) is printed, and layer 2 time is chunks x the per-chunk time measured elsewhere.

    bench_multicommit.py N CHURN_PERCENT [SPECS] [--compare]    (for example: 20 100 A:0,B:5)

--compare (AGENT-219 equality check): no timing. Plants made-up words into the added lines (fixed seed), as plain terms and as `q.*word`
terms, then runs old layer 1 (main's copy, test_layer1_speed.old_layer1) and the guard's layer1() on the same lines for each spec and for
the planted terms alone. Prints counts only. Exits 1 if any hit list differs, or if the planted terms hit nothing.
"""
import os
import random
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench_layer1 as b

ARGS = [a for a in sys.argv[1:] if a != "--compare"]
COMPARE = "--compare" in sys.argv[1:]
N = int(ARGS[0])
CHURN = int(ARGS[1])


def sh(*cmd, cwd):
    subprocess.run(cmd, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def compare(lg, added, seed=13, words_n=20):
    """Old layer 1 (main's copy) and the guard's layer1() on the same added lines, per term spec. Returns True when every spec matches and the
    planted terms hit. Made-up words only; prints counts and seconds."""
    from test_layer1_speed import old_layer1
    rng = random.Random(seed)
    words = [b.word(rng) for _ in range(words_n)]
    lines, planted_in = [], 0
    for f, n, text, c in added:
        if n and rng.random() < 0.02:
            text, planted_in = text + " q " + words[rng.randrange(words_n)], planted_in + 1
        lines.append((f, n, text, c))
    planted = words + ["q.*" + w for w in words]
    specs = [("A:0", b.make_terms(11, 0, "A")), ("A:5", b.make_terms(11, round(b.TOTAL * 5 / 100), "A")),
             ("B:5", b.make_terms(11, round(b.TOTAL * 5 / 100), "B"))]
    specs = [(name, terms + planted) for name, terms in specs] + [("planted", planted)]
    ok = True
    print("compare: %d added lines, %d planted into %d of them" % (len(lines), planted_in, len(lines)), flush=True)
    for name, terms in specs:
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "terms")
            b.write_terms(path, terms)
            t0 = time.time()
            new = lg.layer1(lines, path)
            new_s = round(time.time() - t0, 3)
            t0 = time.time()
            old = old_layer1(lines, path)
            old_s = round(time.time() - t0, 1)
        differences = abs(len(old) - len(new)) + sum(1 for x, y in zip(old, new) if x != y)
        print("   %s: %d lines compared, %d hits (old %d), %d differences; layer 1 old %.1f s, new %.3f s"
              % (name, len(lines), len(new), len(old), differences, old_s, new_s), flush=True)
        if differences:
            ok = False
        if name == "planted" and not new:
            ok = False
            print("   planted terms hit nothing: the check would prove nothing", flush=True)
    return ok


def main():
    lg = b.load_guard()
    with open(os.path.join(b.REPO, b.FILES[0]), encoding="utf-8", errors="replace") as f:
        base_lines = f.read().splitlines()
    rng = random.Random(7)
    with tempfile.TemporaryDirectory() as d:
        remote, work = os.path.join(d, "remote.git"), os.path.join(d, "work")
        sh("git", "init", "-q", "--bare", "-b", "main", remote, cwd=d)
        sh("git", "clone", "-q", remote, work, cwd=d)
        os.environ.update(GIT_AUTHOR_NAME="Bench Author", GIT_AUTHOR_EMAIL="bench.author@benchmail.test",
                          GIT_COMMITTER_NAME="Bench Author", GIT_COMMITTER_EMAIL="bench.author@benchmail.test")
        path = os.path.join(work, "work-mode.jsonl")
        lines = list(base_lines)
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        sh("git", "add", "-A", cwd=work)
        sh("git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "base", cwd=work)
        sh("git", "update-ref", "refs/remotes/origin/main", "HEAD", cwd=work)   # a push is never made: the tracking ref stands in for the remote
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
        for k in range(1, N + 1):
            for i in range(len(lines)):
                if rng.random() * 100 < CHURN:
                    lines[i] = lines[i] + " ." + str(k)
            with open(path, "w") as f:
                f.write("\n".join(lines) + "\n")
            sh("git", "-c", "commit.gpgsign=false", "commit", "-q", "-am", "c%d" % k, cwd=work)
        tip = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
        os.chdir(work)
        t0 = time.time()
        added, binary, notes, trees = lg.prepush(["refs/heads/main %s refs/heads/main %s" % (tip, base)], "origin", remote)
        collect_s = round(time.time() - t0, 2)
        nbytes = sum(len(t.encode("utf-8", "replace")) for _, _, t, _ in added)
        t0 = time.time()
        prompts = lg.chunk_prompts(["context line"], lg.corpus(added, numbered=False), lg.CHUNK_BYTES, lg.INTRO)
        chunk_s = round(time.time() - t0, 2)
        print("N=%d churn=%d%%: %d commits, %d added lines, %.2f MB; git collect %.2f s; layer-2 chunks %d (building them %.2f s)"
              % (N, CHURN, N, len(added), nbytes / 1e6, collect_s, len(prompts), chunk_s), flush=True)
        if COMPARE:
            sys.exit(0 if compare(lg, added) else 1)
        for spec in (ARGS[2] if len(ARGS) > 2 else "A:0,A:5").split(","):
            shape, share = spec.split(":")[0], int(spec.split(":")[1])
            terms = b.make_terms(11, round(b.TOTAL * share / 100), shape)
            hits, secs = b.layer1_time(lg, added, terms)
            print("   layer 1, %d%% dot terms shape %s: %.1f s (%d hits)" % (share, shape, secs, hits), flush=True)


main()
