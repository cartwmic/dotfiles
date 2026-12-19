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
reconcile script. `check_golden()` does the work; the self-test runs it on a small fixture with one edit per case.

Run directly: python3 tests/profiles/test_golden_source_digests.py
"""
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests/golden-effects/work-mac.jsonl"
COPY = "home/.local/share/chezmoi/"
OTHER = "other/"
# directories that test_work_mac_instances.py copies whole with shutil.copytree: a file added to one needs a golden refresh too
COPYTREES = ("dot_local/share/instances/launchd", ".chezmoitemplates", ".texts")
# files the tests write into the capture themselves: not checkout files
SYNTHETIC = frozenset({".install-password-manager.sh", "dot_decoy", "local.txt", "other-hook.sh", "run_after_99_decoy.sh", "scratch.txt", "upstream.txt"})
APPLIED_COPIES = {"home/.local/user_scripts/instances_reconcile.sh": "dot_local/user_scripts/executable_instances_reconcile.sh"}
SHA_PLACEHOLDER = re.compile(r"<SHA(\d+)>")

if str(ROOT / "tests/support") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests/support"))
import golden_effects  # noqa: E402  (imported for its normalisation only; install() is not called)


def _real_copy(path):
    """True if a golden path is a checkout file under COPY or OTHER that the test checks (not a synthetic file)."""
    for prefix in (COPY, OTHER):
        if path.startswith(prefix):
            return path[len(prefix):] not in SYNTHETIC
    return False


def _walk_order(rels):
    """The order golden_effects._files visits files: a directory's files in name order, then its subdirectories in name order."""
    def key(rel):
        *dirs, name = rel.split("/")
        return [(1, d) for d in dirs] + [(0, name)]
    return sorted(rels, key=key)


def _label(value):
    """A short name for a golden body: the digest of a `<sha256 ...>` entry, or the length and digest of a plain-text one."""
    value = str(value)
    if value.startswith("<sha256 "):
        return value[8:16]
    return "text(%dB, %s)" % (len(value), hashlib.sha256(value.encode()).hexdigest()[:8])


def _expected(root, order, pre):
    """{rel: (kind, exec, body) as the capture would record it, or None if the file is missing}, numbering ids from `pre`."""
    ids = {"__pre_%d__" % i: i + 1 for i in range(pre)}
    exp = {}
    for rel in order:
        path = root / rel
        if not os.path.lexists(path):
            exp[rel] = None
            continue
        golden_effects._norm(COPY + rel, set(), ids)  # the capture normalises the path first, so it uses these ids too
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            exp[rel] = ("link", None, golden_effects._norm(os.readlink(path), set(), ids))
            continue
        body = golden_effects._norm(golden_effects._text(path.read_bytes()), set(), ids)
        if len(body) > 256:
            body = "<sha256 %s>" % hashlib.sha256(body.encode()).hexdigest()
        exp[rel] = ("file", bool(st.st_mode & 0o111), body)
    return exp


def _compare(display, mode, want, got, failures):
    """Add to failures what differs between a golden entry (mode, want) and the expected checkout entry `got`."""
    if got is None:
        failures.add("%s: golden names it, file missing" % display)
        return
    want_kind = "link" if mode == "link" else "file"
    if want_kind != got[0]:
        failures.add("%s: golden %s, file %s" % (display, want_kind, got[0]))
        return
    if want_kind == "link":
        if want != got[2]:
            failures.add("%s: golden link to %s, file link to %s" % (display, want, got[2]))
        return
    problems = []
    want_exec = bool(int(mode, 8) & 0o111)  # the exec bit only: a umask group/other bit is not a change
    if want_exec != got[1]:
        problems.append("golden mode %s (exec=%s), file exec=%s" % (mode, want_exec, got[1]))
    if want != got[2]:
        problems.append("golden %s, file %s" % (_label(want), _label(got[2])))
    if problems:
        failures.add("%s: %s" % (display, "; ".join(problems)))


def check_golden(root, golden):
    """Return (checked, failures): the checkout files whose golden entry was compared, and the sorted reasons the golden is stale."""
    failures, checked, record_path_sets = set(), set(), []
    memo = {}
    for rec_idx, line in enumerate(golden.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        rec = json.loads(line)
        files = rec.get("files") or []
        if not files:
            continue
        broken = None
        for path, _mode, content in files:
            if not _real_copy(path):
                numbers = [n for n in SHA_PLACEHOLDER.findall("%s\n%s" % (path, content)) if n != "256"]
                if numbers:
                    broken = (path, numbers[0])
                    break
        if broken:
            failures.add("record %d (%s#%s): non-checkout file %s contains <SHA%s>; replay offset unknown"
                         % (rec_idx, rec.get("test"), rec.get("n"), broken[0], broken[1]))
            continue
        pre = 0  # ids the capture numbered before it reached the files
        for field, value in rec.items():
            if field != "files":
                for number in SHA_PLACEHOLDER.findall(json.dumps(value)):
                    if number != "256":
                        pre = max(pre, int(number))
        chez, other, applied = {}, {}, {}
        for path, mode, content in files:
            if mode == "dir":
                continue
            if _real_copy(path) and path.startswith(COPY):
                chez[path[len(COPY):]] = (mode, content)
            elif _real_copy(path):
                other[path[len(OTHER):]] = (mode, content)
            elif path in APPLIED_COPIES:
                applied[path] = (mode, content)
        has_other = any(path.startswith(OTHER) for path, _mode, _content in files)
        record_path_sets.append(set(chez))
        order = _walk_order(chez)
        key = (pre, tuple(order))
        if key not in memo:
            memo[key] = _expected(root, order, pre)
        exp = memo[key]
        for rel in order:
            mode, want = chez[rel]
            if exp[rel] is not None:
                checked.add(rel)
            _compare(rel, mode, want, exp[rel], failures)
        if has_other:
            for rel in order:
                if rel not in other:
                    failures.add("%s%s: in checkout, missing from golden" % (OTHER, rel))
            for rel, (mode, want) in other.items():
                if rel not in exp:
                    failures.add("%s%s: in %s, missing from %s" % (OTHER, rel, OTHER, COPY))
                else:
                    _compare(OTHER + rel, mode, want, exp[rel], failures)
        for applied_path, source in APPLIED_COPIES.items():
            if applied_path in applied:
                mode, want = applied[applied_path]
                if source not in exp:
                    failures.add("%s: source %s missing from %s" % (applied_path, source, COPY))
                else:
                    _compare(applied_path, mode, want, exp[source], failures)
    if record_path_sets:  # a file under a copied tree that no record holds is an addition the golden does not know about
        in_every_record = set.intersection(*record_path_sets)
        for tree in COPYTREES:
            for path in sorted((root / tree).rglob("*")):
                if path.is_dir() and not path.is_symlink():
                    continue
                rel = path.relative_to(root).as_posix()
                if rel not in in_every_record:
                    failures.add("%s: in checkout, missing from golden" % rel)
    return checked, sorted(failures)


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
            fix = ("refresh tests/golden-effects/work-mac.jsonl in this pull request: scripts/golden-effects.py merge on macOS, or update "
                   "the affected home/.local/share/chezmoi/, other/ and home/.local/user_scripts/instances_reconcile.sh entries, as #1414, "
                   "#1622 and #1659 did")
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


if __name__ == "__main__":
    unittest.main()
