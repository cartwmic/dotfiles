"""Render the three harness instruction templates for each profile with the real chezmoi.

The subagents, ownership and escalation paragraphs are in every render, ownership directly before escalation. profile-work.md is included only for axon-work-computer and
profile-personal.md only for personal; termux gets neither. The ledger sentences are work-only (profile-work.md); personal and termux never name the ledger,
and personal carries the native T3 escalation paragraph (P-24). Skipped when chezmoi is not installed.

    python3 -m unittest discover -s tests/instructions-profile -v
"""

import functools
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_slice  # noqa: E402  (a render reads a slice of the source: only the templates its text reaches)
INSTR = ROOT / "dot_local" / "share" / "agent-harness" / "canonical" / "instructions"
TEMPLATES = {
    "claude": ROOT / "dot_claude" / "CLAUDE.md.tmpl",
    "codex": ROOT / "dot_codex" / "modify_AGENTS.md.tmpl",
    "pi": ROOT / "dot_pi" / "private_agent" / "literal_AGENTS.md.tmpl",
}
WORK = "Never merge or deploy without my explicit approval for that change."
PERSONAL = "Merging and deploying approved work is yours to do: if checks pass and it keeps the product requirements, ship it and tell me after."
SEAT_HEADING = "## Agent seats and models"
SEAT_POINTER = "The seat models live in `~/.config/agent-harness/seat-models.json`."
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
BUILDER_RULE = "- The builder executes a plan on its seat model (`seat-models get builder`); there is no larger builder fallback. Opus coordinates, plans, synthesizes swarms and reviews; it does not build."
MAIN_RULE = ("- The `main` seat in the file is the model my own main session is meant to run. The harness defaults (Claude Code, Pi) are set separately; "
             "the file does not switch them.")
OLD_MAIN_RULE = "Sessions I open myself are not covered by this table."
SCOUT_LINE = "- A scout is for wide reading and searching that needs no judgment. It reports what it found and changes nothing."
ADVISOR_LIMIT = (
    "Advisor tool. If you have it, call it once per session, early, before you commit to an approach. This replaces the tool's own "
    "advice to call it again before declaring done. Call it a second time only when you are stuck or changing approach. "
    "A helper (a sub-agent started with the Agent tool) never calls it."
)
CLI_PROXY_LINE = "- Computer use runs through my cli proxy, like the other seats."
WORK_SEAT_BULLETS = (
    "- Coordinator, the planner and the reviewer use Cursor (`gemini-4-neon`, `medium` effort). Leads use Claude Code (Anthropic, `claude-sonnet-5-5`, `high` effort); T3 provider claudeAgent. "
    "Builders use Pi (`work-glm/test-model`, `high` thinking). Computer use uses Claude Code (Anthropic, `claude-sonnet-5-5`, `high` effort).",
)
SUBAGENTS = (
    "Subagents. Prefer to use subagents. In a session I open myself that is not a seat, confirm with me at the start "
    "when you will use subagents and which models they will use; if that is not clear, ask again, and do not guess. "
    "In a seat session (coordinator, lead, planner, builder or reviewer: its brief's first line names the seat), do "
    "not ask me which subagents or models to use: the seat table decides, and the brief says the rest."
)
ESCALATION = (
    "Decisions and escalation. Decide anything that doesn't materially matter yourself, and don't ask about it: "
    "library choices, naming, style, reversible implementation details. Escalate only what materially matters: "
    "one-way doors, security or privacy, buying things (hardware, subscriptions, paid services), deleting data, "
    "behaviour other people will see, and taste or product calls only I can make. Never ask me about spend on agent "
    "work: report it. Escalate up the chain, not around it: a worker goes to its lead, a lead to the coordinator, the "
    "coordinator to me. Each level settles what it can before passing anything up. If running something could answer "
    "the question, run it instead. When you do ask: one question at a time, with your recommendation. The "
    "coordinator, and any session I open myself, ask me directly, with your harness's question tool where the seat has one. "
    "A lead, planner, builder or reviewer session does not ask me directly: a worker goes to its lead, and a lead hands "
    "the decision up to the coordinator, who asks me. No is an acceptable answer."
)
# Work only (profile-work.md, "Work escalation"): the ledger mechanism. Every fragment is word for word the sentence that used to sit in the common text.
WORK_ESCALATION = (
    "a lead records the decision with `ledger open` and stops, so the coordinator asks me.",
    "`ledger open --question` needs `--because` (one of the fixed reasons; the command lists them) and refuses an id with no words beside it, "
    "so say what each ask or decision is in plain words.",
    "a lead records it with `ledger open`",
)
WORK_ESCALATION_HEADING = "## Work escalation"
# Personal only (profile-personal.md, P-24): the native T3 path.
PERSONAL_ESCALATION_HEADING = "## Escalation (native T3)"
PERSONAL_ESCALATION = (
    "A lead hands a decision up by sending it, with its recommendation, to the pinned Coordinator thread with `t3_thread_send`, "
    "one question in plain words. The coordinator opens each decision for me as a `decision` T3 question card (T3's Workflows page, "
    '"Questions waiting on you", or "what\'s open?" in Main) and keeps FYIs in its own thread. It does not use a question tool, '
    "because that tool holds its pane. A worker still goes to its lead."
)
# Personal only. profile-personal.md keeps one pointer (P-30) to the on-demand skill canonical/skills/main-inbox/SKILL.md, which holds the Main inbox
# rules (P-26 to P-29 and P-31). The commands are the contract: a phone has no Workflows page.
MAIN_INBOX_HEADING = "## Main: what's open and what happened"
MAIN_INBOX_TOKENS = ("load the `main-inbox` skill", "forwarding inbox-off decisions", "In Main (the Antigravity chat thread), for any inbox, status or check-in question")  # the pointer: each personal render carries it
MAIN_MOVED_TOKENS = ('**"What\'s open?"**', "decision-answer list", "DECISION_NOTE_END", "coordinator-digest --since", "fleet-view --door main")  # moved out: no render carries them
MAIN_SKILL = INSTR.parent / "skills" / "main-inbox" / "SKILL.md"
MAIN_SKILL_TOKENS = (
    "open-items", "approve-plan", "approve-merge", "revise", "hold", "when `other` is listed", "decision-answer send --run <runId> --wait <name> --id ans-<runId>-<name>",
    "--reason-stdin <<'DECISION_NOTE_END'", "DECISION_NOTE_END", "run `open-items` again", "coordinator-digest --since", "fleet-view --door main",
    "What's currently moving?", "catch me up", "**Any general check-in or status question**", "(answered by Main)", "Decision needed [", "DECISION_MSG_END", "never reuse an `--id`", "already answered",
    "needs a reason", "Kept until a run waits for it.", "Delivered.", "Already delivered.", "Nothing is open.", "Never change my choice and never write a reason for me.",
    "124", "nothing was posted", "t3 workflow store set decision-inbox",
)
BAR_HAND_UP = "a worker goes to its lead, a lead hands it up, the coordinator asks me and puts the answer in the brief."
DOGFOOD = (
    'Dogfood, not trials. No trials, pilots or phased enrolment ("one lead first", "seven days on one repo"): they do not give signal fast '
    "enough. The quickest path forward is always dogfooding: when a change is built, switch it on for real use. We still log and record "
    "measures to make decisions as if we were in a trial. So every plan, design and brief names the measures and where they are logged, "
    "gives the number that would change course, and keeps a one-command way back. No step waits on an observation period. Building in "
    "small steps is fine when each step is switched on as it lands."
)
OLD_LINES = (
    "At the start of a session, confirm with the user when you will use subagents",
    "using your harness's question tool. No is an acceptable answer.",
    "security or privacy, spending, deleting data",
)
OWNERSHIP = (
    "Ownership. A codebase you work in is yours: what it's for and how it's built are your call, and you'll keep "
    "building on it. Merge duplicate code and fix bugs you find nearby. The escalation rules below still hold."
)
SCHEDULE_HEADING = "## Scheduled work"
SCHEDULE_RULE = (
    "A schedule is agent work if a run starts or messages a model. On personal hosts, standing agent schedules run "
    "as native T3 workflows (`~/.t3/workflows/`), and I approve each one first unless it is a one-off less than 24 hours out."
)
BAR_HEADING = "## The bar"
BAR_QUESTION = (
    "What is the bar for <repo>? Personal (my own project, good enough) or shared "
    "(work I share and want to be proud of)?"
)
BAR_HOLD_SHARED = "Until it is answered, hold the work to `shared` and do not cite §10."
BAR_STATEMENT = 'Say the bar in one line before your first plan, change or review in the repo ("Bar: cartwmic/loop-engine = shared"), so I can correct it.'
WORK_NO_ROW_LINE = (
    "On this machine, never add a row for an employer repo to dotfiles (that would put its name in a public repo): "
    "after Michael answers, the answer holds for the session."
)
BAR_LOOP_ENGINE = (
    "the lead approves a Loop Engine run's intent itself and starts the run, without my sign-off. "
    "`shared`: work I share with other people and want to be proud of; §10 does not apply; "
    "I sign off a Loop Engine run's intent before it starts."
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
ENFORCEMENT_HEADING = "## Enforcement: the inverted pyramid (stopgap)"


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
    def test_fragments_hold_the_exact_rule(self):
        self.assertIn(WORK, (INSTR / "profile-work.md").read_text())
        self.assertIn(PERSONAL, (INSTR / "profile-personal.md").read_text())
        self.assertIn(ESCALATION, (INSTR / "AGENTS.md").read_text())
        self.assertIn(BAR_HAND_UP, (INSTR / "AGENTS.md").read_text())
        self.assertNotIn("ledger", (INSTR / "AGENTS.md").read_text())
        self.assertNotIn("ledger", (INSTR / "profile-personal.md").read_text())
        self.assertIn(WORK_ESCALATION_HEADING, (INSTR / "profile-work.md").read_text())
        self.assertIn(PERSONAL_ESCALATION, (INSTR / "profile-personal.md").read_text())
        self.assertIn(OWNERSHIP + "\n\n" + ESCALATION, (INSTR / "AGENTS.md").read_text())
        self.assertIn(OWNERSHIP, (INSTR / "AGENTS.md").read_text())
        self.assertIn(SUBAGENTS, (INSTR / "AGENTS.md").read_text())
        self.assertIn(DOGFOOD, (INSTR / "AGENTS.md").read_text())

    def test_every_harness_and_profile(self):
        for name, template in TEMPLATES.items():
            for profile, want, not_want in (
                ("personal", PERSONAL, WORK),
                ("axon-work-computer", WORK, PERSONAL),
                ("termux", None, None),
            ):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(ESCALATION), 1)
                    self.assertEqual(text.count(OWNERSHIP), 1)
                    self.assertEqual(text.count(SUBAGENTS), 1)
                    for old in OLD_LINES:
                        self.assertNotIn(old, text)
                    self.assertIn(OWNERSHIP + "\n\n" + ESCALATION, text)
                    self.assertNotIn("Decisions and doors", text)
                    self.assertNotIn("Walk through two-way doors", text)
                    if want:
                        self.assertEqual(text.count(want), 1)
                        self.assertNotIn(not_want, text)
                    else:
                        self.assertNotIn(WORK, text)
                        self.assertNotIn(PERSONAL, text)
                    self.assertEqual(profile == "axon-work-computer", "## Work computer" in text)
                    self.assertEqual(profile == "personal", "## Personal computer" in text)


    def test_the_ledger_is_work_only(self):
        # profile-work.md carries the ledger mechanism; personal and termux never name it. The bar bullet is split the same way.
        for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(BAR_HAND_UP), 1)
                    self.assertEqual(text.count(WORK_ESCALATION_HEADING), int(profile == "axon-work-computer"))
                    for fragment in WORK_ESCALATION:
                        self.assertEqual(text.count(fragment), int(profile == "axon-work-computer"))
                    if profile == "axon-work-computer":
                        self.assertGreater(text.index(WORK_ESCALATION_HEADING), text.index(ESCALATION))
                    else:
                        self.assertNotIn("ledger", text)

    def test_personal_escalation_is_native_t3_and_never_lead_asks(self):
        # Personal: P-24 once. The common text still says a lead does not ask me directly; nothing may say a lead asks me, or records with the ledger.
        for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(PERSONAL_ESCALATION), int(profile == "personal"))
                    self.assertEqual(text.count(PERSONAL_ESCALATION_HEADING), int(profile == "personal"))
                    self.assertEqual(text.count(MAIN_INBOX_HEADING), int(profile == "personal"))
                    for token in MAIN_INBOX_TOKENS:
                        self.assertGreaterEqual(text.count(token), int(profile == "personal"), token)
                        if profile != "personal":
                            self.assertEqual(text.count(token), 0, f"{token} reached {profile}")
                    for token in MAIN_MOVED_TOKENS:
                        self.assertEqual(text.count(token), 0, f"{token} is in the instructions; it moved to the main-inbox skill")
                    self.assertEqual(text.count("does not ask me directly"), 1)
                    self.assertNotIn("lead asks", text)
                    if profile != "axon-work-computer":
                        self.assertNotIn("a lead records the decision", text)

    def test_gemini_render_is_personal_only_and_native_t3(self):
        # dot_gemini/GEMINI.md.tmpl has no profile branches (it is ignored on every other profile in .chezmoiignore), so only personal is rendered.
        text = render(GEMINI, "personal")
        self.assertEqual(text.count(ESCALATION), 1)
        self.assertEqual(text.count(BAR_HAND_UP), 1)
        self.assertEqual(text.count(PERSONAL_ESCALATION), 1)
        self.assertNotIn("ledger", text)
        # Main reads GEMINI.md: it carries the pointer to the skill, and none of the moved prose
        self.assertEqual(text.count(MAIN_INBOX_HEADING), 1)
        for token in MAIN_INBOX_TOKENS:
            self.assertIn(token, text)
        for token in MAIN_MOVED_TOKENS:
            self.assertNotIn(token, text)

    def test_the_main_inbox_skill_carries_every_rule_token_and_is_personal_only(self):
        skill = MAIN_SKILL.read_text(encoding="utf-8")
        self.assertTrue(skill.startswith("---\nname: main-inbox\ndescription: "))
        for token in MAIN_SKILL_TOKENS:
            self.assertIn(token, skill)
        self.assertLess(len(skill.split("\n---\n", 1)[0]), 1500)
        # The skill is personal only: the work and termux profiles ignore it (.chezmoiignore) and their seat files and script 20 leave it out
        self.assertIn(".local/share/agent-harness/canonical/skills/main-inbox", (ROOT / ".chezmoiignore").read_text(encoding="utf-8"))

    def test_the_main_inbox_answer_id_is_per_card_not_a_per_run_counter(self):
        # A run can hold two gates (approve-plan, then approve-plan-o1 after a revise). A counter `ans-<runId>-<n>` restarts at 1 for the
        # second gate, and T3 answers the repeated id `Already delivered.` (exit 0) with nothing delivered. The id must carry the card's name.
        skill = MAIN_SKILL.read_text(encoding="utf-8")
        self.assertNotIn("ans-<runId>-<n>", skill)
        self.assertIn("--id ans-<runId>-<name> --choice", skill)
        self.assertIn("--id ans-<runId>-<name>-2", skill)

    def test_the_harness_readme_send_example_is_per_card_too(self):
        # People copy the README's send example, so it must not show the per-run counter that the skill was fixed away from.
        readme = (ROOT / "dot_local" / "share" / "agent-harness" / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("ans-<runId>-<n>", readme)
        self.assertIn("--id ans-<runId>-<name>", readme)

    def test_main_inbox_general_check_in_runs_all_three_in_order_and_keeps_narrow_checks(self):
        # AGENT-204: a general check-in or status question in Main gets open items, finished FYIs and in-flight work together, in that order.
        # The combined rule is found by its bold lead; each part is checked inside its own clause, so deleting one part fails the test.
        skill = MAIN_SKILL.read_text(encoding="utf-8")
        frontmatter, body = skill.split("\n---\n", 1)
        for phrase in (
            "Use only in Main (the Antigravity chat thread) for any inbox, status, or check-in question",
            "In Main it loads on ANY general check-in or status question (not only listed phrases)",
            "anything new?", "what's up?", "status?", "how are things?", "what did I miss?", "catch me up",
            "what's open?", "what needs my focus?", "what's happened?", "what's currently moving?", "what's moving?",
        ):
            self.assertIn(phrase, frontmatter)
        paragraphs = [p.strip() for p in body.strip().split("\n\n")]
        matches = [p for p in paragraphs if p.startswith("**Any general check-in or status question**")]
        self.assertEqual(len(matches), 1)
        p31 = matches[0]
        self.assertNotIn("\n", p31)  # one unbroken paragraph: one rule unit for rule_tiers.py
        self.assertIn("A narrow ask keeps its single check:", p31)
        combined, rest = p31.split("A narrow ask keeps its single check:", 1)
        self.assertIn("If one of the three fails,", rest)
        narrow, failure = rest.split("If one of the three fails,", 1)
        # the combined rule: the three commands in order, and the fleet view as the third part, never the whole reply
        for command in ("open-items", "coordinator-digest", "fleet-view --door main"):
            self.assertIn(command, combined)
        self.assertLess(combined.index("open-items"), combined.index("coordinator-digest"))
        self.assertLess(combined.index("coordinator-digest"), combined.index("fleet-view --door main"))
        for phrase in ("as the third part", "not as the whole reply", "with the first two parts before it", "in that order as one answer"):
            self.assertIn(phrase, combined)
        self.assertNotIn("as its rules above say", p31)  # the old whole-reply wording that P-29 would bring along
        # the narrow asks keep their single check
        for phrase in ("runs `open-items` only", "runs `coordinator-digest` only", "runs `fleet-view --door main` only",
                       "what's open?", "what needs my focus?", "what happened?", "what's moving?", "what's currently moving?"):
            self.assertIn(phrase, narrow)
        # a failed part: the other two are posted and one line says which failed
        for phrase in ("post the other two", "one line", "failed"):
            self.assertIn(phrase, failure)

    def test_no_render_carries_tier_tags(self):
        # The labels live in seats/rule-tiers.json. 16 renders: 5 harnesses x 3 profiles, and gemini on personal.
        cases = [(name, profile, template) for name, template in {**TEMPLATES, "cursor": CURSOR, "worker": WORKER}.items() for profile in ("personal", "axon-work-computer", "termux")]
        cases.append(("gemini", "personal", GEMINI))
        self.assertEqual(len(cases), 16)
        for name, profile, template in cases:
            with self.subTest(harness=name, profile=profile):
                self.assertNotIn("[tier:", render(template, profile))

    def test_the_dogfood_rule_is_in_every_render_once(self):
        # Presence and count only: this pins the text, it does not (and cannot) check that a plan obeys it.
        for name, template in {**TEMPLATES, "cursor": CURSOR}.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(DOGFOOD), 1)
                    self.assertEqual(text.count("Dogfood, not trials."), 1)

    def test_personal_seat_section_points_at_the_file_and_has_no_table(self):
        for name, template in {**TEMPLATES, "cursor": CURSOR, "gemini": GEMINI, "worker": WORKER}.items():
            with self.subTest(harness=name):
                text = render(template, "personal")
                self.assertEqual(text.count(SEAT_HEADING), 1)
                self.assertEqual(text.count(SEAT_POINTER), 1)
                for gone in ("| Main |", "| Coordinator |", "| Computer use |", "| Swarm workers |"):
                    self.assertNotIn(gone, text)
                self.assertNotIn("Sonnet 5.5 high for anything long", text)
                self.assertEqual(text.count(BUILDER_RULE), 1)
                self.assertNotIn("| Browser work |", text)
                self.assertNotIn("Terra", text)
                self.assertEqual(text.count(CLI_PROXY_LINE), 1)

    def test_the_main_rule_is_in_the_personal_seat_section_only(self):
        for name, template in {**TEMPLATES, "cursor": CURSOR, "gemini": GEMINI, "worker": WORKER}.items():
            with self.subTest(harness=name):
                text = render(template, "personal")
                self.assertEqual(text.count(MAIN_RULE), 1)
                self.assertNotIn(OLD_MAIN_RULE, text)
                section = text[text.index(SEAT_HEADING):text.index("## Bar table")]
                self.assertIn(MAIN_RULE, section)
        for name, template in TEMPLATES.items():
            with self.subTest(harness=name, profile="axon-work-computer"):
                work = render(template, "axon-work-computer")
                self.assertNotIn("| Main |", work)
                self.assertNotIn(MAIN_RULE, work)

    def test_personal_seat_section_has_the_scout_rule_and_no_scout_row(self):
        for name, template in TEMPLATES.items():
            with self.subTest(harness=name):
                personal = render(template, "personal")
                self.assertEqual(personal.count(SCOUT_LINE), 1)
                self.assertNotIn("| Scout |", personal)
                work = render(template, "axon-work-computer")
                self.assertNotIn("Scout", work)

    def test_advisor_is_a_one_call_limit_in_every_render(self):
        for name, template in TEMPLATES.items():
            for profile in ("personal", "axon-work-computer"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(ADVISOR_LIMIT), 1)
                    self.assertEqual(text.count("Advisor tool."), 1)

    def test_work_seat_table_has_the_computer_use_row(self):
        for name, template in TEMPLATES.items():
            with self.subTest(harness=name):
                text = render(template, "axon-work-computer")
                self.assertEqual(text.count(SEAT_HEADING), 1)
                for row in SEAT_ROWS["axon-work-computer"]:
                    self.assertEqual(text.count(row), 1)
                self.assertNotIn("| Browser work |", text)
                self.assertNotIn("| Browser use |", text)
                self.assertNotIn(CLI_PROXY_LINE, text)
                self.assertNotIn("127.0.0.1:9333", text)   # the tool rule lives in the using-computer skill
                for bullet in WORK_SEAT_BULLETS:
                    self.assertEqual(text.count(bullet), 1)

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
                    self.assertEqual(text.count(BAR_QUESTION), 1)
                    self.assertEqual(text.count(BAR_HOLD_SHARED), 1)
                    self.assertEqual(text.count(BAR_LOOP_ENGINE), 1)
                    self.assertEqual(text.count(BAR_STATEMENT), 1)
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

    def test_no_render_carries_the_old_risk_tolerance_block(self):
        for name, template in TEMPLATES.items():
            for profile in ("personal", "axon-work-computer", "termux"):
                with self.subTest(harness=name, profile=profile):
                    self.assertNotIn("Risk tolerance is high", render(template, profile))

    def test_enforcement_heading_renders_for_every_harness_and_profile(self):
        for name, template in {**TEMPLATES, "cursor": CURSOR}.items():
            for profile in ("personal", "axon-work-computer"):
                with self.subTest(harness=name, profile=profile):
                    text = render(template, profile)
                    self.assertEqual(text.count(ENFORCEMENT_HEADING), 1)
                    self.assertLess(text.index(ENFORCEMENT_HEADING), text.index(BAR_HEADING))


if __name__ == "__main__":
    unittest.main()
