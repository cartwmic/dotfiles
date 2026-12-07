"""check_verdict.py: a reader's verdict becomes an exit code only for the exact bytes read, from a reader who did not write them.

Run: python3 tests/auditing-obligations/test_check_verdict.py
"""
import support  # first: keeps the run out of the real log
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path


class CheckVerdictTest(unittest.TestCase):
    def verdict(self, report_bytes=b"the report\n", check="recall", sha=None, reader="reader-1", verdict="PASS", writer="writer-0", ask="recall"):
        d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        (d / "REPORT.md").write_bytes(b"the report\n")
        digest = sha or hashlib.sha256(report_bytes).hexdigest()
        (d / "V.md").write_text(f"check: {check}\nfile-sha256: {digest}\nreader: {reader}\nverdict: {verdict}\n\nreason\n")
        extra = ["--writer", writer] if writer else []
        return support.run("check_verdict.py", ask, d / "REPORT.md", d / "V.md", *extra)

    def test_pass_only_for_this_check_these_bytes_a_named_other_reader_and_a_pass(self):
        self.assertEqual(self.verdict().returncode, 0)
        cases = [
            ("another check", dict(check="facts"), "is for check 'facts'"),
            ("other bytes", dict(report_bytes=b"the report, edited\n"), "read other bytes"),
            ("the writer read it", dict(reader="Writer-1", writer="writer-1"), "is the file's writer"),
            ("the reader said FAIL", dict(verdict="FAIL"), "verdict is 'FAIL'"),
            ("no reader named", dict(reader=" "), "names no reader"),
        ]
        self.assertEqual(self.verdict(writer="").returncode, 2)
        for name, kwargs, why in cases:
            with self.subTest(name):
                r = self.verdict(**kwargs)
                self.assertEqual(r.returncode, 1)
                self.assertIn(why, r.stdout)

    def test_a_missing_verdict_file_and_an_unknown_check_exit_2(self):
        self.assertEqual(support.run("check_verdict.py", "recall", "/no/report", "/no/verdict", "--writer", "w").returncode, 2)
        self.assertEqual(support.run("check_verdict.py", "taste", "a", "b", "--writer", "w").returncode, 2)


def recorded(rel):
    """A recorded report under ~/.local/share/coordinator-workspace (never copied into the repo, which is public); None when absent."""
    p = Path(os.path.expanduser("~" + (os.environ.get("USER") or ""))) / ".local/share/coordinator-workspace" / rel  # HOME is a scratch folder here: ~user is the real home
    return p if p.exists() else None


class SeverityGateTest(unittest.TestCase):
    """--report/--gate severity: a check fails only on a MATERIAL or untagged repair item; trivial ones are residuals on the record."""

    def run_gate(self, report, verdict="FAIL", gate="severity", prior=None, check="recall"):
        d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        (d / "F.md").write_bytes(b"the file\n")
        (d / "V.md").write_text(f"check: {check}\nfile-sha256: {hashlib.sha256(b'the file' + bytes([10])).hexdigest()}\nreader: reader-1\nverdict: {verdict}\n\nreason\n")
        args = [check, d / "F.md", d / "V.md", "--writer", "w"]
        if report is not None:
            (d / f"{check}-r1.md").write_text(report)
            args += ["--report", d / f"{check}-r1.md", "--gate", gate]
        if prior is not None:
            (d / "PRIOR.txt").write_text(prior)
            args += ["--prior-residuals", d / "PRIOR.txt"]
        return support.run("check_verdict.py", *args)

    def test_the_decision_table(self):
        mat = "Repairs\n1. [MATERIAL] Line 3: Change \"a\" to \"b\"\n2. [TRIVIAL] Line 9: wording\n"
        triv = "Repairs\n1. [TRIVIAL] Line 3: wording\n2. **[trivial]** Lines 4 and 7: tense\n"
        none = "Repairs: none. Nothing to change.\n\nNon-blocking notes (wording, not facts):\n- a note\n"
        cases = [
            ("PASS", None, 0, "PASS by"),                        # no report: today's behaviour
            ("PASS", none, 0, "PASS by"),
            ("PASS", triv, 0, "residuals: 2"),
            ("PASS", mat, 1, "PASS with 1 material (0 untagged) items"),
            ("PASS", "Repairs\n1. fix it\n", 1, "1 untagged"),
            ("FAIL", None, None, None),                           # no --report at all: the old rule, exit 1
            ("FAIL", mat, 1, "1 material (0 untagged), 1 trivial"),
            ("FAIL", "Repairs\n1. fix it\n", 1, "1 material (1 untagged)"),
            ("FAIL", triv, 0, "residual: L3 [TRIVIAL] Line 3: wording"),
            ("FAIL", "no heading here\n", 1, "no Repairs items"),
            ("FAIL", "Repairs\n", 1, "no Repairs items"),
            ("FAIL", none, 1, "no Repairs items"),
        ]
        for verdict, report, code, words in cases:
            with self.subTest(verdict=verdict, report=(report or "")[:30]):
                r = self.run_gate(report, verdict)
                if code is None:
                    self.assertEqual(self.run_gate(None, "FAIL").returncode, 1)
                    continue
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertIn(words, r.stdout)

    def test_gate_all_and_no_report_keep_the_old_exit_codes(self):
        triv = "Repairs\n1. [TRIVIAL] Line 3: wording\n"
        self.assertEqual(self.run_gate(triv, "FAIL", gate="all").returncode, 1)
        self.assertEqual(self.run_gate(triv, "PASS", gate="all").returncode, 0)
        self.assertEqual(self.run_gate(None, "FAIL").returncode, 1)

    def test_prior_residuals_print_on_a_pass_even_with_no_report_and_are_capped(self):
        triv = "Repairs\n1. [TRIVIAL] Line 3: wording\n"
        r = self.run_gate(triv, "PASS", prior="r1 recall L9: old wording\n")
        self.assertIn("prior r1 recall L9: old wording", r.stdout)
        many = "".join(f"r1 facts L{i}: " + "x" * 400 + "\n" for i in range(100))
        r = self.run_gate(triv, "PASS", prior=many)
        self.assertLess(len(r.stdout.encode()), 16000)
        self.assertIn("\u2026and 60 more", r.stdout)

    def test_a_pass_whose_report_file_is_missing_still_prints_the_prior_residuals(self):
        d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        (d / "F.md").write_bytes(b"the file\n")
        (d / "V.md").write_text(f"check: recall\nfile-sha256: {hashlib.sha256(b'the file' + bytes([10])).hexdigest()}\nreader: reader-1\nverdict: PASS\n\nreason\n")
        (d / "PRIOR.txt").write_text("r1 recall L9: old wording\n")
        args = ["recall", d / "F.md", d / "V.md", "--writer", "w", "--report", d / "never-written.md", "--gate", "severity", "--prior-residuals", d / "PRIOR.txt"]
        r = support.run("check_verdict.py", *args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("recall: PASS by reader-1", r.stdout)
        self.assertIn("prior r1 recall L9: old wording", r.stdout)
        (d / "V.md").write_text(f"check: recall\nfile-sha256: {hashlib.sha256(b'the file' + bytes([10])).hexdigest()}\nreader: reader-1\nverdict: FAIL\n\nreason\n")
        self.assertEqual(support.run("check_verdict.py", *args).returncode, 1)  # a FAIL with no report still fails

    def test_an_indented_note_under_an_item_does_not_drop_the_material_item_after_it(self):
        r = self.run_gate('## Repairs\n1. [TRIVIAL] Line 4: Change "a" to "b".\n   Note: this is only wording.\n2. [MATERIAL] Line 9: the count 12 is wrong; it is 14.\n')
        self.assertNotEqual(r.returncode, 0, r.stdout)
        r = self.run_gate('Repairs\n1. [TRIVIAL] Line 4: tense\nNotes:\n2. [MATERIAL] Line 9: the count 12 is wrong; it is 14.\n')  # a real label, then a tagged item
        self.assertNotEqual(r.returncode, 0, r.stdout)
        r = self.run_gate('Repairs\n1. [TRIVIAL] Line 4: tense\nNotes:\n1. [TRIVIAL] Line 9: more tense\n')  # trivial after a label stays a note
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_items_mode_parses_tags_cites_and_conflicts(self):
        d = Path(tempfile.mkdtemp(dir=support.SCRATCH))
        (d / "recall-r1.md").write_text('## Repairs (most serious first)\n1. [MATERIAL] Line 12: Change "total is 5" to "total is 6" (ci-par.py line 69, tests-full.log line 1384; 37\u201351 s)\n2. [TRIVIAL] Lines 12 and 20: tense\n3. plain\n   continues here\n\n## Drift (not repairs)\n1. [MATERIAL] Line 99: not a repair\n')
        (d / "facts-r1.md").write_text('Repairs\n1. [MATERIAL] Line 12: Change "total is 5" to "total is 5 (of 6)"\n')
        r = support.run("check_verdict.py", "--items", d / "recall-r1.md", d / "facts-r1.md")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        items = got["checks"]["recall"]["items"]
        self.assertEqual([i["severity"] for i in items], ["material", "trivial", "untagged"])
        self.assertEqual(items[0]["lines"], [12])  # "line 69" of another file and "37\u201351 s" are not cites
        self.assertEqual(items[1]["lines"], [12, 20])
        self.assertTrue(items[1]["colocated"])  # a MATERIAL item cites line 12 too
        self.assertIn("continues here", items[2]["text"])
        self.assertEqual((got["material"], got["trivial"], got["untagged"]), (3, 1, 1))
        self.assertEqual(len(got["conflicts"]), 1)  # same line, overlapping "old", different "new": the smaller change wins
        self.assertEqual(got["conflicts"][0]["smaller"], "b")
        self.assertEqual(support.run("check_verdict.py", "--items", d / "nope-r1.md").returncode, 2)

    def test_the_recorded_ci_speed_and_pr_triage_reports(self):
        # Proof a on the real recorded files (they stay outside the repo): untagged items fail, tagged copies behave by their tags.
        ci_speed = [recorded(rel) for rel in ("ci-speed-investigation/vouch-out/r1/checks", "ci-speed-investigation/vouch-out2/r1/checks")]
        triage = recorded("dotfiles-gardening/vouch-out-pr/r2/checks")
        found = [p for p in ci_speed + [triage] if p]
        if not found:
            self.skipTest("the recorded vouch reports are not on this machine")
        self.assertTrue(any(ci_speed) and triage, "both the recorded ci-speed and PR-triage reports must be found, not one")
        for folder in found:
            for report in sorted(folder.glob("*-r*.md")):
                check = report.name.split("-")[0]
                with self.subTest(report=str(report)):
                    text = report.read_text(errors="replace")
                    parsed = json.loads(support.run("check_verdict.py", "--items", report).stdout)["checks"][check]
                    if not parsed["items"]:
                        continue
                    self.assertTrue(all(i["severity"] == "untagged" for i in parsed["items"]))
                    self.assertEqual(self.run_gate(text, "FAIL", check=check).returncode, 1)          # untagged: fails
                    self.assertEqual(self.run_gate(text, "PASS", check=check).returncode, 1)          # untagged in a PASS: fails closed
                    items = parsed["items"]
                    trivial = tagged(text, items, lambda i: "[TRIVIAL]")
                    r = self.run_gate(trivial, "FAIL", check=check)                                   # all trivial: passes with residuals on the record
                    self.assertEqual(r.returncode, 0, r.stdout)
                    self.assertIn(f"residuals: {len(items)}", r.stdout)
                    mixed = tagged(text, items, lambda i: "[MATERIAL]" if i["index"] == 1 else "[TRIVIAL]")
                    self.assertEqual(self.run_gate(mixed, "FAIL", check=check).returncode, 1)         # one material: fails
                    one_missing = tagged(text, items, lambda i: "" if i["index"] == 1 else "[TRIVIAL]")
                    self.assertEqual(self.run_gate(one_missing, "FAIL", check=check).returncode, 1)   # one tag removed: fails


def tagged(text, items, tag_of):
    """A copy of a recorded report with a tag put after each item's number (the items are found again the way the parser finds them)."""
    out = []
    by_text = {i["text"].split("\n")[0]: i for i in items}
    for line in text.splitlines():
        m = __import__("re").match(r"^(\s{0,3}\d+[.)]\s)(.*)$", line)
        if m and m.group(2).strip() in by_text:
            tag = tag_of(by_text[m.group(2).strip()])
            line = f"{m.group(1)}{tag} {m.group(2)}" if tag else line
        out.append(line)
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    unittest.main()
