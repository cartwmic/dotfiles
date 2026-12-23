"""The work-Mac golden file must match the checkout files its capture copies.

`tests/golden-effects/work-mac.jsonl` is compared with a fresh capture only on main (a macOS job). A stale entry therefore showed up only
after a merge: #1607 and #1657 both edited `.chezmoiignore` without a golden refresh. This test runs on every pull request (tests/profiles
is in the guard job) and checks the golden against this checkout.

What the capture (tests/support/golden_effects.py) records for each checkout file it copies:
- `home/.local/share/chezmoi/<rel>`: the copy, with its mode (`0o644`, `0o755`, or `link`). Its content is normalised by
  `golden_effects._norm()`: paths, times and each hex token of 7 to 40 characters become `<SHAn>`, numbered per record in order of first
  appearance. A body of more than 256 bytes is kept as `<sha256 ...>`; a shorter one is kept as plain text.
- `other/<rel>`: the same copy, cloned by the `push_upstream()` tests.
- `home/.local/user_scripts/instances_reconcile.sh`: the applied copy of `dot_local/user_scripts/executable_instances_reconcile.sh`.

The numbering in a record starts after the ids in its earlier fields (argv, env, stdin, stdout, stderr, git). This test replays that count
(`pre`) before it normalises a file. If a non-checkout file in a record holds a `<SHAn>` (n not 256), the replay offset is unknown, and the
test fails on that file rather than on the digests. Files the tests write themselves (SYNTHETIC) are not checked.

The test checks each copy's content and exec bit, deleted copies, added files under COPYTREES, the `other/` clones and the applied
reconcile script. `check_golden()` in tests/support/golden_sources.py does the work; the self-test runs it on a small fixture with one edit per case.

Run directly: python3 tests/profiles/test_golden_source_digests.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests/golden-effects/work-mac.jsonl"

if str(ROOT / "tests/support") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests/support"))
import golden_effects  # noqa: E402  (imported for its normalisation only; install() is not called)
from golden_sources import APPLIED_COPIES, COPY, OTHER, check_golden, check_records, join  # noqa: E402


def _lines(tag):
    return "".join("# %s line %d\n" % (tag, i) for i in range(30)).encode()


# checkout path: (bytes, mode). The body of each is over 256 bytes except shquote, which tests the plain-text path.
FIXTURE = {
    ".chezmoiignore": (_lines("ignore"), 0o644),
    ".chezmoitemplates/fleet_seat": (_lines("fleet") + b"# commit abc1234f\n", 0o644),
    ".chezmoitemplates/shquote": (b"shquote helper\n", 0o644),
    ".texts/op-shim-connect": (_lines("connect"), 0o644),
    ".texts/op-shim-service-account": (_lines("service"), 0o755),
    "dot_local/user_scripts/executable_instances_reconcile.sh": (_lines("reconcile"), 0o755),
}
APPLIED_PATH, APPLIED_SOURCE = next(iter(APPLIED_COPIES.items()))


def _write(path, body, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.chmod(path, mode)  # chmod, not the umask, so the mode is exact


def _build(tmp):
    """Write a checkout under tmp/checkout and the capture of it under tmp/scratch. Return (checkout, records): records[0] has
    0 ids before its files, records[1] has 2 (from its stdout), so the golden holds two digests for the hex-bearing file."""
    checkout, scratch = tmp / "checkout", tmp / "scratch"
    for rel, (body, mode) in FIXTURE.items():
        _write(checkout / rel, body, mode)
        _write(scratch / COPY / rel, body, mode)
        _write(scratch / OTHER / rel, body, mode)
    body, mode = FIXTURE[APPLIED_SOURCE]
    _write(scratch / APPLIED_PATH, body, mode)
    records = []
    for n, stdout in ((0, None), (1, "fedcba98 76543210")):
        ids = {}
        rec = {"test": "fixture", "n": n}
        if stdout:
            rec["stdout"] = golden_effects._norm(stdout, set(), ids)
        rec["files"] = golden_effects._files(str(scratch), {str(scratch)}, ids)
        records.append(rec)
    return checkout, records


def _write_golden(tmp, records):
    path = tmp / "golden.jsonl"
    path.write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
    return path


def _entry(records, path):
    return next(entry for entry in records[0]["files"] if entry[0] == path)


class GoldenSourceDigests(unittest.TestCase):
    def test_golden_file_order_matches_the_capture(self):
        # Digests are computed in walk order, but golden_effects._files sorts
        # the complete list before writing the capture.
        for line in GOLDEN.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            paths = [entry[0] for entry in record["files"]]
            self.assertEqual(paths, sorted(paths), (record["test"], record["n"]))

    def test_every_checkout_file_in_work_mac_golden_matches_checkout(self):
        checked, failures = check_golden(ROOT, GOLDEN)
        if any("replay offset unknown" in failure for failure in failures):
            fix = ("a non-checkout file in the golden holds a commit id, so the replay is off: update check_golden in this test "
                   "(see its docstring); do not refresh the golden for this")
        else:
            fix = ("run `python3 scripts/golden-effects.py refresh` in this pull request (in a merge too: it settles a conflict in that "
                   "file). It sets checksums only. For anything it stops at: scripts/golden-effects.py merge on macOS, or update the affected "
                   "home/.local/share/chezmoi/, other/ and home/.local/user_scripts/instances_reconcile.sh entries, as #1414, #1622 and "
                   "#1659 did")
        self.assertEqual(failures, [], "the work-Mac golden does not match the checkout: " + fix + "\n" + "\n".join(failures))
        self.assertIn(".chezmoiignore", checked, "the golden no longer records .chezmoiignore as a checked copy: this test checks nothing")
        self.assertGreaterEqual(len(checked), 20, "the golden's shape changed: too few checkout files are checked")

    def assert_names(self, failures, prefixes):
        """Every failure starts with one of the prefixes, and each prefix starts at least one failure."""
        for failure in failures:
            self.assertTrue(any(failure.startswith(prefix) for prefix in prefixes), "unexpected failure: " + failure)
        for prefix in prefixes:
            self.assertTrue(any(failure.startswith(prefix) for failure in failures), "no failure names %r: %r" % (prefix, failures))

    def test_check_golden_catches_all_mismatch_modes(self):
        def append(rel, text):
            def edit(checkout, records):
                path = checkout / rel
                path.write_bytes(path.read_bytes() + text)
            return edit

        def delete(rel):
            def edit(checkout, records):
                (checkout / rel).unlink()
            return edit

        def set_entry(path, content):
            def edit(checkout, records):
                _entry(records, path)[2] = content
            return edit

        def drop_entry(path):
            def edit(checkout, records):
                records[0]["files"].remove(_entry(records, path))
            return edit

        def add_golden_row(path, mode, content):
            def edit(checkout, records):
                records[0]["files"].append([path, mode, content])
            return edit

        def add_checkout(rel, body):
            def edit(checkout, records):
                _write(checkout / rel, body, 0o644)
            return edit

        cases = [
            ("single digest edit", append(".chezmoiignore", b"# extra\n"),
             [".chezmoiignore: golden ", "other/.chezmoiignore: golden "]),
            ("multi digest edit", append(".chezmoitemplates/fleet_seat", b"# more\n"),
             [".chezmoitemplates/fleet_seat: golden ", "other/.chezmoitemplates/fleet_seat: golden "]),
            ("plain text edit", append(".chezmoitemplates/shquote", b" "),
             [".chezmoitemplates/shquote: golden text(", "other/.chezmoitemplates/shquote: golden text("]),
            ("deleted copy", delete(".texts/op-shim-connect"),
             [".texts/op-shim-connect: golden names it, file missing", "other/.texts/op-shim-connect: golden names it, file missing"]),
            ("added file under a copied tree", add_checkout(".chezmoitemplates/new_template", b"new\n"),
             [".chezmoitemplates/new_template: in checkout, missing from golden"]),
            ("non-checkout entry with a commit id", add_golden_row("home/.local/state/fixture.txt", "0o644", "seen <SHA1>"),
             ["record 0 (fixture#0): non-checkout file home/.local/state/fixture.txt contains <SHA1>; replay offset unknown"]),
            ("stale other/ clone", set_entry("other/.chezmoitemplates/shquote", "old\n"),
             ["other/.chezmoitemplates/shquote: golden text("]),
            ("missing other/ clone", drop_entry("other/.chezmoitemplates/shquote"),
             ["other/.chezmoitemplates/shquote: in checkout, missing from golden"]),
            ("stale applied reconcile copy", set_entry(APPLIED_PATH, "<sha256 " + "0" * 64 + ">"),
             [APPLIED_PATH + ": golden 00000000, file "]),
        ]
        for name, edit, prefixes in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                checkout, records = _build(tmp)
                self.assertEqual(check_golden(checkout, _write_golden(tmp, records))[1], [], "the fixture does not pass before the edit")
                edit(checkout, records)
                self.assert_names(check_golden(checkout, _write_golden(tmp, records))[1], prefixes)
                # a refresh settles the edits that changed only a checksum, and still names every other one
                only_checksums = name in ("single digest edit", "multi digest edit", "stale applied reconcile copy")
                self.assert_names(check_records(checkout, records, refresh=True)[1], [] if only_checksums else prefixes)
                self.assert_names(check_golden(checkout, _write_golden(tmp, records))[1], [] if only_checksums else prefixes)

        with self.subTest("exec bit"), tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            checkout, records = _build(tmp)
            golden = _write_golden(tmp, records)
            target = checkout / ".texts/op-shim-connect"
            os.chmod(target, 0o664)  # group-writable, as under umask 002: no exec bit, so no failure
            self.assertEqual(check_golden(checkout, golden)[1], [], "a group-writable copy must not fail")
            os.chmod(target, 0o755)
            self.assert_names(check_golden(checkout, golden)[1], [
                ".texts/op-shim-connect: golden mode 0o644 (exec=False), file exec=True",
                "other/.texts/op-shim-connect: golden mode 0o644 (exec=False), file exec=True",
            ])


IGNORE, RESULT, STUB = COPY + ".chezmoiignore", "home/.local/state/result.json", "bin/chezmoi"


def _digest(letter):
    return "<sha256 %s>" % (letter * 64)


def _record(n=0, stdout="ok", files=(), without=()):
    """A record with one copied checkout file, one result and one stub that is kept as a checksum too."""
    content = {IGNORE: _digest("a"), RESULT: "{}", STUB: _digest("b"), **dict(files)}
    return {"test": "t", "n": n, "stdin": None, "stdout": stdout, "files": sorted([p, "0o644", c] for p, c in content.items() if p not in without)}


class JoinTwoVersions(unittest.TestCase):
    def join(self, ours, theirs, base=None):
        return join([_record()] if base is None else base, ours, theirs)

    def test_a_checksum_that_both_sides_changed_and_a_file_that_each_side_added_are_no_clash(self):
        joined, clashes, taken = self.join([_record(files={IGNORE: _digest("c"), COPY + ".texts/ours": "o"})],
                                           [_record(files={IGNORE: _digest("d"), COPY + ".texts/theirs": "t"})])
        self.assertEqual(clashes, [])
        self.assertEqual(taken, [COPY + ".texts/ours: new", COPY + ".texts/theirs: new"])
        self.assertEqual([entry[0] for entry in joined[0]["files"]], sorted([IGNORE, RESULT, STUB, COPY + ".texts/ours", COPY + ".texts/theirs"]))
        self.assertIsNone(joined[0]["stdin"])

    def test_a_change_on_one_side_is_kept_and_named_whichever_side_it_is(self):
        for name, changed, what in (
                ("a result", _record(files={RESULT: "new"}), RESULT + " of record t #0: changed"),
                ("the output", _record(stdout="new"), "stdout of record t #0: changed"),
                ("a file taken out", _record(without=(RESULT,)), RESULT + " of record t #0: taken out")):
            other = _record(files={IGNORE: _digest("c")})
            for ours, theirs in ((changed, other), (other, changed)):
                with self.subTest(name, changed_here=ours is changed):
                    joined, clashes, taken = self.join([ours], [theirs])
                    self.assertEqual((clashes, taken), ([], [what]))
                    pieces = lambda rec: (rec["stdout"], [entry for entry in rec["files"] if entry[0] != IGNORE])
                    self.assertEqual(pieces(joined[0]), pieces(changed))

    def test_a_result_that_both_sides_changed_is_a_clash_also_when_it_is_kept_as_a_checksum(self):
        for name, ours, theirs, what in (
                ("a result", {RESULT: "x"}, {RESULT: "y"}, RESULT + " of record t #0"),
                ("a checksum that is no copied checkout file", {STUB: _digest("c")}, {STUB: _digest("d")}, STUB + " of record t #0"),
                ("a short source", {COPY + "short": "x"}, {COPY + "short": "y"}, COPY + "short")):
            with self.subTest(name):
                self.assertEqual(self.join([_record(files=ours)], [_record(files=theirs)])[1], [what])
        self.assertEqual(self.join([_record(stdout="x")], [_record(stdout="y")])[1], ["stdout of record t #0"])

    def test_a_record_that_one_side_added_or_took_out(self):
        two = [_record(), _record(1)]
        other = [_record(files={IGNORE: _digest("c")})]
        joined, clashes, taken = self.join(two, other)
        self.assertEqual((len(joined), clashes, taken), (2, [], ["record t #1: new"]))
        joined, clashes, taken = self.join(other, [_record(files={IGNORE: _digest("d")}), _record(1, files={IGNORE: _digest("d")})], base=two)
        self.assertEqual((len(joined), clashes, taken), (1, [], ["record t #1: taken out"]))
        self.assertEqual(self.join(other, [_record(), _record(1, stdout="new")], base=two)[1],
                         ["record t #1: taken out on one side, changed on the other"])


class RefreshCommand(unittest.TestCase):
    """`scripts/golden-effects.py refresh` in a small repository, as a person runs it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout, self.records = _build(Path(tmp.name))
        self.golden = self.checkout / "tests/golden-effects/work-mac.jsonl"
        self.env = {**os.environ, "HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        for who in ("AUTHOR", "COMMITTER"):
            self.env.update({"GIT_%s_NAME" % who: "Test", "GIT_%s_EMAIL" % who: "test@example.com"})
        self.save()
        self.git("init", "-q", "-b", "main")
        self.commit()

    def git(self, *args, ok=True):
        done = subprocess.run(["git", *args], cwd=self.checkout, env=self.env, capture_output=True, text=True)
        if ok:
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def save(self):
        self.golden.parent.mkdir(parents=True, exist_ok=True)
        self.golden.write_text("".join(json.dumps(rec, sort_keys=True) + "\n" for rec in self.records), encoding="utf-8")

    def refresh(self):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/golden-effects.py"), "refresh"], cwd=self.checkout, env=self.env,
                              capture_output=True, text=True)

    def append(self, rel):
        with open(self.checkout / rel, "a") as f:
            f.write("# more\n")

    def merge_two_branches(self, side_result=None, main_result=None):
        """Each branch changes another source and refreshes the file, so git cannot join the file itself."""
        for branch, rel, result in (("side", ".chezmoiignore", side_result), ("main", ".texts/op-shim-connect", main_result)):
            self.git("checkout", "-q", *(["-b"] if branch == "side" else []), branch)
            self.append(rel)
            if result:
                self.records[0]["rc"] = result
                self.save()
            self.assertEqual(self.refresh().returncode, 0)
            self.commit()
        self.assertEqual(self.git("merge", "side", ok=False).returncode, 1)
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").stdout.split(), ["tests/golden-effects/work-mac.jsonl"])

    def test_it_settles_a_merge_conflict_and_stages_the_file(self):
        self.merge_two_branches(side_result=7)
        done = self.refresh()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("rc of record fixture #0: new", done.stdout)
        self.assertEqual(check_golden(self.checkout, self.golden)[1], [])
        self.assertEqual(json.loads(self.golden.read_text().splitlines()[0])["rc"], 7)
        self.git("commit", "-q", "--no-edit")
        self.assertEqual(self.git("status", "--porcelain").stdout, "")

    def test_it_leaves_a_result_that_both_sides_changed_to_a_person(self):
        self.merge_two_branches(side_result=7, main_result=8)
        before = self.golden.read_bytes()
        done = self.refresh()
        self.assertEqual(done.returncode, 1)
        self.assertIn("a person has to choose:\n  rc of record fixture #0", done.stderr)
        self.assertEqual(self.golden.read_bytes(), before)
        self.assertNotEqual(self.git("diff", "--name-only", "--diff-filter=U").stdout, "")

    def test_it_waits_for_the_other_conflicts(self):
        # A source with conflict marks in it would give a wrong checksum.
        for branch, line in (("side", "# side\n"), ("main", "# main\n")):
            self.git("checkout", "-q", *(["-b"] if branch == "side" else []), branch)
            (self.checkout / ".chezmoiignore").write_text(line * 40)
            self.assertEqual(self.refresh().returncode, 0)
            self.commit()
        self.git("merge", "side", ok=False)
        done = self.refresh()
        self.assertEqual(done.returncode, 1)
        self.assertIn("`git add` them first:\n  .chezmoiignore", done.stderr)

    def test_it_names_what_is_more_than_a_checksum_and_writes_nothing(self):
        self.append(".chezmoiignore")
        self.append(".chezmoitemplates/shquote")
        before = self.golden.read_bytes()
        done = self.refresh()
        self.assertEqual(done.returncode, 1)
        self.assertIn("  .chezmoitemplates/shquote: golden text(", done.stderr)
        self.assertNotIn("chezmoiignore", done.stderr)
        self.assertEqual(self.golden.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
