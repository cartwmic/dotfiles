"""AGENT-41 run 4, decision #5801: the six binary launch checks, each proven from the sanitized evidence fixture for the exact pinned binary.

The fixture holds only event names, tool names, decisions, exit codes, source names and effect flags, copied from the saved probe and
collector records. Its "sources" name those records by sha256; the records themselves are not in the repository, so this test checks the
fixture's shape and rules, not the files. The four open checks (tool classes, server scope, skills, effort) are not proven here: they stay
OPEN with proof procedures in codex-capabilities.json. Offline: no Codex runs, no provider, no probe.

    python3 -m unittest discover -s tests/seat-policy -p "test_codex_launch_evidence.py" -v
"""
import copy
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEATS_DIR = ROOT / "dot_local" / "share" / "agent-harness" / "seats"
DIGEST = "84ca8a7c07da3efff57c517d4e7936b73c6297d6be744c2281acebcd48de82f8"
VERSION = "codex-cli 0.177.3"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / ("codex-launch-evidence-%s.json" % DIGEST)
SIX = frozenset({"shell_pre_tool_use", "patch_pre_tool_use", "mcp_pre_tool_use", "prompt_refuse", "stop_block", "session_start"})
OPEN_FOUR = frozenset({"tool_classes", "mcp_scope", "skills", "effort"})
HEX64 = re.compile(r"[0-9a-f]{64}")
TOOL_EVENTS_ALLOWED = ["PreToolUse:allow:0", "PostToolUse:allow:0"]
TOOL_EVENTS_DENIED = ["PreToolUse:deny:0"]
# Tool checks: the tool the saved records used, and the effect that must be true on an allowed call and false on a denied one.
TOOL_CHECKS = {
    "shell_pre_tool_use": ("Bash", "file_written"),
    "patch_pre_tool_use": ("apply_patch", "file_written"),
    "mcp_pre_tool_use": ("mcp__probe__echo", "output_echoes_marker"),
}
# Fixed checks: each case the check needs, with the exact events the saved records show for it.
FIXED_CHECKS = {
    "prompt_refuse": {"refused": ["UserPromptSubmit:refuse:2"]},
    "stop_block": {"blocked_then_allowed": ["Stop:block:2", "Stop:allow:0"]},
    "session_start": {"startup": ["SessionStart:allow:0:startup"], "resume": ["SessionStart:allow:0:resume"]},
}
ALLOWED_KEYS = ({"version", "binary_sha256", "binary_version", "sanitized", "sources", "checks", "tool", "events", "file_written",
                 "output_echoes_marker", "allowed", "denied", "refused", "blocked_then_allowed", "startup", "resume"}
                | set(TOOL_CHECKS) | set(FIXED_CHECKS))


def unsanitized(node):
    """How many keys or string values are outside the fixture's fields, or carry a path (a slash). The caller leaves out "sources"."""
    if isinstance(node, dict):
        return sum((0 if key in ALLOWED_KEYS else 1) + unsanitized(value) for key, value in node.items())
    if isinstance(node, list):
        return sum(unsanitized(value) for value in node)
    if isinstance(node, str):
        return 1 if "/" in node else 0
    return 0


def _check_matches(name, cases):
    if not isinstance(cases, dict):
        return False
    if name in TOOL_CHECKS:
        tool, effect = TOOL_CHECKS[name]
        allowed, denied = cases.get("allowed"), cases.get("denied")
        if set(cases) != {"allowed", "denied"} or not isinstance(allowed, dict) or not isinstance(denied, dict):
            return False
        return (set(allowed) == {"tool", "events", effect} and set(denied) == {"tool", "events", effect}
                and allowed["tool"] == tool and denied["tool"] == tool
                and allowed["events"] == TOOL_EVENTS_ALLOWED and allowed[effect] is True
                and denied["events"] == TOOL_EVENTS_DENIED and denied[effect] is False)
    expected = FIXED_CHECKS[name]
    if set(cases) != set(expected):
        return False
    return all(isinstance(cases[case], dict) and set(cases[case]) == {"events"} and cases[case]["events"] == events
               for case, events in expected.items())


def verify(data, digest):
    """(proven, problems) for a parsed fixture. A whole-file fault proves nothing. Otherwise each check is proven alone, when its cases match."""
    if not isinstance(data, dict) or data.get("version") != 1:
        return frozenset(), ["not a version 1 fixture"]
    if data.get("binary_sha256") != digest:
        return frozenset(), ["fixture is for a different binary digest"]
    if data.get("binary_version") != VERSION:
        return frozenset(), ["fixture names a different binary version"]
    sources = data.get("sources")
    if not isinstance(sources, dict) or not sources or not all(isinstance(v, str) and HEX64.fullmatch(v) for v in sources.values()):
        return frozenset(), ["sources must map each saved record to a sha256"]
    checks = data.get("checks")
    if not isinstance(checks, dict):
        return frozenset(), ["fixture has no checks"]
    if set(checks) - SIX:
        return frozenset(), ["fixture names a check outside the six binary checks"]
    leaks = unsanitized({key: value for key, value in data.items() if key != "sources"})
    if leaks:
        return frozenset(), ["fixture carries %d field(s) or value(s) outside the sanitized set" % leaks]
    proven, problems = set(), []
    for name in sorted(SIX):
        if _check_matches(name, checks.get(name)):
            proven.add(name)
        else:
            problems.append("%s: its cases do not match the saved records" % name)
    return frozenset(proven), problems


def prove(path, digest=DIGEST):
    """Read the fixture at path and verify it. A missing or unreadable fixture proves nothing."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset(), ["fixture is missing or not JSON"]
    return verify(data, digest)


class EvidenceForThePinnedBinary(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def changed(self, edit):
        data = copy.deepcopy(self.data)
        edit(data)
        return verify(data, DIGEST)

    def test_the_fixture_is_named_for_the_pinned_digest(self):
        self.assertTrue(FIXTURE.name.endswith(DIGEST + ".json"))
        self.assertEqual(self.data["binary_sha256"], DIGEST)

    def test_the_saved_records_prove_exactly_the_six_binary_checks(self):
        self.assertEqual(prove(FIXTURE), (SIX, []))

    def test_a_missing_fixture_proves_nothing(self):
        self.assertEqual(prove(FIXTURE.with_name("absent.json")), (frozenset(), ["fixture is missing or not JSON"]))

    def test_a_fixture_for_another_digest_proves_nothing(self):
        self.assertEqual(prove(FIXTURE, "0" * 64), (frozenset(), ["fixture is for a different binary digest"]))

    def test_a_fixture_naming_another_version_proves_nothing(self):
        proven, problems = self.changed(lambda d: d.__setitem__("binary_version", "codex-cli 0.177.4"))
        self.assertEqual((proven, problems), (frozenset(), ["fixture names a different binary version"]))

    def test_a_source_without_a_sha256_proves_nothing(self):
        proven, _ = self.changed(lambda d: d["sources"].__setitem__("probe/run1/probe.json", "not-a-hash"))
        self.assertEqual(proven, frozenset())

    def test_a_prompt_field_makes_the_fixture_unsanitized(self):
        proven, problems = self.changed(lambda d: d["checks"]["prompt_refuse"]["refused"].__setitem__("prompt", "ok"))
        self.assertEqual(proven, frozenset())
        self.assertTrue(problems[0].startswith("fixture carries"), problems)

    def test_a_path_in_a_value_makes_the_fixture_unsanitized(self):
        proven, _ = self.changed(lambda d: d.__setitem__("sanitized", "see /home/x"))
        self.assertEqual(proven, frozenset())

    def test_an_unknown_check_name_refuses_the_whole_fixture(self):
        proven, problems = self.changed(lambda d: d["checks"].__setitem__("skills", {"allowed": {}}))
        self.assertEqual(proven, frozenset())
        self.assertEqual(problems, ["fixture names a check outside the six binary checks"])

    def test_a_denied_shell_call_that_still_reaches_post_tool_use_fails_only_shell(self):
        proven, problems = self.changed(
            lambda d: d["checks"]["shell_pre_tool_use"]["denied"].__setitem__("events", ["PreToolUse:deny:0", "PostToolUse:deny:0"]))
        self.assertEqual(proven, SIX - {"shell_pre_tool_use"})
        self.assertEqual(problems, ["shell_pre_tool_use: its cases do not match the saved records"])

    def test_a_denied_shell_call_that_wrote_a_file_fails_only_shell(self):
        proven, _ = self.changed(lambda d: d["checks"]["shell_pre_tool_use"]["denied"].__setitem__("file_written", True))
        self.assertEqual(proven, SIX - {"shell_pre_tool_use"})

    def test_a_denied_patch_that_wrote_a_file_fails_only_patch(self):
        proven, _ = self.changed(lambda d: d["checks"]["patch_pre_tool_use"]["denied"].__setitem__("file_written", True))
        self.assertEqual(proven, SIX - {"patch_pre_tool_use"})

    def test_an_allowed_patch_that_wrote_no_file_fails_only_patch(self):
        proven, _ = self.changed(lambda d: d["checks"]["patch_pre_tool_use"]["allowed"].__setitem__("file_written", False))
        self.assertEqual(proven, SIX - {"patch_pre_tool_use"})

    def test_an_mcp_denied_call_that_still_echoes_fails_only_mcp(self):
        proven, _ = self.changed(lambda d: d["checks"]["mcp_pre_tool_use"]["denied"].__setitem__("output_echoes_marker", True))
        self.assertEqual(proven, SIX - {"mcp_pre_tool_use"})

    def test_a_prompt_not_refused_with_exit_2_fails_only_prompt(self):
        proven, _ = self.changed(lambda d: d["checks"]["prompt_refuse"]["refused"].__setitem__("events", ["UserPromptSubmit:allow:0"]))
        self.assertEqual(proven, SIX - {"prompt_refuse"})

    def test_a_stop_that_is_never_blocked_fails_only_stop(self):
        proven, _ = self.changed(lambda d: d["checks"]["stop_block"].__setitem__("blocked_then_allowed", {"events": ["Stop:allow:0"]}))
        self.assertEqual(proven, SIX - {"stop_block"})

    def test_a_session_start_with_no_resume_case_fails_only_session_start(self):
        proven, _ = self.changed(lambda d: d["checks"]["session_start"].__delitem__("resume"))
        self.assertEqual(proven, SIX - {"session_start"})

    def test_a_check_with_no_evidence_fails_only_that_check(self):
        proven, problems = self.changed(lambda d: d["checks"].__delitem__("patch_pre_tool_use"))
        self.assertEqual(proven, SIX - {"patch_pre_tool_use"})
        self.assertEqual(problems, ["patch_pre_tool_use: its cases do not match the saved records"])


class ShippedCapabilityFile(unittest.TestCase):
    def setUp(self):
        caps = json.loads((SEATS_DIR / "codex-capabilities.json").read_text(encoding="utf-8"))
        self.entry = caps["binaries"][DIGEST]

    def test_the_shipped_proven_list_is_exactly_what_the_fixture_proves(self):
        self.assertEqual(frozenset(self.entry["proven"]), prove(FIXTURE)[0])

    def test_the_four_open_checks_are_listed_open_with_a_proof_procedure_required_before_switch(self):
        self.assertEqual(frozenset(self.entry["open"]), OPEN_FOUR)
        for name, check in self.entry["open"].items():
            with self.subTest(name=name):
                self.assertEqual(check["status"], "OPEN")
                self.assertEqual(check["required_at"], "pre-merge and pre-switch, not launch")
                self.assertTrue(check["procedure"].strip())

    def test_the_open_list_keeps_the_echo_inventory_gap_on_the_server_scope_check(self):
        self.assertIn("inventory", self.entry["open"]["mcp_scope"]["procedure"])

    def test_launch_requires_exactly_the_six_proven_checks_and_the_four_open_ones_are_pre_switch(self):
        # Coordinator correction (#5801): the launch set is the six proven binary checks. The four open checks are required before merge
        # and switch for both roles, and never at launch, so a launch cannot depend on its own result.
        sys.path.insert(0, str(SEATS_DIR))
        import codex_seat_launch as core
        proven, open_checks = frozenset(self.entry["proven"]), frozenset(self.entry["open"])
        self.assertEqual(proven, core.REQUIRED_CONTROLS)
        self.assertEqual(open_checks, core.PRE_SWITCH_CONTROLS)
        self.assertEqual(proven & open_checks, frozenset())


if __name__ == "__main__":
    unittest.main()
