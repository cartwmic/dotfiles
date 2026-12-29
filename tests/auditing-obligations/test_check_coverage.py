"""check_coverage.py: every obligation id is in the report with its verdict, the counts are the script's, DONE needs a live read, and each audit leaves a line in the log.

Run: python3 tests/auditing-obligations/test_check_coverage.py
"""
import support  # first: keeps the run out of the real log
import json
import os
import subprocess
from pathlib import Path
import unittest

import obligfix as fx


def audit(register=None, verdicts=None, report=None, extra_args=(), env=None):
    """Write the three files and run the check on them. Returns (result, folder)."""
    d = fx.folder()
    register = fx.REGISTER if register is None else register
    verdicts = fx.good_verdicts() if verdicts is None else verdicts
    fx.tsv(d / "OBLIGATIONS.tsv", fx.COLUMNS, register)
    fx.tsv(d / "VERDICTS.tsv", fx.VERDICT_COLUMNS, verdicts)
    (d / "REPORT.md").write_text(report if report is not None else fx.report_for(register, verdicts))
    r = support.run("check_coverage.py", d / "OBLIGATIONS.tsv", d / "VERDICTS.tsv", "--report", d / "REPORT.md", *extra_args, env=env)
    return r, d


def last_log():
    return support.log_lines()[-1]


class CoverageTest(unittest.TestCase):
    def test_a_complete_consistent_audit_passes_prints_the_counts_and_logs_them(self):
        r, _ = audit()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "Counts: total=5 DONE=2 PARTIAL=1 GATED=1 DROPPED=0 UNVERIFIED=1")
        self.assertIn("2 of 5 obligations are PARTIAL, DROPPED or UNVERIFIED: the report is not clean", r.stdout)
        line = last_log()
        self.assertEqual((line["script"], line["action"], line["outcome"]), ("check_coverage.py", "check-coverage", "ok"))
        self.assertEqual((line["total"], line["done"], line["partial"], line["gated"], line["dropped"], line["unverified"], line["silent_drops"]), (5, 2, 1, 1, 0, 1, 0))
        self.assertEqual(line["unverified_share"], 0.2)
        self.assertNotIn("audited", line)  # a check is not an audit hand-over until vouch verify passed

    def test_an_obligation_with_no_verdict_row_is_a_silent_drop_and_fails_naming_the_id(self):
        r, _ = audit(verdicts=fx.good_verdicts()[:-1] + [])
        self.assertEqual(r.returncode, 1)
        self.assertIn("O5: no verdict row (a silent drop)", r.stdout)
        self.assertEqual((last_log()["outcome"], last_log()["silent_drops"]), ("failed", 1))

    def test_an_obligation_missing_from_the_report_or_reported_with_another_verdict_fails(self):
        verdicts = fx.good_verdicts()
        report = fx.report_for(fx.REGISTER, verdicts).replace("| O4 | UNVERIFIED | see probe |\n", "").replace("| O2 | DONE |", "| O2 | PARTIAL |")
        r, _ = audit(report=report)
        self.assertEqual(r.returncode, 1)
        self.assertIn("report: O4 is not in the report (a silent drop)", r.stdout)
        self.assertIn("report: O2 is in the report with no line that says DONE", r.stdout)

    def test_an_id_that_only_starts_like_another_does_not_count_as_that_id(self):
        reg = [fx.ob("O1", "a"), fx.ob("O10", "b")]
        verdicts = [fx.verdict("O1", "DONE"), fx.verdict("O10", "DONE")]
        report = fx.report_for(reg, verdicts).replace("| O1 | DONE | see probe |\n", "")
        r, _ = audit(register=reg, verdicts=verdicts, report=report)
        self.assertEqual(r.returncode, 1)
        self.assertIn("report: O1 is not in the report", r.stdout)

    def test_the_counts_line_and_the_live_state_line_must_be_the_scripts_and_present_once(self):
        good = fx.report_for(fx.REGISTER, fx.good_verdicts())
        for name, report, why in (
            ("a wrong count", good.replace("DONE=2", "DONE=3"), "the Counts line is different"),
            ("no counts", "\n".join(l for l in good.splitlines() if not l.startswith("Counts:")), "has 0 lines starting 'Counts:'"),
            ("two counts", good + "\n" + good.splitlines()[2] + "\n", "has 2 lines starting 'Counts:'"),
            ("no live time", good.replace("Live state read at: 2030-01-01T12:00:00Z", ""), "no line `Live state read at"),
            ("a bad live time", good.replace("2030-01-01T12:00:00Z", "yesterday"), "is not an ISO time"),
        ):
            with self.subTest(name):
                r, _ = audit(report=report)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(why, r.stdout)

    def test_done_partial_and_dropped_need_a_live_probe_with_its_time_and_a_closeout_is_not_one(self):
        cases = [
            ("no probe", fx.verdict("O1", "DONE", probe=""), "DONE needs `probe`"),
            ("the closeout as probe", fx.verdict("O1", "DONE", probe="the closeout"), "DONE needs `probe`"),
            ("the transcript as probe", fx.verdict("O1", "PARTIAL", probe="Transcript"), "PARTIAL needs `probe`"),
            ("no time", fx.verdict("O1", "DROPPED", at=""), "DROPPED needs `probed_at`"),
            ("a time that is not ISO", fx.verdict("O1", "DONE", at="noon"), "DONE needs `probed_at`"),
            ("no evidence", fx.verdict("O1", "DONE", evidence=" "), "DONE needs evidence"),
            ("a verdict that does not exist", fx.verdict("O1", "MOSTLY"), "verdict 'MOSTLY' is not one of"),
        ]
        for name, row, why in cases:
            with self.subTest(name):
                v = [row] + fx.good_verdicts()[1:]
                r, _ = audit(verdicts=v, report=fx.report_for(fx.REGISTER, fx.good_verdicts()))
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(why, r.stdout)

    def test_unverified_and_gated_need_a_reason_but_no_probe(self):
        v = fx.good_verdicts()
        v[3] = ["O4", "UNVERIFIED", "", "", ""]
        r, _ = audit(verdicts=v)
        self.assertEqual(r.returncode, 1)
        self.assertIn("O4: UNVERIFIED needs evidence", r.stdout)

    def test_a_verdict_for_an_unknown_id_or_a_second_verdict_for_one_id_fails(self):
        v = fx.good_verdicts() + [fx.verdict("O9", "DONE"), fx.verdict("O1", "DONE")]
        r, _ = audit(verdicts=v, report=fx.report_for(fx.REGISTER, fx.good_verdicts()))
        self.assertEqual(r.returncode, 1)
        self.assertIn("O9: a verdict for an id that is not in the register", r.stdout)
        self.assertIn("O1: more than one verdict row", r.stdout)

    def test_a_register_that_breaks_the_schema_or_an_unreadable_file_exits_2(self):
        bad = fx.REGISTER + [fx.ob("O6", "x", type_="chore")]
        r, _ = audit(register=bad, report="# empty\n")
        self.assertEqual(r.returncode, 2)
        self.assertIn("type 'chore' is not one of", r.stderr)
        self.assertEqual(support.run("check_coverage.py", "/no/reg", "/no/v", "--report", "/no/r").returncode, 2)

    def test_the_slice_check_runs_when_shards_are_given(self):
        d = fx.folder()
        fx.tsv(d / "OBLIGATIONS.tsv", fx.COLUMNS, fx.REGISTER)
        out = d / "shards"
        self.assertEqual(support.run("shard_obligations.py", d / "OBLIGATIONS.tsv", "--out", out).returncode, 0)
        r, _ = audit(extra_args=("--shards", out))
        self.assertEqual(r.returncode, 0, r.stdout)  # slices that partition this register pass
        (out / "shard-001.tsv").write_text("\t".join(fx.COLUMNS) + "\n")
        r, _ = audit(extra_args=("--shards", out))
        self.assertEqual(r.returncode, 1)
        self.assertIn("in the register and in no slice", r.stdout)


class VouchVerifyTest(unittest.TestCase):
    def installed(self):
        folder = fx.folder()
        (folder / "vouch").symlink_to(Path(__file__).resolve().parents[2] / "dot_local/bin/executable_vouch")
        return {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}"}

    def test_with_vouch_verify_passing_the_audit_is_logged_with_helpers_rounds_and_wall_time(self):
        env = self.installed()
        d = fx.folder()
        fx.tsv(d / "OBLIGATIONS.tsv", fx.COLUMNS, fx.REGISTER)
        fx.tsv(d / "VERDICTS.tsv", fx.VERDICT_COLUMNS, fx.good_verdicts())
        (d / "REPORT.md").write_text(fx.report_for(fx.REGISTER, fx.good_verdicts()))
        report = str(d / "REPORT.md")
        reviewers = [dict(name="neon", model="gemini-4-neon"), dict(name="astra", model="gpt-6.3-astra")]
        env["SEAT_MODELS_PATH"] = str(d / "seat-models.json")
        env["VOUCH_WORKFLOW_INTERNAL"] = "1"
        (d / "seat-models.json").write_text(json.dumps(dict(reviewers=reviewers)))
        receipt = json.loads(subprocess.check_output(["vouch", "check", report, "--json", "--by", "author"], env=env))
        answers = {r["name"]: dict(model=r["model"], tries=[dict(reader=r["name"], reply=dict(
            file_sha256=receipt["sha256"], unread=[], findings=[]))]) for r in reviewers}
        subprocess.run(["vouch", "judge", report, "--submission", receipt["submission"]],
                       input=json.dumps(answers), text=True, env=env, check=True)
        r = support.run("check_coverage.py", d / "OBLIGATIONS.tsv", d / "VERDICTS.tsv", "--report", d / "REPORT.md", "--vouch-verify", d / "REPORT.md", "--helpers", "7", "--rounds", "2", "--started", "2020-01-01T00:00:00Z", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        line = last_log()
        self.assertEqual((line["audited"], line["helpers"], line["rounds"]), (True, 7, 2))
        self.assertGreater(line["wall_minutes"], 0)

    def test_a_report_vouch_will_not_verify_fails_and_is_not_logged_as_an_audit(self):
        r, _ = audit(extra_args=("--vouch-verify", "REPORT.md"), env=self.installed())
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("vouch verify REPORT.md: not passed", r.stdout)
        self.assertNotIn("audited", last_log())

    def test_with_no_vouch_at_all_it_exits_2(self):
        empty = fx.folder()
        r, _ = audit(extra_args=("--vouch-verify", "x"), env={"PATH": str(empty), "HOME": str(empty)})
        self.assertEqual(r.returncode, 2)
        self.assertIn("`vouch` is not on the search path", r.stderr)


if __name__ == "__main__":
    unittest.main()
