"""Antigravity (agy) is a first-class harness on the personal profile: whatever the canonical MCP server file, the canonical skills and the canonical
instruction files hold must reach the files agy reads, and nothing reaches it on the work profile.
Renders the profile (real chezmoi), runs the real apply script's `antigravity` step in a scratch HOME, and fails when a canonical server is missing from
~/.gemini/config/mcp_config.json (unless named in canonical/mcp/antigravity-exclude.txt) or a canonical skill is missing from ~/.gemini/config/skills,
the one skills folder agy reads (proven on agy 1.5.20: ~/.agents/skills is not read).

    python3 tests/antigravity/test_parity.py -v
"""
import json
import os
import shutil
import stat
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_apply import GEMINI_TMPL, HARNESS, Apply, access, canonical_skills, exclusions  # noqa: E402
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
import old_suite  # noqa: E402
from old_suite import pruned  # noqa: E402

INSTRUCTIONS = HARNESS / "canonical/instructions"
# Which canonical instruction file the personal agent gets (the Cursor rule and the Codex block use the same set). A new file in canonical/instructions
# fails test_every_canonical_instruction_file_is_accounted_for until it is placed here (and in dot_gemini/GEMINI.md.tmpl).
INSTRUCTION_FILES = {"AGENTS.md": True, "hindsight-guidance.md": True, "profile-personal.md": True, "profile-work.md": False, "axon-playbook.md.tmpl": False}


def missing_servers(servers):
    return sorted(set(access.servers("personal")) - exclusions() - set(servers))


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class AntigravityParity(unittest.TestCase):
    _shared_apply = None

    @classmethod
    def setUpClass(cls):
        if old_suite.OLD:
            return
        class _Holder:
            def addCleanup(self, fn, *args):
                cls.addClassCleanup(fn, *args)
        a = Apply(_Holder())
        a.run()
        cls._shared_apply = a

    def _fresh_or_shared(self):
        if self._shared_apply is not None:
            return self._shared_apply
        a = Apply(self)
        a.run()
        return a

    def test_every_canonical_mcp_server_reaches_agy(self):
        a = self._fresh_or_shared()
        self.assertEqual(missing_servers(a.servers()), [],
                         "canonical MCP servers missing from ~/.gemini/config/mcp_config.json (add them to the apply, or to antigravity-exclude.txt with a reason)")

    def test_every_entry_is_in_agys_shape_with_no_runtime_reference(self):
        a = self._fresh_or_shared()
        servers = a.servers()
        self.assertTrue(servers)
        for name, entry in servers.items():
            self.assertEqual(entry["disabled"], False, name)
            self.assertTrue(("command" in entry) != ("serverUrl" in entry), "%s must be a command or a serverUrl entry: %s" % (name, sorted(entry)))
            self.assertNotIn("url", entry, name)
        self.assertNotIn("${", a.mcp.read_text(), "a ${NAME} reference is not expanded by agy and must not be written")
        self.assertEqual(stat.S_IMODE(a.mcp.stat().st_mode), 0o600)

    def test_hindsights_thread_header_is_dropped_but_the_server_stays(self):
        a = self._fresh_or_shared()
        self.assertIn("hindsight", a.servers())
        self.assertNotIn("X-Thread", a.servers()["hindsight"].get("headers", {}))

    def test_secrets_resolve_through_the_claude_adapters_references(self):
        a = self._fresh_or_shared()
        self.assertIn("read", a.calls.read_text() if a.calls.exists() else "", "no 1Password read happened, so a secret-bearing server could not resolve")

    def test_every_canonical_skill_reaches_the_folder_agy_reads(self):
        a = self._fresh_or_shared()
        seen = {x.name for x in a.skills.iterdir() if (x / "SKILL.md").is_file()}
        self.assertEqual(sorted(set(canonical_skills()) - seen), [], "canonical skills agy cannot see")

    def test_skill_links_keep_foreign_entries_like_omarchys(self):
        a = Apply(self)
        a.skills.mkdir(parents=True)
        (a.tmp / "omarchy-skill").mkdir()
        (a.skills / "omarchy").symlink_to(a.tmp / "omarchy-skill")
        a.run()
        self.assertEqual(os.readlink(a.skills / "omarchy"), str(a.tmp / "omarchy-skill"))

    def test_entries_the_apply_never_wrote_are_kept_and_the_ones_it_wrote_are_pruned(self):
        a = Apply(self)
        a.mcp.write_text(json.dumps({"mcpServers": {"mine": {"command": "x", "disabled": False}}, "other": 1}))
        a.run()
        self.assertIn("mine", a.servers())
        self.assertEqual(json.loads(a.mcp.read_text())["other"], 1)
        managed = a.tmp / "generated/antigravity/mcp-managed.json"
        managed.write_text(json.dumps(sorted(set(a.servers()) - {"mine"}) + ["gone"]))  # an earlier apply wrote "gone", canonical no longer has it
        cfg = json.loads(a.mcp.read_text())
        cfg["mcpServers"]["gone"] = {"command": "y", "disabled": False}
        a.mcp.write_text(json.dumps(cfg))
        a.run()
        self.assertNotIn("gone", a.servers())
        self.assertIn("mine", a.servers())

    def test_a_file_that_is_not_json_is_left_alone(self):
        a = Apply(self)
        a.mcp.write_text("not json")
        a.run()
        self.assertEqual(a.mcp.read_text(), "not json")

    def test_without_the_personal_only_exclusion_file_nothing_is_written_under_gemini(self):
        for harness in ("antigravity", "all", "skills"):
            with self.subTest(harness=harness):
                a = Apply(self, profile="axon-work-computer", exclude=False)
                shutil.rmtree(a.home / ".gemini")
                a.run(harness)
                self.assertFalse((a.home / ".gemini").exists(), "the work profile got an Antigravity file")

    def test_the_exclusion_list_names_only_canonical_servers(self):
        self.assertEqual(sorted(exclusions() - set(access.servers("personal"))), [])

    def test_a_canonical_server_the_apply_does_not_write_fails_the_check(self):
        a = Apply(self, exclude="hindsight\n")  # the apply skips hindsight here, the real list does not name it
        a.run()
        self.assertEqual(missing_servers(a.servers()), ["hindsight"])

    def records(self, a):
        log = a.home / ".local/state/antigravity-bridge/log.jsonl"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    def test_the_apply_step_writes_a_json_record_of_what_it_did(self):
        a = Apply(self)
        a.run()
        got = self.records(a)
        self.assertEqual([r["action"] for r in got if r["action"] in ("mcp-apply", "mcp-config-written")], ["mcp-config-written", "mcp-apply"])
        self.assertTrue(all(r["source"] == "apply_harness_config" for r in got if r["action"].startswith("mcp-")))
        again = len(self.records(a))
        a.run()
        self.assertEqual([r["action"] for r in self.records(a)[again:]], ["mcp-apply"], "a second run changes nothing but still says so")
        self.assertIn("unchanged", self.records(a)[-1]["detail"])

    def test_every_server_left_out_is_a_line_naming_the_server_and_the_reason(self):
        a = Apply(self, exclude="hindsight\n")
        a.run()
        left = {r["server"]: r["detail"] for r in self.records(a) if r["action"] == "mcp-left-out"}
        self.assertTrue(left["hindsight"].startswith("excluded"), left)

    def test_a_server_whose_secret_cannot_be_resolved_is_left_out_and_recorded(self):
        a = Apply(self, token=False)  # no 1Password token: every server that needs a secret is dropped by the shared render
        a.run()
        left = {r["server"]: r["detail"] for r in self.records(a) if r["action"] == "mcp-left-out"}
        gone = sorted(set(access.servers("personal")) - exclusions() - set(a.servers()))
        self.assertTrue(gone, "the fixture should drop at least one server")
        self.assertEqual(sorted(n for n in left if left[n].startswith("secret-unavailable")), gone)

    def test_the_instructions_carry_every_canonical_file_on_personal(self):
        rendered = access.chezmoi("personal", "execute-template", stdin=GEMINI_TMPL.read_text())
        for name, wanted in INSTRUCTION_FILES.items():
            p = INSTRUCTIONS / name
            first = next(l for l in p.read_text().splitlines() if l.strip())
            if wanted:
                text = access.chezmoi("personal", "execute-template", stdin=p.read_text()) if name.endswith(".tmpl") else p.read_text()
                self.assertIn(text.strip(), rendered, "%s is missing from GEMINI.md" % name)
            else:
                self.assertNotIn(first, rendered, "%s belongs to the work profile and is in GEMINI.md" % name)

    def test_every_canonical_instruction_file_is_accounted_for(self):
        self.assertEqual(sorted(p.name for p in INSTRUCTIONS.iterdir()), sorted(INSTRUCTION_FILES))


if __name__ == "__main__":
    unittest.main()
