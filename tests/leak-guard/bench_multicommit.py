#!/usr/bin/env python3
"""Measure-only (AGENT-219): time the leak guard's own pre-push collection and layer 1 on a push of many commits, each one changing lines of
tests/golden-effects/work-mac.jsonl. Made-up terms only; prints counts and seconds, never a term. Layer 2 is not called: its chunk count
(from the guard's own chunk_prompts) is printed, and layer 2 time is chunks x the per-chunk time measured elsewhere.

    bench_multicommit.py N CHURN_PERCENT      (for example: 20 100)
"""
import os
import random
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench_layer1 as b

N = int(sys.argv[1])
CHURN = int(sys.argv[2])


def sh(*cmd, cwd):
    subprocess.run(cmd, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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
        path = os.path.join(work, "work-mac.jsonl")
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
        for spec in (sys.argv[3] if len(sys.argv) > 3 else "A:0,A:5").split(","):
            shape, share = spec.split(":")[0], int(spec.split(":")[1])
            terms = b.make_terms(11, round(b.TOTAL * share / 100), shape)
            hits, secs = b.layer1_time(lg, added, terms)
            print("   layer 1, %d%% dot terms shape %s: %.1f s (%d hits)" % (share, shape, secs, hits), flush=True)


main()
