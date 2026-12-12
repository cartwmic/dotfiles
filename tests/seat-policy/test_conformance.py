"""Conformance suite for the seat policy (dot_local/share/agent-harness/seats/seats.json, version 2; contract: seats/CONTRACT.md).

One data file says what every seat is, in harness-neutral fields. This suite holds each part to it:
  - the conformance matrix: every policy item x every harness (claude, antigravity, pi, codex, cursor) has a state; a `limit` names a doc and a test on disk;
  - the Claude Code adapter (.chezmoitemplates/fleet_seat) renders each seat file's model, advisor, denies and CLAUDE.md exclusion from it;
  - the T3 instance table (dot_t3/private_userdata/modify_private_settings.json.tmpl) and the coordinator seat file hold the compaction windows, MCP files and advisor
    switches that the policy says (temporary duplication until run 3, pinned here);
  - the Pi adapter (.chezmoitemplates/pi_settings_desired) renders the default model, the subagent model and the thinking levels from it;
The validator is dot_local/share/agent-harness/seats/seat_policy.py. Which model a seat runs is not in this policy: it is ~/.config/agent-harness/seat-models.json (tests/seat-models).

Every run appends one JSONL record to $SEAT_POLICY_CONFORMANCE_LOG (default ~/.local/state/agent-harness/seat-policy-conformance.jsonl) and prints it on
stderr as `seat-policy-conformance: <json>`, pass or fail.

    python3 -m unittest discover -s tests/seat-policy -v
"""
import copy
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness/seats"))
sys.dont_write_bytecode = True
import seat_policy  # noqa: E402
import source_slice  # noqa: E402
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

SEATS_DIR = REPO / "dot_local/share/agent-harness/seats"
FOUR_TOOLS = ["ListAgents", "ReportFindings", "ScheduleWakeup", "Workflow"]
# Read, not checked: a broken policy must still load so the suite can name what is wrong with it (PolicyDataTest checks it).
POLICY = seat_policy.load()
HARNESS_NAMES = ("claude", "antigravity", "pi", "codex", "cursor")
# seats.json no longer carries an Antigravity model (the Neon reviewer lives in seat-models.json). The tests that need one build this scratch model.
SCRATCH_ANTIGRAVITY = "scratch-antigravity-high"


def with_scratch_antigravity(policy):
    """A copy of the policy with one Antigravity model, under its own instance."""
    p = copy.deepcopy(policy)
    p["models"][SCRATCH_ANTIGRAVITY] = {"label": "Scratch Antigravity high", "harness": "antigravity", "instance": "antigravity", "model": "scratch-antigravity", "effort": "high"}
    return p
PROFILES = {"personal": "personal", "axon-work-computer": "work"}


def chezmoi_render(text, profile, extra_data=None):
    """Render a template text with the real chezmoi, as the profile, in an empty home (no hooks from the developer's own config)."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("{}\n")
        data = {"profile": profile, **(WORK_DATA if profile == "axon-work-computer" else {}), **(extra_data or {})}
        r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config), "--config-format", "yaml", "--destination", str(home),
                            "execute-template", "--override-data", json.dumps(data)],
                           input=text, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)
    assert r.returncode == 0, r.stderr
    return r.stdout


_CACHE = {}


def cached(key, text, profile, extra_data=None):
    """Each distinct render runs once per process: the suite renders the same templates from many tests."""
    if key not in _CACHE:
        _CACHE[key] = chezmoi_render(text, profile, extra_data)
    return _CACHE[key]


def seat_file(seat, profile="personal"):
    text = '{{ includeTemplate "fleet_seat" (dict "seat" "%s" "ctx" .) }}' % seat
    return json.loads(cached(("seat", seat, profile), text, profile))


def pi_settings(profile):
    text = (REPO / ".chezmoitemplates/pi_settings_desired").read_text(encoding="utf-8")
    return json.loads(cached(("pi", profile), text, profile))


def broken(change):
    """A copy of the real policy with `change(copy)` applied, and the problems the validator finds in it."""
    p = copy.deepcopy(POLICY)
    change(p)
    return seat_policy.validate(p)


def claude_seats(policy=POLICY):
    return seat_policy.claude_seats(policy)


class LoggingTestSuite(unittest.TestSuite):
    """Runs the suite, then logs one record of what happened (outcome, counts, suite time, cells by state)."""

    def run(self, result, debug=False):
        started = time.monotonic()
        before = (result.testsRun, len(result.failures), len(result.errors), len(result.skipped))
        result = super().run(result, debug)
        failed = [str(t) for t, _ in result.failures + result.errors]
        record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": os.environ.get("SEAT_POLICY_RUN_ID") or str(uuid.uuid4()),
                  "action": "conformance", "outcome": "failed" if failed else "ok",
                  "tests_run": result.testsRun - before[0], "failures": len(result.failures) - before[1], "errors": len(result.errors) - before[2],
                  "skipped": len(result.skipped) - before[3], "duration_ms": round((time.monotonic() - started) * 1000),
                  **seat_policy.conformance_summary(POLICY), "failed_tests": failed, "problems": seat_policy.validate(POLICY)}
        line = json.dumps(record)
        print("seat-policy-conformance: " + line, file=sys.stderr)
        log = Path(os.environ.get("SEAT_POLICY_CONFORMANCE_LOG") or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
                                                                                  "agent-harness", "seat-policy-conformance.jsonl"))
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass  # a log that cannot be written does not change the result
        return result


def load_tests(loader, standard_tests, pattern):
    suite = LoggingTestSuite()
    suite.addTests(standard_tests)
    return suite


class PolicyDataTest(unittest.TestCase):
    def test_the_real_file_is_sound(self):
        self.assertEqual(seat_policy.validate(POLICY), [])
        self.assertEqual(seat_policy.check(), POLICY)  # check() returns the policy, and raises on a bad one

    def test_empty_or_missing_models_section_is_reported(self):
        for what, change in {"empty models": lambda p: p.update(models={}),
                             "missing models": lambda p: p.pop("models")}.items():
            with self.subTest(what):
                self.assertIn("models must be a non-empty object", broken(change))

    def test_every_playbook_exists_or_says_why_not(self):
        for name, seat in POLICY["seats"].items():
            if "variant_of" in seat:
                continue
            playbook = seat["playbook"]
            self.assertTrue(playbook.startswith("none: ") or (SEATS_DIR / playbook).is_file(), (name, playbook))

    def test_every_model_reference_is_a_catalog_key_or_says_why_not(self):
        for name, seat in POLICY["seats"].items():
            if "model" in seat:
                self.assertTrue(seat["model"] in POLICY["models"] or seat["model"].startswith("unset: "), name)
            self.assertFalse("extra_reviewers" in seat or "reviewer_name" in seat, name)  # the reviewers are in the seat models file

    def test_a_model_and_effort_appear_once(self):
        triples = [(m["harness"], m["model"], m["effort"]) for m in POLICY["models"].values()]
        self.assertEqual(len(triples), len(set(triples)))
        # seats point at one catalog entry, they do not retype it: builder, builder_small and scout share Haiku; coordinator and planner share Neon; lead is Sonnet
        self.assertEqual({POLICY["seats"][s]["model"] for s in ("builder", "builder_small", "scout")}, {"haiku-xhigh"})
        self.assertNotIn("model", POLICY["seats"]["lead"])  # the seats that run no model in this file name none

    def test_the_validator_refuses_each_kind_of_mistake(self):
        cases = {
            "a duplicate model and effort": lambda p: p["models"].update({"again": dict(p["models"]["opus-medium"])}),
            "a seat model that is not in the catalog": lambda p: p["seats"]["lead"].update(model="nope"),
            "a missing playbook": lambda p: p["seats"]["lead"].update(playbook="nope.md"),
            "a playbook with no reason": lambda p: p["seats"]["lead"].update(playbook=""),
            "an unknown capability": lambda p: p["seats"]["lead"].update(capability="boss"),
            "an unset model with no reason": lambda p: p["seats"]["computer"].update(model="unset:"),
            "a Pi thinking level for a model with no provider on that side": lambda p: p["pi"]["thinkingLevels"]["work"].append("gpt-sol-high"),
            "a Pi default that is not in the catalog": lambda p: p["pi"].update(defaultModel="nope"),
            "a variant of a seat that does not exist": lambda p: p["seats"]["builder_small"].update(variant_of="nope"),
            "an advisor model that is not in the catalog": lambda p: p["seats"]["builder"]["advisor"].update(model="nope"),
            "an advisor model with the advisor off": lambda p: p["seats"]["lead"]["advisor"].update(model="opus-medium"),
            "a skills block without its list": lambda p: p["seats"]["lead"].update(skills={}),
            "a v1 Claude block": lambda p: p["seats"]["lead"].update(claude={"skills_keep": [], "deny_extra": []}),
            "a wrong version": lambda p: p.update(version=1),
            "a model with no harness": lambda p: p["models"]["opus-medium"].update(harness="vim"),
            "a Pi provider block with no provider": lambda p: p["models"]["opus-medium"].update(pi={"providers": {}}),
            "an extra reviewer list, which was removed": lambda p: p["seats"]["reviewer"].update(extra_reviewers=[{"name": "neon", "model": SCRATCH_ANTIGRAVITY}]),
            "a reviewer name on a seat, which was removed": lambda p: p["seats"]["reviewer"].update(reviewer_name="opus"),
            "a seat that names a model and no instance": lambda p: p["seats"]["lead"].update(model="sonnet-high"),
            "an Antigravity model with no instance": lambda p: p["models"].update({SCRATCH_ANTIGRAVITY: {"label": "Scratch Antigravity high", "harness": "antigravity", "model": "scratch-antigravity", "effort": "high"}}),
            "an instance on a model that is not on Antigravity": lambda p: p["models"]["opus-medium"].update(instance="coordinator"),
            "a model with the v1 option key": lambda p: p["models"]["opus-medium"].update(option={"id": "effort", "value": "medium"}),
            "a model effort that is not a level": lambda p: p["models"]["opus-medium"].update(effort="max"),
            "a harness with no effort option": lambda p: p["harnesses"]["pi"].update(effort_option=None),
            "a codex effort option that is blank": lambda p: p["harnesses"]["codex"].update(effort_option=" "),
            "a harness block with an extra key": lambda p: p["harnesses"]["claude"].update(extra=1),
            "a harness that is not listed": lambda p: p["harnesses"].pop("cursor"),
            "a policy item that is not unique": lambda p: p["policy_items"].append("effort"),
            "a required policy item that is missing": lambda p: p["policy_items"].remove("effort"),
            "a tool class with no description": lambda p: p["tool_classes"]["artifact"].update(description=""),
            "a tool class with no Claude tools": lambda p: p["tool_classes"]["artifact"]["harnesses"].update(claude=[]),
            "a tool class for a harness that does not exist": lambda p: p["tool_classes"]["artifact"]["harnesses"].update(vim=["x"]),
            "an MCP scope with a duplicate server": lambda p: p["mcp_scopes"]["standard"].update(servers=["plane", "plane"]),
            "an MCP scope with no file": lambda p: p["mcp_scopes"]["standard"]["harnesses"]["claude"].update(file=""),
            "a deny list with an unknown class": lambda p: p["seats"]["lead"].update(deny_tool_classes=["nope"]),
            "a deny list that repeats a class": lambda p: p["seats"]["lead"].update(deny_tool_classes=["artifact", "artifact"]),
            "an MCP scope that is not in the catalog": lambda p: p["seats"]["lead"].update(mcp_scope="nope"),
            "a compaction window that is a boolean": lambda p: p["seats"]["lead"].update(compaction_window=True),
            "a compaction window that is not positive": lambda p: p["seats"]["lead"].update(compaction_window=0),
            "instructions that are not full or worker": lambda p: p["seats"]["lead"].update(instructions="half"),
            "an advisor with no enabled flag": lambda p: p["seats"]["lead"].update(advisor={"model": "opus-medium"}),
            "a seat harness key that is not a harness": lambda p: p["seats"]["scout"].update(harnesses={"vim": {}}),
            "a seat harness value that is not a dict": lambda p: p["seats"]["scout"].update(harnesses={"claude": True}),
            "a seat harness key that is not allowed for that harness": lambda p: p["seats"]["scout"]["harnesses"]["claude"].update(extra=True),
            "a seat harness flag that is not a boolean": lambda p: p["seats"]["scout"]["harnesses"]["claude"].update(seat_default_model="yes"),
            "a default model on a seat with no model": lambda p: p["seats"]["computer"].update(harnesses={"claude": {"seat_default_model": True}}),
            "a seat that still carries a Claude block": lambda p: p["seats"]["scout"].update(claude={}),
            "a model entry that is not an object": lambda p: p["models"].update(bad="x"),
            "a seat with a blank instance": lambda p: p["seats"]["lead"].update(instance=""),
            "a seat entry that is not an object": lambda p: p["seats"].update(lead="lead"),
            "a native_deny that is not a boolean": lambda p: p["harnesses"]["claude"].update(native_deny="yes"),
            "an allow list with an unknown class": lambda p: p["seats"]["scout"].update(allow_tool_classes=["nope"]),
            "an empty allow list": lambda p: p["seats"]["scout"].update(allow_tool_classes=[]),
            "an allow class that is also denied": lambda p: p["seats"]["scout"].update(allow_tool_classes=["read", "artifact"]),
            "a tool name in two classes for Claude": lambda p: p["tool_classes"]["shell"]["harnesses"]["claude"].append("Read"),
            "a tool class with no Claude list": lambda p: p["tool_classes"]["shell"]["harnesses"].pop("claude"),
            "a Pi tool list that repeats a name": lambda p: p["tool_classes"]["shell"]["harnesses"].update(pi=["Bash", "Bash"]),
        }
        for what, change in cases.items():
            with self.subTest(what):
                self.assertTrue(broken(change), what)
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.check({"version": 1})

    def test_the_kernel_resolves_variants_and_takes_optional_non_claude_lists(self):
        # a class with no Pi list is fine (non-Claude lists are optional); a variant resolves to its base seat; unknown seats resolve to None
        p = copy.deepcopy(POLICY)
        p["tool_classes"]["shell"]["harnesses"].pop("pi", None)
        self.assertEqual(seat_policy.validate(p), [])
        self.assertEqual(seat_policy.resolve_seat(POLICY, "builder_small"), "builder")
        self.assertEqual(seat_policy.resolve_seat(POLICY, "builder"), "builder")
        self.assertIsNone(seat_policy.resolve_seat(POLICY, "nobody"))
        self.assertEqual(seat_policy.tool_class(POLICY, "Read"), "read")
        self.assertIsNone(seat_policy.tool_class(POLICY, "NoSuchTool"))
        self.assertEqual(seat_policy.decide(POLICY, "scout", "claude", "Read")[0], "allow")
        self.assertEqual(seat_policy.decide(POLICY, "scout", "claude", "NoSuchTool")[0], "deny")
        self.assertEqual(seat_policy.validate([]), ["seats.json must be a JSON object"])

    def test_project_names_what_each_harness_runs(self):
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.project("vim", "lead")
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.project("claude", "nobody")
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.project("claude", "lead", profile="mars")
        self.assertEqual(seat_policy.project("pi", "builder_small", "axon-work-computer"), {"model": "anthropic/claude-haiku-5-5"})
        self.assertEqual(seat_policy.project("pi", "builder_small", "personal"), {"model": "claude-compat/claude-haiku-5-5"})
        self.assertEqual(seat_policy.project("claude", "builder_small")["instanceId"], "seat-builder")
        self.assertTrue(seat_policy.project("claude", "computer").startswith("unsupported: "))
        self.assertTrue(seat_policy.project("claude", "lead").startswith("unsupported: no model in seats.json"))
        self.assertTrue(seat_policy.project("antigravity", "builder").startswith("unsupported: the seat runs claude"))
        self.assertTrue(seat_policy.project("claude", "coordinator").startswith("unsupported: no model in seats.json"))
        self.assertNotIn("cross-review", seat_policy.project("antigravity", "builder"))

    def test_the_coordinator_planner_and_reviewer_name_no_model_here_on_any_harness(self):
        for seat in ("coordinator", "planner", "reviewer", "lead", "computer", "homelab-chat"):
            for harness in seat_policy.HARNESSES:
                got = seat_policy.project(harness, seat)
                self.assertEqual(got, "unsupported: no model in seats.json (the seat's model is in the seat models file)", (seat, harness))

    def test_a_seat_with_a_model_but_no_instance_is_unsupported_on_claude_not_a_crash(self):
        p = copy.deepcopy(POLICY)
        p["seats"]["scout"].pop("instance")
        self.assertEqual(seat_policy.project("claude", "scout", policy=p), "unsupported: no instance in seats.json")
        self.assertEqual(seat_policy.project("claude", "scout", policy=POLICY)["instanceId"], "seat-scout")

    def test_a_seat_that_is_not_run_by_a_harness_says_so(self):
        # no empty answer: a harness a seat does not run gets "unsupported: <reason>"
        for seat in POLICY["seats"]:
            for harness in seat_policy.HARNESSES:
                for profile in PROFILES:
                    got = seat_policy.project(harness, seat, profile)
                    self.assertTrue(isinstance(got, dict) and got.get("model") or (isinstance(got, str) and got.startswith("unsupported: ") and len(got) > 14), (seat, harness, profile, got))

    def test_the_claude_seat_list_and_the_deny_lists_are_the_policys(self):
        self.assertEqual(seat_policy.claude_seats(POLICY), ["coordinator", "lead", "planner", "builder", "reviewer", "computer", "scout", "homelab-chat"])
        self.assertEqual(seat_policy.claude_deny(POLICY, "scout")[:5], ["Artifact", "ListAgents", "ReportFindings", "ScheduleWakeup", "Workflow"])
        self.assertEqual(seat_policy.claude_deny(POLICY, "homelab-chat"), ["Artifact"])
        self.assertEqual(seat_policy.claude_deny(POLICY, "coordinator")[-3:], ["AskUserQuestion", "Edit", "Write"])
        self.assertEqual(seat_policy.claude_deny(POLICY, "scout")[-11:], ["Edit", "Write", "NotebookEdit", "EnterWorktree", "ExitWorktree", "CronCreate",
                                                                        "CronDelete", "SendMessage", "TaskStop", "DesignSync", "mcp__t3-code"])
        self.assertFalse(seat_policy.has_claude_seat_file(POLICY["seats"]["builder_small"]))
        flagged = copy.deepcopy(POLICY)
        flagged["seats"]["lead"]["harnesses"] = {"claude": {"seat_file": False}}
        self.assertFalse(seat_policy.has_claude_seat_file(flagged["seats"]["lead"]))
        self.assertNotIn("lead", seat_policy.claude_seats(flagged))


class ConformanceMatrixTest(unittest.TestCase):
    """Policy item x harness: every cell has a state, a limit has a doc and a test on disk, and no harness gains an item the others lack."""

    def test_every_harness_has_every_policy_item_and_nothing_else(self):
        items = set(POLICY["policy_items"])
        self.assertEqual(set(POLICY["conformance"]), set(HARNESS_NAMES))
        for harness in HARNESS_NAMES:
            self.assertEqual(set(POLICY["conformance"][harness]), items, harness)

    def test_claude_is_supported_and_the_other_harnesses_start_todo(self):
        for item in POLICY["policy_items"]:
            self.assertEqual(POLICY["conformance"]["claude"][item], {"state": "supported"}, item)
            for harness in HARNESS_NAMES[1:]:
                self.assertEqual(POLICY["conformance"][harness][item], {"state": "todo"}, (harness, item))

    def test_the_summary_counts_six_supported_and_twenty_four_todo(self):
        summary = seat_policy.conformance_summary(POLICY)
        self.assertEqual(summary["total_cells"], 30)
        self.assertEqual(summary["cells_by_state"], {"supported": 6, "limit": 0, "todo": 24})
        self.assertEqual(summary["cells_by_harness"], {h: 6 for h in HARNESS_NAMES})

    def test_a_missing_cell_a_stateless_cell_and_an_undeclared_item_are_each_named(self):
        cases = {
            "conformance.codex.effort: missing cell": lambda p: p["conformance"]["codex"].pop("effort"),
            "conformance.pi.advisor needs a state": lambda p: p["conformance"]["pi"].update(advisor={}),
            "conformance.cursor.extra_item: item not listed in policy_items": lambda p: p["conformance"]["cursor"].update(extra_item={"state": "todo"}),
            "conformance.claude.extra_item: missing cell": lambda p: (p["policy_items"].append("extra_item"),
                                                                      p["conformance"]["cursor"].update(extra_item={"state": "todo"})),
            "conformance must have exactly the harnesses": lambda p: p["conformance"].pop("cursor"),
            "conformance.pi must be an object": lambda p: p["conformance"].update(pi=[]),
            "conformance.pi.effort: todo takes no doc or test": lambda p: p["conformance"]["pi"]["effort"].update(doc="README.md"),
            "policy_items must be unique": lambda p: p.update(policy_items=p["policy_items"] + ["effort"]),
        }
        for want, change in cases.items():
            with self.subTest(want):
                problems = broken(change)
                self.assertTrue(any(want in problem for problem in problems), (want, problems))

    def test_a_limit_needs_a_doc_and_a_test_that_exist(self):
        def limit(doc, test):
            return lambda p: p["conformance"]["pi"].update(advisor={"state": "limit", "doc": doc, "test": test})
        real = {"doc": "dot_local/share/agent-harness/seats/CONTRACT.md", "test": "tests/seat-policy/test_conformance.py"}
        self.assertEqual(broken(limit(**real)), [])
        self.assertTrue(any("docs/does-not-exist.md" in p for p in broken(limit("docs/does-not-exist.md", real["test"]))))
        self.assertTrue(any("tests/nope.py" in p for p in broken(limit(real["doc"], "tests/nope.py"))))
        self.assertTrue(any("must be a relative path" in p for p in broken(limit("/etc/passwd", real["test"]))))
        self.assertTrue(any("must be a relative path" in p for p in broken(limit("../secrets.md", real["test"]))))
        self.assertTrue(any("must be a relative path" in p for p in broken(limit("", real["test"]))))
        self.assertTrue(any("exactly state, doc and test" in p for p in broken(lambda p: p["conformance"]["pi"].update(advisor={"state": "limit", "doc": real["doc"]}))))

    def test_without_a_checkout_a_limit_is_only_checked_for_its_syntax(self):
        p = copy.deepcopy(POLICY)
        p["conformance"]["pi"]["advisor"] = {"state": "limit", "doc": "docs/does-not-exist.md", "test": "tests/nope.py"}
        self.assertEqual(seat_policy.validate(p, repo_root=None), [])
        self.assertTrue(seat_policy.validate(p, repo_root=REPO))
        p["conformance"]["pi"]["advisor"]["doc"] = "../escape.md"
        self.assertTrue(seat_policy.validate(p, repo_root=None))

    def test_a_harness_with_an_unknown_option_block_is_refused(self):
        self.assertTrue(broken(lambda p: p["harnesses"].update(pi={"effort_option": "thinking", "extra": 1})))
        self.assertTrue(broken(lambda p: p["harnesses"].update(claude={"effort_option": None})))


class ProjectionTest(unittest.TestCase):
    def test_codex_and_cursor_project_their_own_models_without_a_claude_instance(self):
        p = copy.deepcopy(POLICY)
        p["models"]["codex-test"] = {"label": "Codex test", "harness": "codex", "model": "gpt-test", "effort": "high"}
        p["seats"]["scout"]["model"] = "codex-test"
        # codex's option is reasoningEffort (probed, t3_adapters run 3), so its projection carries the option too.
        self.assertEqual(seat_policy.project("codex", "scout", policy=p), {"label": "Codex test", "model": "gpt-test", "effort": "high", "options": [{"id": "reasoningEffort", "value": "high"}]})
        self.assertTrue(seat_policy.project("cursor", "scout", policy=p).startswith("unsupported: the seat runs codex"))
        self.assertTrue(seat_policy.project("claude", "scout", policy=p).startswith("unsupported: the seat runs codex"))
        p["harnesses"]["codex"]["effort_option"] = "reasoning"
        self.assertEqual(seat_policy.project("codex", "scout", policy=p)["options"], [{"id": "reasoning", "value": "high"}])
        p["models"]["cursor-test"] = {"label": "Cursor test", "harness": "cursor", "model": "cursor-model", "effort": "low"}
        p["seats"]["scout"]["model"] = "cursor-test"
        self.assertEqual(seat_policy.project("cursor", "scout", policy=p), {"label": "Cursor test", "model": "cursor-model", "effort": "low"})
        self.assertEqual(seat_policy.validate(p), [])


    def test_the_seat_file_refuses_extra_reviewers_and_no_launch_from_the_deleted_table_survives(self):
        # The extra reviewers the old seat table fed are refused by the validator, and nothing launches a harness from the models table any more.
        problems = broken(lambda p: p["seats"]["reviewer"].update(extra_reviewers=[{"name": "neon", "model": "gemini-4-neon"}]))
        self.assertTrue(any("extra_reviewers" in x for x in problems), problems)
        self.assertFalse(hasattr(seat_policy, "_run_harness"))
        self.assertFalse(hasattr(seat_policy, "seat_models"))

    def test_an_antigravity_projection_names_no_extra_reviewers(self):
        # The old projection listed extra reviewers as a cross-review entry. A seat's antigravity entry is its own instance, with or without that list.
        antigravity = SCRATCH_ANTIGRAVITY
        plain = with_scratch_antigravity(POLICY)
        plain["seats"]["scout"]["model"] = antigravity
        with_extras = copy.deepcopy(plain)
        with_extras["seats"]["scout"]["extra_reviewers"] = [{"name": "neon", "model": antigravity, "instance": "x"}]
        got = seat_policy.project("antigravity", "scout", policy=with_extras)
        self.assertNotIn("cross-review", got)
        self.assertEqual(got, seat_policy.project("antigravity", "scout", policy=plain))

    def test_a_seat_on_another_harness_is_not_lent_an_antigravity_extra_reviewer(self):
        # The old projection let a seat with no antigravity model of its own borrow an extra reviewer on antigravity. Now the seat is unsupported there.
        antigravity = SCRATCH_ANTIGRAVITY
        with_extras = with_scratch_antigravity(POLICY)
        with_extras["seats"]["scout"]["extra_reviewers"] = [{"name": "neon", "model": antigravity}]
        self.assertEqual(seat_policy.project("antigravity", "scout", policy=with_extras), "unsupported: the seat runs claude")

class CommandLineAndLogTest(unittest.TestCase):
    """seat_policy.main: each argument shape, the exit code it returns and the record it logs."""

    def test_the_default_policy_is_ok_and_logs_to_the_state_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
                os.environ.pop("SEAT_POLICY_LOG", None)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(seat_policy.main([]), 0)
            record = json.loads((state / "agent-harness/seat-policy.jsonl").read_text().splitlines()[-1])
            self.assertEqual((record["outcome"], record["exit_code"], record["action"]), ("ok", 0, "project"))
            self.assertEqual(record["cells_by_state"], {"supported": 6, "limit": 0, "todo": 24})

    def test_a_named_good_policy_is_ok_and_a_bad_one_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log.jsonl"
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps(POLICY))
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"version": 1}')
            notjson = Path(tmp) / "notjson.json"
            notjson.write_text("{")
            with mock.patch.dict(os.environ, {"SEAT_POLICY_LOG": str(log)}), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(seat_policy.main(["--policy", str(good)]), 0)
                self.assertEqual(seat_policy.main(["--policy", str(bad)]), 1)
                self.assertEqual(seat_policy.main(["--policy", str(Path(tmp) / "missing.json")]), 1)
                self.assertEqual(seat_policy.main(["--policy", str(notjson)]), 1)
                self.assertEqual(seat_policy.main(["--nope"]), 2)
                self.assertEqual(seat_policy.main(["--policy"]), 2)
            outcomes = [(r["outcome"], r["exit_code"]) for r in map(json.loads, log.read_text().splitlines())]
            self.assertEqual(outcomes, [("ok", 0), ("refused", 1), ("refused", 1), ("refused", 1), ("refused", 2), ("refused", 2)])

    def test_running_as_a_program_exits_non_zero_on_a_refused_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"version": 1}\n', encoding="utf-8")
            log = Path(tmp) / "seat-policy.jsonl"
            env = {**os.environ, "SEAT_POLICY_LOG": str(log)}
            r = subprocess.run([sys.executable, str(REPO / "dot_local/share/agent-harness/seats/seat_policy.py"), "--policy", str(bad)],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("seat_policy:", r.stderr)
            record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual((record["outcome"], record["exit_code"]), ("refused", 1))

    def test_a_log_that_cannot_be_written_does_not_change_the_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("not a folder")
            with mock.patch.dict(os.environ, {"SEAT_POLICY_LOG": str(blocker / "log.jsonl")}), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(seat_policy.main([]), 0)

    def test_the_log_path_follows_the_environment(self):
        with mock.patch.dict(os.environ, {"SEAT_POLICY_LOG": "/tmp/x.jsonl"}):
            self.assertEqual(seat_policy.log_path(), Path("/tmp/x.jsonl"))
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/tmp/state"}):
            os.environ.pop("SEAT_POLICY_LOG", None)
            self.assertEqual(seat_policy.log_path(), Path("/tmp/state/agent-harness/seat-policy.jsonl"))
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("SEAT_POLICY_LOG", None)
            os.environ.pop("XDG_STATE_HOME", None)
            self.assertEqual(seat_policy.log_path(), Path(os.path.expanduser("~")) / ".local/state/agent-harness/seat-policy.jsonl")


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class ClaudeAdapterTest(unittest.TestCase):
    def test_each_seat_file_follows_the_policy(self):
        for seat in claude_seats():
            with self.subTest(seat):
                d = POLICY["seats"][seat]
                f = seat_file(seat)
                advisor = d["advisor"]
                self.assertEqual(f["permissions"]["deny"], seat_policy.claude_deny(POLICY, seat))
                self.assertEqual(f["env"], {"COORDINATOR_SEAT": seat})
                self.assertEqual("claudeMdExcludes" in f, d["instructions"] == "worker")
                self.assertEqual(f.get("advisorModel"), POLICY["models"][advisor["model"]]["model"] if advisor["enabled"] and "model" in advisor else None)
                if d.get("harnesses", {}).get("claude", {}).get("seat_default_model"):
                    m = POLICY["models"][d["model"]]
                    self.assertEqual((f["model"], f["modelSettings"]), (m["model"], {m["model"]: {"effortLevel": m["effort"]}}))
                else:
                    self.assertNotIn("model", f)
                # a kept skill is never turned off; the policy's keep-list is what the file leaves on
                self.assertEqual(set(d["skills"]["keep"]) & set(f["skillOverrides"]), set())

    def test_workflow_authoring_stays_listed_only_for_the_chat_seat(self):
        for seat in claude_seats():
            self.assertEqual("workflow-authoring" in seat_file(seat)["skillOverrides"], POLICY["seats"][seat]["capability"] != "chat", seat)

    def test_the_lead_seat_file_leaves_reading_review_on(self):
        # the lead runs reading reviews; a skill "off" in skillOverrides cannot be loaded with the Skill tool
        for profile in ("personal", "axon-work-computer"):
            self.assertNotIn("reading-review", seat_file("lead", profile)["skillOverrides"], profile)
            # discovery works, and the coordinator (which only routes) stays without it
            self.assertEqual(seat_file("coordinator", profile)["skillOverrides"].get("reading-review"), "off", profile)

    def test_the_work_profile_renders_the_same_seat_files(self):
        for seat in claude_seats():
            self.assertEqual(seat_file(seat, "axon-work-computer")["permissions"]["deny"], seat_file(seat)["permissions"]["deny"], seat)

    def test_a_seat_with_no_claude_seat_file_is_refused(self):
        with self.assertRaises(AssertionError) as raised:
            chezmoi_render('{{ includeTemplate "fleet_seat" (dict "seat" "builder_small" "ctx" .) }}', "personal")
        self.assertIn("has no Claude Code seat file", str(raised.exception))
        with self.assertRaises(AssertionError) as raised:
            chezmoi_render('{{ includeTemplate "fleet_seat" (dict "seat" "nobody" "ctx" .) }}', "personal")
        self.assertIn("unknown seat", str(raised.exception))

    def test_the_other_model_ids_in_claude_settings_are_the_policys(self):
        # dot_claude/agents/reader.md (the read-only helper) runs the scout's model; the user-level default (dot_claude/modify_settings.json.tmpl) stays Opus 5.5 medium (the Coordinator seat moved to Antigravity, the Claude Code default did not)
        scout = seat_policy.project("claude", "scout")
        opus = POLICY["models"]["opus-medium"]
        coordinator = {"model": opus["model"], "options": [{"id": "effort", "value": opus["effort"]}]}
        self.assertIn("model: %s\n" % scout["model"], (REPO / "dot_claude/agents/reader.md").read_text())
        settings = (REPO / "dot_claude/modify_settings.json.tmpl").read_text()
        # the T3 instances (dot_t3/private_userdata/modify_private_settings.json.tmpl) point the sub-agents of the lead, builder and planner at the scout's model
        self.assertIn('"name" "CLAUDE_CODE_SUBAGENT_MODEL" "value" "%s"' % scout["model"], (REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text())
        self.assertIn('.model = "%s"' % coordinator["model"], settings)
        self.assertIn('.modelSettings["%s"].effortLevel //= "%s"' % (coordinator["model"], coordinator["options"][0]["value"]), settings)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class WiringPinTest(unittest.TestCase):
    """The Claude Code settings the policy's compaction window, advisor and MCP scope name, rendered and held to it.

    Temporary: seats.json holds a second copy of these facts until run 3 makes the T3 template and the MCP templates read it. Until then this pins both copies."""
    T3 = (REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text(encoding="utf-8")
    COORD = (REPO / "dot_claude/fleet/seat-coordinator.json.tmpl").read_text(encoding="utf-8")
    MCP = {"mcp": "dot_claude/fleet/mcp.json.tmpl", "mcp-computer": "dot_claude/fleet/mcp-computer.json.tmpl",
           "mcp-homelab-chat": "dot_claude/fleet/mcp-homelab-chat.json.tmpl", "mcp-scout": "dot_claude/fleet/mcp-scout.json.tmpl"}
    T3_SEATS = ("lead", "builder", "planner", "reviewer", "scout", "computer", "homelab-chat")

    def want_table(self):
        text = cached(("t3-personal-linux",), self.T3, "personal", {"chezmoi": {"os": "linux"}})
        m = re.search(r"^WANT='(.*)'$", text, re.M)
        self.assertIsNotNone(m, "no WANT line in the rendered T3 table")
        return json.loads(m.group(1))

    def test_the_t3_instances_hold_the_compaction_window_advisor_and_mcp_file_the_policy_names(self):
        want = self.want_table()
        for seat in self.T3_SEATS:
            d = POLICY["seats"][seat]
            config = want["seat-%s" % seat]["config"]
            self.assertEqual(config["autoCompactWindow"], str(d["compaction_window"]), seat)
            disabled = any(e["name"] == "CLAUDE_CODE_DISABLE_ADVISOR_TOOL" and e["value"] == "1" for e in want["seat-%s" % seat].get("environment", []))
            self.assertEqual(disabled, not d["advisor"]["enabled"], seat)
            mcp = POLICY["mcp_scopes"][d["mcp_scope"]]["harnesses"]["claude"]["file"]
            self.assertIn("--mcp-config ", config["launchArgs"], seat)
            self.assertTrue(config["launchArgs"].endswith("/%s.json" % mcp), (seat, config["launchArgs"]))

    def test_the_coordinator_window_is_the_policys_in_its_seat_file_and_the_t3_auto_compact_map(self):
        d = POLICY["seats"]["coordinator"]
        coord = json.loads(cached(("coordinator-seat-file",), self.COORD, "personal", {"chezmoi": {"os": "linux"}}))
        self.assertEqual(coord["autoCompactWindow"], d["compaction_window"])
        text = cached(("t3-personal-linux",), self.T3, "personal", {"chezmoi": {"os": "linux"}})
        windows = json.loads(re.search(r"^AUTO_COMPACT_WINDOWS='(.*)'$", text, re.M).group(1))
        self.assertEqual(windows["coordinator"], str(d["compaction_window"]))

    def test_each_mcp_file_serves_the_servers_its_scope_names(self):
        # one render per profile: every MCP file in a single template, each as a JSON member
        for profile, plane in (("personal", True), ("axon-work-computer", False)):
            with self.subTest(profile):
                body = ", ".join('"%s": {{ includeTemplate "%s" . }}' % (name, path) for name, path in self.MCP.items())
                extra = {"chezmoi": {"os": "linux"}} if profile == "personal" else None
                got = json.loads(cached(("mcp-batch", profile), "{" + body + "}", profile, extra))
                for name, scope in (("mcp", "standard"), ("mcp-computer", "computer"), ("mcp-homelab-chat", "memory-only"), ("mcp-scout", "none")):
                    want = set(POLICY["mcp_scopes"][scope]["servers"])
                    if not plane:
                        want.discard("plane")
                    keys = set(got[name]["mcpServers"])
                    self.assertTrue(keys <= set(POLICY["mcp_scopes"][scope]["servers"]), (name, keys))
                    self.assertEqual(keys, want, (profile, name))


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class PiAdapterTest(unittest.TestCase):
    def test_pi_defaults_and_thinking_levels_follow_the_policy(self):
        for profile, side in PROFILES.items():
            with self.subTest(profile):
                s = pi_settings(profile)
                default = POLICY["models"][POLICY["pi"]["defaultModel"]]
                self.assertEqual((s["defaultProvider"], s["defaultModel"]), (default["pi"]["providers"][side], default["model"]))
                want = {"%s/%s" % (POLICY["models"][k]["pi"]["providers"][side], POLICY["models"][k]["model"]): POLICY["models"][k]["effort"]
                        for k in POLICY["pi"]["thinkingLevels"][side]}
                self.assertEqual(s["modelThinkingLevels"], want)
                self.assertEqual(list(s["modelThinkingLevels"]), list(want))  # the order is part of the file
                if side == "personal":
                    sub = POLICY["models"][POLICY["pi"]["subagentModel"]["personal"]]
                    self.assertEqual(s["subagents"], {"defaultModel": "%s/%s" % (sub["pi"]["providers"]["personal"], sub["model"])})
                else:
                    self.assertEqual(s["subagents"], {"defaultModel": "work-glm/test-model", "disableThinking": True})  # machine data, not seat policy

    def test_every_pi_model_a_seat_uses_is_enabled(self):
        for profile in PROFILES:
            enabled = set(pi_settings(profile)["enabledModels"])
            with self.subTest(profile):
                for seat in POLICY["seats"]:
                    got = seat_policy.project("pi", seat, profile)
                    if isinstance(got, dict):
                        self.assertIn(got["model"], enabled, seat)
                for model in pi_settings(profile)["modelThinkingLevels"]:
                    self.assertIn(model, enabled)
                self.assertIn(pi_settings(profile)["subagents"]["defaultModel"], enabled)
                self.assertIn("%s/%s" % (pi_settings(profile)["defaultProvider"], pi_settings(profile)["defaultModel"]), enabled)

    def test_the_work_profile_has_no_glm_entry_in_thinking_levels(self):
        self.assertEqual(list(pi_settings("axon-work-computer")["modelThinkingLevels"]), ["anthropic/claude-opus-5-5"])
        self.assertNotIn("openrouter/z-ai/glm-5.3-flash", pi_settings("personal")["modelThinkingLevels"])


class DeployedCopyTest(unittest.TestCase):
    """The kernel run from a deployed copy: a seats folder with no checkout beside it, so REPO is None and `validate` checks no on-disk paths."""

    def deployed(self, tmp):
        dst = Path(tmp) / ".local/share/agent-harness/seats"
        shutil.copytree(SEATS_DIR, dst, ignore=shutil.ignore_patterns("__pycache__"))
        return dst / "seat_policy.py"

    def test_a_deployed_copy_runs_with_no_arguments_and_logs_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "seat-policy.jsonl"
            r = subprocess.run([sys.executable, str(self.deployed(tmp))], capture_output=True, text=True, env={**os.environ, "SEAT_POLICY_LOG": str(log)})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(log.read_text().splitlines()[-1])["outcome"], "ok")

    def test_a_limit_cell_with_missing_files_passes_deployed_and_fails_from_the_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = json.loads((SEATS_DIR / "seats.json").read_text(encoding="utf-8"))
            policy["conformance"]["pi"]["advisor"] = {"state": "limit", "doc": "docs/does-not-exist.md", "test": "tests/does-not-exist.py"}
            limit_policy = Path(tmp) / "limit-policy.json"
            limit_policy.write_text(json.dumps(policy), encoding="utf-8")
            log = Path(tmp) / "seat-policy.jsonl"
            env = {**os.environ, "SEAT_POLICY_LOG": str(log)}
            deployed = subprocess.run([sys.executable, str(self.deployed(tmp)), "--policy", str(limit_policy)], capture_output=True, text=True, env=env)
            self.assertEqual(deployed.returncode, 0, deployed.stderr)
            source = subprocess.run([sys.executable, str(REPO / "dot_local/share/agent-harness/seats/seat_policy.py"), "--policy", str(limit_policy)],
                                    capture_output=True, text=True, env=env)
            self.assertEqual(source.returncode, 1, source.stdout)
            self.assertIn("does not exist", source.stderr)

    def test_a_shallow_path_finds_no_checkout_and_does_not_crash(self):
        import importlib.util
        with tempfile.TemporaryDirectory() as tmp:  # the folder is shallow (under the root): the unguarded parents[3] would raise IndexError here
            shallow = Path(tmp) / "seat_policy.py"
            shutil.copy(SEATS_DIR / "seat_policy.py", shallow)
            spec = importlib.util.spec_from_file_location("shallow_seat_policy", shallow)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertIsNone(module.REPO)
            self.assertEqual(module.SEATS_DIR, str(Path(tmp)))  # the kernel keeps paths as strings (no pathlib import, for the hook's speed)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class RealDeployTest(unittest.TestCase):
    """chezmoi puts the kernel beside seats.json on personal and does not manage it on work. A throwaway config, HOME and destination; only the seats folder is applied."""

    def chezmoi(self, config, home, *args):
        return subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(config), "--config-format", "yaml", "--destination", str(home), *args],
                              capture_output=True, text=True, timeout=600, env=source_tree.chezmoi_env(home))

    def test_personal_deploys_the_kernel_and_the_deployed_copy_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home = tmp / "home"
            home.mkdir()
            config = tmp / "chezmoi.yaml"
            config.write_text("data:\n  profile: personal\n", encoding="utf-8")
            seats = home / ".local/share/agent-harness/seats"
            seats.mkdir(parents=True)  # chezmoi apply of a target needs its parent folders to exist
            applied = self.chezmoi(config, home, "apply", "--exclude=scripts,externals", str(seats))
            self.assertEqual(applied.returncode, 0, applied.stderr)
            log = tmp / "seat-policy.jsonl"
            r = subprocess.run([sys.executable, str(seats / "seat_policy.py")], capture_output=True, text=True, env={**os.environ, "SEAT_POLICY_LOG": str(log)})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(log.read_text().splitlines()[-1])["outcome"], "ok")

    def test_work_does_not_manage_the_kernel(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home = tmp / "home"
            home.mkdir()
            config = tmp / "chezmoi.yaml"
            config.write_text("data: " + json.dumps({"profile": "axon-work-computer", **WORK_DATA}) + "\n", encoding="utf-8")
            managed = self.chezmoi(config, home, "managed").stdout.split()
            self.assertTrue(managed, "chezmoi managed listed nothing on the work profile")
            self.assertNotIn(".local/share/agent-harness/seats/seat_policy.py", managed)

    # AGENT-41 run 2: the seat guard, the seat stop and the two payload mappers are the scout hook's files (plan check 1). Personal deploys them;
    # work does not manage the seats folder, so none of them lands there.
    GUARD_FILES = (".local/share/agent-harness/seats/seat_guard.py", ".local/share/agent-harness/seats/seat_stop.py",
                   ".local/share/agent-harness/seats/mappers/claude.py", ".local/share/agent-harness/seats/mappers/cursor.py")

    def test_personal_deploys_the_guard_stop_and_mapper_files_and_work_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            personal_home = tmp / "personal"
            personal_home.mkdir()
            personal_config = tmp / "personal.yaml"
            personal_config.write_text("data:\n  profile: personal\n", encoding="utf-8")
            managed = self.chezmoi(personal_config, personal_home, "managed").stdout.split()
            for rel in self.GUARD_FILES:
                self.assertIn(rel, managed, "personal does not manage %s" % rel)
            (personal_home / ".local/share/agent-harness/seats").mkdir(parents=True)  # chezmoi apply of a target needs its parent folders
            applied = self.chezmoi(personal_config, personal_home, "apply", "--exclude=scripts,externals",
                                   str(personal_home / ".local/share/agent-harness/seats"))
            self.assertEqual(applied.returncode, 0, applied.stderr)
            for rel in self.GUARD_FILES:
                self.assertTrue((personal_home / rel).is_file(), "personal apply did not write %s" % rel)
            work_home = tmp / "work"
            work_home.mkdir()
            work_config = tmp / "work.yaml"
            work_config.write_text("data: " + json.dumps({"profile": "axon-work-computer", **WORK_DATA}) + "\n", encoding="utf-8")
            work_managed = self.chezmoi(work_config, work_home, "managed").stdout.split()
            for rel in self.GUARD_FILES:
                self.assertNotIn(rel, work_managed, "work manages %s" % rel)


if __name__ == "__main__":
    unittest.main()
