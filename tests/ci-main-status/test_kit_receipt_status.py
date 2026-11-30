"""`ci-main-status --merge-gate cartwmic/agent-kit --pr N` posts what the kgate log says as commit statuses on the head.

The kit's release gate and unit.yml run on GitHub, where this machine's kgate log is not visible; the statuses carry it:
`kgate/whole-suite` (the whole-suite run the gate accepted) and `kgate/node-floor` (the node floor run on Node 22.19.0), each described `tree=<tree> job=<id>`.
Runs the real script against the fake gh of test_ci_main_status and a kgate log fixture, as test_kit_receipt.py does.
"""
from test_kit_receipt import KIT, PR, SUITE, KitReceipt

FLOOR = "sh -c 'npm ci && sh scripts/node-floor-suite.sh'"


class KitReceiptStatuses(KitReceipt):
    def posts(self):
        """The statuses the script asked gh to post: (context, description) of each."""
        out = []
        for line in self.log.read_text().splitlines():
            if "/statuses/" in line and "POST" in line:
                words = line.split(" -f ")
                out.append((words[2].removeprefix("context="), words[3].removeprefix("description="), line.split()[1]))
        return out

    def test_posts_the_whole_suite_status_on_the_head_when_the_gate_passes(self):
        self.kgate(self.record("kgate-7"))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.posts(), [("kgate/whole-suite", f"tree={self.tree} job=kgate-7", f"repos/{KIT}/statuses/{self.head}")])
        self.assertIn("posted kgate/whole-suite", out)

    def test_posts_the_node_floor_status_too_when_kgate_ran_the_floor_to_a_pass_on_the_head_and_tree(self):
        self.kgate(self.record("kgate-7"), self.record("kgate-8", cmd=FLOOR))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertEqual([(c, d) for c, d, _ in self.posts()], [("kgate/whole-suite", f"tree={self.tree} job=kgate-7"), ("kgate/node-floor", f"tree={self.tree} job=kgate-8")])

    def test_posts_no_floor_status_for_a_floor_run_that_failed_ran_on_another_tree_or_is_another_command(self):
        other = "f" * 40
        for name, floor in {
            "failed": self.record("kgate-8", cmd=FLOOR, exit=1),
            "another tree": self.record("kgate-8", cmd=FLOOR, tree=other),
            "another head": self.record("kgate-8", cmd=FLOOR, head=other),
            "a filtered floor": self.record("kgate-8", cmd="sh -c 'npm ci && sh scripts/node-floor-suite.sh src'"),
            "the suite command": self.record("kgate-8", cmd=SUITE),
        }.items():
            with self.subTest(name):
                self.log.write_text("")
                self.kgate(self.record("kgate-7"), floor)
                rc, out = self.gate("--pr", PR)
                self.assertEqual(rc, 0, out)
                self.assertEqual([c for c, _, _ in self.posts()].count("kgate/node-floor"), 0, out)

    def test_posts_nothing_when_the_gate_refuses(self):
        self.kgate()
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
