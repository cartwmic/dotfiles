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
FIXTURE = REPO / "tests/seat-models/fixtures/seat-models.json"
TS = REPO / "dot_local/share/agent-harness/seats/load-seat-models.ts"
POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"
# The shipped policy has codex on. DISABLED_POLICY is the same policy with only t3_adapters.codex.enabled set to false. setUpModule
# writes it into a temp directory outside the repo, and tearDownModule removes that directory. Nothing is created at import time, so a
# run that imports other test modules first cannot delete the file before these tests use it.
DISABLED_POLICY = None
_DISABLED_DIR = None


def setUpModule():
    global DISABLED_POLICY, _DISABLED_DIR
    _DISABLED_DIR = tempfile.TemporaryDirectory(prefix="seat-codex-disabled-")
    DISABLED_POLICY = Path(_DISABLED_DIR.name) / "seats.json"
    disabled = json.loads(POLICY.read_text(encoding="utf-8"))
    disabled["t3_adapters"]["codex"]["enabled"] = False
    DISABLED_POLICY.write_text(json.dumps(disabled), encoding="utf-8")


def tearDownModule():
    _DISABLED_DIR.cleanup()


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
        """Test-edit (AGENT-41 run 4, Slice 2): codex has no `prefix` any more (instance_pattern seat-{seat}-codex), so the retired
        codex-seat-scout id maps to no harness. Slice 3 rejects it explicitly; here it is simply not a route."""
        got = self.call(("harnessOfInstance", "seat-lead"), ("harnessOfInstance", "seat-reviewer"),
                        ("harnessOfInstance", "agy-seat-lead"), ("harnessOfInstance", "pi-seat-builder"),
                        ("harnessOfInstance", "codex-seat-scout"))
        # Test-edit (AGENT-41 run 4, Slice 3, lead item 2): only generated routes count. The live policy has antigravity and pi disabled, so
        # agy-seat-* and pi-seat-* are not routes here (None), while the seat-* Claude rule still reads seat-lead and seat-reviewer as claude.
        self.assertEqual([r["ok"] for r in got], ["claude", "claude", None, None, None])

    def test_a_dedicated_codex_route_is_unrouteable_while_codex_is_disabled(self):
        """AGENT-41 run 4 (Slice 3, plan line 50): a disabled copy of the policy (codex off) routes no seat-<seat>-codex id. Neither the
        Claude seat-* rule nor anything else may pick one up."""
        got = run_calls([{"fn": "harnessOfInstance", "args": [i]} for i in ("seat-lead-codex", "seat-builder-codex")], DISABLED_POLICY)
        self.assertEqual([r["ok"] for r in got], [None, None])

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
        codex = seat("codex")  # Test-edit (AGENT-41 run 4, Slice 2): a hand-made codex id, since seat-*-codex reads as Claude until Slice 3
        got = self.call(("withEffort", claude, "high"), ("withEffort", codex, "xhigh"))
        self.assertEqual(got[0]["ok"]["options"], [{"id": "effort", "value": "high"}])
        self.assertEqual(got[1]["ok"]["options"], [{"id": "reasoningEffort", "value": "xhigh"}])

    def test_withEffort_refuses_a_value_the_harness_does_not_allow(self):
        # Test-edit (AGENT-41 run 4, Slice 3, lead item 2): antigravity and pi are disabled in the live policy, so their prefixed ids are not
        # routes. This test turns both on in a scratch copy so that it still tests the value check.
        with tempfile.TemporaryDirectory(prefix="seat-agy-on-") as d:
            policy = json.loads(POLICY.read_text(encoding="utf-8"))
            policy["t3_adapters"]["antigravity"]["enabled"] = True
            policy["t3_adapters"]["pi"]["enabled"] = True
            path = Path(d) / "seats.json"
            path.write_text(json.dumps(policy), encoding="utf-8")
            antigravity = seat("agy-seat-reviewer", ("thought_level", "medium"))
            pi = seat("pi-seat-builder")
            got = run_calls([{"fn": "withEffort", "args": [antigravity, "xhigh"]}, {"fn": "withEffort", "args": [pi, "medium"]}], path)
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


LOAD_DRIVER = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
try { mod.loadSeatModels(); console.log(JSON.stringify({ ok: true })); } catch (e) { console.log(JSON.stringify({ throws: String(e.message) })); }
"""

SEAT_KEYS = ["main", "coordinator", "lead", "planner", "builder", "builder_small", "scout", "computer", "swarm_workers", "swarm_synthesis"]


def models_with(**instances):
    """A valid seat-models file (version 1, the fixture's seats) with the instances passed in. Test-edit (AGENT-41 run 4, Slice 3): both readers
    now check version 1 and each seat's effort option and model, so a Codex route passed in also takes its own option (reasoningEffort) and a
    model it can run (gpt-6.3-astra)."""
    obj = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for key, instance in instances.items():
        if instance.endswith("-codex"):
            obj[key] = {**obj[key], "instanceId": instance, "model": "gpt-6.3-astra", "options": [{"id": "reasoningEffort", "value": "high"}]}
        else:
            obj[key] = {**obj[key], "instanceId": instance}
    return obj


def load_with(models, policy_path):
    """loadSeatModels() run on `models` under `policy_path`, reported as data (ok or the thrown message)."""
    with tempfile.TemporaryDirectory(prefix="seat-load-") as d:
        driver, seats_file = Path(d) / "driver.mjs", Path(d) / "seat-models.json"  # both ours, outside the repo
        driver.write_text(LOAD_DRIVER)
        seats_file.write_text(json.dumps(models))
        env = dict(os.environ, SEATS_POLICY_PATH=str(policy_path), SEAT_MODELS_PATH=str(seats_file))
        done = subprocess.run(["node", str(driver), str(TS)], env=env, capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise AssertionError("node failed: " + done.stderr)
        return json.loads(done.stdout)


class DedicatedCodexRoutesTest(unittest.TestCase):
    """AGENT-41 run 4, Slice 3 (amended.md: only lead and builder get a dedicated Codex route; both readers reject disabled, retired,
    unlisted and wrong-role routes). These run against the shipped policy (codex on, `enabled`) and against DISABLED_POLICY (codex off)."""

    enabled = POLICY

    def harness_under(self, policy_path, *ids):
        return [r["ok"] for r in run_calls([{"fn": "harnessOfInstance", "args": [i]} for i in ids], policy_path)]

    def test_the_two_listed_seats_read_as_codex_when_codex_is_enabled(self):
        self.assertIs(json.loads(self.enabled.read_text(encoding="utf-8"))["t3_adapters"]["codex"]["enabled"], True)
        self.assertEqual(self.harness_under(self.enabled, "seat-lead-codex", "seat-builder-codex"), ["codex", "codex"])

    def test_every_other_seat_or_role_on_a_codex_shaped_id_is_unrouteable_even_when_enabled(self):
        ids = ["seat-planner-codex", "seat-reviewer-codex", "seat-scout-codex", "seat-computer-codex", "seat-main-codex",
               "seat-coordinator-codex", "seat-builder_small-codex", "seat-swarm_workers-codex"]
        self.assertEqual(self.harness_under(self.enabled, *ids), [None] * len(ids))

    def test_a_retired_codex_seat_id_is_unrouteable(self):
        ids = ["codex-seat-lead", "codex-seat-builder", "codex-seat-scout"]
        self.assertEqual(self.harness_under(self.enabled, *ids), [None] * len(ids))
        self.assertEqual(self.harness_under(DISABLED_POLICY, *ids), [None] * len(ids))

    def test_a_disabled_copy_routes_no_codex_seat_id(self):
        """Codex off (DISABLED_POLICY): neither dedicated route is a route."""
        ids = ["seat-lead-codex", "seat-builder-codex"]
        self.assertEqual(self.harness_under(DISABLED_POLICY, *ids), [None, None])

    def test_a_dedicated_route_reads_codex_effort_from_codex_when_enabled(self):
        got = run_calls([{"fn": "withEffort", "args": [seat("seat-builder-codex"), "xhigh"]}], self.enabled)[0]
        self.assertEqual(got["ok"]["options"], [{"id": "reasoningEffort", "value": "xhigh"}])

    def test_loading_a_table_with_the_dedicated_routes_on_their_own_seats_succeeds(self):
        models = models_with(lead="seat-lead-codex", builder="seat-builder-codex")
        self.assertEqual(load_with(models, self.enabled), {"ok": True})

    def test_loading_refuses_a_dedicated_route_on_a_seat_that_is_not_its_own(self):
        """builder_small, planner, a reviewer, main and coordinator may not point at either dedicated route."""
        cases = {"builder_small": "seat-builder-codex", "planner": "seat-lead-codex", "main": "seat-lead-codex",
                 "coordinator": "seat-builder-codex", "scout": "seat-builder-codex"}
        for key, instance in cases.items():
            with self.subTest(seat=key, instance=instance):
                got = load_with(models_with(**{key: instance}), self.enabled)
                self.assertIn("throws", got, "a wrong-role route must refuse the table")

    def test_loading_refuses_a_reviewer_on_a_dedicated_route(self):
        models = models_with()
        models["reviewers"][0]["instanceId"] = "seat-lead-codex"
        self.assertIn("throws", load_with(models, self.enabled))

    def test_loading_refuses_a_dedicated_route_while_codex_is_disabled(self):
        self.assertIn("throws", load_with(models_with(lead="seat-lead-codex"), DISABLED_POLICY))

    def test_loading_refuses_a_retired_codex_seat_id_on_any_seat(self):
        self.assertIn("throws", load_with(models_with(lead="codex-seat-lead"), self.enabled))
        self.assertIn("throws", load_with(models_with(lead="codex-seat-lead"), DISABLED_POLICY))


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
        # Test-edit (AGENT-41 run 4, Slice 3): with no policy there are no seat names, so seat-lead is not a Claude seat (fail closed). Before
        # this, seat-* read as claude for any policy.
        self.assertEqual([r.get("ok") for r in got], [None, None, None, None, None])
        self.assertNotIn("throws", json.dumps(got))

    def test_withEffort_still_refuses_when_the_policy_is_missing(self):
        missing = Path("/nonexistent-run3-seats/seats.json")
        got = run_calls([{"fn": "withEffort", "args": [seat("seat-lead", ("effort", "high")), "high"]}], missing)
        self.assertIn("which has no effort option", got[0]["throws"])


if __name__ == "__main__":
    unittest.main()
