"""Conformance suite for the seat policy (dot_local/share/agent-harness/seats/seats.json; contract: seats/CONTRACT.md).

One data file says what every seat is. This suite holds each adapter to it:
  - the Claude Code adapter (.chezmoitemplates/fleet_seat) renders each seat file's model, advisor, denies and CLAUDE.md exclusion from it;
  - the Pi adapter (.chezmoitemplates/pi_settings_desired) renders the default model, the subagent model and the thinking levels from it;
  - the T3 workflows' table (seats/models.json, read by load-seat-models.ts) is generated from it by scripts/render_seat_models.py;
  - Antigravity runs the seats whose model is on Antigravity (the coordinator and planner) and the cross-review model, and the table carries them with the catalog's instance.
The loader and validator are scripts/seat_policy.py; the generator is scripts/render_seat_models.py.

    python3 -m unittest discover -s tests/seat-policy -v
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
sys.path.insert(0, str(REPO / "scripts"))
sys.dont_write_bytecode = True
import seat_policy  # noqa: E402
import render_seat_models  # noqa: E402
import source_slice  # noqa: E402
import source_tree  # noqa: E402

SEATS_DIR = REPO / "dot_local/share/agent-harness/seats"
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}
FOUR_TOOLS = ["ListAgents", "ReportFindings", "ScheduleWakeup", "Workflow"]
POLICY = seat_policy.check()
CLAUDE_SEATS = [s for s, d in POLICY["seats"].items() if "claude" in d]


def chezmoi_render(text, profile):
    """Render a template text with the real chezmoi, as the profile, in an empty home (no hooks from the developer's own config)."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("{}\n")
        data = {"profile": profile, **(WORK_DATA if profile == "axon-work-computer" else {})}
        r = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config), "--config-format", "yaml", "--destination", str(home),
                            "execute-template", "--override-data", json.dumps(data)],
                           input=text, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)
    assert r.returncode == 0, r.stderr
    return r.stdout


_SEAT_FILES = {}


def seat_file(seat, profile="personal"):
    if (seat, profile) not in _SEAT_FILES:
        _SEAT_FILES[(seat, profile)] = json.loads(chezmoi_render('{{ includeTemplate "fleet_seat" (dict "seat" "%s" "ctx" .) }}' % seat, profile))
    return _SEAT_FILES[(seat, profile)]


_PI = {}


def pi_settings(profile):
    if profile not in _PI:
        _PI[profile] = json.loads(chezmoi_render((REPO / ".chezmoitemplates/pi_settings_desired").read_text(encoding="utf-8"), profile))
    return _PI[profile]


def broken(change):
    """A copy of the real policy with `change(copy)` applied, and the problems the validator finds in it."""
    p = copy.deepcopy(POLICY)
    change(p)
    return seat_policy.validate(p)


class PolicyDataTest(unittest.TestCase):
    def test_the_real_file_is_sound(self):
        self.assertEqual(seat_policy.validate(POLICY), [])
        self.assertEqual(seat_policy.check(), POLICY)  # check() returns the policy, and raises on a bad one

    def test_every_playbook_exists_or_says_why_not(self):
        for name, seat in POLICY["seats"].items():
            if "variant_of" in seat:
                continue
            playbook = seat["playbook"]
            self.assertTrue(playbook.startswith("none: ") or (SEATS_DIR / playbook).is_file(), (name, playbook))

    def test_every_model_reference_is_a_catalog_key_or_says_why_not(self):
        for name, seat in POLICY["seats"].items():
            self.assertTrue(seat["model"] in POLICY["models"] or seat["model"].startswith("unset: "), name)
            for extra in seat.get("extra_reviewers", []):
                self.assertIn(extra["model"], POLICY["models"])

    def test_a_model_and_effort_appear_once(self):
        pairs = [(m["harness"], m["model"], json.dumps(m.get("option"), sort_keys=True)) for m in POLICY["models"].values()]
        self.assertEqual(len(pairs), len(set(pairs)))
        # seats point at one catalog entry, they do not retype it: builder, builder_small and scout share Haiku; coordinator and planner share Neon; lead is Sonnet
        self.assertEqual({POLICY["seats"][s]["model"] for s in ("builder", "builder_small", "scout")}, {"haiku-xhigh"})
        self.assertEqual({POLICY["seats"][s]["model"] for s in ("coordinator", "planner")}, {"gemini-neon-high"})
        self.assertEqual(POLICY["seats"]["lead"]["model"], "sonnet-high")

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
            "an advisor that is not in the catalog": lambda p: p["seats"]["builder"]["claude"].update(advisor_model="nope"),
            "a Claude block without its lists": lambda p: p["seats"]["lead"]["claude"].pop("skills_keep"),
            "a wrong version": lambda p: p.update(version=2),
            "a model with no harness": lambda p: p["models"]["opus-medium"].update(harness="vim"),
            "a Pi provider block with no provider": lambda p: p["models"]["opus-medium"].update(pi={"providers": {}}),
            "an extra reviewer that is not in the catalog": lambda p: p["seats"]["reviewer"]["extra_reviewers"][0].update(model="nope"),
            "an Antigravity model with no instance": lambda p: p["models"]["gemini-neon-high"].pop("instance"),
            "an instance on a model that is not on Antigravity": lambda p: p["models"]["opus-medium"].update(instance="coordinator"),
            "an extra reviewer that carries its own instance": lambda p: p["seats"]["reviewer"]["extra_reviewers"][0].update(instance="antigravity"),
            "an extra reviewer that is not on Antigravity": lambda p: p["seats"]["reviewer"]["extra_reviewers"][0].update(model="sonnet-high"),
        }
        for what, change in cases.items():
            with self.subTest(what):
                self.assertTrue(broken(change), what)
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.check({"version": 2})

    def test_project_names_what_each_harness_runs(self):
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.project("vim", "lead")
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.project("claude", "nobody")
        with self.assertRaises(seat_policy.PolicyError):
            seat_policy.project("claude", "lead", profile="mars")
        self.assertEqual(seat_policy.project("claude", "lead")["model"], "claude-sonnet-5-5")
        self.assertEqual(seat_policy.project("pi", "lead", "axon-work-computer"), {"model": "anthropic/claude-sonnet-5-5"})
        self.assertEqual(seat_policy.project("pi", "lead", "personal"), {"model": "claude-compat/claude-sonnet-5-5"})
        self.assertEqual(seat_policy.project("claude", "builder_small")["instanceId"], "seat-builder")
        self.assertTrue(seat_policy.project("claude", "computer").startswith("unsupported: "))
        self.assertTrue(seat_policy.project("antigravity", "lead").startswith("unsupported: the seat runs claude"))
        self.assertTrue(seat_policy.project("claude", "coordinator").startswith("unsupported: the seat runs antigravity"))
        self.assertNotIn("cross-review", seat_policy.project("antigravity", "lead"))

    def test_the_coordinator_and_planner_run_on_antigravity_and_the_reviewer_is_unchanged(self):
        want = {"label": "Gemini 4 Neon high (via Antigravity)", "instanceId": "antigravity", "model": "gemini-4-neon", "options": [{"id": "thought_level", "value": "high"}]}
        for seat in ("coordinator", "planner", "reviewer"):
            self.assertEqual(seat_policy.project("antigravity", seat), want, seat)

    def test_a_seat_whose_model_models_json_cannot_launch_is_refused(self):
        for what, change in {"an unset model": lambda p: p["seats"]["lead"].update(model="unset: nothing launches this seat"),
                             "a Pi model": lambda p: p["seats"]["lead"].update(model="gpt-sol-high")}.items():
            with self.subTest(what):
                p = copy.deepcopy(POLICY)
                change(p)
                with self.assertRaises(seat_policy.PolicyError):
                    seat_policy._run_harness(p, "lead")
                with self.assertRaises(seat_policy.PolicyError):
                    seat_policy.seat_models(p)

    def test_a_seat_that_is_not_run_by_a_harness_says_so(self):
        # no empty answer: a harness a seat does not run gets "unsupported: <reason>"
        for seat in POLICY["seats"]:
            for harness in seat_policy.HARNESSES:
                for profile in ("personal", "axon-work-computer"):
                    got = seat_policy.project(harness, seat, profile)
                    self.assertTrue(isinstance(got, dict) and got.get("model") or (isinstance(got, str) and got.startswith("unsupported: ") and len(got) > 14), (seat, harness, profile, got))


class ModelsTableTest(unittest.TestCase):
    def test_the_table_holds_no_stray_answer_and_no_sonnet_builder(self):
        text = (SEATS_DIR / "models.json").read_text(encoding="utf-8")
        self.assertNotIn("unsupported", text)
        table = json.loads(text)
        for seat in ("builder", "builder_small"):
            self.assertEqual((table[seat]["instanceId"], table[seat]["model"]), ("seat-builder", "claude-haiku-5-5"), seat)
            self.assertNotIn("sonnet", json.dumps(table[seat]))
        for seat in ("coordinator", "planner"):
            self.assertEqual((table[seat]["instanceId"], table[seat]["model"]), ("antigravity", "gemini-4-neon"), seat)
        self.assertEqual(table["lead"]["model"], "claude-sonnet-5-5")

    def test_models_json_is_what_the_policy_says(self):
        self.assertEqual((SEATS_DIR / "models.json").read_text(encoding="utf-8"), render_seat_models.render())
        self.assertEqual(json.loads((SEATS_DIR / "models.json").read_text()), seat_policy.seat_models())

    def test_the_check_mode_fails_on_a_stale_table_and_the_write_mode_fixes_it(self):
        saved = render_seat_models.TARGET
        with tempfile.TemporaryDirectory() as tmp:
            render_seat_models.TARGET = Path(tmp) / "models.json"
            try:
                shutil.copy(saved, render_seat_models.TARGET)
                self.assertEqual(render_seat_models.main(["--check"]), 0)
                render_seat_models.TARGET.write_text(render_seat_models.TARGET.read_text().replace("claude-haiku-5-5", "claude-haiku-5-4"))
                self.assertEqual(render_seat_models.main(["--check"]), 1)
                self.assertEqual(render_seat_models.main([]), 0)
                self.assertEqual(render_seat_models.main(["--check"]), 0)
                self.assertEqual(render_seat_models.main(["--nope"]), 2)
            finally:
                render_seat_models.TARGET = saved

    def test_the_command_line_check_passes_on_the_real_tree(self):
        r = subprocess.run([sys.executable, str(REPO / "scripts/render_seat_models.py"), "--check"], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        r = subprocess.run([sys.executable, str(REPO / "scripts/seat_policy.py")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("builder_small", r.stdout)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_the_workflows_loader_reads_what_the_policy_projects(self):
        """load-seat-models.ts is what the T3 workflows call: its answer for each seat is the policy's projection (Antigravity's reviewer included)."""
        script = ('import { loadSeatModels, modelOf } from %s; const m = loadSeatModels();'
                  'console.log(JSON.stringify({ seats: Object.fromEntries(["coordinator","lead","planner","builder","builder_small","scout"].map(s => [s, modelOf(m[s])])), reviewers: m.reviewers.map(r => ({ name: r.name, ...modelOf(r) })) }))'
                  % json.dumps(str(SEATS_DIR / "load-seat-models.ts")))
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True, text=True,
                           env={**os.environ, "SEAT_MODELS_PATH": str(SEATS_DIR / "models.json")})
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        for seat, model in got["seats"].items():
            want = seat_policy.project(seat_policy._run_harness(POLICY, seat), seat)
            self.assertEqual(model, {"instanceId": want["instanceId"], "model": want["model"], "options": want["options"]}, seat)
        neon = [x for x in got["reviewers"] if x["name"] == "neon"][0]
        want = seat_policy.project("antigravity", "reviewer")
        self.assertEqual(neon, {"name": "neon", "instanceId": "antigravity", "model": want["model"], "options": want["options"]})
        self.assertEqual(neon["options"], [{"id": "thought_level", "value": "high"}])  # Antigravity's effort option is thought_level, not effort
        self.assertEqual([x["name"] for x in got["reviewers"]], ["opus", "neon"])


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class ClaudeAdapterTest(unittest.TestCase):
    def test_each_seat_file_follows_the_policy(self):
        for seat in CLAUDE_SEATS:
            with self.subTest(seat):
                d, claude, f = POLICY["seats"][seat], POLICY["seats"][seat]["claude"], seat_file(seat)
                four = [] if d["capability"] == "chat" else FOUR_TOOLS
                self.assertEqual(f["permissions"]["deny"], ["Artifact"] + four + claude["deny_extra"])
                self.assertEqual(f["env"], {"COORDINATOR_SEAT": seat})
                self.assertEqual("claudeMdExcludes" in f, bool(claude.get("excludes_user_claude_md")))
                self.assertEqual(f.get("advisorModel"), POLICY["models"][claude["advisor_model"]]["model"] if "advisor_model" in claude else None)
                if claude.get("seat_default_model"):
                    m = POLICY["models"][d["model"]]
                    self.assertEqual((f["model"], f["modelSettings"]), (m["model"], {m["model"]: {"effortLevel": m["option"]["value"]}}))
                else:
                    self.assertNotIn("model", f)
                # a kept skill is never turned off; the policy's keep-list is what the file leaves on
                self.assertEqual(set(claude["skills_keep"]) & set(f["skillOverrides"]), set())

    def test_workflow_authoring_stays_listed_only_for_the_chat_seat(self):
        for seat in CLAUDE_SEATS:
            self.assertEqual("workflow-authoring" in seat_file(seat)["skillOverrides"], POLICY["seats"][seat]["capability"] != "chat", seat)

    def test_the_work_profile_renders_the_same_seat_files(self):
        for seat in CLAUDE_SEATS:
            self.assertEqual(seat_file(seat, "axon-work-computer")["permissions"]["deny"], seat_file(seat)["permissions"]["deny"], seat)

    def test_a_seat_with_no_claude_block_is_refused(self):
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
        coordinator = {"model": opus["model"], "options": [opus["option"]]}
        self.assertIn("model: %s\n" % scout["model"], (REPO / "dot_claude/agents/reader.md").read_text())
        settings = (REPO / "dot_claude/modify_settings.json.tmpl").read_text()
        # the T3 instances (dot_t3/private_userdata/modify_settings.json.tmpl) point the sub-agents of the lead, builder and planner at the scout's model
        self.assertIn('"name" "CLAUDE_CODE_SUBAGENT_MODEL" "value" "%s"' % scout["model"], (REPO / "dot_t3/private_userdata/modify_settings.json.tmpl").read_text())
        self.assertIn('.model = "%s"' % coordinator["model"], settings)
        self.assertIn('.modelSettings["%s"].effortLevel //= "%s"' % (coordinator["model"], coordinator["options"][0]["value"]), settings)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class PiAdapterTest(unittest.TestCase):
    SIDES = {"personal": "personal", "axon-work-computer": "work"}

    def test_pi_defaults_and_thinking_levels_follow_the_policy(self):
        for profile, side in self.SIDES.items():
            with self.subTest(profile):
                s = pi_settings(profile)
                default = POLICY["models"][POLICY["pi"]["defaultModel"]]
                self.assertEqual((s["defaultProvider"], s["defaultModel"]), (default["pi"]["providers"][side], default["model"]))
                want = {"%s/%s" % (POLICY["models"][k]["pi"]["providers"][side], POLICY["models"][k]["model"]): POLICY["models"][k]["option"]["value"]
                        for k in POLICY["pi"]["thinkingLevels"][side]}
                self.assertEqual(s["modelThinkingLevels"], want)
                self.assertEqual(list(s["modelThinkingLevels"]), list(want))  # the order is part of the file
                if side == "personal":
                    sub = POLICY["models"][POLICY["pi"]["subagentModel"]["personal"]]
                    self.assertEqual(s["subagents"], {"defaultModel": "%s/%s" % (sub["pi"]["providers"]["personal"], sub["model"])})
                else:
                    self.assertEqual(s["subagents"], {"defaultModel": "work-glm/test-model", "disableThinking": True})  # machine data, not seat policy

    def test_every_pi_model_a_seat_uses_is_enabled(self):
        for profile in self.SIDES:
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


if __name__ == "__main__":
    unittest.main()
