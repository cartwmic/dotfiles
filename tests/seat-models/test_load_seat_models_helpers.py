"""Unit tests for the t3_adapters helpers in dot_local/share/agent-harness/seats/load-seat-models.ts (AGENT-41 run 3).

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
        cases = [("harnessOfInstance", i) for i in ["claudeAgent", "claude-hub", "coordinator", "codex", "codex-hub", "pi", "antigravity"]]
        got = [r["ok"] for r in self.call(*cases)]
        self.assertEqual(got, ["claude", "claude", "claude", "codex", "codex", "pi", "antigravity"])

    def test_generated_seat_instances_map_by_the_seat_prefix_and_the_adapter_prefix(self):
        got = self.call(("harnessOfInstance", "seat-lead"), ("harnessOfInstance", "seat-reviewer"),
                        ("harnessOfInstance", "agy-seat-lead"), ("harnessOfInstance", "pi-seat-builder"),
                        ("harnessOfInstance", "codex-seat-scout"))
        self.assertEqual([r["ok"] for r in got], ["claude", "claude", "antigravity", "pi", "codex"])

    def test_an_unknown_or_bare_id_maps_to_null_and_never_throws(self):
        got = self.call(("harnessOfInstance", "mystery-1"), ("harnessOfInstance", "main"), ("harnessOfInstance", ""),
                        ("harnessOfInstance", "cursor-seat-scout"), ("harnessOfInstance", "seat-"))
        self.assertEqual([r["ok"] for r in got], [None, None, None, None, None])

    def test_each_harness_has_its_own_effort_option_and_cursor_has_none(self):
        got = self.call(("effortOptionOf", "claude"), ("effortOptionOf", "antigravity"), ("effortOptionOf", "pi"),
                        ("effortOptionOf", "codex"), ("effortOptionOf", "cursor"), ("effortOptionOf", None),
                        ("effortOptionOf", "nonesuch"))
        self.assertEqual([r["ok"] for r in got], ["effort", "thought_level", "thinking", "reasoningEffort", None, None, None])

    def test_the_adapter_entry_is_read_for_each_harness(self):
        got = self.call(("adapterOf", "claude"), ("adapterOf", "cursor"), ("adapterOf", None))
        self.assertEqual(got[0]["ok"]["fast_reader_effort"], "high")
        self.assertEqual(got[1]["ok"]["effort_values"], [])
        self.assertIsNone(got[2]["ok"])

    def test_withEffort_sets_the_harness_option_when_the_value_is_allowed(self):
        claude = seat("seat-lead", ("effort", "medium"), model="claude-sonnet-5-5")
        codex = seat("codex-seat-scout")
        got = self.call(("withEffort", claude, "high"), ("withEffort", codex, "xhigh"))
        self.assertEqual(got[0]["ok"]["options"], [{"id": "effort", "value": "high"}])
        self.assertEqual(got[1]["ok"]["options"], [{"id": "reasoningEffort", "value": "xhigh"}])

    def test_withEffort_refuses_a_value_the_harness_does_not_allow(self):
        antigravity = seat("agy-seat-reviewer", ("thought_level", "medium"))
        pi = seat("pi-seat-builder")
        got = self.call(("withEffort", antigravity, "xhigh"), ("withEffort", pi, "medium"))
        self.assertIn("not allowed on antigravity", got[0]["throws"])
        self.assertIn("not allowed on pi", got[1]["throws"])

    def test_withEffort_checks_claude_values_against_the_model_that_runs(self):
        # Claude's values depend on the model (effort_values_by_model): xhigh runs on haiku 5.5 (builder_small) and is refused on
        # opus 4.5, whose list has no xhigh; a model not in the map allows nothing.
        haiku = seat("seat-builder", ("effort", "xhigh"), model="claude-haiku-5-5")
        opus45 = seat("seat-lead", ("effort", "medium"), model="claude-opus-4-5")
        unlisted = seat("seat-lead", ("effort", "medium"), model="claude-unlisted-9")
        got = self.call(("withEffort", haiku, "xhigh"), ("withEffort", opus45, "xhigh"), ("withEffort", opus45, "max"), ("withEffort", unlisted, "low"))
        self.assertEqual(got[0]["ok"]["options"], [{"id": "effort", "value": "xhigh"}])
        self.assertIn("not allowed on claude model claude-opus-4-5", got[1]["throws"])
        self.assertEqual(got[2]["ok"]["options"], [{"id": "effort", "value": "max"}])
        self.assertIn("not allowed on claude model claude-unlisted-9", got[3]["throws"])

    def test_withEffort_refuses_a_harness_with_no_effort_option_or_no_known_harness(self):
        got = self.call(("withEffort", seat("cursor-seat-scout"), "low"), ("withEffort", seat("mystery-1"), "low"))
        self.assertIn("which has no effort option", got[0]["throws"])
        self.assertIn("no known harness", got[1]["throws"])


class HelpersWithoutAPolicyFileTest(unittest.TestCase):
    def test_loading_a_missing_policy_gives_no_harness_option_or_adapter_and_does_not_throw(self):
        missing = Path("/nonexistent-run3-seats/seats.json")
        got = run_calls([
            {"fn": "harnessOfInstance", "args": ["seat-lead"]},
            {"fn": "harnessOfInstance", "args": ["agy-seat-lead"]},
            {"fn": "effortOptionOf", "args": ["claude"]},
            {"fn": "adapterOf", "args": ["claude"]},
            {"fn": "harnessOfInstance", "args": ["mystery-1"]},
        ], missing)
        self.assertEqual([r.get("ok") for r in got], ["claude", None, None, None, None])
        self.assertNotIn("throws", json.dumps(got))

    def test_withEffort_still_refuses_when_the_policy_is_missing(self):
        missing = Path("/nonexistent-run3-seats/seats.json")
        got = run_calls([{"fn": "withEffort", "args": [seat("seat-lead", ("effort", "high")), "high"]}], missing)
        self.assertIn("which has no effort option", got[0]["throws"])


if __name__ == "__main__":
    unittest.main()
