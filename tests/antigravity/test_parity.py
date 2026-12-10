"""Antigravity (agy) is a first-class harness on the personal profile: whatever the canonical MCP server file, the canonical skills and the canonical
instruction files hold must reach the files agy reads, and nothing reaches it on the work profile.
Renders the profile (real chezmoi), runs the real apply script's `antigravity` step in a scratch HOME, and fails when a canonical server is missing from
~/.gemini/config/mcp_config.json (unless named in canonical/mcp/antigravity-exclude.txt) or a canonical skill is missing from ~/.gemini/config/skills,
the one skills folder agy reads (proven on agy 1.5.20: ~/.agents/skills is not read).

    python3 tests/antigravity/test_parity.py -v
"""
import json
import os
import re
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



# ---- the GEMINI.md size cap ----
# Antigravity reads at most 24,000 bytes of GEMINI.md, so a rendered file over 23,000 bytes leaves no margin, and a `## Bar table` that ends past
# 24,000 bytes is cut off for Main and the Gemini seats (the bar table is what they read to pick a bar). Every number here is UTF-8 bytes, not characters.
GEMINI_CAP, GEMINI_BAR_END = 23_000, 24_000
BAR_HEADING = "## Bar table"
BAR_RULE = "The bar table is rendered from `seats/bars.json`"


def gemini_sizes(rendered):
    """UTF-8 byte offsets of a rendered GEMINI.md: total, the end of the bar table's last row, and the end of its section; None if the heading is missing.

    The `## Bar table` section runs from its heading to the next `\n## ` heading or the end of the file, whichever comes first, trimmed of trailing
    whitespace. Its end is the end of the bar table's rule line (the line after the table), so the rule line counts toward the 24,000-byte limit.
    """
    head = re.search(r"^%s$" % re.escape(BAR_HEADING), rendered, re.M)
    if head is None:
        return None
    following = re.search(r"\n## ", rendered[head.end():])
    stop = head.end() + following.start() if following else len(rendered)
    section = rendered[head.start():stop].rstrip()
    stop = head.start() + len(section)
    rows = list(re.finditer(r"^\|.*\|$", section, re.M))
    size = lambda chars: len(rendered[:chars].encode("utf-8"))
    return {
        "total": len(rendered.encode("utf-8")),
        "last_row_end": size(head.start() + rows[-1].end()) if rows else 0,
        "section_end": size(stop),
        "rows": len(rows),
        "rule_in_section": BAR_RULE in section,
    }


def gemini_size_problems(rendered, max_bytes=GEMINI_CAP, bar_end_limit=GEMINI_BAR_END):
    """The reasons a rendered GEMINI.md is over its size limits; an empty list when it is within them. Prints the numbers it measured."""
    sizes = gemini_sizes(rendered)
    if sizes is None:
        return ["%s is missing from the rendered GEMINI.md" % BAR_HEADING]
    print("GEMINI.md: total_bytes=%d last_bar_row_end=%d bar_section_end=%d (cap %d; the bar table must end by byte %d)"
          % (sizes["total"], sizes["last_row_end"], sizes["section_end"], max_bytes, bar_end_limit))
    problems = []
    if not sizes["rows"]:
        problems.append("the bar table has no rows")
    if not sizes["rule_in_section"]:
        problems.append("the bar table's rule line (%r) is missing from its section" % BAR_RULE)
    if sizes["total"] > max_bytes:
        problems.append("GEMINI.md is %d bytes, over the %d-byte cap" % (sizes["total"], max_bytes))
    if sizes["rows"] and sizes["section_end"] <= sizes["last_row_end"]:
        problems.append("the bar table's rule line does not follow its last row")
    if sizes["section_end"] > bar_end_limit:
        problems.append("the ## Bar table section (rule line included) ends at byte %d, past byte %d" % (sizes["section_end"], bar_end_limit))
    return problems


def bar_doc(table_end_at, rule_len):
    """A small GEMINI.md-like text: a bar table whose last row ends at byte `table_end_at`, then the rule line, `rule_len` bytes long."""
    head = "## Bar table\n\n| Remote | Bar |\n|---|---|\n"
    pad = table_end_at - len(head) - len("| ") - len(" | shared |")
    row = "| " + "a" * pad + " | shared |"
    rule = BAR_RULE + " " + "x" * (rule_len - len(BAR_RULE) - 1)
    text = head + row + "\n\n" + rule + "\n"
    assert len(text[: len(head) + len(row)].encode("utf-8")) == table_end_at
    return text


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class GeminiSize(unittest.TestCase):
    def test_the_rendered_gemini_md_is_under_the_cap_and_its_bar_table_ends_inside_24000_bytes(self):
        rendered = access.chezmoi("personal", "execute-template", stdin=GEMINI_TMPL.read_text())
        self.assertEqual(gemini_size_problems(rendered), [])

    def test_a_file_over_23000_bytes_fails(self):
        base = access.chezmoi("personal", "execute-template", stdin=GEMINI_TMPL.read_text())
        padded = base.replace(BAR_HEADING, "x" * (GEMINI_CAP - len(base.encode("utf-8")) + 1) + "\n\n" + BAR_HEADING, 1)
        self.assertTrue(any("over the 23000-byte cap" in p for p in gemini_size_problems(padded)))

    def test_a_bar_table_whose_rule_line_pushes_the_section_past_24000_fails_even_when_the_last_row_is_inside(self):
        text = bar_doc(table_end_at=23_990, rule_len=200)
        sizes = gemini_sizes(text)
        self.assertLessEqual(sizes["last_row_end"], GEMINI_BAR_END)
        self.assertGreater(sizes["section_end"], GEMINI_BAR_END)
        problems = gemini_size_problems(text, max_bytes=10**9)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("past byte 24000", problems[0])

    def test_a_section_followed_by_another_heading_ends_before_that_heading(self):
        text = bar_doc(table_end_at=1_000, rule_len=80) + "\n## Next section\n\n" + "y" * 30_000 + "\n"
        sizes = gemini_sizes(text)
        self.assertLess(sizes["section_end"], 1_200)
        self.assertEqual(gemini_size_problems(text, max_bytes=10**9), [])

    def test_the_cap_counts_utf8_bytes_not_characters(self):
        # 11,000 section signs are 22,000 bytes: the text is under 23,000 characters, but over 23,000 bytes, so the byte count must fail it.
        text = bar_doc(table_end_at=1_000, rule_len=80) + "\u00a7" * 11_000
        self.assertLess(len(text), GEMINI_CAP)
        self.assertTrue(any("over the 23000-byte cap" in p for p in gemini_size_problems(text, bar_end_limit=10**9)))

    def test_a_missing_bar_table_or_its_rule_line_fails(self):
        self.assertEqual(gemini_size_problems("# nothing here\n"), ["## Bar table is missing from the rendered GEMINI.md"])
        self.assertTrue(any("rule line" in p for p in gemini_size_problems(bar_doc(1_000, 80).replace(BAR_RULE, "other"))))


if __name__ == "__main__":
    unittest.main()
