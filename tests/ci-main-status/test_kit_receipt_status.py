"""`ci-main-status --merge-gate cartwmic/agent-kit --pr N` posts what the kgate log says as commit statuses on the head.

The kit's release gate and unit.yml run on GitHub, where this machine's kgate log is not visible; the statuses carry it:
`kgate/whole-suite` (the whole-suite run the gate accepted) and `kgate/node-floor` (the node floor run on Node 22.19.0), each described `tree=<tree> job=<id>`.
Runs the real script against the fake gh of test_ci_main_status and a kgate log fixture, as test_kit_receipt.py does.
"""
import json
import unittest
from pathlib import Path

from test_ci_main_status import SCRIPT
import test_kit_receipt as _kit  # the module, not the class: a class imported by name is also found in this module and its tests run twice
from test_kit_receipt import KIT, PR, SUITE
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

FLOOR = "sh -c 'npm ci && sh scripts/node-floor-suite.sh'"


class KitReceiptStatuses(_kit.KitReceipt):
    def posts(self):
        """The statuses the script asked gh to post: (context, state, description, api path) of each, read by the name of each -f field, not its place."""
        out = []
        for line in self.log.read_text().splitlines():
            if "/statuses/" in line and "POST" in line:
                fields = dict(w.split("=", 1) for w in line.split(" -f ")[1:])
                out.append((fields["context"], fields["state"], fields["description"], line.split()[1]))
        return out

    def row(self):
        """The receipt row the gate wrote to hidden-red.jsonl for its last call."""
        return json.loads(Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()[-1])["receipt"]

    def test_posts_the_whole_suite_status_on_the_head_when_the_gate_passes(self):
        self.kgate(self.record("kgate-7"))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.posts(), [("kgate/whole-suite", "success", f"tree={self.tree} job=kgate-7", f"repos/{KIT}/statuses/{self.head}")])
        self.assertIn("posted kgate/whole-suite", out)

    def test_posts_the_node_floor_status_too_when_kgate_ran_the_floor_to_a_pass_on_the_head_and_tree(self):
        self.kgate(self.record("kgate-7"), self.record("kgate-8", cmd=FLOOR))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertEqual([(c, st, d) for c, st, d, _ in self.posts()],
                         [("kgate/whole-suite", "success", f"tree={self.tree} job=kgate-7"), ("kgate/node-floor", "success", f"tree={self.tree} job=kgate-8")])

    def test_posts_no_floor_status_for_a_floor_run_on_another_tree_or_head_or_another_command(self):
        other = "f" * 40
        for name, floor in {
            "another tree": self.record("kgate-8", cmd=FLOOR, tree=other),
            "another head": self.record("kgate-8", cmd=FLOOR, head=other),
            "a filtered floor": self.record("kgate-8", cmd="sh -c 'npm ci && sh scripts/node-floor-suite.sh src'"),
            "the suite command": self.record("kgate-8", cmd=SUITE),
            "a cancelled floor": self.record("kgate-8", cmd=FLOOR, cancelled=True),
        }.items():
            with self.subTest(name):
                self.log.write_text("")
                self.kgate(self.record("kgate-7"), floor)
                rc, out = self.gate("--pr", PR)
                self.assertEqual(rc, 0, out)
                self.assertEqual([c for c, *_ in self.posts()].count("kgate/node-floor"), 0, out)

    def test_a_floor_run_that_failed_posts_failure_for_the_floor_so_an_old_success_cannot_stand(self):
        """A floor that passed, then ran again and failed: the newest run decides, and the status GitHub holds must say so (a release reads the newest)."""
        self.kgate(self.record("kgate-6", cmd=FLOOR), self.record("kgate-7"), self.record("kgate-8", cmd=FLOOR, exit=1))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertEqual([(c, st, d) for c, st, d, _ in self.posts()],
                         [("kgate/whole-suite", "success", f"tree={self.tree} job=kgate-7"), ("kgate/node-floor", "failure", f"tree={self.tree} job=kgate-8")])

    def test_a_whole_suite_run_that_failed_refuses_and_posts_failure_for_it(self):
        self.kgate(self.record("kgate-6"), self.record("kgate-7", exit=1))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 1, out)
        self.assertEqual([(c, st, d) for c, st, d, _ in self.posts()], [("kgate/whole-suite", "failure", f"tree={self.tree} job=kgate-7")])

    def test_posts_nothing_when_there_is_no_kgate_run_or_the_check_is_not_green(self):
        self.kgate()
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.posts(), [])
        self.kgate(self.record("kgate-7"))
        self.unit(("completed", "failure"))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.posts(), [])

    def test_a_status_that_cannot_be_posted_is_a_note_and_the_merge_is_not_held(self):
        self.kgate(self.record("kgate-7"))
        self.fail_path = {"/statuses/": "HTTP 403: Resource not accessible"}
        self.write_fixture()
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertIn("could not post kgate/whole-suite", out)
        self.assertIn("a release of this tree waits for GitHub's own run", out)

    def test_each_post_and_each_failed_post_is_a_line_of_the_receipt_row_in_the_log(self):
        self.kgate(self.record("kgate-7"), self.record("kgate-8", cmd=FLOOR))
        self.assertEqual(self.gate("--pr", PR)[0], 0)
        self.assertEqual(self.row()["statuses"], [
            {"context": "kgate/whole-suite", "state": "success", "job": "kgate-7", "posted": True, "error": None},
            {"context": "kgate/node-floor", "state": "success", "job": "kgate-8", "posted": True, "error": None}])
        self.fail_path = {"/statuses/": "HTTP 403: Resource not accessible"}
        self.write_fixture()
        self.assertEqual(self.gate("--pr", PR)[0], 0)
        failed = self.row()["statuses"]
        self.assertEqual([(e["context"], e["posted"]) for e in failed], [("kgate/whole-suite", False), ("kgate/node-floor", False)])
        self.assertTrue(all("HTTP 403" in e["error"] for e in failed), failed)

    def test_a_row_without_statuses_is_the_way_back_and_the_gate_still_passes_and_posts_nothing(self):
        """The documented switch-off: remove "statuses" from the kit's receipt row. It once raised KeyError and refused every kit merge."""
        script = self.tmp_path / "ci-main-status-no-statuses"
        text = SCRIPT.read_text()
        self.assertIn('"statuses": {"suite": "kgate/whole-suite", "floor": "kgate/node-floor"}', text)
        script.write_text(text.replace(', "statuses": {"suite": "kgate/whole-suite", "floor": "kgate/node-floor"}', ""))
        script.chmod(0o755)
        self.kgate(self.record("kgate-7"), self.record("kgate-8", cmd=FLOOR))
        self.script_path = script
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(self.posts(), [])

    def test_a_refusal_for_a_failed_run_says_which_other_one_job_form_counts(self):
        """The refusal tells how to get the receipt: the kgate command, and the other forms of the one job that count (npm ci, typecheck and an
        unfiltered npm test in any order). The posted failure status follows it."""
        self.kgate(self.record("kgate-7", exit=1))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 1, out)
        self.assertIn("run-and-wake -- kgate -- sh -c 'npm ci && npm run typecheck && npm test'", out)
        self.assertIn("Another one-job form counts too: npm ci, `npm run typecheck` and an unfiltered `npm test` in any order, joined by `&&`, redirects allowed, no `| tail` on them.", out)
        self.assertLess(out.index("Another one-job form counts too"), out.index("posted kgate/whole-suite failure"))


if __name__ == "__main__":
    unittest.main()
