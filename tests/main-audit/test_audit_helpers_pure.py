"""Zero-mock table tests for the pure helpers of `scripts/main-audit.py` (no I/O, no stand-ins).

Two-Lane rule (decision #6271): this is the pure lane. The helpers here take plain values and return plain values.
Functions that read snapshot files, run git or call the network are not tested in this file.
"""

import datetime
import importlib.util
import os
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(os.path.dirname(HERE))
_spec = importlib.util.spec_from_file_location("main_audit", os.path.join(REPO_DIR, "scripts", "main-audit.py"))
ma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ma)

UTC = datetime.timezone.utc
SHA_A = "a" * 40
SHA_B = "b" * 40
DIGEST = "0" * 64
READ_AT = "2026-12-16T03:36:25Z"
NEXT = '<https://api.github.com/x?page=2>; rel="next"'
PREV = '<https://api.github.com/x?page=1>; rel="prev"'
GOOD_MANIFEST = {
    "schema": 1,
    "repo": "cartwmic/dotfiles",
    "base": SHA_A,
    "tip": SHA_B,
    "tip_seen_before": SHA_A,
    "tip_seen_after": SHA_B,
    "files": {"scripts/main-audit.py": DIGEST},
    "failed_reads": [],
}


def changed(obj, **changes):
    out = dict(obj)
    out.update(changes)
    return out


def key_step(result, status="completed", name="resolve-plane-key"):
    return {"name": name, "status": status, "result": result}


def recorder():
    calls = []

    def E(*args, **kwargs):
        calls.append((args, kwargs))

    return E, calls


class StampTest(unittest.TestCase):
    CASES = [
        ("microseconds kept", datetime.datetime(2026, 12, 16, 3, 36, 25, 123456, tzinfo=UTC), "2026-12-16T03:36:25.123456Z"),
        ("zero microseconds keep .000000", datetime.datetime(2026, 1, 2, 0, 0, 0, 0, tzinfo=UTC), "2026-01-02T00:00:00.000000Z"),
        ("last instant of a year", datetime.datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=UTC), "2026-12-31T23:59:59.999999Z"),
    ]

    def test_fixed_time_formats_exactly(self):
        for label, dt, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.stamp(dt), expected)

    def test_no_argument_reads_clock_and_keeps_format(self):
        self.assertRegex(ma.stamp(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")


class ParseTsTest(unittest.TestCase):
    CASES = [
        ("Z suffix is UTC", "2026-12-16T03:36:25Z", datetime.datetime(2026, 12, 16, 3, 36, 25, tzinfo=UTC)),
        ("Z suffix with microseconds", "2026-12-16T03:36:25.500000Z", datetime.datetime(2026, 12, 16, 3, 36, 25, 500000, tzinfo=UTC)),
        ("+00:00 suffix is UTC", "2026-12-16T03:36:25+00:00", datetime.datetime(2026, 12, 16, 3, 36, 25, tzinfo=UTC)),
    ]

    def test_aware_text_is_that_instant_in_utc(self):
        for label, text, expected in self.CASES:
            with self.subTest(label):
                t = ma.parse_ts(text)
                self.assertEqual(t, expected)
                self.assertEqual(t.utcoffset(), datetime.timedelta(0))

    def test_naive_text_stays_naive(self):
        self.assertIsNone(ma.parse_ts("2026-12-16T03:36:25").tzinfo)

    def test_garbage_raises_value_error(self):
        for label, text in [("empty", ""), ("word", "junk"), ("month 13", "2026-13-01T00:00:00Z")]:
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    ma.parse_ts(text)

    def test_round_trip_with_stamp(self):
        dt = datetime.datetime(2026, 12, 16, 3, 36, 25, 123456, tzinfo=UTC)
        self.assertEqual(ma.parse_ts(ma.stamp(dt)), dt)


class SafeTsTest(unittest.TestCase):
    CASES = [
        ("Z is aware UTC", "2026-12-16T03:36:25Z", datetime.datetime(2026, 12, 16, 3, 36, 25, tzinfo=UTC)),
        ("+02:00 kept aware", "2026-12-16T03:36:25+02:00",
         datetime.datetime(2026, 12, 16, 3, 36, 25, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))),
        ("last microsecond of a day", "2026-12-16T23:59:59.999999Z",
         datetime.datetime(2026, 12, 16, 23, 59, 59, 999999, tzinfo=UTC)),
        ("naive is None", "2026-12-16T03:36:25", None),
        ("empty is None", "", None),
        ("junk is None", "junk", None),
        ("None is None", None, None),
    ]

    def test_aware_time_or_none(self):
        for label, text, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.safe_ts(text), expected)


class PagesCompleteTest(unittest.TestCase):
    CASES = [
        ("valid, last link not next", {"api_version": ma.API, "pages": [{"items": [{"id": 1}], "link": PREV}]}, True),
        ("valid, no link", {"api_version": ma.API, "pages": [{"items": [{"id": 1}]}]}, True),
        ("earlier page has next, last does not", {"api_version": ma.API, "pages": [{"items": [], "link": NEXT}, {"items": [{"id": 2}]}]}, True),
        ("last link has next", {"api_version": ma.API, "pages": [{"items": [{"id": 1}], "link": NEXT}]}, False),
        ("not an object", [], False),
        ("api_version wrong", {"api_version": "1999-01-01", "pages": [{"items": []}]}, False),
        ("api_version missing", {"pages": [{"items": []}]}, False),
        ("pages missing", {"api_version": ma.API}, False),
        ("pages empty", {"api_version": ma.API, "pages": []}, False),
        ("pages not a list", {"api_version": ma.API, "pages": {"items": []}}, False),
        ("page not an object", {"api_version": ma.API, "pages": ["x"]}, False),
        ("items missing", {"api_version": ma.API, "pages": [{"link": PREV}]}, False),
        ("items not a list", {"api_version": ma.API, "pages": [{"items": {}}]}, False),
        ("item not an object", {"api_version": ma.API, "pages": [{"items": [1]}]}, False),
    ]

    def test_complete_only_when_last_page_has_no_next(self):
        for label, obj, expected in self.CASES:
            with self.subTest(label):
                self.assertIs(ma.pages_complete(obj), expected)


class PageItemsTest(unittest.TestCase):
    CASES = [
        ("None", None, []),
        ("list is not an object", [], []),
        ("pages not a list", {"pages": "x"}, []),
        ("no pages", {}, []),
        ("empty pages", {"pages": []}, []),
        ("object items kept in order, other values dropped",
         {"pages": [{"items": [{"a": 1}, "x", {"b": 2}]}, "bad page", {"items": "nope"}, {"items": [{"c": 3}]}]},
         [{"a": 1}, {"b": 2}, {"c": 3}]),
    ]

    def test_only_object_items_from_good_pages(self):
        for label, obj, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.page_items(obj), expected)


class NormKeyTest(unittest.TestCase):
    CASES = [
        ("None", None, ""),
        ("empty", "", ""),
        ("spaces only", "   ", ""),
        ("trimmed and upper-cased", " ab-1 ", "AB-1"),
        ("int becomes text", 12, "12"),
    ]

    def test_normalises_key(self):
        for label, key, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.norm_key(key), expected)


class GatePlaneKeysTest(unittest.TestCase):
    OK = {"ok": True, "key": "PROJ-1"}
    CASES = [
        ("completed, ok, key", {"steps": [key_step(OK)]}, {"PROJ-1"}),
        ("status not completed", {"steps": [key_step(OK, status="running")]}, set()),
        ("ok not exactly True", {"steps": [key_step({"ok": 1, "key": "PROJ-1"})]}, set()),
        ("empty key", {"steps": [key_step({"ok": True, "key": ""})]}, set()),
        ("result not an object", {"steps": [key_step("PROJ-1")]}, set()),
        ("other step ignored", {"steps": [key_step(OK, name="other-step")]}, set()),
        ("key normalised", {"steps": [key_step({"ok": True, "key": " proj-2 "})]}, {"PROJ-2"}),
        ("two steps, two keys",
         {"steps": [key_step({"ok": True, "key": "PROJ-3"}), key_step({"ok": True, "key": "PROJ-4"})]}, {"PROJ-3", "PROJ-4"}),
        ("payload planeItem added", {"steps": [], "run": {"payload": {"planeItem": "proj-5"}}}, {"PROJ-5"}),
        ("payload absent", {"steps": [], "run": {}}, set()),
        ("run absent", {"steps": []}, set()),
        ("payload not an object", {"steps": [], "run": {"payload": "PROJ-6"}}, set()),
        ("blank payload planeItem discarded", {"steps": [], "run": {"payload": {"planeItem": "   "}}}, set()),
        ("same key from both sources is one key",
         {"steps": [key_step({"ok": True, "key": "proj-8"})], "run": {"payload": {"planeItem": "PROJ-8"}}}, {"PROJ-8"}),
    ]

    def test_keys_from_completed_steps_and_payload(self):
        for label, show, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.gate_plane_keys(show), expected)


class LenientRowsTest(unittest.TestCase):
    CASES = [
        ("empty bytes", b"", []),
        ("only object lines kept",
         b'{"a": 1}\n[1, 2]\n3\nnull\nnot json\n{"trunc\n{"b": 2}\n',
         [{"a": 1}, {"b": 2}]),
    ]

    def test_object_lines_only(self):
        for label, data, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.lenient_rows(data), expected)


class IsDigestTest(unittest.TestCase):
    CASES = [
        ("hex digest", DIGEST, True),
        ("non-empty text", "abc", True),
        ("empty string", "", False),
        ("None", None, False),
        ("number", 1, False),
    ]

    def test_non_empty_text_only(self):
        for label, value, expected in self.CASES:
            with self.subTest(label):
                self.assertIs(ma.is_digest(value), expected)


class PlanePagesOkTest(unittest.TestCase):
    CASES = [
        ("no pages", [], False),
        ("pages not a list", {"results": []}, False),
        ("None", None, False),
        ("page not an object", ["x"], False),
        ("results missing", [{}], False),
        ("results not a list", [{"results": {}}], False),
        ("result not an object", [{"results": [1]}], False),
        ("one good page", [{"results": [{"id": 1}]}], True),
        ("good pages, one empty", [{"results": [{"id": 1}]}, {"results": []}], True),
    ]

    def test_every_page_has_result_objects(self):
        for label, pages, expected in self.CASES:
            with self.subTest(label):
                self.assertIs(ma.plane_pages_ok(pages), expected)


class KeyOfRowTest(unittest.TestCase):
    CASES = [
        ("key before colon", {"detail": "PROJ-1: moved"}, "PROJ-1"),
        ("no colon", {"detail": "PROJ-1"}, "PROJ-1"),
        ("detail missing", {}, ""),
        ("detail None", {"detail": None}, ""),
        ("space before colon stripped", {"detail": "PROJ-1 : moved"}, "PROJ-1"),
        ("leading space stripped", {"detail": "  PROJ-1: x"}, "PROJ-1"),
    ]

    def test_key_is_text_before_colon_space(self):
        for label, row, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.key_of_row(row), expected)


class DeployStateTest(unittest.TestCase):
    CASES = [
        ("no readback", None, SHA_A, "absent"),
        ("not an object", "success", SHA_A, "invalid"),
        ("read_at missing", {"merge_sha": SHA_A, "result": "success"}, SHA_A, "invalid"),
        ("read_at naive", {"merge_sha": SHA_A, "read_at": "2026-12-16T03:36:25", "result": "success"}, SHA_A, "invalid"),
        ("readback for another merge", {"merge_sha": SHA_B, "read_at": READ_AT, "result": "success"}, SHA_A, "invalid"),
        ("result pending", {"merge_sha": SHA_A, "read_at": READ_AT, "result": "pending"}, SHA_A, "invalid"),
        ("success", {"merge_sha": SHA_A, "read_at": READ_AT, "result": "success"}, SHA_A, "success"),
        ("failure", {"merge_sha": SHA_A, "read_at": READ_AT, "result": "failure"}, SHA_A, "failure"),
    ]

    def test_absent_invalid_success_failure(self):
        for label, dep, m, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(ma.deploy_state(dep, m), expected)


class ManifestOkTest(unittest.TestCase):
    CASES = [
        ("None", None, False),
        ("empty object", {}, False),
        ("schema 2", changed(GOOD_MANIFEST, schema=2), False),
        ("files not an object", changed(GOOD_MANIFEST, files=[]), False),
        ("empty path", changed(GOOD_MANIFEST, files={"": DIGEST}), False),
        ("absolute path", changed(GOOD_MANIFEST, files={"/etc/passwd": DIGEST}), False),
        ("parent segment", changed(GOOD_MANIFEST, files={"a/../b.py": DIGEST}), False),
        ("NUL in path", changed(GOOD_MANIFEST, files={"a\x00b.py": DIGEST}), False),
        ("digest not hex", changed(GOOD_MANIFEST, files={"a.py": "xyz"}), False),
        ("digest uppercase", changed(GOOD_MANIFEST, files={"a.py": "A" * 64}), False),
        ("digest not text", changed(GOOD_MANIFEST, files={"a.py": 1}), False),
        ("repo without owner", changed(GOOD_MANIFEST, repo="dotfiles"), False),
        ("repo not text", changed(GOOD_MANIFEST, repo=None), False),
        ("base not a SHA", changed(GOOD_MANIFEST, base="abc"), False),
        ("tip missing", changed(GOOD_MANIFEST, tip=None), False),
        ("tip_seen_before missing is allowed", changed(GOOD_MANIFEST, tip_seen_before=None), True),
        ("tip_seen_after missing is allowed", changed(GOOD_MANIFEST, tip_seen_after=None), True),
        ("tip_seen_after not a SHA", changed(GOOD_MANIFEST, tip_seen_after="junk"), False),
        ("failed_reads not a list", changed(GOOD_MANIFEST, failed_reads={}), False),
        ("failed read not an object", changed(GOOD_MANIFEST, failed_reads=["x"]), False),
        ("one failed read object", changed(GOOD_MANIFEST, failed_reads=[{"path": "x", "error": "y"}]), True),
        ("valid", GOOD_MANIFEST, True),
    ]

    def test_manifest_is_valid_only_when_every_field_is(self):
        for label, man, expected in self.CASES:
            with self.subTest(label):
                self.assertIs(ma.manifest_ok(man), expected)


class ContentGuardTest(unittest.TestCase):
    """The guard runs before any git call, so these cases never reach a process."""
    CASES = [
        ("both bad", "xyz", "abc"),
        ("base bad, head valid", "xyz", SHA_B),
        ("base valid, head bad", SHA_A, "abc"),
    ]

    def test_bad_recorded_commit_is_unverified_and_returns_none(self):
        x = types.SimpleNamespace(snap="unused")
        for label, bs, rh in self.CASES:
            with self.subTest(label):
                E, calls = recorder()
                self.assertIsNone(ma.content(x, E, 7, bs, rh, SHA_A, SHA_B))
                self.assertEqual(calls, [(("content", "content-unverified"),
                                          {"pr": 7, "observed": "recorded base or head is not a full commit ID"})])


if __name__ == "__main__":
    unittest.main()
