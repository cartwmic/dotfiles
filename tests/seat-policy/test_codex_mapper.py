"""The Codex PreToolUse mapper (AGENT-41 run 4, Slice 4): read(payload) -> (raw name, mapped name), answer(outcome, reason) -> (stdout, stderr,
exit). Codex's own names are kept: a shell call is Bash, an edit is apply_patch, an MCP tool is mcp__<server>__<tool>. Nothing is renamed to a
Claude class. A payload with no tool name is refused, so the caller fails closed.
"""
import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MAPPER = REPO / "dot_local/share/agent-harness/seats/mappers/codex.py"


def load_mapper():
    loader = importlib.machinery.SourceFileLoader("codex_mapper", str(MAPPER))
    spec = importlib.util.spec_from_loader("codex_mapper", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class CodexMapperTest(unittest.TestCase):
    def setUp(self):
        self.mapper = load_mapper()

    def test_a_shell_call_keeps_its_name(self):
        self.assertEqual(self.mapper.read({"tool_name": "Bash", "tool_input": {"command": "ls"}}), ("Bash", "Bash"))

    def test_an_apply_patch_call_maps_to_edit(self):
        self.assertEqual(self.mapper.read({"tool_name": "apply_patch", "tool_input": {"command": "*** Begin Patch"}}),
                         ("apply_patch", "Edit"))

    def test_an_mcp_call_keeps_its_name(self):
        self.assertEqual(self.mapper.read({"tool_name": "mcp__probe__echo", "tool_input": {"text": "x"}}),
                         ("mcp__probe__echo", "mcp__probe__echo"))

    def test_an_unknown_name_passes_through_unchanged(self):
        self.assertEqual(self.mapper.read({"tool_name": "novel_tool"}), ("novel_tool", "novel_tool"))

    def test_a_payload_with_no_tool_name_is_refused(self):
        for bad in ({}, {"tool_name": ""}, {"tool_name": 7}, "not a dict"):
            with self.subTest(payload=bad):
                with self.assertRaises(ValueError):
                    self.mapper.read(bad)

    def test_a_deny_is_the_probe_tested_native_json_with_exit_zero(self):
        out, err, code = self.mapper.answer("deny", "seat guard: probe")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                                    "permissionDecisionReason": "seat guard: probe"}})

    def test_an_allow_prints_nothing_and_exits_zero(self):
        self.assertEqual(self.mapper.answer("allow", ""), ("", "", 0))


def load_seat_policy():
    path = REPO / "dot_local/share/agent-harness/seats/seat_policy.py"
    loader = importlib.machinery.SourceFileLoader("seat_policy", str(path))
    spec = importlib.util.spec_from_loader("seat_policy", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class SharedNameMapping(unittest.TestCase):
    """One mapping from Codex's names to the Claude shape that seat_policy.tool_class reads. The guard and the protect hook both use it."""

    def setUp(self):
        self.mapper = load_mapper()
        self.seat_policy = load_seat_policy()
        self.policy = self.seat_policy.load()

    def test_a_shell_call_maps_to_bash(self):
        self.assertEqual(self.mapper.read({"tool_name": "Bash"}), ("Bash", "Bash"))

    def test_the_direct_t3_alias_maps_to_the_canonical_server(self):
        self.assertEqual(self.mapper.read({"tool_name": "mcp__t3_code_direct__t3_thread_wait"}),
                         ("mcp__t3_code_direct__t3_thread_wait", "mcp__t3-code__t3_thread_wait"))

    def test_the_canonical_t3_name_is_unchanged(self):
        self.assertEqual(self.mapper.read({"tool_name": "mcp__t3-code__delegate_task"}),
                         ("mcp__t3-code__delegate_task", "mcp__t3-code__delegate_task"))

    def test_another_server_name_is_unchanged(self):
        self.assertEqual(self.mapper.read({"tool_name": "mcp__plane__workitem"}), ("mcp__plane__workitem", "mcp__plane__workitem"))

    def test_a_patch_maps_to_a_class_and_its_raw_name_maps_to_none(self):
        mapped = self.mapper.read({"tool_name": "apply_patch"})[1]
        self.assertEqual(self.seat_policy.tool_class(self.policy, mapped), "file_write")
        self.assertIsNone(self.seat_policy.tool_class(self.policy, "apply_patch"))

    def test_both_t3_names_classify_as_t3_orchestration(self):
        for raw in ("mcp__t3_code_direct__t3_thread_wait", "mcp__t3-code__t3_thread_wait"):
            with self.subTest(raw=raw):
                mapped = self.mapper.read({"tool_name": raw})[1]
                self.assertEqual(self.seat_policy.tool_class(self.policy, mapped), "t3_orchestration")


class PatchPaths(unittest.TestCase):
    """patch_paths is the one reader of an apply_patch text: every Add, Update and Delete target and each Move to destination, in order. The
    guard, the protect hook and the adapter all use it, so a malformed or ambiguous patch raises and the caller refuses."""

    def setUp(self):
        self.mapper = load_mapper()

    def test_every_target_and_move_destination_is_named_in_order(self):
        text = ("*** Begin Patch\n*** Add File: a.txt\n+x\n*** Update File: b.txt\n*** Move to: c.txt\n@@\n-a\n+b\n"
                "*** Delete File: d.txt\n*** End of File\n*** End Patch\n")
        self.assertEqual(self.mapper.patch_paths(text), ("a.txt", "b.txt", "c.txt", "d.txt"))

    def test_a_body_line_that_looks_like_a_header_names_nothing(self):
        text = "*** Begin Patch\n+*** Update File: fake.txt\n*** Add File: real.txt\n+x\n*** End Patch"
        self.assertEqual(self.mapper.patch_paths(text), ("real.txt",))

    def test_a_patch_that_names_no_file_is_refused(self):
        for text in ("*** Begin Patch\n*** End Patch", "*** Begin Patch\n+just body\n*** End Patch", ""):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    self.mapper.patch_paths(text)

    def test_a_directive_it_does_not_know_is_refused_not_skipped(self):
        for text in ("*** Begin Patch\n*** Frobnicate File: x.txt\n*** End Patch", "*** Begin Patch\n***Update File: x.txt\n*** End Patch",
                     "*** Begin Patch\n*** Update File:\n*** End Patch", "*** Begin Patch\n*** Update File: x.txt\n*** Archive: x\n*** End Patch"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    self.mapper.patch_paths(text)

    def test_a_text_that_is_not_a_string_is_refused(self):
        for bad in (None, ["*** Update File: a.txt"], 7):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.mapper.patch_paths(bad)


if __name__ == "__main__":
    unittest.main()
