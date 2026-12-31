"""Render the harness instruction templates for each profile with the real chezmoi.

Verifies profile separation and work-computer isolation: profile-work.md reaches only axon-work-computer,
profile-personal.md and personal-only rules (Blood, kgate test, T3 Update button, no-sandboxing, Main inbox,
native T3 escalation, seat-models/scout/main rules, scheduling) reach only personal, work keeps its employer-repo
privacy rule and ledger rules off personal/termux, and rendered outputs carry no source rulebook tags.
Skipped when chezmoi is not installed.

    python3 -m unittest discover -s tests/instructions-profile -v
"""

import functools
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_slice  # noqa: E402  (a render reads a slice of the source: only the templates its text reaches)
import source_tree  # noqa: E402

TEMPLATES = {
    "claude": ROOT / "dot_claude" / "CLAUDE.md.tmpl",
    "codex": ROOT / "dot_codex" / "modify_AGENTS.md.tmpl",
    "pi": ROOT / "dot_pi" / "private_agent" / "literal_AGENTS.md.tmpl",
}
WORK = "Never merge or deploy without my explicit approval for that change."
PERSONAL = "Merging and deploying approved work is yours to do: if checks pass and it keeps the product requirements, ship it and tell me after."
T3_UPDATE = ("Update T3 only with its Update button, never with `t3 update`. "
             "One exception: the nightly job `t3-nightly` sends T3's own update requests itself.")
PERSONAL_TESTS = ("On personal Linux, run tests with `kgate test FILE [Class.test_m]` or `kgate test FOLDER` "
                  "(one named test runs here for up to a minute; the rest go to the cluster), and run other heavy test or build jobs with `run-and-wake -- kgate -- <cmd>`.")
NO_SANDBOX = ("Do not add sandboxing or require it as a condition of work unless Michael explicitly asks for it. "
              "Respect existing access controls and task permissions.")
SEAT_HEADING = "## Agent seats and models"
SEAT_ROWS = {
    "axon-work-computer": (
        "| Coordinator | Gemini 4 Neon medium, Cursor (gemini-4-neon) |",
        "| Lead | Sonnet 5.5 high, Claude Code (claude-sonnet-5-5) |",
        "| Planner | Gemini 4 Neon medium, Cursor (gemini-4-neon) |",
        "| Reviewer | Gemini 4 Neon medium, Cursor (gemini-4-neon) |",
        "| Builder | GLM 5.3 Flash H200 high, Pi (work-glm/test-model) |",
        "| Computer use | Sonnet 5.5 high, Claude Code (claude-sonnet-5-5) |",
    ),
}
SCOUT_LINE = "- A scout is for wide reading and searching that needs no judgment. It reports what it found and changes nothing."
ADVISOR_LIMIT = (
    "Advisor tool. If you have it, call it only when you are stuck. This replaces the tool's own "
    "advice to call it before you start and before declaring done. "
    "A helper (a sub-agent started with the Agent tool) never calls it."
)
CLI_PROXY_LINE = "- Computer use runs through my cli proxy, like the other seats."
WORK_ESCALATION_HEADING = "## Work escalation"
PERSONAL_ESCALATION_HEADING = "## Escalation (native T3)"
PERSONAL_ESCALATION = (
    "A lead hands a decision up by sending it, with its recommendation, to the pinned Coordinator thread with `t3_thread_send`, "
    "one question in plain words. The coordinator opens each decision for me as a `decision` T3 question card (T3's Workflows page, "
    '"Questions waiting on you", or "what\'s open?" in Main) and keeps FYIs in its own thread. It does not use a question tool, '
    "because that tool holds its pane. A worker still goes to its lead."
)
SENT_ALREADY = (
    "A message to a thread on another machine that ends with \"The linked environment's answer did not match this version\" has arrived there: "
    "look at that thread, and do not send it again."
)
MAIN_INBOX_HEADING = "## Main: what's open and what happened"
MAIN_INBOX_TOKENS = ("load the `main-inbox` skill", "forwarding inbox-off decisions", "In Main (the Antigravity chat thread), for any inbox, status or check-in question")
BLOOD_DEFAULT = (
    "Write new programs and all approved rewrites in Blood. A small gain is no reason to skip or delay a rewrite. "
    "Never ask for an exception. Name any technical blocker and make solving it the next job. "
    "For each rewrite, compare speed, size, correctness and test coverage before and after.\n"
    "Use the supplied pieces first (std and Blood's pkg/*) before writing your own.\n"
    "Before writing Blood, read the relevant sections of blood guide testing. Keep parsing and I/O at the edges. "
    "Wire replaceable dependencies there (blood guide effects, Services and provide). "
    "Keep tests that check exact outcomes and state after failure. Use property tests for general rules, "
    "deterministic simulations for sequences, failure injection for dependency errors, fuzzing for parsers "
    "and model checking for small state machines when they fit."
)
SCHEDULE_HEADING = "## Scheduled work"
SCHEDULE_RULE = (
    "A schedule is agent work if a run starts or messages a model. On personal hosts, standing agent schedules run "
    "as native T3 workflows (`~/.t3/workflows/`), and I approve each one first unless it is a one-off less than 24 hours out."
)
BAR_HEADING = "## The bar"
WORK_NO_ROW_LINE = (
    "On this machine, never add a row for an employer repo to dotfiles (that would put its name in a public repo): "
    "after Michael answers, the answer holds for the session."
)
BAR_TABLE_HEADING = "## Bar table"
BAR_ROWS = {
    "personal": (
        "| `github.com/cartwmic/loop-engine`, `gitea.internal.cartwmic.com/cartwmic/loop-engine` | shared |",
        "| `github.com/cartwmic/dotfiles`, `gitea.internal.cartwmic.com/cartwmic/dotfiles` | shared |",
        "| `github.com/cartwmic/*`, `gitea.internal.cartwmic.com/cartwmic/*` | personal |",
    ),
    "axon-work-computer": (
        "| `git.example.test/*`, `github.com/axon-*` | shared |",
        "| `github.com/cartwmic/dotfiles` | shared |",
        "| `github.com/cartwmic/coordinator` | personal |",
    ),
}
CURSOR = ROOT / "dot_cursor" / "rules" / "agent-harness.mdc.tmpl"
WORKER = ROOT / "dot_claude" / "fleet" / "worker" / "CLAUDE.md.tmpl"   # builder, planner, reviewer and scout load this instead of ~/.claude/CLAUDE.md
GEMINI = ROOT / "dot_gemini" / "GEMINI.md.tmpl"

# The local data keys the work profile requires (docs/profiles.md, "Local data keys"); placeholder values.
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


def render(template, profile):
    return _render(template.read_text(encoding="utf-8"), profile)


@functools.cache
def _render(text, profile):
    """One chezmoi call per template text and profile in a process: the render reads only those (and the source), and the tests ask for the same pairs again and again."""
    with tempfile.TemporaryDirectory() as home:
        config = Path(home) / "chezmoi.yaml"
        config.write_text("{}\n")
        result = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config), "execute-template", "--override-data", json.dumps({"profile": profile, **(WORK_DATA if profile == "axon-work-computer" else {})})],
            input=text, capture_output=True, text=True, timeout=120,
        )
    assert result.returncode == 0, result.stderr
    return result.stdout


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class InstructionProfileTests(unittest.TestCase):
    def test_every_harness_and_profile(self):
        for name, template in TEMPLATES.items():
            for profile, want, not_want in (
                ("personal", PERSONAL, WORK),
                ("axon-work-computer", WORK, PERSONAL),
                ("termux", None, None),
            ):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    if profile == "personal":
                        self.assertIn("`change intent FILE`", text)
                        self.assertIn("`change intent FILE --ask`", text)
                        self.assertNotIn("a Loop Engine run's intent", text)
                    else:
                        self.assertNotIn("change intent FILE", text)
                    if want:
                        self.assertEqual(text.count(want), 1)
                        self.assertNotIn(not_want, text)
                    else:
                        self.assertNotIn(WORK, text)
                        self.assertNotIn(PERSONAL, text)
                    self.assertEqual(profile == "axon-work-computer", "## Work computer" in text)
                    self.assertEqual(profile == "personal", "## Personal computer" in text)
                    self.assertEqual(text.count(T3_UPDATE), int(profile == "personal"))

    def test_the_ledger_is_work_only(self):
        # profile-work.md carries the ledger mechanism; personal and termux never name it.
        for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(WORK_ESCALATION_HEADING), int(profile == "axon-work-computer"))
                    if profile != "axon-work-computer":
                        self.assertNotIn("ledger", text)

    def test_personal_escalation_and_personal_rules_stay_off_work_and_termux(self):
        for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    is_personal = int(profile == "personal")
                    self.assertEqual(text.count(PERSONAL_ESCALATION), is_personal)
                    self.assertEqual(text.count(PERSONAL_ESCALATION_HEADING), is_personal)
                    self.assertEqual(text.count(SENT_ALREADY), is_personal)
                    self.assertEqual(text.count(MAIN_INBOX_HEADING), is_personal)
                    self.assertEqual(text.count(PERSONAL_TESTS), is_personal)
                    self.assertEqual(text.split("\n").count(NO_SANDBOX), is_personal)
                    self.assertEqual(text.count(SCOUT_LINE), is_personal)
                    for token in MAIN_INBOX_TOKENS:
                        self.assertGreaterEqual(text.count(token), is_personal, token)
                        if not is_personal:
                            self.assertEqual(text.count(token), 0, f"{token} reached {profile}")
                    self.assertEqual(text.count("does not ask me directly"), 1)
                    self.assertNotIn("lead asks", text)
                    if profile != "axon-work-computer":
                        self.assertNotIn("a lead records the decision", text)
                    else:
                        self.assertNotIn("| Main |", text)
                        self.assertNotIn("Scout", text)

    def test_gemini_render_is_personal_only_and_native_t3(self):
        # dot_gemini/GEMINI.md.tmpl has no profile branches (it is ignored on every other profile in .chezmoiignore), so only personal is rendered.
        text = render(GEMINI, "personal")
        self.assertEqual(text.count(PERSONAL_ESCALATION), 1)
        self.assertEqual(text.count(PERSONAL_ESCALATION_HEADING), 1)
        self.assertEqual(text.count(MAIN_INBOX_HEADING), 1)
        self.assertEqual(text.count(PERSONAL_TESTS), 1)
        self.assertEqual(text.split("\n").count(NO_SANDBOX), 1)
        for token in MAIN_INBOX_TOKENS:
            self.assertIn(token, text)
        self.assertNotIn("ledger", text)
        self.assertIn(".local/share/agent-harness/canonical/skills/main-inbox", (ROOT / ".chezmoiignore").read_text(encoding="utf-8"))

    def test_no_render_carries_tier_tags_or_the_main_model_note(self):
        # The labels stay in the source rulebook. 16 renders: 5 harnesses x 3 profiles, and gemini on personal.
        cases = [(name, profile, template) for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items() for profile in ("personal", "axon-work-computer", "termux")]
        cases.append(("gemini", "personal", GEMINI))
        self.assertEqual(len(cases), 16)
        for name, profile, template in cases:
            with self.subTest(harness=name, profile=profile):
                text = render(template, profile)
                self.assertNotIn("<!-- rule", text)
                self.assertNotIn("[tier:", text)
                self.assertNotIn("main session is meant to run", text)

    def test_the_blood_default_rule_is_in_every_personal_render_only(self):
        self.assertEqual(render(GEMINI, "personal").count(BLOOD_DEFAULT), 1)
        for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(BLOOD_DEFAULT), int(profile == "personal"))
                    if profile != "personal":
                        self.assertNotIn("blood", text.lower())
        principles = (ROOT / "dot_local" / "share" / "agent-harness" / "design-principles.md").read_text(encoding="utf-8")
        self.assertNotIn("blood", principles.lower())

    def test_only_the_approved_work_install_launchers_and_guide_reference_blood(self):
        for goos in ("darwin", "linux"):
            cm = source_tree.ScratchChezmoi("axon-work-computer")
            override = json.dumps({"profile": "axon-work-computer", "chezmoi": {"os": goos}, **WORK_DATA})
            res = cm.run("archive", "--format=tar", "--override-data", override, check=True)
            names = set()
            references = set()
            with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r:") as tf:
                for member in tf.getmembers():
                    if member.isfile():
                        names.add(member.name)
                        data = tf.extractfile(member).read()
                        if b"blood" in data.lower():
                            references.add(member.name)
            expected = {"68_blood.sh", ".local/bin/blood-exec", ".local/bin/repo-facts"} if goos == "darwin" else set()
            expected.update({".local/bin/shx-waiting", ".local/share/shx/README.md"})
            self.assertEqual(references, expected, goos)
            self.assertGreater(len(names), 100)
            self.assertNotIn(".local/share/agent-harness/canonical/instructions/profile-personal.md", names, goos)

    def test_advisor_is_for_when_stuck_at_work_and_not_named_on_personal(self):
        for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items():
            for profile, count in (("personal", 0), ("axon-work-computer", 1)):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(ADVISOR_LIMIT), count)
                    self.assertEqual(text.lower().count("advisor tool"), count)

    def test_work_seat_table_has_the_computer_use_row(self):
        for name, template in TEMPLATES.items():
            with self.subTest(harness=name):
                text = render(template, "axon-work-computer")
                self.assertEqual(text.count(SEAT_HEADING), 1)
                for row in SEAT_ROWS["axon-work-computer"]:
                    self.assertEqual(text.count(row), 1)
                self.assertNotIn(CLI_PROXY_LINE, text)
                self.assertNotIn("127.0.0.1:9333", text)   # the tool rule lives in the using-computer skill

    def test_termux_has_no_seat_table(self):
        for name, template in TEMPLATES.items():
            with self.subTest(harness=name):
                self.assertNotIn(SEAT_HEADING, render(template, "termux"))

    def test_scheduling_rule_is_personal_only(self):
        for name, template in TEMPLATES.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(SCHEDULE_HEADING), int(profile == "personal"))
                    self.assertEqual(text.count(SCHEDULE_RULE), int(profile == "personal"))
                    self.assertEqual("schedule-approvals.yaml" in text, profile == "personal")

    def test_bar_rule_and_table_in_every_harness(self):
        for name, template in TEMPLATES.items():
            for profile in ("personal", "axon-work-computer"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(BAR_HEADING), 1)
                    self.assertEqual(text.count(WORK_NO_ROW_LINE), int(profile == "axon-work-computer"))
                    self.assertEqual(text.count(BAR_TABLE_HEADING), 1)
                    self.assertLess(text.index(BAR_HEADING), text.index(BAR_TABLE_HEADING))
                    for row in BAR_ROWS[profile]:
                        self.assertEqual(text.count(row), 1)
                    # First match wins: the rows must stay in BAR_ROWS order.
                    places = [text.index(row) for row in BAR_ROWS[profile]]
                    self.assertEqual(places, sorted(places))
                    other = "axon-work-computer" if profile == "personal" else "personal"
                    for row in BAR_ROWS[other]:
                        self.assertNotIn(row, text)

    def test_termux_has_the_rule_but_no_table(self):
        for name, template in TEMPLATES.items():
            with self.subTest(harness=name):
                text = render(template, "termux")
                self.assertEqual(text.count(BAR_HEADING), 1)
                self.assertNotIn(BAR_TABLE_HEADING, text)


if __name__ == "__main__":
    unittest.main()
