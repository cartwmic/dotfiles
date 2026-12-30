"""Installed files, wiring and settings. Run with python3 -m unittest discover -s tests/harness-parity -v."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

REPO = Path(os.environ.get("DOTFILES_ROOT", Path(__file__).resolve().parents[2]))
SCRIPT = Path(__file__).resolve().parents[2] / "scripts/harness_parity.py"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPT.parent), str(REPO / "tests/support"), str(REPO / "dot_local/share/agent-harness/hooks"), str(REPO / "dot_local/share/agent-harness")]
import harness_parity as hp
import parity_table as pt
import source_tree
from work_data import WORK_DATA

M = hp.HARNESS_MANIFEST
WORK = "axon-work-computer"
POD = "personal-pod"
POINTER = "~/.local/share/agent-harness/seats/<seat>.md"
RULE = "A single required rule.\n"
SKILL = "hill-climb"
MARKER = "antigravity-exclude.txt"


# Stands in for `codex app-server`: like Codex, it trusts a hook only when the recorded hash is the hash of what is installed there.
FAKE_CODEX = r"""#!/usr/bin/env python3
import hashlib, json, os, re, sys, tomllib
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
assert sys.argv[1:] == ["app-server"] and home == Path(os.environ["HOME"]) / ".codex"
def hooks():
    path = home / "hooks.json"
    config = home / "config.toml"
    state = tomllib.loads(config.read_text()).get("hooks", {}).get("state", {}) if config.exists() else {}
    for event, groups in json.loads(path.read_bytes())["hooks"].items():
        name = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
        for i, group in enumerate(groups):
            for j, handler in enumerate(group["hooks"]):
                key = f"{path}:{name}:{i}:{j}"
                digest = "sha256:" + hashlib.sha256(json.dumps([name, group.get("matcher"), handler]).encode()).hexdigest()
                saved = state.get(key, {})
                status = {None: "untrusted", digest: "trusted"}.get(saved.get("trusted_hash"), "modified")
                yield dict(key=key, currentHash=digest, trustStatus=status, enabled=saved.get("enabled", True))
for line in sys.stdin:
    request = json.loads(line)
    if "id" in request:
        listed = {"data": [{"hooks": list(hooks())}]} if request["method"] == "hooks/list" else {}
        print(json.dumps({"id": request["id"], "result": listed}), flush=True)
"""


def write_program(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o700)
    return path


def sees(harness, *guards):
    """What these checks hold in the table when the harness shows them every tool."""
    return set().union(*(hp.required(guard, harness) for guard in guards))


def kill_guard(harness):
    return sees(harness, "refuse-pattern-kill")



class Core(unittest.TestCase):
    def fixture(self, profile="personal"):
        self.profile = profile
        self.expected = {}
        for variant in M["profiles"][profile]["variants"]:
            body = RULE + "Second rule.\n"
            if profile != WORK:
                body += POINTER + "\n"
            if variant == "codex":
                body = hp.BEGIN + "\n" + body + hp.END + "\n"
            if variant == "cursor":
                body = "---\nalwaysApply: true\n---\n" + body
            self.expected[variant] = body
        self.actual = self.expected.copy()
        bundles = {SKILL, "main-inbox", "creating-formal-verification", "using-browse"}
        names = bundles - set(M["profiles"][profile]["excluded_skills"])
        self.targets = {name: "/canonical/" + name for name in bundles}
        self.roots = {
            root: {name: hp.Skill(self.targets[name], True, True) for name in names}
            for root in M["profiles"][profile]["skill_roots"]
        }
        self.roots["cursor-local"] = {}
        self.skills = hp.Skills(Path("/canonical"), bundles, self.roots, profile != WORK, profile != WORK, True)
        roster = {"builder": "builder.md", "lead": "lead.md", "homelab-chat": "none"}
        briefs = {"main.md": b"main", "builder.md": b"build", "lead.md": b"lead"}
        self.seats = hp.Seats(roster, roster.copy(), briefs, briefs.copy())
        self.listings = {"instructions": set(M["instructions"]), "skills": bundles,
                         "skill_files": {name + "/SKILL.md" for name in bundles},
                         "seats": set(briefs), "roster": roster}
        self.assertEqual(self.compare(), [])
        self.assertEqual(hp.check_manifest(M, self.listings), [])

    def setUp(self):
        self.fixture()

    def compare(self):
        return hp.compare_parity(M, self.profile, self.expected, self.actual, self.skills, self.seats)

    def fault(self, kind, harness, item=None):
        found = self.compare()
        self.assertTrue(all(set(f) == {"profile", "harness", "item", "kind", "detail"} for f in found))
        self.assertIn((kind, self.profile, harness, item or M["outputs"][harness]),
                      [(f["kind"], f["profile"], f["harness"], f["item"]) for f in found])

    def test_duplicate_rule(self):
        self.actual["claude-main"] += RULE
        self.fault("instruction", "claude-main")

    def everything(self):
        """What each harness has when it lacks only what its list says."""
        wiring = hp.wiring_lacks(hp.LACKS)
        return {name: sees(name, *hp.GUARDS) - set(wiring.get(name, {})) for name in hp.TOOLS}

    def test_only_guards_wired_somewhere_are_required_everywhere(self):
        self.assertEqual(list(hp.guard_failures(WORK, {"claude": set(), "pi": set()})), [])
        found = hp.guard_failures(WORK, {"claude": set(), "pi": {"agent-check"}})
        self.assertEqual([(f["harness"], f["item"]) for f in found], [("claude", "agent-check")])

    def test_a_missing_check_needs_a_reason_and_a_reason_needs_a_missing_check(self):
        table = self.everything()
        wiring = hp.wiring_lacks(hp.LACKS)
        self.assertEqual(list(hp.guard_failures("personal", table)), [])
        for harness in table:
            with self.subTest(harness=harness):
                lost, stale = sorted(table[harness])[0], sorted(wiring.get(harness, {}))[:1]
                found = hp.guard_failures("personal", {**table, harness: table[harness] - {lost} | set(stale)})
                self.assertEqual([(f["harness"], f["item"]) for f in found], [(harness, item) for item in (lost, *stale)])
        self.assertEqual(pt.validate_gaps(hp.LACKS), [])
        for harness, lacks in wiring.items():
            self.assertEqual(set(lacks) - sees(harness, *hp.GUARDS), set(), harness)   # a reason for a check or tool that is gone, or misspelled

    def test_parity_table_is_the_single_source_of_truth(self):
        import importlib.util
        import hooks_render
        from agent_check.domain import models as ac_models

        self.assertIs(hp.GUARDS, pt.GUARDS)
        self.assertIs(hp.LACKS, pt.LACKS)
        self.assertIs(hp.TOOLS, pt.TOOLS)
        self.assertIs(hp.NOT_GUARDS, pt.NOT_GUARDS)
        self.assertEqual(pt.HARNESSES, tuple(pt.TOOLS))
        non_stop = {ac_models.INTENT_RULE.name, ac_models.CLAIM_CHECK_RULE.name}
        discovered_stop = set(ac_models.STOP_RULES) | {
            val.name for val in ac_models.__dict__.values()
            if isinstance(val, ac_models.RuleSpec) and val.name not in non_stop
        }
        self.assertEqual(set(pt.STOP_RULES), discovered_stop)
        # Load the rendered t3_text_gate module so runtime CHECKS mutations (not only the literal) are seen.
        rendered_hooks = hooks_render.hooks_dir("personal")
        with tempfile.TemporaryDirectory() as hooks_tmp:
            for src in rendered_hooks.iterdir():
                if src.is_file():
                    shutil.copy(src, Path(hooks_tmp) / src.name.removeprefix("executable_"))
            spec = importlib.util.spec_from_file_location("_parity_t3_text_gate", Path(hooks_tmp) / "t3_text_gate.py")
            mod = importlib.util.module_from_spec(spec)
            prev_path = list(sys.path)
            sys.path.insert(0, hooks_tmp)
            try:
                spec.loader.exec_module(mod)
            finally:
                sys.path[:] = prev_path
        self.assertEqual(set(pt.T3_TEXT_CHECKS), set(mod.CHECKS))
        # Every Python script in hooks/ must be registered in GUARDS, T3_TEXT_CHECKS, NOT_GUARDS or HOOK_SUPPORT_FILES.
        known_scripts = (
            {Path(s).name for _, scripts, _ in pt.GUARDS.values() for s in scripts}
            | {f"t3_text_{name}.py" for name in pt.T3_TEXT_CHECKS}
            | {name for name in pt.NOT_GUARDS if name.endswith(".py")}
            | set(pt.HOOK_SUPPORT_FILES)
        )
        hook_py_files = {
            p.name.removeprefix("executable_").removesuffix(".tmpl")
            for p in (REPO / "dot_local/share/agent-harness/hooks").iterdir()
            if p.is_file() and p.name.removesuffix(".tmpl").endswith(".py")
        }
        self.assertEqual(hook_py_files - known_scripts, set(), "unregistered hook script(s) in dot_local/share/agent-harness/hooks/")
        covered_guards = {check.split("/", 1)[0] for check in pt.BEHAVIORAL_CHECKS}
        self.assertEqual(covered_guards, set(pt.GUARDS))
        for key in pt.STOP_RULES:
            self.assertIn(f"agent-check/{key}", pt.BEHAVIORAL_CHECKS)
        for key in pt.T3_TEXT_CHECKS:
            self.assertIn(f"t3-text-gate/{key}", pt.BEHAVIORAL_CHECKS)

    def test_gap_policy_requires_open_board_item_except_the_five_accepted_gaps(self):
        self.assertEqual(len(pt.ACCEPTED_GAPS), 5)
        bad_no_item = {"codex": {"agent-check/unverified-assertion@standalone": pt.Gap(reason="missing item")}}
        self.assertEqual([p["kind"] for p in pt.validate_gaps(bad_no_item)], ["gap-policy"])
        bad_card = {"codex": {"agent-check/unverified-assertion@standalone": pt.Gap(reason="wrong card", card=pt.ACCEPTED_CARD)}}
        self.assertEqual([p["kind"] for p in pt.validate_gaps(bad_card)], ["gap-policy"])
        bad_behavior_key = {"codex": {"nonexistent-check@standalone": pt.Gap(reason="typo", item="AGENT-724")}}
        self.assertEqual([p["kind"] for p in pt.validate_gaps(bad_behavior_key)], ["gap-policy"])
        bad_mode_key = {"codex": {"caller-limits@standalone": pt.Gap(reason="wrong mode", item="AGENT-724")}}
        self.assertEqual([p["kind"] for p in pt.validate_gaps(bad_mode_key)], ["gap-policy"])
        valid_gap = {"codex": {"agent-check/unverified-assertion@standalone": pt.Gap(reason="open", item="AGENT-724")}}
        self.assertEqual(pt.validate_gaps(valid_gap, item_states={"AGENT-724": "open"}), [])
        self.assertEqual([p["kind"] for p in pt.validate_gaps(valid_gap, item_states={"AGENT-724": "closed"})], ["gap-item-closed"])
        self.assertEqual([p["kind"] for p in pt.validate_gaps(valid_gap, item_states={"AGENT-724": "missing"})], ["gap-item-missing"])
        self.assertEqual([p["kind"] for p in pt.validate_gaps(valid_gap, item_states={"AGENT-724": "not known"})], ["gap-item-unknown"])

    def test_check_board_items_distinguishes_open_closed_missing_and_not_known(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = write_program(Path(tmp) / "plane-item", """#!/usr/bin/env python3
import json, sys
key = sys.argv[2]
if key == "AGENT-1":
    print(json.dumps({"group": "started"}))
elif key == "AGENT-2":
    print(json.dumps({"group": "completed"}))
elif key == "AGENT-3":
    sys.exit(3)
else:
    sys.exit(1)
""")
            states = hp.check_board_items({"AGENT-1", "AGENT-2", "AGENT-3", "AGENT-4"}, plane_bin=str(stub))
            self.assertEqual(states, {"AGENT-1": "open", "AGENT-2": "closed", "AGENT-3": "missing", "AGENT-4": "not known"})
            missing_bin = hp.check_board_items({"AGENT-1"}, plane_bin=str(Path(tmp) / "no-such-bin"))
            self.assertEqual(missing_bin, {"AGENT-1": "not known"})

    def test_ast_parser_pure_in_memory(self):
        new_table = (
            'MODES = ("t3", "standalone")\n'
            'TOOLS = {"claude": {}, "newharness": {}}\n'
            'CHECK_MODES = {"brand-new-check": MODES}\n'
            'LACKS = {"newharness": {"brand-new-check@t3": Gap(reason="open", item="AGENT-999")}}\n'
        )
        lacks, tools, check_modes, parse_probs = pt._parse_lacks_from_source(new_table)
        self.assertEqual(parse_probs, [])
        self.assertEqual(set(tools), {"claude", "newharness"})
        self.assertEqual(check_modes, {"brand-new-check": ("t3", "standalone")})
        self.assertEqual(pt.validate_gaps(lacks, item_states={"AGENT-999": "open"}, tools=tools, check_modes=check_modes), [])
        self.assertEqual(
            [p["kind"] for p in pt.validate_gaps(lacks, item_states={"AGENT-999": "closed"}, tools=tools, check_modes=check_modes)],
            ["gap-item-closed"],
        )

        # Post-definition loop mutation, aliasing LACKS, or duplicate LACKS assignment must all fail closed.
        for label, extra in (
            ("loop-mutation", 'for h in ("claude",):\n    LACKS[h] = {"brand-new-check@t3": Gap(reason="loop", item="AGENT-999")}\n'),
            ("alias-mutation", 'nh_gaps = LACKS["newharness"]\nnh_gaps["brand-new-check@standalone"] = Gap(reason="alias", item="AGENT-999")\n'),
            ("helper-alias", 'def get_gaps():\n    return LACKS["newharness"]\nnh_gaps = get_gaps()\nnh_gaps["brand-new-check@standalone"] = Gap(reason="helper", item="AGENT-999")\n'),
            ("duplicate-assign", 'LACKS = {"claude": {}}\n'),
        ):
            with self.subTest(label=label):
                _, _, _, probs = pt._parse_lacks_from_source(new_table + extra)
                self.assertTrue(any(p["kind"] == "gap-policy" for p in probs), probs)

    def test_ast_parser_matches_real_parity_table(self):
        real_source = (REPO / pt.PARITY_TABLE_REPO_PATH).read_text(encoding="utf-8")
        lacks, tools, check_modes, problems = pt._parse_lacks_from_source(real_source)
        self.assertEqual(problems, [])
        self.assertEqual(lacks, pt.LACKS)
        self.assertEqual(set(tools), set(pt.TOOLS))
        self.assertEqual(check_modes, pt.CHECK_MODES)

    def test_a_hook_that_no_list_names_is_reported(self):
        def names(harness, event, matcher, command):
            return {name for name, _ in hp.unnamed(harness, event, {"matcher": matcher, "hooks": [{"command": command}]})}

        def ours(script):
            return f'python3 "$HOME/.local/share/agent-harness/hooks/{script}"'

        vouch = "shartifact_vouch_gate.py"
        for harness, event, matcher, command, expected in (
            ("claude", "PreToolUse", "Bash|Write", ours(vouch), set()),
            ("claude", "PreToolUse", "Bash|Read", ours(vouch), {vouch}),                                          # a tool of another kind
            ("claude", "PreToolUse", "Bash|mcp__shartifacts__deploy_app", ours(vouch), {vouch}),                  # a tool in no list
            ("claude", "PreToolUse", r"Bash|mcp__shartifacts__\w+", ours(vouch), {vouch}),
            ("claude", "PreToolUse", "Bash|mcp__.*", ours(vouch), {vouch}),
            ("claude", "SessionStart", "compact", ours("caller_limits.py"), set()),
            ("claude", "SessionStart", "compact|startup", ours("caller_limits.py"), {"caller_limits.py"}),        # also at another moment
            ("claude", "PreToolUse", "^mcp__t3[-_]code__(create_issue|comment_on_issue)$", ours("t3_text_gate.py"), set()),
            ("claude", "PreToolUse", "Bash|mcp__shartifacts__.*", ours(vouch), {vouch}),                          # a pattern can let in more than the list
            ("claude", "PreToolUse", "Bash", 'COORDINATOR_STATE_DIR="/s" node "/c/src/t3-hook/hook.ts" pre', set()),   # the coordinator's own
            ("cursor", "preToolUse", "^(Shell|MCP:(page|deploy_app)|CallDynamicTool)$", ours("vouch_adapter.py"), {"vouch_adapter.py"}),
            ("claude", "PreToolUse", "Bash|Monitor|Glob|Grep", ours("refuse_pattern_kill.py"), set()),
            ("cursor", "preToolUse", "Shell", ours("shell_guard.py"), set()),
            ("claude", "PreToolUse", "*", ours("caller_limits.py"), set()),
            ("claude", "UserPromptSubmit", None, ours("caller_limits.py"), {"caller_limits.py"}),                 # a known script on another event
            ("claude", "Stop", None, '"$HOME/.local/bin/agent-check" stop', set()),
            ("claude", "UserPromptSubmit", None, '"$HOME/.local/bin/agent-check" stop', {"agent-check"}),
            ("cursor", "afterAgentResponse", None, ours("cursor_agent_check.py"), set()),
            ("claude", "PreToolUse", "Bash", 'python3 "$HOME/.claude/hooks/other.py"', {"other.py"}),             # another folder
            ("claude", "PreToolUse", "Bash", "jq -e .tool_input", {"a pretooluse hook without a script"}),                         # no script at all
            ("claude", "PreToolUse", "Bash|Write", ours(vouch) + " && " + ours("second.py"), {"second.py"}),
        ):
            with self.subTest(harness=harness, event=event, matcher=matcher, command=command):
                self.assertEqual(names(harness, event, matcher, command), expected)

    def test_a_check_is_counted_for_each_tool_it_is_shown(self):
        def wired(harness, event, matcher, script):
            group = {"matcher": matcher, "hooks": [{"command": f"/hooks/{script}"}]}
            return set(hp.wired_guards(harness, event, group, {script}))

        vouch = "shartifact_vouch_gate.py"
        self.assertEqual(wired("claude", "PreToolUse", "Bash", vouch) | wired("claude", "PreToolUse", "Monitor", vouch), {"shartifact-vouch/Bash", "shartifact-vouch/Monitor"})
        self.assertEqual(wired("codex", "PreToolUse", "^mcp__t3[-_]code__create_issue$", "t3_text_gate.py"), {"t3-text-gate/mcp__t3_code__create_issue"})   # one of six
        for harness, event, matcher, script, expected in (
            ("claude", "PreToolUse", "*", "caller_limits.py", {"caller-limits"}), ("claude", "PreToolUse", "Bash", "caller_limits.py", set()),
            ("claude", "SessionStart", "compact", "caller_limits.py", {"role-reminder"}), ("claude", "SessionStart", "startup", "caller_limits.py", set()),
        ):
            with self.subTest(event=event, matcher=matcher):
                self.assertEqual(wired(harness, event, matcher, script), expected)

    def test_which_guards_an_installed_group_counts_for(self):
        def group(matcher, *names):
            return {"enabled": True, "PreToolUse": [{"matcher": matcher, "hooks": [
                {"command": f'python3 -I "$HOME/.local/share/agent-harness/hooks/{name}"'} for name in names]}]}

        both = ("caller_limits.py", "vouch_adapter.py")
        for harness, matcher, installed, enabled, expected in (
            ("gemini", "*", both, True, {"caller-limits"} | sees("gemini", "shartifact-vouch")),
            ("gemini", "run_command", both, True, {"shartifact-vouch/run_command"}),
            ("gemini", "*", both[:1], True, {"caller-limits"}),
            ("gemini", "*", both, False, set()),
        ):
            with self.subTest(matcher=matcher, installed=installed, enabled=enabled):
                entry = dict(group(matcher, *both), enabled=enabled)
                self.assertEqual(set(hp.wired_guards(harness, "agent-harness-shell-guard", entry, set(installed))), expected)
        shell = group("run_command", "antigravity_guard.py")
        self.assertEqual(len(list(hp.wired_guards("gemini", "agent-harness-shell-guard", shell, {"antigravity_guard.py"}))), 1)

    def test_how_a_codex_trust_answer_is_judged(self):
        hooks = [dict(key=status, trustStatus=status, enabled=True) for status in ("trusted", "managed", "modified", "untrusted", "new-word")]
        hooks += [dict(key="disabled", trustStatus="trusted", enabled=False), dict(key="no flag", trustStatus="trusted")]
        judged = hp.trusted_hooks({"data": [{"hooks": hooks[:3]}, {"hooks": hooks[3:]}]})
        self.assertEqual({key for key, trusted in judged.items() if trusted}, {"trusted", "managed", "no flag"})
        self.assertEqual(len(judged), len(hooks))
        for answer in ({}, {"data": [{}]}, {"data": [{"hooks": [{"key": "no status"}]}]}):
            with self.assertRaises(KeyError):
                hp.trusted_hooks(answer)

    def test_how_the_log_names_a_failed_step(self):
        def record(*steps):
            try:
                if not steps:
                    raise ValueError("hidden-message")
                with hp.step(*steps[0]):
                    if steps[1:]:
                        with hp.step(*steps[1]):
                            raise OSError("hidden-message")
                    raise ValueError("hidden-message")
            except hp.FAULTS as exc:
                return hp.fault("personal", exc)

        outer, inner = ("check the hooks", "hooks"), ("run the hook installer", "dot_cursor/modify_hooks.json.tmpl")
        for steps, item, harness, error in (((outer,), *outer, "ValueError"), ((outer, inner), *inner, "OSError"),
                                            ((), "compare the installation", "installed files", "ValueError")):
            found = record(*steps)
            self.assertEqual((found["kind"], found["profile"], found["item"], found["harness"]), ("runtime", "personal", item, harness))
            self.assertTrue(found["detail"].startswith(error))
            self.assertNotIn("hidden-", json.dumps(found))

    def test_personal_leak_after_work_rule(self):
        self.fixture(WORK)
        self.actual["cursor"] += "Merging and deploying approved work is yours to do.\n"
        self.fault("instruction", "cursor")

    def test_duplicate_codex_pair(self):
        self.actual["codex"] *= 2
        self.fault("markers", "codex")

    def test_unmatched_codex_marker(self):
        for marker in (hp.BEGIN, hp.END):
            with self.subTest(marker=marker):
                self.actual["codex"] = self.expected["codex"] + marker
                self.fault("markers", "codex")

    def test_codex_ignores_user_text_but_not_a_missing_pointer(self):
        self.actual["codex"] = POINTER + "\n" + self.actual["codex"] + "personal notes"
        self.assertEqual(self.compare(), [])
        self.actual["codex"] = self.actual["codex"].replace(POINTER + "\n" + hp.END, hp.END)
        self.fault("pointer", "codex", POINTER)

    def test_cursor_frontmatter(self):
        for header in ("", "---\nalwaysApply: false\n---\n", "---\nalwaysApply: true\nalwaysApply: false\n---\n"):
            self.actual["cursor"] = self.expected["cursor"] = header + RULE + POINTER
            self.fault("frontmatter", "cursor")

    def test_foreign_symlink(self):
        self.roots["claude"][SKILL] = hp.Skill("/other", True, True)
        self.fault("skill-target", "claude", SKILL)
        self.fault("shadow", "cursor", SKILL)
        self.skills = replace(self.skills, third_party=False)
        self.assertEqual([f["harness"] for f in self.compare()], ["claude"])

    def test_unreadable_skill(self):
        self.roots["pi"][SKILL] = hp.Skill(self.targets[SKILL], True, False)
        self.fault("unreadable", "pi", SKILL)

    def test_cursor_local_conflict(self):
        self.roots["cursor-local"][SKILL] = hp.Skill("/foreign", False, True)
        self.fault("shadow", "cursor", SKILL)

    def test_identical_imports_and_unrelated_extras(self):
        self.roots["cursor-local"]["private"] = hp.Skill("/other", False, True)
        self.roots["codex"]["extra"] = hp.Skill("/extra", True, True)
        self.assertEqual(self.compare(), [])
        self.roots["codex"][SKILL] = hp.Skill("/other", True, True)
        self.fault("shadow", "cursor", SKILL)

    def test_reverse_target_alias(self):
        self.roots["pi"]["old-name"] = self.roots["pi"][SKILL]
        self.fault("alias", "pi", "old-name")

    def test_forbidden_skill(self):
        for profile, name in ((WORK, "main-inbox"), (WORK, "creating-formal-verification"), (POD, "using-browse")):
            self.fixture(profile)
            self.roots["claude"][name] = hp.Skill(self.targets[name], True, True)
            self.fault("forbidden", "claude", name)
            self.roots["claude"]["renamed"] = self.roots["claude"].pop(name)
            self.fault("forbidden", "claude", "renamed")

    def test_dropped_brief(self):
        del self.seats.installed["lead.md"]
        self.fault("brief", "seats", "lead.md")

    def test_main_brief_is_checked_without_a_fleet_policy(self):
        self.seats.installed["main.md"] = b"stale"
        self.fault("brief", "seats", "main.md")

    def test_swapped_playbook(self):
        for roster in (self.seats.roster, self.seats.playbooks):
            roster["builder"] = "lead.md"
            self.fault("playbook", "seats", "builder")
            roster["builder"] = "builder.md"

    def test_brief_bytes(self):
        self.seats.installed["lead.md"] += b"\r\n"
        self.fault("brief", "seats", "lead.md")

    def undeclared(self, group, name):
        self.listings[group].add(name)
        self.assertEqual([(f["kind"], f["item"]) for f in hp.check_manifest(M, self.listings)],
                         [("undeclared", group + "/" + name)])

    def test_undeclared_instruction(self):
        self.undeclared("instructions", "new.md")

    def test_undeclared_seat(self):
        self.undeclared("seats", "obsolete.md")

    def test_stale_profile_exclusion(self):
        self.listings["skills"].remove("using-browse")
        self.listings["skill_files"].remove("using-browse/SKILL.md")
        self.assertEqual([(f["kind"], f["profile"], f["item"]) for f in hp.check_manifest(M, self.listings)],
                         [("stale-exclusion", POD, "using-browse")])

    def test_conflicting_skill_entry_points(self):
        self.listings["skill_files"].add(SKILL + "/SKILL.md.tmpl")
        self.assertEqual([f["kind"] for f in hp.check_manifest(M, self.listings)], ["skill-source"])

    def test_missing_sources(self):
        for group in ("instructions", "seats"):
            self.fixture()
            name = self.listings[group].pop()
            self.assertEqual([(f["kind"], f["item"]) for f in hp.check_manifest(M, self.listings)],
                             [("missing", group + "/" + name)])

    def test_stale_output(self):
        self.actual["pi-append"] = self.actual["pi-append"].replace(RULE, "Older rule.\n")
        self.fault("instruction", "pi-append")

    def test_activation(self):
        self.skills = replace(self.skills, enabled=False)
        self.fault("stale-activation", "gemini", MARKER)
        self.skills = replace(self.skills, marker=False)
        del self.actual["gemini"], self.roots["gemini"]
        self.assertEqual(self.compare(), [])

    def test_missing_skill_and_nonlink(self):
        del self.roots["agents"][SKILL]
        self.fault("missing-skill", "agents", SKILL)
        self.roots["agents"][SKILL] = hp.Skill(self.targets[SKILL], False, True)
        self.fault("skill-target", "agents", SKILL)


def drop_rule(profile, variant):
    def test(self):
        self.fixture(profile)
        self.actual[variant] = self.actual[variant].replace(RULE, "", 1)
        self.fault("instruction", variant)
    return test


for profile in ("personal", WORK):
    for variant in M["profiles"][profile]["variants"]:
        setattr(Core, f"test_drop_{profile}_{variant}".replace("-", "_"), drop_rule(profile, variant))


WRAPPERS = {
    "claude-main": "dot_claude/CLAUDE.md.tmpl",
    "claude-worker": "dot_claude/fleet/worker/CLAUDE.md.tmpl",
    "codex": "dot_codex/modify_AGENTS.md.tmpl",
    "cursor": "dot_cursor/rules/agent-harness.mdc.tmpl",
    "gemini": "dot_gemini/GEMINI.md.tmpl",
    "pi-agents": "dot_pi/private_agent/literal_AGENTS.md.tmpl",
    "pi-append": "dot_pi/private_agent/APPEND_SYSTEM.md.tmpl",
}


class Home:
    """All effects go to a fresh disposable home. The shared offline source stays read-only."""
    def __init__(self, root, profile="personal", source=None, enabled=True):
        self.home = root
        self.source = source or source_tree.source()
        self.profile = profile
        self.spec = M["profiles"][profile]
        self.data = {"profile": "personal" if profile == POD else profile,
                     "container": {"enabled": profile == POD}, "antigravity": {"enabled": enabled}}
        if profile == WORK:
            self.data.update(WORK_DATA)
        self.config = root / ".config/chezmoi/chezmoi.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"data": self.data}))
        self.env = source_tree.chezmoi_env(root, PYTHONDONTWRITEBYTECODE="1")
        self.env.pop("OP_SERVICE_ACCOUNT_TOKEN", None)
        self.env["CODEX_BIN"] = str(write_program(root / "fake/codex", FAKE_CODEX))

    def run(self, cmd, stdin="", env=None):
        result = subprocess.run(cmd, cwd=self.home, env=env or self.env, input=stdin, text=True,
                                capture_output=True, timeout=15)
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout

    def chezmoi(self, *args, stdin=""):
        return self.run(["chezmoi", "--source", self.source, "--destination", self.home,
                         "--config", self.config, *args], stdin)

    def execute(self, text):
        return self.chezmoi("execute-template", stdin=text)

    def modify(self, script, content):
        return self.run(["sh", "-c", script], content)

    def templates(self, paths):
        # One chezmoi start, independent template scopes, lossless whitespace.
        request = "".join('{{ includeTemplate "' + path + '" . | toJson }}\n' for path in paths)
        return [json.loads(line) for line in self.execute(request).splitlines()]

    def outputs(self):
        names = self.spec["variants"]
        result = dict(zip(names, self.templates([WRAPPERS[key] for key in names]), strict=True))
        if "codex" in result:
            result["codex"] = self.modify(result["codex"], "")
        return result

    def install(self, action):
        share = self.home / hp.SHARE
        canonical = share / "canonical"
        mcp = canonical / "mcp"
        mcp.mkdir(parents=True)
        (mcp / "servers.json").write_text(json.dumps({"mcpServers": {"fixture": {"command": "true"}}}))
        (mcp / "cursor-exclude.txt").touch()
        if self.profile != WORK:
            (mcp / MARKER).touch()
        source = self.source / hp.SOURCE
        files = {}
        directory = source / "canonical/skills"
        for file in directory.rglob("*"):
            if not file.is_file() or "__pycache__" in file.parts or file.suffix == ".pyc":
                continue
            path = file.relative_to(directory)
            if path.parts[0] in self.spec["excluded_skills"]:
                continue
            dest = path.with_name(path.name.removeprefix("executable_").removesuffix(".tmpl"))
            files[dest] = str(hp.SOURCE / "canonical/skills" / path)
        templates = [file for file in files.values() if file.endswith(".tmpl")]
        rendered = dict(zip(templates, self.templates(templates), strict=True))
        for name, file in files.items():
            path = canonical / "skills" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(rendered[file].encode() if file in rendered else (self.source / file).read_bytes())
        if self.profile != WORK:
            shutil.copytree(source / "seats", share / "seats")
        for name, text in self.outputs().items():
            path = self.home / M["outputs"][name]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        for folder in ("adapters", "generated", "external-skills"):
            (share / folder).mkdir()
        env = dict(HOME=str(self.home), PATH=self.env["PATH"], AGENT_HARNESS_INLINE_SECRETS="0",
                   AGENT_HARNESS_APPLY_CLAUDE_MCP="0", AGENT_HARNESS_ANTIGRAVITY_BRIDGE=str(share / "absent"),
                   AGENT_HARNESS_CANONICAL_ROOT=str(canonical), AGENT_HARNESS_ADAPTERS_ROOT=str(share / "adapters"),
                   AGENT_HARNESS_GENERATED_ROOT=str(share / "generated"),
                   AGENT_HARNESS_EXTERNAL_ROOT=str(share / "external-skills"))
        self.run(["sh", self.source / "dot_local/user_scripts/executable_apply_harness_config.sh", action], env=env)
        self.install_hooks()

    def install_hooks(self):
        files = hp.hook_files(self.source, self.profile, self.spec["variants"])
        modifiers = [(src, dest) for name, (src, dest) in hp.HOOK_MODIFIERS.items()
                     if name == "claude" or name in self.spec["variants"]]
        templates = [str(p) for p in files if p.suffix == ".tmpl"] + [src for src, _ in modifiers]
        rendered = dict(zip(templates, self.templates(templates), strict=True))
        for src, dest in files.items():
            if not rendered.get(str(src), "content").strip():
                continue   # as chezmoi does with a template that renders empty
            path = self.home / dest
            path.parent.mkdir(parents=True, exist_ok=True)
            if src.suffix == ".tmpl":
                path.write_text(rendered[str(src)])
            else:
                shutil.copyfile(self.source / src, path)
            if src.name.startswith("executable_"):
                path.chmod(0o700)
        for src, dest in modifiers:
            modifier = self.home / "modify.sh"
            modifier.write_text(rendered[src])
            path = self.home / dest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.run(["sh", modifier], "{}"))
            if dest == ".codex/hooks.json":
                self.trust_codex(path)

    def trust_codex(self, path):
        """Record the hash Codex reports for every installed hook, as its own review does."""
        ask = '{"id": 1, "method": "hooks/list"}\n'
        env = dict(self.env, HOME=str(self.home), CODEX_HOME=str(path.parent))
        listed = json.loads(self.run([self.env["CODEX_BIN"], "app-server"], ask, env))["result"]["data"][0]["hooks"]
        path.with_name("config.toml").write_text("".join(
            f'[hooks.state."{hook["key"]}"]\ntrusted_hash = "{hook["currentHash"]}"\n' for hook in listed))

    def live(self, log, *flags, as_json=True, env_extra=None):
        env = {**self.env, "HARNESS_PARITY_SKIP_BOARD": "1"}
        if env_extra:
            env.update(env_extra)
        return subprocess.run([sys.executable, SCRIPT, "--live", "--home", self.home, "--source", self.source,
                               "--log", log, *(["--json"] if as_json else []), *flags],
                              env=env, cwd=self.home, text=True,
                              capture_output=True, timeout=60)


AGY_PROFILE = Path(".t3/userdata/providers/antigravity") / hashlib.sha256(b"antigravity").hexdigest()


SETTINGS = "dot_t3/private_userdata/modify_private_settings.json.tmpl"
OLD_SET_UPS = ("coordinator", "seat-lead", "seat-builder", "seat-reviewer", "seat-computer", "seat-scout", "seat-homelab-chat", "claude-judge")


def t3_inputs():
    providers = {name: dict(driver=name, enabled=True)
                 for name in ("claudeAgent", "codex", "antigravity", "cursor", "pi")}
    providers["claudeAgent"].update(config=dict(autoCompactWindow="500000", launchArgs="hidden-args"),
                                    environment=[{"name": "CLAUDE_CODE_FIZZY_GROVE", "value": "hidden-env"}])
    models = {name: {"instanceId": target} for name, target in (
        ("main", "antigravity"), ("lead", "antigravity"), ("coordinator", "claudeAgent"),
        ("builder", "codex"), ("computer", "codex"), ("scout", "claudeAgent"))}
    models["reviewers"] = [{"name": "opus", "instanceId": "claudeAgent"},
                           {"name": "neon", "instanceId": "antigravity"},
                           {"name": "astra", "instanceId": "codex"}]
    return providers, models


class Wiring(unittest.TestCase):
    """How installed hooks are judged, with small installers in jq like the real ones."""
    OURS = {"hooks": [{"command": "/hooks/refuse_pattern_kill.py"}, {"command": "/hooks/lead_turn_end.py"}]}
    USERS = {"hooks": [{"command": "a user's own"}]}

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()

    def installs(self, installed="."):
        """An installer that writes OURS into an empty file and answers the jq expression `installed` for any other."""
        return "jq '" + 'if . == {} then {hooks: {PreToolUse: [$ours]}} else ' + installed + " end' --argjson ours '" + json.dumps(self.OURS) + "'\n"

    def check(self, groups, script=None, harness="claude", codex=None, **settings):
        path = self.home / hp.HOOK_MODIFIERS[harness][1]
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(settings, hooks={"PreToolUse": groups})))
        guards = set()
        found = list(hp.check_wiring(self.home, "personal", harness, script or self.installs(), {"refuse_pattern_kill.py"}, guards, set(), lambda home: codex))
        return [(f["kind"], f["item"], f["detail"]) for f in found], guards

    def test_each_managed_group_must_be_installed_exactly_once(self):
        drift = [("hooks", "wiring", "managed hooks missing, stale or changed")]
        for groups, expected, counted in (([self.OURS], [], True), ([self.USERS, self.OURS], [], True), ([self.USERS], drift, False),
                                          ([self.OURS, self.OURS], drift, False), (None, drift, False)):
            with self.subTest(groups=groups):
                self.assertEqual(self.check(groups), (expected, kill_guard("claude") if counted else set()))

    def test_a_group_the_installer_would_remove_or_cannot_read_is_a_fault(self):
        self.assertEqual(self.check([self.USERS, self.OURS], self.installs("{hooks: {PreToolUse: [$ours]}}"))[0],
                         [("hooks", "wiring", "managed hooks missing, stale or changed")])
        self.assertEqual(self.check([self.USERS, self.OURS], self.installs(".hooks.PreToolUse |= reverse"))[0], [])  # another order is no change
        self.assertEqual(self.check([self.OURS], self.installs('error("hidden")')), ([("hooks", "wiring", "invalid installed hooks")], set()))
        with self.assertRaisesRegex(ValueError, "empty hook render"):
            self.check([self.OURS], "echo '{}'")

    def test_hooks_switched_off_or_unreadable_count_for_nothing(self):
        off = [("hooks", "wiring", "missing, unreadable or disabled")]
        self.assertEqual(self.check([self.OURS], disableAllHooks=True), (off, set()))
        self.assertEqual(self.check([self.OURS], disableAllHooks=False), ([], kill_guard("claude")))
        (self.home / hp.HOOK_MODIFIERS["claude"][1]).write_text("{")
        guards = set()
        found = list(hp.check_wiring(self.home, "personal", "claude", self.installs(), set(), guards, set()))
        self.assertEqual(([f["detail"] for f in found], guards), ([off[0][2]], set()))

    def test_codex_must_trust_every_handler_at_its_installed_position(self):
        key = f"{self.home}/.codex/hooks.json:pre_tool_use:"
        untrusted = ("hook-trust", "PreToolUse", "Codex does not trust the installed hook, so it skips it")
        for trusted, expected in (({"1:0", "1:1"}, []), ({"0:0", "0:1"}, [untrusted] * 2), ({"1:0"}, [untrusted]), (set(), [untrusted] * 2)):
            answer = {key + place: place in trusted for place in ("0:0", "0:1", "1:0", "1:1")}
            with self.subTest(trusted=trusted):
                self.assertEqual(self.check([self.USERS, self.OURS], harness="codex", codex=answer), (expected, kill_guard("codex")))
                self.assertEqual(self.check([self.USERS, self.OURS], codex=answer)[0], [])  # no other harness has a trust record
        self.assertEqual(self.check([self.OURS], harness="codex", codex=None)[0],
                         [("hook-trust", "trust", "could not be confirmed: no Codex program answered")])

    def test_the_name_codex_gives_an_event(self):
        for event, name in (("PreToolUse", "pre_tool_use"), ("UserPromptSubmit", "user_prompt_submit"), ("Stop", "stop")):
            self.assertEqual(hp.codex_trust_event(event), name)

    def test_when_pi_settings_switch_an_extension_off(self):
        path = self.home / ".pi/agent/extensions/refuse-pattern-kill/index.ts"
        path.parent.mkdir(parents=True)
        exact = "extensions/refuse-pattern-kill/index.ts"
        for entries, off in (
            (None, False), ([], False), (["/other", exact, "+" + exact, 7, ""], False), (["-extensions/other/index.ts", "!extensions/other/**"], False),
            (["-" + exact], True), (["-./" + exact], True), ([f"-{path}"], True), (["-~/.pi/agent/" + exact], True),
            (["!extensions/**"], True), (["!index.ts"], True), (["!**/{refuse-pattern-kill,other}/*.ts"], True), (["!~/.pi/agent/extensions/refuse-pattern-kill/*"], True)):
            with self.subTest(entries=entries):
                (self.home / ".pi/agent/settings.json").write_text(json.dumps({"extensions": entries}))
                self.assertIs(hp.pi_switched_off(self.home, path), off)
        (self.home / ".pi/agent/settings.json").unlink()
        self.assertFalse(hp.pi_switched_off(self.home, path))


class Providers(unittest.TestCase):
    def setUp(self):
        self.providers, self.models = t3_inputs()
        self.assertEqual(self.compare(), [])

    def compare(self, profile="personal", linux=True):
        instances = {key: hp.provider_snapshot(value) for key, value in self.providers.items()}
        failures = hp.compare_t3_instances(profile, instances, self.models, linux=linux)
        self.assertNotIn("hidden-", json.dumps(failures))
        return [(f["harness"], f["item"]) for f in failures]

    def test_required_defaults(self):
        for key in list(self.providers):
            with self.subTest(key=key):
                value = self.providers.pop(key)
                self.assertIn((key, "providerInstances"), self.compare())
                self.providers[key] = dict(value, enabled=1, driver="hidden-driver")
                self.assertIn((key, "enabled"), self.compare())
                self.assertIn((key, "driver"), self.compare())
                self.providers[key] = value

    def test_the_shared_set_up_keeps_its_window_and_its_message_setting(self):
        self.providers["claudeAgent"]["environment"] = []
        self.providers["claudeAgent"]["config"]["autoCompactWindow"] = 500000
        self.assertEqual(self.compare(), [("claudeAgent", "autoCompactWindow"), ("claudeAgent", "CLAUDE_CODE_FIZZY_GROVE")])

    def test_codex_setup_mode(self):
        for config, expected in (({}, []), ({"setupMode": "existing"}, []),
                                 ({"setupMode": "managed"}, [("codex", "setupMode")])):
            with self.subTest(config=config):
                self.providers["codex"]["config"] = config
                self.assertEqual(self.compare(), expected)

    def test_every_separate_set_up_fails_and_is_named(self):
        claude = {"driver": "claudeAgent"}
        for key, value in [*((key, {"enabled": False}) for key in (*OLD_SET_UPS, "seat-planner", "seat-lead-codex", "pi-lead", "seat-new", "agy-seat-x", "pi-seat-x", "cursor-seat-x", "codex-seat-x")),
                           ("a-new-name", claude), ("claude_Work2", claude)]:
            with self.subTest(key=key):
                self.providers[key] = value
                for profile in ("personal", POD):
                    self.assertEqual(self.compare(profile), [(key, "separate set-up")])
                self.assertEqual(self.compare(WORK), [])
                del self.providers[key]
        self.providers["hidden-text with spaces"] = claude
        self.assertEqual(self.compare(), [("a set-up with an unusual name", "separate set-up")])

    def test_another_codex_is_fine_and_the_retired_proxy_set_up_is_not(self):
        self.providers["my-codex"] = {"driver": "codex"}
        self.providers["claude-hub"] = {"driver": "claudeAgent"}
        for profile, linux in (("personal", True), ("personal", False), (POD, True)):
            self.assertEqual(self.compare(profile, linux), [("claude-hub", "separate set-up")], (profile, linux))

    def test_all_ordinary_seats_and_reviewers_must_use_enabled_defaults(self):
        self.providers["other"] = dict(driver="codex", enabled=True)
        for seat in ("main", "lead", "builder", "computer", "coordinator", "scout"):
            entry = self.models.pop(seat)
            self.assertIn(("seat-models", seat), self.compare())
            for target in ("other", "coordinator", "seat-scout", "agy-seat-x", "seat-" + seat, None):
                self.models[seat] = {"instanceId": target}
                self.assertIn(("seat-models", seat), self.compare())
            self.models[seat] = entry
        self.models["reviewers"].append({"name": "new", "instanceId": "cursor"})
        self.models["lead"]["instanceId"] = "pi"
        self.assertEqual(self.compare(), [])
        self.providers["pi"]["enabled"] = False
        self.providers["cursor"]["driver"] = "codex"
        self.assertIn(("seat-models", "lead"), self.compare())
        self.assertIn(("seat-models", "reviewers[3]"), self.compare())

    def test_all_model_rows_are_checked_without_logging_unknown_names(self):
        for name in ("planner", "builder_small", "swarm_workers", "swarm_synthesis", "hidden-row"):
            for target in ("seat-planner", "seat-builder", "hidden-target"):
                with self.subTest(name=name, target=target):
                    self.models[name] = {"instanceId": target}
                    self.assertTrue(any(h == "seat-models" and i.startswith("row[") for h, i in self.compare()))
            self.models[name] = {"instanceId": "codex"}
        self.assertEqual(self.compare(), [])

    def test_builder_and_scout_rows_are_required(self):
        for profile in ("personal", POD):
            for seat in ("builder", "scout"):
                with self.subTest(profile=profile, seat=seat):
                    entry = self.models.pop(seat)
                    found = self.compare(profile)
                    self.models[seat] = entry
                    self.assertEqual([item for harness, item in found if harness == "seat-models"], [seat])

    def test_invalid_reviewers(self):
        for entries in (None, [], [{}], [{"name": "hidden-x", "instanceId": "other"}],
                        [self.models["reviewers"][0]] * 2):
            self.models["reviewers"] = entries
            self.assertTrue(any(item.startswith("reviewers") for _, item in self.compare()))

    def test_platform_gates(self):
        self.assertEqual(self.compare(WORK), [])
        del self.providers["pi"]
        self.assertEqual(self.compare(POD), [])
        self.models["main"]["instanceId"] = "pi"
        self.assertIn(("seat-models", "main"), self.compare(POD))
        self.models["main"]["instanceId"] = "codex"
        self.assertEqual(self.compare(linux=False), [])

    def test_the_pod_needs_no_codex_or_cursor_instance(self):
        del self.providers["pi"], self.providers["cursor"]
        for key in ("builder", "computer"):
            self.models[key]["instanceId"] = "antigravity"
        self.models["reviewers"].pop()
        self.providers["codex"]["enabled"] = False
        self.assertEqual(self.compare(POD), [])
        del self.providers["codex"]
        self.assertEqual(self.compare(POD), [])
        self.assertIn(("codex", "providerInstances"), self.compare(linux=False))
        self.assertIn(("cursor", "providerInstances"), self.compare(linux=False))
        self.models["builder"]["instanceId"] = "codex"  # a seat still needs the instance it names
        self.assertEqual(self.compare(POD), [("seat-models", "builder")])
        del self.providers["antigravity"]
        self.assertIn(("antigravity", "providerInstances"), self.compare(POD))


class Installation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.root = Path(cls.scratch.name).resolve()
        cls.offline = source_tree.source()
        source_tree.no_op_dir()
        # source_tree may hardlink to the checkout. copytree's regular copies separate every inode.
        cls.clean = cls.private_source("clean")

        def prepare(profile, action, enabled=True):
            home = cls.scratch_home(profile, cls.clean if profile != WORK else cls.offline, enabled)
            home.install(action)
            return home

        pairs = [("personal", "skills"), ("personal", "all"), (WORK, "skills"), (POD, "all")]
        with ThreadPoolExecutor(5) as pool:
            stale = pool.submit(prepare, "personal", "all", False)
            jobs = {pair: pool.submit(prepare, *pair) for pair in pairs}
            cls.homes = {pair: job.result() for pair, job in jobs.items()}
            cls.stale = stale.result()

    @classmethod
    def private_source(cls, name):
        # Copy just the inputs of these renders. Managed-destination checks always use the full tree.
        root = cls.root / name
        for directory in (".chezmoitemplates", hp.SOURCE / "canonical", hp.SOURCE / "seats",
                          hp.SOURCE / "hooks", "dot_cursor/hooks",
                          hp.PI_EXTENSIONS):
            shutil.copytree(cls.offline / directory, root / directory)
        for file in (*WRAPPERS.values(), ".chezmoidata.toml", source_tree.EXTERNALS,
                     *(src for src, _ in hp.HOOK_MODIFIERS.values()), "dot_local/bin/executable_agent-check",
                     "dot_local/user_scripts/executable_apply_harness_config.sh"):
            (root / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cls.offline / file, root / file)
        return root

    @classmethod
    def scratch_home(cls, profile="personal", source=None, enabled=True):
        return Home(Path(tempfile.mkdtemp(dir=cls.root)), profile, source, enabled)

    def test_manifest_and_managed_destinations(self):
        listings = hp.inventory(self.offline / hp.SOURCE)
        self.assertEqual(hp.check_manifest(M, listings), [])

        def managed(profile):
            home = self.scratch_home(profile)
            paths = set(home.chezmoi("managed").splitlines())
            self.assertTrue(paths.isdisjoint({"scripts/harness_parity.py", "tests/harness-parity/test_parity.py",
                                              "tests/cursor/test_parity.py", "tests/antigravity/test_parity.py"}))
            self.assertEqual({name for name, path in M["outputs"].items() if path in paths},
                             set(home.spec["variants"]))
            fleet = {f["item"] for f in hp.fleet_failures(profile, paths)}  # the pull request check: only the work computer gets these files
            self.assertEqual(fleet, {p for p in paths if p.startswith(".claude/fleet")} if profile == WORK else set())
            self.assertEqual(".claude/fleet/seat-lead.json" in fleet, profile == WORK)
            hook_files = hp.hook_files(self.offline, profile, home.spec["variants"])
            expected = {str(p) for p in hook_files.values()}
            all_files = hp.hook_files(self.offline, "personal", M["profiles"]["personal"]["variants"])
            self.assertEqual(expected, paths.intersection(map(str, all_files.values())))
            self.assertEqual({p for p in paths if p.startswith((".local/share/agent-harness/hooks/", ".cursor/hooks/"))},
                             {p for p in expected if p.startswith((".local/share/agent-harness/hooks/", ".cursor/hooks/"))})
            for harness, (_, dest) in hp.HOOK_MODIFIERS.items():
                self.assertEqual(dest in paths, harness == "claude" or harness in home.spec["variants"])
            self.assertIn("20_apply_harness_config.sh", paths)
            self.assertEqual("21_link_skills_and_refresh_seat_files.sh" in paths, profile != POD)
            skills = {Path(p).parent.name for p in paths if p.startswith(str(hp.SHARE / "canonical/skills") + "/")
                      and p.endswith("/SKILL.md")}
            self.assertEqual(skills, listings["skills"] - set(home.spec["excluded_skills"]))
            if profile == WORK:
                self.assertFalse(any(p == ".gemini" or p.startswith(".gemini/") for p in paths))
            if profile == POD:
                self.assertFalse(any(p.split("/")[0] in {".codex", ".cursor"} for p in paths))
                self.assertFalse(any("/canonical/skills/using-browse" in p for p in paths))
            else:
                self.assertIn(".codex/AGENTS.md", paths)
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(managed, M["profiles"]))

    def written(self, source, pod, system):
        """What the pull request check says about the settings that `source` writes into T3 on one kind of machine."""
        home = self.scratch_home(POD if pod else "personal", source)
        script = home.chezmoi("execute-template", "--override-data", json.dumps({"chezmoi": {"os": system}}), stdin=(source / SETTINGS).read_text())
        return [(f["harness"], f["item"]) for f in hp.set_up_failures(home.profile, hp.written_set_ups(script))]

    def test_example_7_a_separate_claude_set_up_fails_the_pull_request_check_and_is_named(self):
        """Someone adds a separate Claude set-up again, and the check of the pull request fails."""
        machines = ((False, "linux"), (False, "darwin"), (True, "linux"))
        for pod, system in machines:
            self.assertEqual(self.written(self.offline, pod, system), [], (pod, system))
        changed = self.root / "set-up-again"
        shutil.copytree(self.offline, changed, symlinks=True)
        text = (changed / SETTINGS).read_text()
        anchor = "# WANT stays on one line"
        self.assertEqual(text.count(anchor), 1)
        for name in ("seat-lead", "a-new-name"):
            (changed / SETTINGS).write_text(text.replace(anchor, '{{- $want = set $want "%s" (dict "driver" "claudeAgent") }}\n{{- $owned = append $owned "%s" }}\n' % (name, name) + anchor))
            for pod, system in machines:
                self.assertEqual(self.written(changed, pod, system), [(name, "separate set-up")], (pod, system))
        # the same for its files: let them through to every machine again
        ignore = (changed / ".chezmoiignore").read_text()
        self.assertEqual(ignore.count("\n!.claude/fleet\n"), 1)
        (changed / ".chezmoiignore").write_text(ignore + "\n!.claude/fleet\n")
        paths = self.scratch_home("personal", changed).chezmoi("managed").splitlines()
        self.assertIn(".claude/fleet/seat-lead.json", [f["item"] for f in hp.fleet_failures("personal", paths)])

    def test_wrappers_and_changed_canonical_inputs(self):
        private = self.private_source("changed")
        directory = private / hp.SOURCE / "canonical/instructions"
        probes = {name: "PROBE-" + name for name in M["instructions"]}
        for name, marker in probes.items():
            with (directory / name).open("a") as stream:
                stream.write("\n" + marker + "\n")

        def verify(pair):
            profile, source = pair
            home = self.scratch_home(profile, source)
            expected = hp.expected_outputs(source, profile, home.execute, home.spec["variants"])
            actual = home.outputs()
            for name, output in actual.items():
                self.assertTrue(output == expected[name], (profile, name))
                if source == private:
                    consumed = {"AGENTS.md", "hindsight-guidance.md"}
                    consumed.update({"profile-work.md", "axon-playbook.md.tmpl"} if profile == WORK
                                    else {"profile-personal.md"})
                    if name in ("claude-worker", "pi-agents"):
                        consumed.remove("hindsight-guidance.md")
                    if name == "pi-append":
                        consumed = {"hindsight-guidance.md"}
                    for fragment, marker in probes.items():
                        self.assertEqual(output.count(marker), int(fragment in consumed), (profile, name, fragment))

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(verify, [(p, src) for p in ("personal", WORK) for src in (self.offline, private)]))
        for name, marker in probes.items():
            self.assertNotIn(marker, (self.offline / hp.SOURCE / "canonical/instructions" / name).read_text())

    def test_an_output_needs_only_its_own_wrapper(self):
        source = self.root / "own-wrapper"
        shutil.copytree(self.offline / hp.SOURCE / "canonical/instructions", source / hp.SOURCE / "canonical/instructions")
        self.assertIn("gemini", hp.expected_outputs(source, "personal", None, ["gemini"]))
        with self.assertRaises(FileNotFoundError):
            hp.expected_outputs(source, "personal", None, ["claude-main"])
        # The spacing of the template comment is not part of the instructions.
        wrapper = source / ".chezmoitemplates/claude_instructions"
        wrapper.parent.mkdir()
        original = (self.offline / ".chezmoitemplates/claude_instructions").read_text()
        wrapper.write_text(original)
        expected = hp.expected_outputs(source, "personal", None, ["claude-main"])
        self.assertTrue(expected["claude-main"].startswith("# "))
        self.assertIn("*/ -}}\n", original)
        for ending in ("*/ -}} \n\n", "*/ -}}"):
            wrapper.write_text(original.replace("*/ -}}\n", ending, 1))
            self.assertEqual(hp.expected_outputs(source, "personal", None, ["claude-main"]), expected)

    def test_modify_codex_preserves_surroundings_and_is_idempotent(self):
        def verify(profile):
            home = self.scratch_home(profile)
            script = home.execute((self.offline / WRAPPERS["codex"]).read_text())
            block = hp.expected_outputs(self.offline, profile, home.execute, ["codex"])["codex"]
            for existing, expected in (("", block), ("before\n", "before\n\n" + block),
                                       ("before\n" + hp.BEGIN + "\nold\n" + hp.END + "\nafter\n",
                                        "before\n" + block + "after\n")):
                result = home.modify(script, existing)
                self.assertEqual(result, expected)
                self.assertEqual(home.modify(script, result), expected)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(verify, ("personal", WORK)))

    def check_live(self, home, code):
        log = home.home / (self._testMethodName + ".jsonl")
        result = home.live(log)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        row = json.loads(result.stdout)
        self.assertEqual(log.read_text().splitlines(), [result.stdout.strip()])
        self.assertEqual(row["profile"], home.profile)
        self.assertEqual(row["outcome"], ("pass", "fail", "error")[code])
        self.assertEqual(set(row), {"ts", "id", "mode", "profile", "source_rev", "checked_variants",
                                    "skipped_variants", "skills_digest", "briefs_digest", "outcome",
                                    "failures", "duration_ms", "t3_checked"})
        self.assertFalse(row["t3_checked"])
        return row

    def test_apply_paths_in_fresh_homes_and_live_pass(self):
        def verify(pair):
            profile, action = pair
            home = self.homes[pair]
            share = home.home / hp.SHARE
            self.assertEqual((share / "generated/claude/setup-mcp.sh").exists(), action == "all")
            row = self.check_live(home, 0)
            self.assertEqual(row["checked_variants"], list(home.spec["variants"]))
            self.assertEqual(set(row["skipped_variants"]), set(M["outputs"]) - set(home.spec["variants"]))
            self.assertEqual(row["failures"], [])

            def digest(files):
                pairs = sorted((key, hashlib.sha256(path.read_bytes()).hexdigest()) for key, path in files)
                return hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()

            skills = [(root + "/" + path.parent.name, path) for root in home.spec["skill_roots"]
                      for path in (share / "canonical/skills").glob("*/SKILL.md")]
            briefs = [(p.name, p) for p in (share / "seats").glob("*.md") if p.name != "CONTRACT.md"]
            self.assertEqual(row["skills_digest"], digest(skills))
            self.assertEqual(row["briefs_digest"], digest(briefs))

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(verify, self.homes))

    def test_text_output_and_an_unwritable_log(self):
        home = self.homes["personal", "skills"]
        log = home.home / "text.jsonl"
        for code, flags in ((0, []), (1, ["--require-t3"])):
            result = home.live(log, *flags, as_json=False)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertIn(("pass", "fail")[code], result.stdout)
            row = json.loads(log.read_text().splitlines()[-1])
            self.assertEqual(bool(row["failures"]), bool(code))
        result = home.live(home.home)  # A directory cannot be opened for append.
        self.assertEqual(result.returncode, 2)
        self.assertIn("--log", result.stderr)

    def test_the_log_alone_tells_two_faults_apart(self):
        home = self.homes["personal", "skills"]
        self.addCleanup(setattr, home, "source", home.source)
        home.source = self.private_source("faults")
        log = home.home / "faults.jsonl"
        for name in ("dot_cursor/modify_hooks.json.tmpl", "dot_gemini/config/modify_hooks.json.tmpl"):
            path = home.source / name
            original = path.read_text()
            path.write_text("echo hidden-message >&2; exit 3\n")
            result = home.live(log)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertNotIn("hidden-", result.stdout + result.stderr)
            path.write_text(original)
        (home.source / ".chezmoitemplates/claude_instructions").unlink()
        self.assertEqual(home.live(log).returncode, 2)
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(f["kind"], f["harness"], f["item"]) for row in rows for f in row["failures"]],
                         [("runtime", "dot_cursor/modify_hooks.json.tmpl", "run the hook installer"),
                          ("runtime", "dot_gemini/config/modify_hooks.json.tmpl", "run the hook installer"),
                          ("runtime", str(hp.SOURCE / "canonical/instructions"), "render the instructions")])
        self.assertNotIn("hidden-", log.read_text())

    def test_which_installed_files_count_as_a_guard(self):
        def check(pair, *variants):
            home = self.homes[pair]
            return [(f["kind"], f["harness"], f["item"]) for f in hp.check_hooks(home.source, home.home, home.profile, variants or home.spec["variants"], home.execute)]

        self.assertEqual(check((POD, "all")), [])  # the pod has no Codex or Cursor hooks file, and none is asked for
        pair = ("personal", "all")
        root = self.homes[pair].home
        extension, script = ".pi/agent/extensions/refuse-pattern-kill/index.ts", ".cursor/hooks/shell_guard.py"
        self.assertEqual(check(pair, "cursor"), [])
        path = root / extension
        content = path.read_bytes()
        self.addCleanup(path.write_bytes, content)
        path.write_text("changed")
        self.assertEqual(check(pair, "cursor"), [("hook-file", "pi", extension), *(("guard", "pi", item) for item in sorted(kill_guard("pi")))])
        path.write_bytes(content)
        self.addCleanup((root / script).chmod, 0o700)
        (root / script).chmod(0o600)
        self.assertEqual(check(pair, "cursor"), [("hook-file", "hooks", script), *(("guard", "cursor", item) for item in sorted(kill_guard("cursor") - set(hp.LACKS["cursor"])))])
        (root / script).chmod(0o700)
        settings = root / ".pi/agent/settings.json"
        self.addCleanup(settings.unlink)
        settings.write_text(json.dumps({"extensions": ["-" + extension.removeprefix(".pi/agent/")]}))
        self.assertEqual(check(pair, "cursor"), [("guard", "pi", "refuse-pattern-kill")])

    def test_example_2_a_file_this_profile_does_not_have_is_not_asked_for(self):
        door = ".local/share/agent-harness/hooks/door.json"
        home = self.homes["personal", "all"]
        self.assertFalse((home.home / door).exists())
        found = hp.check_hooks(home.source, home.home, home.profile, home.spec["variants"], home.execute)
        self.assertEqual([f["item"] for f in found if f["kind"] == "hook-file"], [])

    def test_when_t3_is_checked(self):
        fixture, _ = self.t3_home()
        home = fixture.home

        def inspect(profile="personal", deployment="personal", required=False):
            row = dict(failures=[], t3_checked=False)
            system = "linux" if sys.platform.startswith("linux") else "darwin"
            hp.inspect_t3(home, profile, dict(profile=deployment, os=system), required, row)
            return [(f["harness"], f["item"]) for f in row["failures"]], row["t3_checked"]

        partial = ([("installation", "providerInstances")], False)
        settings, models = home / hp.PROVIDERS, home / hp.MODELS
        self.assertEqual(inspect(), ([], True))
        for work in (dict(profile=WORK), dict(deployment=WORK)):
            self.assertEqual(inspect(**work, required=True), ([], False))
        for path in (settings, models):
            saved = path.rename(home / "saved")
            self.assertEqual(inspect(), partial)
            saved.rename(path)
        settings.unlink()
        models.unlink()
        self.assertEqual(inspect(), ([], False))
        self.assertEqual(inspect(required=True), partial)

    def test_json_nested_too_deeply_is_a_fault_with_a_record(self):
        home = self.homes["personal", "skills"]
        path = home.home / ".claude/settings.json"
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.write_text("[" * 200_000)
        row = self.check_live(home, 2)
        self.assertEqual([(f["kind"], f["item"]) for f in row["failures"]], [("runtime", "check the hooks")])
        self.assertTrue(row["failures"][0]["detail"].startswith("RecursionError"))

    def test_guard_missing_even_when_installer_agrees(self):
        source = self.private_source("no-shell-guard")
        modifier = source / "dot_cursor/modify_hooks.json.tmpl"
        modifier.write_text(modifier.read_text().replace("| add_guard", ""))
        fixture = self.scratch_home(source=source)
        fixture.install("skills")
        row = self.check_live(fixture, 1)
        self.assertEqual([(f["kind"], f["harness"], f["item"]) for f in row["failures"]],
                         [("guard", "cursor", item) for item in sorted(kill_guard("cursor") - set(hp.LACKS["cursor"]))])

    def test_antigravity_guards_must_see_every_tool_even_when_installer_agrees(self):
        source = self.private_source("one-tool")
        modifier = source / "dot_gemini/config/modify_hooks.json.tmpl"
        text = modifier.read_text()
        self.assertEqual(text.count('matcher: "*"'), 1)
        modifier.write_text(text.replace('matcher: "*"', 'matcher: "run_command"'))
        fixture = self.scratch_home(source=source)
        fixture.install("skills")
        row = self.check_live(fixture, 1)
        self.assertEqual([(f["kind"], f["harness"], f["item"]) for f in row["failures"]],
                         [("guard", "gemini", "caller_limits.py")] + [("guard", "gemini", item) for item in sorted(sees("gemini", "shartifact-vouch", "caller-limits"))
                          if not item.endswith("/run_command")])

    def test_a_new_check_in_one_harness_fails_until_it_is_named(self):
        source = self.private_source("new-check")
        modifier = source / "dot_gemini/config/modify_hooks.json.tmpl"
        text = modifier.read_text()
        self.assertIn("hooks/antigravity_guard.py", text)
        modifier.write_text(text.replace("hooks/antigravity_guard.py", "hooks/new_check.py"))
        extension = source / hp.PI_EXTENSIONS / "new-extension"
        extension.mkdir()
        (extension / "index.ts").write_text("")
        vouch = source / hp.PI_EXTENSIONS / "shartifact-vouch/index.ts"
        vouch.write_text(vouch.read_text() + 'const more = ["mcp__shartifacts__", \'read\'];\n')
        fixture = self.scratch_home(source=source)
        fixture.install("skills")
        failures = [f for f in self.check_live(fixture, 1)["failures"] if f["kind"] == "guard"]
        found = {(f["harness"], f["item"]) for f in failures}
        self.assertEqual([f["detail"].split()[3] for f in failures if f["item"] == "shartifact-vouch"], ["mcp__shartifacts__", "read"])
        self.assertEqual(
            found,
            {
                ("gemini", "new_check.py"),
                ("gemini", "refuse-pattern-kill/run_command"),
                ("gemini", "refuse-pattern-kill/grep_search"),
                ("gemini", "refuse-pattern-kill/find_by_name"),
                ("pi", "new-extension"),
                ("pi", "shartifact-vouch"),
            },
        )

    def test_a_check_that_only_one_harness_has_is_missed_when_it_breaks(self):
        source = self.private_source("reminder")
        modifier = source / "dot_claude/modify_settings.json.tmpl"
        text = modifier.read_text()
        self.assertEqual(text.count('matcher: "compact"'), 1)
        modifier.write_text(text.replace('matcher: "compact"', 'matcher: "startup"'))
        fixture = self.scratch_home(source=source)
        fixture.install("skills")
        self.assertEqual([(f["kind"], f["harness"], f["item"]) for f in self.check_live(fixture, 1)["failures"]], [("guard", "claude", "caller_limits.py"), ("guard", "claude", "role-reminder")])

    def test_a_skill_header_that_pi_cannot_read_fails(self):
        source = self.private_source("skill-header")
        path = source / hp.SOURCE / "canonical/skills/hill-climb/SKILL.md"
        text = path.read_text()
        for header in ("Use this: now", "Use this #now"):
            with self.subTest(header=header):
                path.write_text(re.sub(r"(?m)^description: .*$", "description: " + header, text, count=1))
                fixture = self.scratch_home(source=source)
                fixture.install("skills")
                self.assertEqual([(f["kind"], f["item"]) for f in self.check_live(fixture, 1)["failures"]], [("skill-file", "hill-climb/SKILL.md")])

    def test_user_hooks_are_preserved_without_running_them(self):
        home = self.homes["personal", "skills"]
        path = home.home / ".claude/settings.json"
        self.addCleanup(path.write_bytes, path.read_bytes())
        doc = json.loads(path.read_bytes())
        marker = home.home / "hidden-command"
        doc["hooks"]["PreToolUse"].append({"hooks": [{"type": "command", "command": f"touch {marker}"}]})
        doc["env"] = {"TOKEN": "hidden-token"}
        data = json.dumps(doc).encode()
        path.write_bytes(data)
        self.assertEqual(self.check_live(home, 0)["failures"], [])
        self.assertEqual(path.read_bytes(), data)
        self.assertFalse(marker.exists())

    def test_removed_stale_and_changed_hooks(self):
        home = self.homes["personal", "skills"]
        for name in (".gemini/config/hooks.json", ".cursor/hooks.json", ".codex/hooks.json"):
            path = home.home / name
            self.addCleanup(path.write_bytes, path.read_bytes())
            doc = json.loads(path.read_bytes())
            if name.startswith(".gemini"):
                del doc["agent-check-stop"]
            elif name.startswith(".cursor"):
                doc["hooks"]["preToolUse"].append({"command": "hidden-/hooks/comment_sync_adapter.py"})
            else:
                doc["hooks"]["PreToolUse"][0]["matcher"] = "hidden-matcher"
            path.write_text(json.dumps(doc))
        row = self.check_live(home, 1)
        self.assertNotIn("hidden-", json.dumps(row))
        failures = {(f["kind"], f["harness"], f["item"]) for f in row["failures"]}
        self.assertIn(("guard", "gemini", "agent-check"), failures)
        for name in ("gemini", "cursor", "codex"):
            self.assertIn(("hooks", name, "wiring"), failures)

    def test_script_and_pi_extension_drift(self):
        home = self.homes["personal", "skills"]
        files = [".pi/agent/extensions/refuse-pattern-kill/index.ts", ".local/share/agent-harness/hooks/bash_rules.py",
                 ".cursor/hooks/shell_guard.py", ".pi/agent/extensions/lead-turn-end/config.json"]
        for name in files:
            path = home.home / name
            self.addCleanup(path.write_bytes, path.read_bytes())
            path.write_text("hidden-content")
        row = self.check_live(home, 1)
        self.assertNotIn("hidden-", json.dumps(row))
        self.assertEqual({f["item"] for f in row["failures"] if f["kind"] == "hook-file"}, set(files))
        self.assertIn(("pi", "refuse-pattern-kill/bash"), [(f["harness"], f["item"]) for f in row["failures"]])

    def test_codex_user_prompt_submit_requires_its_own_trust_record(self):
        source = self.private_source("prompt-hook")
        home = self.scratch_home(source=source)
        home.install("skills")
        modifier = source / "dot_codex/modify_hooks.json.tmpl"
        extra = '.hooks.UserPromptSubmit = [{hooks: [{type: "command", command: "true lead_turn_end.py"}]}]'  # a script the list names
        modifier.write_text(f"(\n{modifier.read_text()}\n) | jq '{extra}'\n")
        path = home.home / ".codex/hooks.json"
        path.write_text(home.run(["jq", extra], path.read_text()))
        config = path.with_name("config.toml")
        original = config.read_text()
        home.trust_codex(path)
        self.assertEqual(self.check_live(home, 0)["failures"], [])
        config.write_text(original)
        result = home.live(home.home / "missing-prompt-trust.jsonl")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual([(f["kind"], f["item"]) for f in json.loads(result.stdout)["failures"]],
                         [("hook-trust", "UserPromptSubmit")])

    def test_codex_trust_is_at_the_installed_position(self):
        home = self.homes[WORK, "skills"]
        path = home.home / ".codex/hooks.json"
        config = path.with_name("config.toml")
        self.addCleanup(path.write_bytes, path.read_bytes())
        self.addCleanup(config.write_bytes, config.read_bytes())
        doc = json.loads(path.read_bytes())
        doc["hooks"]["PreToolUse"].insert(0, {"hooks": [{"type": "command", "command": "hidden-command"}]})
        path.write_text(json.dumps(doc))
        row = self.check_live(home, 1)
        self.assertEqual([(f["kind"], f["item"]) for f in row["failures"]], [("hook-trust", "PreToolUse")])
        data = config.read_text().replace(":0:0", ":1:0")
        config.write_text('token = "hidden-value"\n' + data)
        result = home.live(home.home / "trust.jsonl")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("hidden-", result.stdout + result.stderr + json.dumps(row))

    def test_an_old_codex_hash_at_the_right_position_fails(self):
        home = self.homes[WORK, "skills"]
        config = home.home / ".codex/config.toml"
        original = config.read_text()
        self.addCleanup(config.write_text, original)
        self.assertEqual(self.check_live(home, 0)["failures"], [])
        old = original.replace('trusted_hash = "sha256:', 'trusted_hash = "sha256:0', 1)
        for text in (old, original.replace("trusted_hash", "enabled = false\ntrusted_hash", 1)):
            config.write_text(text)
            result = home.live(home.home / "old-hash.jsonl")
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual([(f["kind"], f["item"]) for f in json.loads(result.stdout)["failures"]],
                             [("hook-trust", "PreToolUse")])

    def test_codex_trust_fails_when_no_codex_answers(self):
        home = self.homes[WORK, "skills"]
        self.addCleanup(setattr, home, "env", home.env)
        silent = write_program(home.home / "silent/codex", "#!/bin/sh\nexit 1\n")
        home.env = dict(home.env, PATH=f"{silent.parent}:{home.env['PATH']}", CODEX_BIN=str(home.home / "absent"))
        row = self.check_live(home, 1)
        self.assertEqual([(f["kind"], f["harness"], f["item"]) for f in row["failures"]], [("hook-trust", "codex", "trust")])
        self.assertIn("could not be confirmed", row["failures"][0]["detail"])

    def test_live_named_fault_and_no_body_in_log(self):
        home = self.homes["personal", "skills"]
        path = home.home / M["outputs"]["cursor"]
        self.addCleanup(path.write_bytes, path.read_bytes())
        with path.open("a") as stream:
            stream.write("private-local-body\n")
        row = self.check_live(home, 1)
        self.assertNotIn("private-local-body", json.dumps(row))
        self.assertEqual([(f["profile"], f["harness"], f["item"], f["kind"]) for f in row["failures"]],
                         [("personal", "cursor", ".cursor/rules/agent-harness.mdc", "instruction")])

    def test_required_t3_inputs_and_work_exclusion(self):
        for profile, code in (("personal", 1), (WORK, 0)):
            fixture = self.homes[profile, "skills"]
            log = fixture.home / "required.jsonl"
            result = fixture.live(log, "--require-t3")
            row = json.loads(result.stdout)
            self.assertEqual(result.returncode, code, row["failures"])
            self.assertFalse(row["t3_checked"])
            self.assertEqual([f["kind"] for f in row["failures"]], ["t3"] if code else [])

    def t3_home(self):
        fixture = self.scratch_home()
        fixture.install("skills")
        home = fixture.home
        providers, models = t3_inputs()
        if not sys.platform.startswith("linux"):
            del providers["pi"]
        (home / hp.MODELS).parent.mkdir(parents=True)
        (home / hp.MODELS).write_text(json.dumps(models))
        path = home / hp.PROVIDERS
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"providerInstances": providers}))
        config = home / AGY_PROFILE / "config"
        config.mkdir(parents=True)
        (home / ".gemini/config/mcp_config.json").touch()
        for name in ("hooks.json", "mcp_config.json"):
            (config / name).symlink_to(home / ".gemini/config" / name)
        return fixture, providers

    def test_the_live_check_names_what_the_move_left_and_is_clean_after_the_apply(self):
        """A machine that still has the old set-ups, rows and files, then this checkout's settings script and the moved table."""
        fixture, providers = self.t3_home()
        settings, models, old_file = (fixture.home / path for path in (hp.PROVIDERS, hp.MODELS, ".claude/fleet/seat-lead.json"))
        moved = models.read_text()
        old = ("claude-judge", "coordinator", "seat-builder", "seat-computer", "seat-homelab-chat", "seat-lead", "seat-reviewer", "seat-scout")
        settings.write_text(json.dumps({"providerInstances": {**providers, **{name: {"driver": "claudeAgent", "enabled": True} for name in old}}}))
        models.write_text(json.dumps({**json.loads(moved), "lead": {"instanceId": "seat-lead"}}))
        old_file.parent.mkdir(parents=True)
        old_file.write_text("{}")
        log = fixture.home / "move.jsonl"
        result = fixture.live(log, "--require-t3")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(sorted((f["harness"], f["item"]) for f in json.loads(result.stdout)["failures"]),
                         sorted([("claude", ".claude/fleet/seat-lead.json"), *((name, "separate set-up") for name in old), ("seat-models", "lead")]))

        settings.write_text(fixture.modify(fixture.execute((fixture.source / SETTINGS).read_text()), settings.read_text()))
        models.write_text(moved)
        old_file.unlink()  # .chezmoiremove does it on an apply: tests/instances/test_retired_claude_files.py
        result = fixture.live(log, "--require-t3")
        self.assertEqual((result.returncode, json.loads(result.stdout)["failures"]), (0, []), result.stderr)

    def test_a_missing_antigravity_profile_reaches_the_live_result(self):
        fixture, _ = self.t3_home()
        (fixture.home / AGY_PROFILE).rename(fixture.home / "saved")
        result = fixture.live(fixture.home / "links.jsonl")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual([(f["kind"], f["harness"], f["item"]) for f in json.loads(result.stdout)["failures"]],
                         [("t3", "antigravity", "config/hooks.json"), ("t3", "antigravity", "config/mcp_config.json")])

    def test_antigravity_instance_links(self):
        home = Path(tempfile.mkdtemp(dir=self.root))
        config = home / AGY_PROFILE / "config"
        shared = home / ".gemini/config"
        other = home / "hidden-other"
        for folder in (config, shared):
            folder.mkdir(parents=True)
        other.touch()
        names = ("hooks.json", "mcp_config.json")
        for name in names:
            (shared / name).touch()
            (config / name).symlink_to(shared / name)

        def check(*items):
            found = list(hp.antigravity_links(home, "personal"))
            self.assertNotIn("hidden-", json.dumps(found))
            self.assertEqual([(f["kind"], f["harness"], f["item"]) for f in found],
                             [("t3", "antigravity", "config/" + name) for name in items])

        check()
        saved = config.parent.rename(home / "saved")
        with self.subTest(fault="missing profile"):
            check(*names)
        saved.rename(config.parent)
        for name in names:
            link = config / name
            link.unlink()
            with self.subTest(name=name, fault="missing link"):
                check(name)
            link.symlink_to(other)
            with self.subTest(name=name, fault="wrong link"):
                check(name)
            link.unlink()
            link.write_text("hidden-stale")
            with self.subTest(name=name, fault="regular file"):
                check(name)
            link.unlink()
            link.symlink_to(shared / name)

    def test_a_settings_file_of_an_old_set_up_is_reported_and_someone_elses_is_not(self):
        fixture, _ = self.t3_home()
        fixture.source = self.offline
        fleet = fixture.home / hp.FLEET
        (fleet / "worker").mkdir(parents=True)
        (fleet / "mine.json").write_text("hidden-mine")
        self.assertEqual(self.old_files(fixture, 0), [])
        for name in ("seat-scout.json", "judge.json", "worker/CLAUDE.md"):
            (fleet / name).write_text("hidden-old")
        self.assertEqual(self.old_files(fixture, 1), [".claude/fleet/judge.json", ".claude/fleet/seat-scout.json", ".claude/fleet/worker/CLAUDE.md"])

    def old_files(self, fixture, code):
        result = fixture.live(fixture.home / "old-files.jsonl", "--require-t3")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn("hidden-", result.stdout)
        failures = json.loads(result.stdout)["failures"]
        self.assertEqual({f["kind"] for f in failures}, {"fleet-file"} if code else set())
        return [f["item"] for f in failures]

    def test_removing_builder_and_scout_briefs_keeps_their_model_rows(self):
        fixture, _ = self.t3_home()
        fixture.source = self.private_source("reduced-roster")
        models = json.loads((fixture.home / hp.MODELS).read_bytes())
        self.assertTrue({"builder", "scout"} <= models.keys())
        source = fixture.source / hp.SOURCE / "seats"
        installed = fixture.home / hp.SHARE / "seats"
        for directory in (source, installed):
            path = directory / "seats.json"
            policy = json.loads(path.read_bytes())
            for role in ("builder", "scout"):
                policy["seats"].pop(role, None)
                (directory / f"{role}.md").unlink(missing_ok=True)
            path.write_text(json.dumps(policy))

        log = fixture.home / "reduced.jsonl"
        result = fixture.live(log, "--require-t3")
        row = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0, row["failures"])
        self.assertTrue(row["t3_checked"])
        self.assertEqual(row["failures"], [])
        (source / "scout.md").touch()
        stale = fixture.live(log, "--require-t3")
        self.assertEqual(stale.returncode, 1)
        self.assertEqual([(f["kind"], f["item"]) for f in json.loads(stale.stdout)["failures"]],
                         [("undeclared", "seats/scout.md")])

    def test_a_separate_set_up_in_the_live_settings_is_named_and_logged(self):
        fixture, providers = self.t3_home()
        path = fixture.home / hp.PROVIDERS
        log = fixture.home / "t3.jsonl"

        def check(code):
            result = fixture.live(log, "--require-t3")
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn("hidden-", result.stdout + result.stderr + log.read_text())
            self.assertEqual(log.read_text().splitlines()[-1], result.stdout.strip())
            return json.loads(result.stdout)

        self.assertTrue(check(0)["t3_checked"])
        for name in OLD_SET_UPS:
            providers[name] = {"driver": "claudeAgent", "enabled": True, "config": {"launchArgs": "hidden-args"}}
        path.write_text(json.dumps({"providerInstances": providers}))
        self.assertEqual({(f["kind"], f["harness"]) for f in check(1)["failures"]}, {("t3", name) for name in OLD_SET_UPS})
        path.write_text("hidden-bad-json")
        self.assertFalse(check(1)["t3_checked"])
        path.unlink()
        partial = fixture.live(log)
        self.assertEqual(partial.returncode, 1)
        self.assertEqual([f["kind"] for f in json.loads(partial.stdout)["failures"]], ["t3"])
        self.assertEqual(len(log.read_text().splitlines()), 4)

    def test_stale_auxiliary_file(self):
        home = self.homes["personal", "skills"]
        name = "hill-climb/references/helpers.md"
        path = home.home / hp.SHARE / "canonical/skills" / name
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.write_text("hidden-support")
        row = self.check_live(home, 1)
        self.assertEqual([(f["kind"], f["item"]) for f in row["failures"]], [("skill-file", name)])
        self.assertNotIn("hidden-support", json.dumps(row))

    def test_empty_or_broken_skill_tree_fails(self):
        source = self.private_source("broken-skills")
        base = source / hp.SOURCE
        folder = base / "canonical/skills"
        (folder / "broken").mkdir()
        self.assertEqual([(f["kind"], f["item"]) for f in hp.check_manifest(M, hp.inventory(base))],
                         [("skill-source", "skills/broken")])
        shutil.rmtree(folder)
        folder.mkdir()
        failures = hp.check_manifest(M, hp.inventory(base))
        self.assertIn(("missing", "skills"), [(f["kind"], f["item"]) for f in failures])

    def test_new_skill_script_links_and_retirement(self):
        source = self.private_source("extra-skill")
        bundle = source / hp.SOURCE / "canonical/skills/new-skill"
        (bundle / "scripts").mkdir(parents=True)
        (bundle / "SKILL.md").write_text("New skill")
        (bundle / "scripts/executable_run.py").write_text("print(42)")
        home = self.scratch_home(source=source)
        home.install("skills")
        installed = home.home / hp.SHARE / "canonical/skills/new-skill"
        script = installed / "scripts/run.py"
        link = home.home / ".claude/skills/new-skill"
        foreign = home.home / "foreign"
        foreign.mkdir()
        (link.parent / "outside").symlink_to(foreign)

        def check(code):
            result = home.live(home.home / "new-skill.jsonl")
            row = json.loads(result.stdout)
            self.assertEqual(result.returncode, code, row["failures"])
            return [(f["kind"], f["harness"], f["item"]) for f in row["failures"]]

        self.assertEqual(check(0), [])
        cache = installed / "__pycache__"
        cache.mkdir()
        (cache / "run.pyc").touch()
        (script.parent / "removed.py").touch()
        self.assertEqual(check(1), [("stale-file", "canonical", "new-skill/scripts/removed.py")])
        (script.parent / "removed.py").unlink()
        script.unlink()
        self.assertEqual(check(1), [("skill-file", "canonical", "new-skill/scripts/run.py")])
        script.write_text("print(42)")
        link.unlink()
        self.assertEqual(check(1), [("missing-skill", "claude", "new-skill")])
        link.symlink_to(foreign)
        self.assertIn(("skill-target", "claude", "new-skill"), check(1))
        link.unlink()
        link.symlink_to(installed)
        (installed / "SKILL.md").write_text("older")
        self.assertEqual(check(1), [("skill-file", "canonical", "new-skill/SKILL.md")])

        shutil.rmtree(bundle)
        expected = sorted(("stale-skill", root, "new-skill") for root in home.spec["skill_roots"])
        self.assertEqual(sorted(check(1)), expected)
        shutil.rmtree(installed)
        self.assertEqual(sorted(check(1)), expected)

    def test_live_retained_marker(self):
        home = self.stale
        self.assertTrue((home.home / ".gemini/config/skills" / SKILL).is_symlink())
        row = self.check_live(home, 1)
        self.assertIn("gemini", row["skipped_variants"])
        self.assertEqual([(f["kind"], f["item"]) for f in row["failures"]], [("stale-activation", MARKER)])

    @unittest.skipIf(os.geteuid() == 0, "root can read mode 000")
    def test_real_unreadable_skill(self):
        home = self.homes["personal", "all"]
        path = home.home / hp.SHARE / "canonical/skills" / SKILL / "SKILL.md"
        self.addCleanup(path.chmod, path.stat().st_mode)
        path.chmod(0)
        row = self.check_live(home, 1)
        self.assertEqual(sorted((f["harness"], f["kind"], f["item"]) for f in row["failures"]),
                         sorted((root, "unreadable", SKILL) for root in home.spec["skill_roots"]))

    def test_live_checks_board_items_end_to_end(self):
        # Use a synthetic gap row in a temp copy of the source tree, independent of real board items like AGENT-724.
        target = "AGENT-9999"
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "parity.jsonl"
            for profile_key in (("personal", "all"), (POD, "all")):
                home = self.homes[profile_key]
                src_copy = Path(tmp) / f"src-{profile_key[0]}"
                shutil.copytree(home.source, src_copy, symlinks=True)
                table_path = src_copy / "dot_local/share/agent-harness/hooks/parity_table.py"
                table_text = table_path.read_text(encoding="utf-8")
                table_path.write_text(
                    table_text.replace(
                        '"caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),',
                        f'"caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD),\n        "agent-check/unverified-assertion@t3": Gap(reason="synthetic test gap", item="{target}"),',
                        1,
                    ),
                    encoding="utf-8",
                )
                for mode, expected_rc, expected_kind in (
                    ("open", 0, None),
                    ("closed", 1, "gap-item-closed"),
                    ("missing", 1, "gap-item-missing"),
                    ("error", 1, "gap-item-unknown"),
                ):
                    stub = write_program(Path(tmp) / f"plane-{mode}", f"""#!/usr/bin/env python3
import json, sys
key = sys.argv[2]
if key == {target!r}:
    if {mode!r} == "closed":
        print(json.dumps({{"group": "completed"}}))
        sys.exit(0)
    if {mode!r} == "missing":
        sys.exit(3)
    if {mode!r} == "error":
        sys.exit(1)
print(json.dumps({{"group": "started"}}))
""")
                    with self.subTest(profile=profile_key[0], mode=mode):
                        run_log = Path(tmp) / f"parity-{profile_key[0]}-{mode}.jsonl"
                        result = subprocess.run(
                            [sys.executable, str(SCRIPT), "--live",
                             "--home", str(home.home), "--source", str(src_copy), "--log", str(run_log), "--json"],
                            env={**home.env, "PYTHONPATH": str(table_path.parent), "PLANE_ITEM_BIN": str(stub), "HARNESS_PARITY_SKIP_BOARD": "0"},
                            cwd=home.home, text=True, capture_output=True, timeout=60,
                        )
                        self.assertTrue(result.stdout.strip(), result.stderr)
                        row = json.loads(result.stdout)
                        # Ignore the expected hook-file mismatch on our synthetic parity_table.py edit.
                        non_table_failures = [f for f in row["failures"] if f.get("item") != ".local/share/agent-harness/hooks/parity_table.py"]
                        if expected_kind is None:
                            self.assertEqual(row["board_items"][target], "open")
                            self.assertEqual(non_table_failures, [])
                        else:
                            self.assertEqual(result.returncode, expected_rc, row["failures"])
                            self.assertIn(expected_kind, [f["kind"] for f in non_table_failures])
                            if mode == "error":
                                self.assertEqual(row["board_items"][target], "not known")

    def test_live_reports_top_level_unlisted_pi_extension_file(self):
        home = self.homes["personal", "all"]
        with tempfile.TemporaryDirectory() as tmp:
            for filename, expected_item in (("unlisted-check.ts", "unlisted-check.ts"), ("unlisted-tmpl.ts.tmpl", "unlisted-tmpl.ts")):
                with self.subTest(filename=filename):
                    extra = home.source / hp.PI_EXTENSIONS / filename
                    extra.write_text("export default function() {}\n")
                    self.addCleanup(extra.unlink, missing_ok=True)
                    result = home.live(Path(tmp) / f"{filename}.jsonl")
                    self.assertEqual(result.returncode, 1, result.stdout)
                    row = json.loads(result.stdout)
                    self.assertIn(("guard", "pi", expected_item), [(f["kind"], f["harness"], f["item"]) for f in row["failures"]])
                    extra.unlink()

    def test_parity_table_cli_check_board_items_git_ref(self):
        table_script = REPO / "dot_local/share/agent-harness/hooks/parity_table.py"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stub = write_program(tmp_path / "plane-item", """#!/usr/bin/env python3
import json, sys
key = sys.argv[2]
if key == "AGENT-901":
    print(json.dumps({"group": "started"}))
elif key == "AGENT-902":
    print(json.dumps({"group": "completed"}))
elif key == "AGENT-903":
    sys.exit(3)
else:
    sys.exit(1)
""")
            gate_log = tmp_path / "parity-board-gate.jsonl"
            env = {**os.environ, "PLANE_ITEM_BIN": str(stub), "PARITY_BOARD_GATE_LOG": str(gate_log)}
            repo = tmp_path / "repo"
            repo.mkdir()
            git = lambda *args: subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-qm", "no-table")
            no_table_sha = git("rev-parse", "HEAD")

            # Repo without parity_table.py passes cleanly; invalid git ref fails closed.
            res = subprocess.run([sys.executable, "-IB", str(table_script), "--check-board-items", "--git-dir", str(repo), "--ref", no_table_sha], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            bad_ref = subprocess.run([sys.executable, "-IB", str(table_script), "--check-board-items", "--git-dir", str(repo), "--ref", "deadbeef"], env=env, capture_output=True, text=True)
            self.assertEqual(bad_ref.returncode, 1)

            table_rel = Path(pt.PARITY_TABLE_REPO_PATH)
            (repo / table_rel).parent.mkdir(parents=True, exist_ok=True)
            sentinel = tmp_path / "must-not-run"
            for key, expected_rc, expected_text in (
                ("AGENT-901", 0, ""),
                ("AGENT-902", 1, "gap-item-closed"),
                ("AGENT-903", 1, "gap-item-missing"),
                ("AGENT-904", 1, "gap-item-unknown"),
            ):
                with self.subTest(key=key):
                    # Self-contained table with a top-level side effect to prove AST-only parsing never executes candidate code.
                    source = (
                        f'from pathlib import Path\nPath({str(sentinel)!r}).write_text("ran")\n'
                        'ACCEPTED_CARD = "4c28954e"\n'
                        'NO_JOBS = "Read-only jobs never start here."\n'
                        'LACKS = {\n'
                        f'    "claude": {{"shartifact-vouch/Monitor": Gap(reason="test", item="{key}")}},\n'
                        '    "codex": {"caller-limits": Gap(reason=NO_JOBS, card=ACCEPTED_CARD)},\n'
                        '}\n'
                    )
                    (repo / table_rel).write_text(source, encoding="utf-8")
                    git("add", str(table_rel))
                    git("commit", "-qm", key)
                    sha = git("rev-parse", "HEAD")
                    run = subprocess.run([sys.executable, "-IB", str(table_script), "--check-board-items", "--git-dir", str(repo), "--ref", sha], env=env, capture_output=True, text=True)
                    self.assertFalse(sentinel.exists(), "candidate parity_table.py must never be executed")
                    self.assertEqual(run.returncode, expected_rc, run.stderr)
                    if expected_text:
                        self.assertIn(expected_text, run.stderr)
            rows = [json.loads(line) for line in gate_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(r["outcome"] == "refused" and r["board_items"].get("AGENT-902") == "closed" for r in rows))
            self.assertTrue(any(r["outcome"] == "ok" and r["board_items"].get("AGENT-901") == "open" for r in rows))

            # Verify the CLI passes proposed TOOLS/CHECK_MODES to validation and carries parser refusals to exit 1.
            new_table = (
                'MODES = ("t3", "standalone")\n'
                'TOOLS = {"claude": {}, "newharness": {}}\n'
                'CHECK_MODES = {"brand-new-check": MODES}\n'
                'LACKS = {"newharness": {"brand-new-check@t3": Gap(reason="open", item="AGENT-901")}}\n'
            )
            (repo / table_rel).write_text(new_table, encoding="utf-8")
            git("add", str(table_rel))
            git("commit", "-qm", "new-harness-and-check")
            new_sha = git("rev-parse", "HEAD")
            ok_new = subprocess.run([sys.executable, "-IB", str(table_script), "--check-board-items", "--git-dir", str(repo), "--ref", new_sha], env=env, capture_output=True, text=True)
            self.assertEqual(ok_new.returncode, 0, ok_new.stderr)

            (repo / table_rel).write_text(new_table + 'nh_gaps = LACKS["newharness"]\n', encoding="utf-8")
            git("add", str(table_rel))
            git("commit", "-qm", "aliased-lacks")
            alias_sha = git("rev-parse", "HEAD")
            bad_alias = subprocess.run([sys.executable, "-IB", str(table_script), "--check-board-items", "--git-dir", str(repo), "--ref", alias_sha], env=env, capture_output=True, text=True)
            self.assertEqual(bad_alias.returncode, 1)
            self.assertIn("gap-policy", bad_alias.stderr)


if __name__ == "__main__":
    unittest.main()
