"""Provider and effort helpers in load-seat-models.ts.

Node 26 strips the TypeScript types itself. A small driver imports the module and runs each call, so a throw is reported
as data. Run directly: python3 tests/seat-models/test_load_seat_models_helpers.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "tests/seat-models/fixtures/seat-models.json"
TS = REPO / "dot_local/share/agent-harness/seats/load-seat-models.ts"
POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"

DRIVER = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const cases = JSON.parse(process.argv[3]);
const out = cases.map(({ fn, args }) => {
  try { return { ok: mod[fn](...args) }; } catch (e) { return { throws: String(e.message) }; }
});
console.log(JSON.stringify(out));
"""


def run_calls(calls, policy_path):
    with tempfile.TemporaryDirectory(prefix="seat-helpers-") as d:
        driver = Path(d) / "driver.mjs"  # outside the repo; the driver is ours, the policy path is the test's input
        driver.write_text(DRIVER)
        env = dict(os.environ, SEATS_POLICY_PATH=str(policy_path))
        done = subprocess.run(
            ["node", str(driver), str(TS), json.dumps(calls)],
            env=env, capture_output=True, text=True, timeout=120,
        )
        if done.returncode != 0:
            raise AssertionError("node failed: " + done.stderr)
        return json.loads(done.stdout)


def seat(instance, *pairs, model="m"):
    return {"label": "x", "instanceId": instance, "model": model, "options": [{"id": i, "value": v} for i, v in pairs]}


class HelpersWithTheRealPolicyTest(unittest.TestCase):
    def call(self, *calls):
        return run_calls([{"fn": fn, "args": list(args)} for fn, *args in calls], POLICY)

    def test_every_hand_made_instance_maps_to_its_harness(self):
        cases = [("harnessOfInstance", i) for i in ["claudeAgent", "codex", "codex-hub", "pi", "antigravity"]]
        got = [r["ok"] for r in self.call(*cases)]
        self.assertEqual(got, ["claude", "codex", "codex", "pi", "antigravity"])

    def test_retired_instances_have_no_harness(self):
        retired = ("seat-lead", "seat-reviewer", "seat-builder", "seat-computer",
                   "coordinator", "seat-scout", "seat-homelab-chat", "claude-judge", "claude-hub",
                   "agy-seat-lead", "pi-seat-builder", "codex-seat-scout", "cursor-seat-reviewer",
                   "seat-lead-codex", "seat-builder-codex")
        got = self.call(*[("harnessOfInstance", instance) for instance in retired])
        self.assertEqual([r["ok"] for r in got], [None] * len(retired))

    def test_an_unknown_or_bare_id_maps_to_null_and_never_throws(self):
        got = self.call(("harnessOfInstance", "mystery-1"), ("harnessOfInstance", "main"), ("harnessOfInstance", ""),
                        ("harnessOfInstance", "cursor-seat-scout"), ("harnessOfInstance", "seat-"))
        self.assertEqual([r["ok"] for r in got], [None, None, None, None, None])

    def test_each_harness_has_its_own_effort_option_and_cursor_has_none(self):
        got = self.call(("effortOptionOf", "claude"), ("effortOptionOf", "antigravity"), ("effortOptionOf", "pi"),
                        ("effortOptionOf", "codex"), ("effortOptionOf", "cursor"), ("effortOptionOf", None),
                        ("effortOptionOf", "nonesuch"))
        self.assertEqual([r["ok"] for r in got], ["effort", "thought_level", "thinking", "reasoningEffort", None, None, None])


class HelpersWithoutAPolicyFileTest(unittest.TestCase):
    def test_loading_a_missing_policy_gives_no_effort_option_or_retired_harness_and_does_not_throw(self):
        missing = Path("/nonexistent-run3-seats/seats.json")
        got = run_calls([
            {"fn": "harnessOfInstance", "args": ["seat-lead"]},
            {"fn": "harnessOfInstance", "args": ["agy-seat-lead"]},
            {"fn": "effortOptionOf", "args": ["claude"]},
            {"fn": "harnessOfInstance", "args": ["mystery-1"]},
        ], missing)
        self.assertEqual([r["ok"] for r in got], [None] * 4)
        self.assertNotIn("throws", json.dumps(got))


if __name__ == "__main__":
    unittest.main()
