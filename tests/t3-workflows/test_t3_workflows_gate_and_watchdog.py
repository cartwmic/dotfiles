#!/usr/bin/env python3

"""Watchdog crash, triage and journal compatibility checks.
"""
from __future__ import annotations

import os
import unittest

import node_worker  # noqa: E402
from harness_lib import WATCHDOG, run_harness, workflow_source  # noqa: E402


class T3WorkflowsTests(unittest.TestCase):
    # 35 s alone, one Node run of the whole watchdog scenario. CI's fast job sets FAST_LANE_SKIP_WATCHDOG=1 and skips it (dotfiles#1941); the full lane (scripts/ci-par.py, CRASH_ID) and a
    # direct run leave it unset and run it, and a PR that changes the watchdog's files runs it in its own ci.yml step.
    @unittest.skipIf(os.environ.get("FAST_LANE_SKIP_WATCHDOG") == "1", "runs in the full lane and on a PR that changes the watchdog's files, not in the fast job")
    def test_watchdog_is_crash_aware_logs_every_scan_first_and_triages_only_on_candidates(self):
        run_harness("watchdog", WATCHDOG)

    def test_scan_step_returns_keep_every_new_field_optional_and_the_quiet_text_out(self):
        """A run saved before a change must still resume: every key of `scan-recent-logs` `returns` after the 13 old required ones is wrapped in Schema.optionalKey.
        Generic on purpose: a future unwrapped field fails it too. Only the ids of the quiet threads are journaled."""
        import re

        source = workflow_source("stewards.ts")
        start = source.index('"scan-recent-logs"')
        block = source[source.index("returns: Schema.Struct({", start):]
        # the struct body: from its opening brace to the matching close, counting nested braces and parentheses
        depth, end = 0, 0
        for i, ch in enumerate(block[len("returns: Schema.Struct(") :], start=len("returns: Schema.Struct(")):
            depth += ch in "({"
            depth -= ch in ")}"
            if depth == 0:
                end = i
                break
        body = block[len("returns: Schema.Struct(") : end]
        keys = re.findall(r"^          (\w+): (.*?),?$", body, flags=re.M)
        old = ["enabled", "errorsLastHour", "workflowFailures", "crashedRuns", "notifyFailures", "traceErrors", "planeSyncFailures", "planeSyncStale", "linksExpiring", "missedWakes", "incompleteApprovals", "candidateCount", "details"]
        self.assertEqual([k for k, _ in keys[: len(old)]], old, "the 13 required keys are the fixed old ones")
        for name, value in keys[len(old) :]:
            self.assertTrue(value.startswith("Schema.optionalKey("), f"{name} must be Schema.optionalKey(...) so an older saved run still decodes")
        names = [k for k, _ in keys]
        self.assertIn("quietItems", names)
        for dead in ("quiet", "quietThreads", "quietToJudge", "quietInfo", "quietLeft"):
            self.assertNotIn(dead, names, f"{dead} is written to the scan row inside the step, not journaled")


def tearDownModule():
    node_worker.close()


if __name__ == "__main__":
    unittest.main()
