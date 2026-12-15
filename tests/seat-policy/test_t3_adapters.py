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
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness/seats"))
import seat_policy  # noqa: E402

SEATS = REPO / "dot_local/share/agent-harness/seats/seats.json"
SEED = REPO / "dot_config/private_agent-harness/create_seat-models.json"
FIXTURES = REPO / "tests/t3-hub/fixtures/driver-models"
HARNESSES = ("claude", "antigravity", "pi", "codex", "cursor")
ENTRY_KEYS = {"enabled", "driver", "prefix", "os", "seat_env", "effort_values", "fast_reader_effort", "hidden_models"}
OPTIONAL_KEYS = {"effort_values_by_model"}  # Claude only: its effort values depend on the model that runs
CODEX_SEATS = ["lead", "builder"]  # the only dedicated Codex seats; codex alone carries the `seats` list (amended.md, Slice 2)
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


def by_model_problems(h, e):
    """effort_values_by_model: model slug -> the effort values the T3 driver lists for it (Claude: from ~/.t3/caches/claudeAgent.json,
    jq '[.models[] | {key: .slug, value: [.. | objects | select(.id? == "effort") | [.options[].id]][0]}] | from_entries').
    effort_values must be the intersection of the non-empty lists, so the harness-wide set never allows a value some model refuses."""
    m = e["effort_values_by_model"]
    if not isinstance(m, dict) or not all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in m.values()):
        return ["%s: effort_values_by_model must map model slugs to lists of effort values" % h]
    problems = []
    nonempty = [set(v) for v in m.values() if v]
    if not nonempty or set(e["effort_values"]) != set.intersection(*nonempty):
        problems.append("%s: effort_values must be the intersection of the per-model lists that are not empty" % h)
    for row in seed_seat_models():
        if harness_of_seed_instance(row["instanceId"]) == h and row["model"] not in m:
            problems.append("%s: effort_values_by_model misses seed model %s" % (h, row["model"]))
    return problems


def allowed_efforts(seats, harness, model):
    """The values withEffort allows for a seat on this harness and model (the per-model map when the harness has one)."""
    e = seats["t3_adapters"][harness]
    if "effort_values_by_model" in e:
        return set(e["effort_values_by_model"].get(model, []))
    return set(e["effort_values"])


def adapter_problems(seats):
    block = seats.get("t3_adapters")
    if not isinstance(block, dict) or set(block) != set(HARNESSES):
        return ["t3_adapters must have exactly the keys %s" % ", ".join(HARNESSES)]
    problems = []
    for h in HARNESSES:
        e = block[h]
        # Test-edit (AGENT-41 run 4, Slice 2): codex has instance_pattern and legacy_prefix in place of prefix, and its seats list.
        required = (ENTRY_KEYS - {"prefix"}) | {"instance_pattern", "legacy_prefix", "seats"} if h == "codex" else ENTRY_KEYS
        allowed = required | OPTIONAL_KEYS
        if not isinstance(e, dict) or not (required <= set(e) <= allowed):
            problems.append("%s: entry keys must be exactly %s, plus any of %s" % (h, sorted(required), sorted(allowed - required)))
            continue
        if h == "codex" and e.get("seats") != CODEX_SEATS:
            problems.append("codex: seats must be exactly %s" % CODEX_SEATS)
        if h == "claude" and "effort_values_by_model" not in e:
            problems.append("claude: effort_values_by_model is required (Claude's values depend on the model)")
        if "effort_values_by_model" in e:
            problems.extend(by_model_problems(h, e))
        if e["enabled"] is not (h == "codex"):
            problems.append("%s: enabled must be the approved value (codex on, the rest off)" % h)
        if e["driver"] is None:
            if e.get("prefix") is not None or e["hidden_models"] or e["os"]:
                problems.append("%s: no driver means no prefix, no OS list and no hidden models" % h)
            # Claude (no driver) still carries the fast-reader value vouch reads; Cursor has no effort values and none.
            if e["effort_values"] and e["fast_reader_effort"] not in e["effort_values"]:
                problems.append("%s: fast_reader_effort must be one of effort_values" % h)
            if not e["effort_values"] and e["fast_reader_effort"] is not None:
                problems.append("%s: no effort values means no fast_reader_effort" % h)
            continue
        if h == "codex":
            if e["instance_pattern"] != "seat-{seat}-codex":
                problems.append("codex: instance_pattern must be seat-{seat}-codex")
            if e["legacy_prefix"] != "codex-seat-":
                problems.append("codex: legacy_prefix must be codex-seat- (cleanup only)")
            if e["seat_env"] != ["T3_SEAT", "COORDINATOR_SEAT"]:
                problems.append("codex: seat_env must be T3_SEAT and COORDINATOR_SEAT, so both identities are set")
        else:
            if not (isinstance(e["prefix"], str) and e["prefix"].endswith("-seat-")):
                problems.append("%s: prefix must end in -seat-" % h)
        if not e["os"] or not set(e["os"]) <= {"linux", "darwin"}:  # the names chezmoi gives .chezmoi.os, which the template compares against
            problems.append("%s: os must be a non-empty list of linux and darwin" % h)
        seat_env = e["seat_env"]
        if h != "codex" and not (seat_env == "T3_SEAT" or (isinstance(seat_env, str) and seat_env.startswith("--") and " " not in seat_env)):
            problems.append("%s: seat_env must be T3_SEAT or a launch-argument flag such as --name" % h)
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

    def test_every_flag_has_its_approved_value(self):
        block = load_seats()["t3_adapters"]
        self.assertEqual({h: block[h]["enabled"] for h in HARNESSES}, {h: h == "codex" for h in HARNESSES})

    def test_claude_has_no_driver_or_prefix_so_its_hand_made_seats_stay_as_they_are(self):
        claude = load_seats()["t3_adapters"]["claude"]
        self.assertIsNone(claude["driver"])
        self.assertIsNone(claude["prefix"])
        self.assertEqual(claude["hidden_models"], [])

    def test_cursor_has_no_driver_so_it_makes_no_instance_and_names_the_limit(self):
        # The cursor driver is registered, but no installed cursor instance lists models (0 in its cache), so the
        # non-empty hidden-list rule cannot hold. Recorded in the run 3 PR body ("Decided in run 3"): Cursor is a tested limit until its adapter run.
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

    def test_codex_seats_must_be_exactly_lead_and_builder(self):
        for bad in (["lead"], ["lead", "builder", "scout"], ["Lead", "builder"], ["lead", "lead"], ["builder", "lead"], []):
            with self.subTest(seats=bad):
                self.assertTrue(broken(lambda s: s["t3_adapters"]["codex"].update(seats=bad)))

    def test_codex_without_a_seats_list_is_refused(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["codex"].pop("seats")))

    def test_a_seats_list_on_another_harness_is_refused(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["pi"].update(seats=["lead", "builder"])))

    def test_the_shipped_codex_seats_list_is_lead_and_builder(self):
        self.assertEqual(load_seats()["t3_adapters"]["codex"]["seats"], ["lead", "builder"])

    def test_codex_names_its_instances_by_pattern_with_both_seat_names_and_a_cleanup_prefix(self):
        """Test-edit (AGENT-41 run 4, Slice 2): codex replaces `prefix` with `instance_pattern` (seat-{seat}-codex), keeps the legacy
        codex-seat- prefix for cleanup only, and names both identities in seat_env (amended.md lines 86-87)."""
        codex = load_seats()["t3_adapters"]["codex"]
        self.assertEqual(codex["instance_pattern"], "seat-{seat}-codex")
        self.assertEqual(codex["legacy_prefix"], "codex-seat-")
        self.assertEqual(codex["seat_env"], ["T3_SEAT", "COORDINATOR_SEAT"])
        self.assertNotIn("prefix", codex)

    def test_codex_seat_env_that_drops_the_coordinator_seat_is_refused(self):
        def mutate(seats):
            seats["t3_adapters"]["codex"]["seat_env"] = ["T3_SEAT"]
        self.assertTrue(broken(mutate))

    def test_codex_pattern_without_the_seat_placeholder_is_refused(self):
        def mutate(seats):
            seats["t3_adapters"]["codex"]["instance_pattern"] = "seat-lead-codex"
        self.assertTrue(broken(mutate))

    def test_an_entry_missing_a_key_is_refused(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["codex"].pop("hidden_models")))

    def test_a_flag_off_its_approved_value_is_refused(self):
        self.assertTrue(broken(lambda s: s["t3_adapters"]["pi"].update(enabled=True)))
        self.assertTrue(broken(lambda s: s["t3_adapters"]["codex"].update(enabled=False)))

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

    def test_every_seed_seat_effort_is_allowed_on_its_seat_model(self):
        # Every seed seat must map to a known harness: an unmapped instance fails here, it is never skipped.
        seats = load_seats()
        for row in seed_seat_models():
            h = harness_of_seed_instance(row["instanceId"])
            self.assertIsNotNone(h, "seed seat %s names instance %s, which no harness maps" % (row["model"], row["instanceId"]))
            allowed = allowed_efforts(seats, h, row["model"])
            for o in row["options"]:
                if o["id"] == seats["harnesses"][h]["effort_option"]:
                    self.assertIn(o["value"], allowed, "%s seat %s" % (h, row["model"]))

    def test_claude_effort_is_checked_per_model_and_builder_small_xhigh_is_allowed(self):
        seats = load_seats()
        claude = seats["t3_adapters"]["claude"]
        self.assertEqual(claude["effort_values"], ["low", "medium", "high", "max"])
        self.assertIn("xhigh", claude["effort_values_by_model"]["claude-haiku-5-5"])  # builder_small's model
        self.assertNotIn("xhigh", claude["effort_values_by_model"]["claude-opus-4-5"])  # a model without it refuses xhigh
        self.assertEqual(allowed_efforts(seats, "claude", "claude-opus-4-5"), {"low", "medium", "high", "max"})
        self.assertEqual(allowed_efforts(seats, "claude", "claude-unlisted-9"), set())  # unlisted model allows nothing
        self.assertEqual(claude["fast_reader_effort"], "high")

    def test_a_claude_effort_map_that_is_not_the_intersection_is_refused(self):
        def widen(s):
            s["t3_adapters"]["claude"]["effort_values"].append("xhigh")

        self.assertTrue(any("intersection" in p for p in broken(widen)))

    def test_a_claude_effort_map_missing_a_seed_model_is_refused(self):
        self.assertTrue(any("misses seed model claude-haiku-5-5" in p for p in broken(lambda s: s["t3_adapters"]["claude"]["effort_values_by_model"].pop("claude-haiku-5-5"))))

    def test_claude_without_its_effort_map_is_refused(self):
        self.assertTrue(any("effort_values_by_model is required" in p for p in broken(lambda s: s["t3_adapters"]["claude"].pop("effort_values_by_model"))))


if __name__ == "__main__":
    unittest.main()
