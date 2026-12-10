"""Checks the top-level t3_adapters key of seats.json (AGENT-41 run 3).

seat_policy.validate() does not read t3_adapters (it allows unknown top-level keys and seat_policy.py is not edited here),
so these rules live in this file. Run directly: python3 tests/seat-policy/test_t3_adapters.py
"""

import copy
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import seat_policy  # noqa: E402

SEATS = REPO / "dot_local/share/agent-harness/seats/seats.json"
SEED = REPO / "dot_config/private_agent-harness/create_seat-models.json"
FIXTURES = REPO / "tests/t3-hub/fixtures/driver-models"
HARNESSES = ("claude", "antigravity", "pi", "codex", "cursor")
ENTRY_KEYS = {"enabled", "driver", "prefix", "os", "seat_env", "effort_values", "fast_reader_effort", "hidden_models"}
# The hand-made instance id each non-Claude harness uses in the seed file.
HAND_MADE = {"antigravity": "antigravity", "pi": "pi", "codex": "codex"}
PAYLOAD_EFFORTS = {"low", "medium", "high", "xhigh"}  # vouch's readerEffort payload schema


def load_seats():
    return json.loads(SEATS.read_text())


def seed_seat_models():
    seed = json.loads(SEED.read_text())
    rows = [v for k, v in seed.items() if k not in ("version", "reviewers")] + seed["reviewers"]
    return rows


def fixture_slugs(harness):
    return json.loads((FIXTURES / f"{harness}.json").read_text())["models"]


def harness_of_seed_instance(instance_id):
    if instance_id.startswith("seat-") or instance_id in ("coordinator", "claudeAgent", "claude-hub"):
        return "claude"
    return instance_id if instance_id in HAND_MADE else None


def adapter_problems(seats):
    block = seats.get("t3_adapters")
    if not isinstance(block, dict) or set(block) != set(HARNESSES):
        return ["t3_adapters must have exactly the keys %s" % ", ".join(HARNESSES)]
    problems = []
    for h in HARNESSES:
        e = block[h]
        if not isinstance(e, dict) or set(e) != ENTRY_KEYS:
            problems.append("%s: entry keys must be exactly %s" % (h, sorted(ENTRY_KEYS)))
            continue
        if e["enabled"] is not False:
            problems.append("%s: enabled must be false in this run (each adapter run flips its own flag)" % h)
        if e["driver"] is None:
            if e["prefix"] is not None or e["hidden_models"] or e["os"]:
                problems.append("%s: no driver means no prefix, no OS list and no hidden models" % h)
            # Claude (no driver) still carries the fast-reader value vouch reads; Cursor has no effort values and none.
            if e["effort_values"] and e["fast_reader_effort"] not in e["effort_values"]:
                problems.append("%s: fast_reader_effort must be one of effort_values" % h)
            if not e["effort_values"] and e["fast_reader_effort"] is not None:
                problems.append("%s: no effort values means no fast_reader_effort" % h)
            continue
        if not (isinstance(e["prefix"], str) and e["prefix"].endswith("-seat-")):
            problems.append("%s: prefix must end in -seat-" % h)
        if not e["os"] or not set(e["os"]) <= {"linux", "darwin"}:  # the names chezmoi gives .chezmoi.os, which the template compares against
            problems.append("%s: os must be a non-empty list of linux and darwin" % h)
        if e["seat_env"] not in ("T3_SEAT", "launch_arg"):
            problems.append("%s: seat_env must be T3_SEAT or launch_arg" % h)
        if not e["effort_values"] or e["fast_reader_effort"] not in e["effort_values"]:
            problems.append("%s: fast_reader_effort must be one of effort_values" % h)
        if e["fast_reader_effort"] not in PAYLOAD_EFFORTS:
            problems.append("%s: fast_reader_effort must be a vouch payload value" % h)
        if not e["hidden_models"]:
            problems.append("%s: hidden_models must not be empty" % h)
        missing = [m for m in fixture_slugs(h) if m not in e["hidden_models"]]
        if missing:
            problems.append("%s: hidden_models misses driver-models fixture entries %s" % (h, missing))
        for row in seed_seat_models():
            if harness_of_seed_instance(row["instanceId"]) == h and row["model"] not in e["hidden_models"]:
                problems.append("%s: hidden_models misses seed model %s" % (h, row["model"]))
    return problems


def broken(mutate):
    seats = load_seats()
    mutate(seats)
    return adapter_problems(seats)


class AdapterDataTest(unittest.TestCase):
    def test_the_real_block_is_sound_and_the_policy_still_validates(self):
        self.assertEqual(adapter_problems(load_seats()), [])
        self.assertEqual(seat_policy.validate(seat_policy.load()), [])

    def test_every_flag_is_off_in_this_run(self):
        block = load_seats()["t3_adapters"]
        self.assertEqual({h: block[h]["enabled"] for h in HARNESSES}, {h: False for h in HARNESSES})

    def test_claude_has_no_driver_or_prefix_so_its_hand_made_seats_stay_as_they_are(self):
        claude = load_seats()["t3_adapters"]["claude"]
        self.assertIsNone(claude["driver"])
        self.assertIsNone(claude["prefix"])
        self.assertEqual(claude["hidden_models"], [])

    def test_cursor_has_no_driver_so_it_makes_no_instance_and_names_the_limit(self):
        # The cursor driver is registered, but no installed cursor instance lists models (0 in its cache), so the
        # non-empty hidden-list rule cannot hold. Recorded in CONTRACT.md ("T3 adapters", Cursor). Cursor waits for its adapter run.
        cursor = load_seats()["t3_adapters"]["cursor"]
        self.assertIsNone(cursor["driver"])
        self.assertIsNone(cursor["prefix"])
        self.assertEqual(cursor["effort_values"], [])
        self.assertIsNone(cursor["fast_reader_effort"])

    def test_codex_effort_option_is_the_probed_reasoningEffort(self):
        self.assertEqual(load_seats()["harnesses"]["codex"]["effort_option"], "reasoningEffort")

    def test_an_unknown_key_inside_an_entry_is_refused(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["pi"].update(extra=1)))

    def test_an_os_name_chezmoi_never_sets_is_refused(self):
        # chezmoi reports macOS as "darwin"; "macos" would never match the template's gate
        self.assertTrue(broken(lambda s: s["t3_adapters"]["pi"].update(os=["macos"])))

    def test_an_entry_missing_a_key_is_refused(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["codex"].pop("hidden_models")))

    def test_a_flag_turned_on_is_refused_in_this_run(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["codex"].update(enabled=True)))

    def test_a_driver_with_an_empty_hidden_list_is_refused(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["pi"].update(hidden_models=[])))

    def test_a_hidden_list_missing_a_fixture_model_is_refused(self):
        def drop(s):
            s["t3_adapters"]["codex"]["hidden_models"].remove(fixture_slugs("codex")[0])

        self.assertTrue(any("fixture" in p for p in broken(drop)))

    def test_a_hidden_list_missing_the_neon_seat_model_is_refused(self):
        def drop(s):
            s["t3_adapters"]["antigravity"]["hidden_models"].remove("gemini-4-neon")

        self.assertTrue(any("seed model gemini-4-neon" in p for p in broken(drop)))

    def test_every_seed_seat_effort_is_allowed_on_its_harness(self):
        block = load_seats()["t3_adapters"]
        for row in seed_seat_models():
            h = harness_of_seed_instance(row["instanceId"])
            if h is None or h == "claude":
                continue  # Claude seats: checked by seat-models check and the Claude seat files
            values = [o["value"] for o in row["options"]]
            for v in values:
                self.assertIn(v, block[h]["effort_values"], "%s seat %s" % (h, row["model"]))

    def test_claude_effort_values_keep_builder_small_xhigh_and_fast_reader_high(self):
        claude = load_seats()["t3_adapters"]["claude"]
        self.assertIn("xhigh", claude["effort_values"])
        self.assertEqual(claude["fast_reader_effort"], "high")


if __name__ == "__main__":
    unittest.main()
