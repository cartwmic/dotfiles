"""Layer 1 (AGENT-219): each distinct line text is matched once, and the required-literal pre-check skips a term only where no match can exist.
Made-up terms and text only. Counts and flags are printed, never a term."""
import collections
import importlib.machinery
import importlib.util
import os
import random
import re
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.path.join(HERE, "..", "..", "dot_local", "bin", "executable_leak-guard")


def load_guard():
    loader = importlib.machinery.SourceFileLoader("leak_guard_layer1", GUARD)
    spec = importlib.util.spec_from_loader("leak_guard_layer1", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


lg = load_guard()
SHA = "0123456789abcdef0123456789abcdef01234567"


def old_layer1(lines, terms_path):
    """Layer 1 as it is on main, its errors included: every term on every line, no de-duplication, no pre-check."""
    terms = []
    for raw in lg.read_list(terms_path, "terms file"):
        if raw.strip() and not raw.lstrip().startswith("#"):
            try:
                terms.append((len(terms) + 1, re.compile(raw, re.I)))
            except re.error as e:
                raise lg.Block("layer 1", "term %d of the terms file %s is not a valid regex (%s)" % (len(terms) + 1, terms_path, e.msg), 1)
    if not terms:
        raise lg.Block("setup", "terms file %s has no terms" % terms_path, 1)
    return ["%s:%d: term %d%s" % (f, n, number, " [commit %s]" % c[:8] if c else "") for f, n, text, c in lines for number, rx in terms if rx.search(text)]


def run_layer1(fn, lines, terms):
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "terms")
        with open(path, "w") as f:
            f.write("\n".join(terms) + "\n")
        return fn(lines, path)


class CountingPattern:
    def __init__(self, rx, raw, counts):
        self.rx, self.raw, self.counts = rx, raw, counts

    def search(self, text):
        self.counts[(self.raw, text)] += 1
        return self.rx.search(text)


class DistinctLineOnce(unittest.TestCase):
    """Red control: on main's layer 1 this fails, because the same line is searched once per commit (3 times)."""

    def test_each_distinct_text_is_searched_once_per_term(self):
        counts = collections.Counter()
        real_compile = re.compile
        lines = [("a.txt", 1, "xx a.b yy", "c1" + "a" * 6), ("b.txt", 1, "xx a.b yy", "c2" + "b" * 6), ("c.txt", 1, "xx a.b yy", "c3" + "c" * 6)]

        def counting(raw, flags=0):
            return CountingPattern(real_compile(raw, flags), raw, counts)

        with mock.patch.object(lg.re, "compile", counting):
            hits = run_layer1(lg.layer1, lines, ["a.b"])
        print("\ndistinct-line: searches per (term, text) max %d, hits %d" % (max(counts.values()), len(hits)))
        self.assertEqual(max(counts.values()), 1, "a (term, line text) pair was searched more than once")
        self.assertEqual(counts[("a.b", "xx a.b yy")], 1)
        self.assertEqual(len(hits), 3, "one hit per (file, line, commit)")


class RequiredLiteral(unittest.TestCase):
    CASES = [
        ("zorblax", "zorblax"),
        ("zor.*blax", "blax"),
        ("zo?rblax", "rblax"),
        ("\\bzorblax\\b", "zorblax"),
        ("(?-i:Z)orblax", "orblax"),
        ("(?x)zor blax", "zorblax"),
        ("abc|abd", None),       # the parser factors the prefix to "ab": under 3 characters
        ("abcd|abce", "abc"),
        ("a|b", None),
        ("ab", None),
        ("a.b", None),
    ]

    def test_literal_derivation(self):
        for raw, want in self.CASES:
            with self.subTest(term_len=len(raw)):
                self.assertEqual(lg.required_literal(raw, lg.TERM_FLAGS), want)

    def test_literal_is_pinned_to_the_parser(self):
        # Every line that matches the term holds the literal, lowercased, so the pre-check cannot skip a hit.
        samples = {"zor.*blax": ["ZORqq BLAX"], "zo?rblax": ["ZRBLAX"], "\\bzorblax\\b": ["zorblax!"], "(?x)zor blax": ["ZORBLAX"],
                   "abcd|abce": ["ABCDx", "abcex"]}
        for raw, lines in samples.items():
            lit = lg.required_literal(raw, lg.TERM_FLAGS)
            rx = re.compile(raw, lg.TERM_FLAGS)
            for text in lines:
                self.assertIsNotNone(rx.search(text), raw)
                self.assertIn(lit, text.lower(), raw)

    def test_no_literal_without_case_folding(self):
        self.assertIsNone(lg.required_literal("zorblax", 0))

    def test_non_ascii_text_still_hits_through_case_folding(self):
        # Kelvin sign (U+212A) folds to k and long s (U+017F) folds to s under re.I: the full regex must still run on such lines.
        self.assertEqual(run_layer1(lg.layer1, [("k.txt", 1, "KKK", None)], ["kkk"]), ["k.txt:1: term 1"])
        self.assertEqual(run_layer1(lg.layer1, [("s.txt", 1, "ſſſ", None)], ["sss"]), ["s.txt:1: term 1"])


class FlagsDrift(unittest.TestCase):
    def test_compile_and_parse_get_the_same_flags_for_every_term(self):
        compiled, parsed = [], []
        real_compile, real_parse = re.compile, lg._rp.parse

        # Only calls made from the guard's own code are recorded: re.compile also calls the parser internally.
        def record_compile(raw, flags=0):
            if sys._getframe(1).f_globals is lg.__dict__:
                compiled.append(flags)
            return real_compile(raw, flags)

        def record_parse(raw, flags=0, *a, **k):
            if sys._getframe(1).f_globals is lg.__dict__:
                parsed.append(flags)
            return real_parse(raw, flags, *a, **k)

        lines = [("f", 1, "zorblax and quux", None)]
        with mock.patch.object(lg.re, "compile", record_compile), mock.patch.object(lg._rp, "parse", record_parse):
            run_layer1(lg.layer1, lines, ["zorblax", "quux.*zed", "a|b"])
        print("\nflags: %d compile calls, %d parse calls" % (len(compiled), len(parsed)))
        self.assertEqual(len(compiled), 3)
        self.assertEqual(compiled, parsed)
        self.assertTrue(all(f == lg.TERM_FLAGS for f in compiled))


def random_corpus(seed):
    """Lines from one made-up vocabulary, some repeated, with both commit forms and a few non-ASCII letters."""
    rng = random.Random(seed)
    vocab = ["zorblax", "quuxer", "blaxo", "qz", "zed", "kelvin", "KKanaka", "ſtream", "x y", "Zorblax-9"]
    texts = [" ".join(rng.choice(vocab) for _ in range(rng.randint(1, 4))) for _ in range(40)]
    lines = []
    for i in range(600):
        text = rng.choice(texts)
        commit = None if rng.random() < 0.3 else SHA
        lines.append(("f%d.txt" % (i % 7), rng.randint(1, 50), text, commit))
    terms = ["zorblax", "quux.*zed", "ZORB?LAX", "kel.*vin", "sſtream", "blax[oe]", "qz", "x y", "zed", "a|b", "\\bquuxer\\b"]
    return lines, terms


class Equality(unittest.TestCase):
    def test_fixed_cases_match_main(self):
        lines = [
            ("a.txt", 1, "zorblax quuxer zed", "c1" + "a" * 6),
            ("b.txt", 2, "zorblax quuxer zed", None),
            ("c.txt", 3, "zorblax quuxer zed", SHA),
            ("d.txt", 4, "ZORBLAX and kelvin K", None),
            ("e.txt", 5, "quux something zed", SHA),
        ]
        terms = ["zorblax", "quux.*zed", "# comment", "", "kelvin", "K", "Zorblax"]
        old = run_layer1(old_layer1, lines, terms)
        new = run_layer1(lg.layer1, lines, terms)
        print("\nfixed: lines %d, hits %d, differences %d" % (len(lines), len(old), sum(1 for a, b in zip(old, new) if a != b) + abs(len(old) - len(new))))
        self.assertEqual(old, new)
        self.assertEqual(new, [
            "a.txt:1: term 1 [commit c1aaaaaa]", "a.txt:1: term 2 [commit c1aaaaaa]", "a.txt:1: term 5 [commit c1aaaaaa]",
            "b.txt:2: term 1", "b.txt:2: term 2", "b.txt:2: term 5",
            "c.txt:3: term 1 [commit 01234567]", "c.txt:3: term 2 [commit 01234567]", "c.txt:3: term 5 [commit 01234567]",
            "d.txt:4: term 1", "d.txt:4: term 3", "d.txt:4: term 4", "d.txt:4: term 5", "e.txt:5: term 2 [commit 01234567]",
        ])
        self.assertGreater(len(new), 0)

    def test_seeded_random_corpus_matches_main(self):
        total_lines = total_hits = differences = 0
        for seed in (1, 2, 3):
            lines, terms = random_corpus(seed)
            old = run_layer1(old_layer1, lines, terms)
            new = run_layer1(lg.layer1, lines, terms)
            total_lines += len(lines)
            total_hits += len(old)
            differences += (len(old) != len(new)) + sum(1 for a, b in zip(old, new) if a != b)
        print("\nrandom: lines compared %d, hits %d, differences %d" % (total_lines, total_hits, differences))
        self.assertGreater(total_hits, 0)
        self.assertEqual(differences, 0)


if __name__ == "__main__":
    unittest.main()
