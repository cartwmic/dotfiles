#!/usr/bin/env python3
"""Step 0 timing gate for the leak guard's layer 1 (AGENT-219). Times layer1() alone on the added lines of
tests/golden-effects/work-mode.jsonl and docs/profiles.md against made-up terms. Prints counts and seconds only, never a term.

    bench_layer1.py make-terms OUT --seed N --dots K --shape A|B   write 2,119 made-up terms to OUT (keep OUT out of git)
    bench_layer1.py time TERMS                                      layer1() on the two files: hit count and seconds
    bench_layer1.py table                                           layer-1 time at dot-term shares 0, 5, 15 and 30 %

Shape A: `word.*word` dot terms (two 8-12 letter words). Shape B: `letter.*word` (one letter, then an 8-12 letter word): the shape that
was slow on the planner's test (`e.*qzxw`). Plain terms are 8-12 letters, some with `[-_ ]?` or `\\b...\\b`. Four-letter random words hit
this diff by chance, so they would block before layer 2 and could not time it; 8 letters and up do not.
"""
import argparse
import importlib.machinery
import importlib.util
import os
import random
import re
import string
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
GUARD = os.path.join(REPO, "dot_local", "bin", "executable_leak-guard")
FILES = ["tests/golden-effects/work-mode.jsonl", "docs/profiles.md"]
TOTAL = 2119
SHARES = (0, 5, 15, 30)


def load_guard():
    loader = importlib.machinery.SourceFileLoader("leak_guard", GUARD)
    spec = importlib.util.spec_from_loader("leak_guard", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def diff_lines():
    """[(file, line, text, commit)] for every line of the two files, as layer 1 sees an added file."""
    out = []
    for rel in FILES:
        with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as f:
            for i, text in enumerate(f.read().splitlines(), 1):
                out.append((rel, i, text, None))
    return out


def word(rng):
    return "".join(rng.choice(string.ascii_lowercase) for _ in range(rng.randint(8, 12)))


def plain_term(rng):
    w = word(rng)
    r = rng.random()
    if r < 0.25:
        cut = rng.randint(1, len(w) - 1)
        return w[:cut] + "[-_ ]?" + w[cut:]
    if r < 0.4:
        return "\\b" + w + "\\b"
    return w


def dot_term(rng, shape):
    head = word(rng) if shape == "A" else rng.choice(string.ascii_lowercase)
    return head + ".*" + word(rng)


def make_terms(seed, dots, shape):
    rng = random.Random(seed)
    terms = [plain_term(rng) for _ in range(TOTAL - dots)] + [dot_term(rng, shape) for _ in range(dots)]
    rng.shuffle(terms)
    return terms


def write_terms(path, terms):
    with open(path, "w") as f:
        f.write("\n".join(terms) + "\n")


def layer1_time(lg, lines, terms):
    """(hit count, seconds) for layer1() over `lines` with `terms`. The terms file lives in a temp dir and is deleted after."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "terms")
        write_terms(path, terms)
        t0 = time.time()
        hits = lg.layer1(lines, path)
        return len(hits), round(time.time() - t0, 3)


def repo_hits_words(terms):
    """True if any 8-12 letter word of the terms appears in the tracked files (`git grep -i -F`). Prints nothing about the words."""
    words = sorted({w for t in terms for w in re.findall(r"[a-z]{8,12}", t)})
    with tempfile.TemporaryDirectory() as d:
        pats = os.path.join(d, "words")
        with open(pats, "w") as f:
            f.write("\n".join(words) + "\n")
        rc = subprocess.run(["git", "-C", REPO, "grep", "-q", "-i", "-F", "-f", pats], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    if rc > 1:
        raise SystemExit("git grep failed (exit %d); the word check did not run" % rc)
    return rc == 0


def cmd_make_terms(args):
    terms = make_terms(args.seed, args.dots, args.shape)
    if repo_hits_words(terms):
        raise SystemExit("a generated word appears in the repo; pick another --seed")
    write_terms(args.out, terms)
    print("wrote %d terms (%d dot terms, shape %s); no generated word appears in the repo" % (TOTAL, args.dots, args.shape))


def slow_lane(lines):
    """(lines, bytes) of text with any byte outside printable ASCII 0x20-0x7e: the lines the guard's planned fast lane would not take."""
    slow = [t for _, _, t, _ in lines if any(not 0x20 <= ord(c) <= 0x7E for c in t)]
    return len(slow), sum(len(t.encode("utf-8")) for t in slow)


def cmd_time(args):
    with open(args.terms) as f:
        terms = [l.rstrip("\n") for l in f if l.strip()]
    lg = load_guard()
    lines = diff_lines()
    hits, secs = layer1_time(lg, lines, terms)
    n, b = slow_lane(lines)
    print("terms %d, hits %d, layer1 %.2f s; slow lane (non-printable-ASCII lines): %d lines, %d bytes of %d lines" % (len(terms), hits, secs, n, b, len(lines)))


def cmd_table(args):
    lg = load_guard()
    lines = diff_lines()
    nbytes = sum(len(t) + 1 for _, _, t, _ in lines)
    print("diff: %d added lines, %.2f MB, longest %d bytes" % (len(lines), nbytes / 1e6, max(len(t) for _, _, t, _ in lines)))
    n, b = slow_lane(lines)
    print("slow lane (non-printable-ASCII lines): %d lines, %d bytes" % (n, b))
    rng = random.Random(1)
    # Plain-only baseline, measured in full.
    plain_all = make_terms(11, 0, "A")
    base_hits, base_s = layer1_time(lg, lines, plain_all)
    print("0%% dot terms (measured, %d plain terms): hits %d, %.2f s" % (TOTAL, base_hits, base_s))
    for shape in ("A", "B"):
        if shape == "A":
            # Shape A is cheap: measure every share in full.
            for share in SHARES[1:]:
                n = round(TOTAL * share / 100)
                hits, secs = layer1_time(lg, lines, make_terms(11, n, "A"))
                print("shape A, %2d%% dot terms (measured): hits %d, %.2f s" % (share, hits, secs))
        else:
            # Shape B is slow: time 20 single dot terms, then estimate each share from the plain baseline.
            samples = [dot_term(rng, "B") for _ in range(20)]
            per = [layer1_time(lg, lines, [s])[1] for s in samples]
            avg = sum(per) / len(per)
            print("shape B, one dot term (20 samples): mean %.2f s, max %.2f s" % (avg, max(per)))
            for share in SHARES[1:]:
                n = round(TOTAL * share / 100)
                est = base_s * (TOTAL - n) / TOTAL + n * avg
                print("shape B, %2d%% dot terms (estimated from the samples): %.0f s" % (share, est))


def main(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make-terms")
    m.add_argument("out")
    m.add_argument("--seed", type=int, required=True)
    m.add_argument("--dots", type=int, default=0)
    m.add_argument("--shape", choices=("A", "B"), default="A")
    m.set_defaults(fn=cmd_make_terms)
    t = sub.add_parser("time")
    t.add_argument("terms")
    t.set_defaults(fn=cmd_time)
    tb = sub.add_parser("table")
    tb.set_defaults(fn=cmd_table)
    args = p.parse_args(argv)
    args.fn(args)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
