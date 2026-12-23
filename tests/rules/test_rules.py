"""Rulebook contracts and CLI faults in a private source tree."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import rules


class Rulebook(unittest.TestCase):
    def test_wording_and_position_do_not_change_identity_or_leak_metadata(self):
        tag = "<!-- rule wait-for-job tier=4 target=3 -->\n"
        first, _ = rules.parse("global", tag + "Wait.\n")
        rewrite, text = rules.parse("global", "# Jobs\n" + tag + "Wait for completion.\n")
        self.assertEqual(first, rewrite)
        self.assertEqual(text, "# Jobs\nWait for completion.\n")
        self.assertIn("wait-for-job  4 -> 3", rules.report(first, {}))

    def test_bad_metadata_and_empty_rules_fail(self):
        for spec in ("bad_name tier=4", "wait tier=0", "wait tier=3", "wait tier=1", "wait tier=2",
                     "wait tier=4 proof=bash.poll", "wait tier=3 proof=path:34", "wait tier=4 target=5",
                     "wait tier=6", "wait tier=4 extra=1", "wait tier=4 tier=4"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                rules.parse("global", f"<!-- rule {spec} -->\nWait.")
        with self.assertRaises(ValueError):
            rules.parse("global", "<!-- rule wait tier=4 -->\n# Heading")

    def test_source_wide_uniqueness(self):
        tag = "<!-- rule wait tier=3 proof=bash.poll -->\nWait.\n"
        for other in (tag, tag.replace("wait", "sleep")):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                rules.render({"one": tag, "two": other}, "")

    def test_both_directions_and_the_layer_are_checked(self):
        entries, _ = rules.parse("global", "<!-- rule wait tier=3 proof=bash.poll -->\nWait.")
        hits = {"bash.poll": {"personal": "yes"}}
        rules.check_proofs(entries, hits)
        for coverage in ({}, {"bash.poll": {}}, {**hits, "bash.extra": {"personal": "yes"}}):
            with self.assertRaises(ValueError):
                rules.check_proofs(entries, coverage)
        with self.assertRaises(ValueError):
            rules.check_proofs([rules.Rule("wait", 1, 1, "bash.poll", "global")], hits)

    def test_seat_render_must_deny_the_right_tools_and_allow_others(self):
        policy = {"seats": {"builder": {"deny_tool_classes": ["artifact"]}},
                  "tool_classes": {"artifact": {"harnesses": {"claude": ["Artifact"]}}}}
        for denied in ([], ["Artifact", "Read"]):
            with self.assertRaisesRegex(ValueError, "wrong denials"):
                rules.seat_proofs(policy, {"builder": {"permissions": {"deny": denied}}}, "personal")

    def test_a_class_with_an_exception_needs_the_one_known_blocking_hook(self):
        policy = {"seats": {"scout": {"deny_tool_classes": ["t3"]}},
                  "tool_classes": {"t3": {"harnesses": {"claude": ["mcp__t3"]}, "except": "submit"}}}
        matcher, command = "^mcp__t3__(?!submit$)", '"$HOME/.local/bin/agent-refuse" a b 2 c; exit 2'
        good = {"type": "command", "command": command, "onFailure": "block", "timeout": 10}

        def proofs(*groups, **settings):
            hooks = {"PreToolUse": [{"matcher": m, "hooks": handlers} for m, *handlers in groups]}
            return rules.seat_proofs(policy, {"scout": {"permissions": {"deny": []}, "hooks": hooks, **settings}}, "axon-work-computer")

        self.assertEqual(proofs((matcher, good)), {"t3"})
        with self.assertRaisesRegex(ValueError, "turns hooks off"):
            proofs((matcher, good), disableAllHooks=True)
        for reason, groups in (("one group with one handler", []),
                               ("one group with one handler", [(matcher, good), (matcher, good)]),
                               ("one group with one handler", [(matcher, good, good)]),
                               ("the matcher is", [("^mcp__other__(?!submit$)", good)]),
                               ("the matcher is", [("^mcp__t3__(?!submit)", good)]),  # lets submit_x through
                               ("the matcher is", [("^mcp__t3__(?!(submit|t3_thread_read)$)", good)]),  # a second tool let through
                               ("the matcher is", [("^mcp__t3__(t3_thread_send|delegate_task)$", good)]),  # a list, which a new tool is not on
                               ("the matcher is", [("^mcp__t3__", good)]),  # stops the one tool too
                               ("the handler", [(matcher, {**good, "type": "http"})]),
                               ("the handler", [(matcher, {**good, "onFailure": "continue"})]),
                               ("the handler", [(matcher, {k: v for k, v in good.items() if k != "onFailure"})]),
                               ("the handler", [(matcher, {k: v for k, v in good.items() if k != "timeout"})]),
                               ("the handler", [(matcher, {**good, "timeout": 60})]),
                               ("the handler", [(matcher, {**good, "timeout": "10"})]),
                               ("the handler", [(matcher, {**good, "async": True})]),  # runs beside the call, so it stops nothing
                               ("the handler", [(matcher, {**good, "asyncRewake": True})]),
                               ("the handler", [(matcher, {**good, "if": "Bash(rm *)"})]),  # never runs for these tools
                               ("exits 0", [(matcher, {**good, "command": "exit 0"})]),
                               ("exits 127", [(matcher, {**good, "command": command.removesuffix("; exit 2")})]),
                               ("exits 0", [(matcher, {**good, "command": command.replace("; exit 2", " && exit 0; exit 2")})]),  # only a helper that says yes shows this one
                               ("exits 0", [(matcher, {**good, "command": command.replace("; exit 2", "; [ $? -gt 127 ] && exit 0; exit 2")})]),  # only one that is killed (137; a missing one gives 127)
                               ("exits 0", [(matcher, {**good, "command": command.replace("; exit 2", "; [ $? -eq 2 ] && exit 0; exit 2")})])):  # only one the shell cannot parse
            with self.subTest(groups=groups), self.assertRaisesRegex(ValueError, reason):
                proofs(*groups)

    def test_each_profile_requires_its_own_denials(self):
        policy = {"seats": {"lead": {"deny_tool_classes": [], "work_deny_tool_classes": ["artifact"]},
                            "builder": {"deny_tool_classes": ["artifact"]}},
                  "tool_classes": {"artifact": {"harnesses": {"claude": ["Artifact"]}}}}

        def proofs(profile, lead):
            return rules.seat_proofs(policy, {"lead": {"permissions": {"deny": lead}}, "builder": {"permissions": {"deny": ["Artifact"]}}}, profile)

        for profile, right, wrong in (("personal", [], ["Artifact"]), ("axon-work-computer", ["Artifact"], [])):
            with self.subTest(profile):
                self.assertEqual(proofs(profile, right), {"artifact"})
                with self.assertRaisesRegex(ValueError, profile + "/lead: wrong denials"):
                    proofs(profile, wrong)

    def test_rendered_drift_and_leaks(self):
        for text in ("edited", "<!-- rule leak tier=4 -->", "[tier:4]"):
            with self.assertRaises(ValueError):
                rules.check_outputs({"global": "clean"}, {"global": text})


class Command(unittest.TestCase):
    def test_missing_proof_module_logs_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "scripts").mkdir()
            for name in ("rules.py", "render-bar-table.py"):
                shutil.copy(ROOT / "scripts" / name, repo / "scripts")
            (repo / "dot_local").symlink_to(ROOT / "dot_local")
            # The rulebook renders normally, but this checkout lacks tests/profiles.
            run = subprocess.run([sys.executable, "-I", "scripts/rules.py", "check"], cwd=repo, text=True,
                                 capture_output=True, env=dict(os.environ, XDG_STATE_HOME=tmp), timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertIn("test_gate_coverage", run.stderr)
            log = repo / "agent-harness/rules.jsonl"
            self.assertTrue(log.is_file(), run.stderr)
            row = json.loads(log.read_text())
            self.assertEqual((row["action"], row["outcome"]), ("check", "error"))
            self.assertIn("ModuleNotFoundError", row["result"])
            self.assertEqual(row["result"], run.stderr.strip())

    def test_check_refuses_seeded_faults_and_logs_one_result_per_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            harness = repo / rules.HARNESS.relative_to(ROOT)
            for path in ("scripts", "tests/profiles", "dot_local/share/agent-harness/hooks"):
                (repo / path).mkdir(parents=True)
            for path in ("scripts/rules.py", "scripts/render-bar-table.py", "tests/profiles/test_gate_coverage.py", "tests/profiles/test_coverage.py"):
                shutil.copy(ROOT / path, repo / path)
            for path in ("tests/support", "tests/agent-check", ".chezmoitemplates", ".chezmoiexternal.toml"):
                (repo / path).symlink_to(ROOT / path)
            for path in ("agent_check", "rules", "canonical", "seats", "design-principles.md"):
                (harness / path).symlink_to(rules.HARNESS / path)
            for path in ("refuse_pattern_kill.py.tmpl", "gh_surface.py", "bash_rules.py.tmpl"):
                shutil.copy(rules.HARNESS / "hooks" / path, harness / "hooks" / path)
            hook = harness / "hooks/bash_rules.py.tmpl"
            samples = repo / "tests/profiles/test_gate_coverage.py"
            output = harness / "design-principles.md"
            output.unlink()  # Only replace the fixture link.
            original = (rules.HARNESS / "design-principles.md").read_text()
            output.write_text(original)
            log = repo / "agent-harness/rules.jsonl"

            def check(code, reason):
                run = subprocess.run([sys.executable, "scripts/rules.py", "check"], cwd=repo, text=True,
                                     capture_output=True, env=dict(os.environ, XDG_STATE_HOME=tmp), timeout=30)
                self.assertEqual(run.returncode, code, run.stderr)
                self.assertIn(reason, run.stderr or run.stdout)
                record = json.loads(log.read_text().splitlines()[-1])
                self.assertEqual(record["outcome"], "failed" if code else "passed")
                self.assertIn(reason, record["result"])

            check(0, "proofs passed")
            for file, before, after, reason in (
                (output, "# Design principles", "Edited", "drift"),
                (output, "# Design principles", "<!-- rule leak tier=4 -->", "leaked"),
                (hook, "def merge_rule(walk, ctx):", "def merge_rule(walk, ctx):\n    return None", "personal/merge"),
                (samples, '    "merge": (', '    "unknown": (', "RULES and breach samples differ"),
                (hook, "RULES = (poll_rule,", "RULES = (", "RULES and breach samples differ"),
            ):
                with self.subTest(reason=reason):
                    saved = file.read_text()
                    file.write_text(saved.replace(before, after))
                    check(1, reason)
                    file.write_text(saved)
            self.assertEqual(len(log.read_text().splitlines()), 6)


if __name__ == "__main__":
    unittest.main()
