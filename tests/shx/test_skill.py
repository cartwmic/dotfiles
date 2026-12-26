#!/usr/bin/env python3
"""The using-shartifacts skill template: valid front matter, profile separation, and CLI usage matching the shipped scripts.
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
PROFILES = ("personal", "axon-work-computer")
# The plan-page rules the work profile keeps (it has no vouch gate and still publishes plans with the old command).
WORK_NAMES = ("ledger publish-plan", "--artifact", "--no-new-choices", "<!-- Decisions:", "<!-- Not on this page:")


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

    def test_work_names_the_old_plan_page_rules(self):
        _, body = parts("axon-work-computer")
        self.assertEqual([n for n in WORK_NAMES if n not in body], [])

    def test_personal_has_no_retired_commands(self):
        _, body = parts("personal")
        self.assertEqual([w for w in ("ledger", "dashboard") if w in body.lower()], [])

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
