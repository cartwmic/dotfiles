#!/usr/bin/env python3
"""The using-shartifacts skill: valid front matter, and it names the commands, tools and fields an agent needs.
The skill is a template: the work profile keeps the old plan-page text and the personal profile gets the new one.
Run: python3 -I tests/shx/test_skill.py
"""
import functools
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
SKILL = ROOT / "dot_local/share/agent-harness/canonical/skills/using-shartifacts/SKILL.md.tmpl"
WORK_GOLDEN = ROOT / "tests/shx/fixtures/work-SKILL.md"  # the skill as it was before the personal text changed
PROFILES = ("personal", "axon-work-computer")


@functools.cache
def render(profile):
    """The skill text for a profile, from one chezmoi call per profile in a process."""
    with tempfile.TemporaryDirectory() as home:
        config = Path(home) / "chezmoi.yaml"
        config.write_text("{}\n")
        override = json.dumps({"profile": profile})
        result = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(SKILL.read_text(encoding="utf-8"))), "--config", str(config), "execute-template", "--override-data", override],
            input=SKILL.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=120,
        )
    assert result.returncode == 0, result.stderr
    return result.stdout

# What the skill must tell an agent, by the exact word it will search for.
NAMES = ("shx-note-image", "shx-waiting", "artifact_comments", "watch_artifacts", "stroke", "status", "gap", "cursor",
         "create_artifact", "update_artifact", "check", "--version", "--out", "--pad", "/view/",
         "current", "ok", "lost", "unchecked", "kind: \"mermaid\"", "kind: \"svg\"", "/api/media",
         "/api/artifacts", "base_version", "409",
         "--title", "## Publish a large page", "--rawfile", "content exceeds 2 MiB", "revisions[-1].version")
# The plan-page rules the work profile keeps (it has no vouch gate and still publishes plans with the old command).
WORK_NAMES = ("ledger publish-plan", "--artifact", "--no-new-choices", "<!-- Decisions:", "<!-- Not on this page:")


def parts(profile="personal"):
    text = render(profile)
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert m, "SKILL.md must start with a --- front matter block"
    front = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        assert sep and key.strip() and value.strip(), "front matter line %r is not 'key: value'" % line
        front[key.strip()] = value.strip()
    return front, m.group(2)


class SkillTest(unittest.TestCase):
    def test_front_matter(self):
        for profile in PROFILES:
            front, _ = parts(profile)
            self.assertEqual(set(front), {"name", "description"})
            self.assertEqual(front["name"], SKILL.parent.name)
            self.assertEqual(front["name"], "using-shartifacts")
            self.assertRegex(front["description"], r"^Use when ")
            self.assertLessEqual(len(front["description"]), 1024)

    def test_names_what_an_agent_needs(self):
        for profile in PROFILES:
            _, body = parts(profile)
            self.assertEqual([n for n in NAMES if n not in body], [], profile)

    def test_work_names_the_old_plan_page_rules(self):
        _, body = parts("axon-work-computer")
        self.assertEqual([n for n in WORK_NAMES if n not in body], [])

    def test_work_render_is_the_old_file(self):
        self.assertEqual(render("axon-work-computer"), WORK_GOLDEN.read_text(encoding="utf-8"))

    def test_personal_plan_page_section(self):
        _, body = parts("personal")
        start = body.index("## Publish a plan page")
        section = " ".join(body[start:body.index("\n## ", start + 1)].split())
        for word in ("shartifact-publish", "--sign-off", "--draft", "update_artifact", "vouched-file", "Decisions:", "PR record"):
            self.assertIn(word, section)
        self.assertIn("unless Michael asks for that. Then `vouch` reads it once, or twice if the plan can lose data or takes something of his away for a while, and the draft lists every finding you did not repair", section)

    def test_personal_has_no_retired_commands(self):
        _, body = parts("personal")
        self.assertEqual([w for w in ("ledger", "dashboard") if w in body.lower()], [])

    def test_says_pages_for_his_review_or_input_go_on_shartifacts(self):
        for profile in PROFILES:
            _, body = parts(profile)
            self.assertRegex(body, r"Pages for Michael's review or input go on shartifacts")
            self.assertNotIn("viz", body)

    def test_command_lines_match_the_command(self):
        # The two forms the skill shows are the two the command takes (core/domain.mjs USAGE).
        _, body = parts()
        usage = (ROOT / "dot_local/share/shx/core/domain.mjs").read_text()
        for form in ("shx-note-image <base-url> <artifact-id> <comment-id> [--version N] [--out file.png] [--pad 24]",
                     "shx-note-image check <base-url> <artifact-id>"):
            self.assertIn(form, usage)
        self.assertIn("[--version N] [--out file.png] [--pad 24]", body)
        waiting = (ROOT / "dot_local/share/shx/core/waiting.mjs").read_text()
        self.assertIn("shx-waiting [<base-url>] [--file F]... [<page-id>...]", waiting)
        self.assertIn("shx-waiting [--file F]... [<page-id>...]", body)
        self.assertRegex(body, r"shx-note-image check https://shartifacts\.internal\.cartwmic\.com <artifact-id>")


if __name__ == "__main__":
    unittest.main()
