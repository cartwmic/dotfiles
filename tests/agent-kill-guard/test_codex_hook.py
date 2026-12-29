"""Codex's PreToolUse guard hook: ~/.codex/hooks.json (dot_codex/modify_hooks.json.tmpl), the [hooks.state] anchor in config.toml
(dot_codex/modify_private_config.toml.tmpl), and the step that trusts exactly that hook through Codex's own API
(dot_local/user_scripts/executable_codex_trust_hooks.py, run after every full apply by run_after_90_codex_hook_trust.sh.tmpl).

The modify scripts are rendered with real chezmoi for both profiles. The trust step runs against a real `codex app-server` in a scratch
CODEX_HOME (skipped without a codex binary); nothing here calls a model.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

os.environ.setdefault("AGENT_HARNESS_GUARD_LOG", os.devnull)  # the hook logs each refusal; a test run leaves no record in the real state dir

try:
    import tomllib
except ImportError:  # Python before 3.11
    tomllib = None

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
HOOKS_TMPL = ROOT / "dot_codex/modify_hooks.json.tmpl"
CONFIG_TMPL = ROOT / "dot_codex/modify_private_config.toml.tmpl"
TRUST = ROOT / "dot_local/user_scripts/executable_codex_trust_hooks.py"
TRUST_STOP = ROOT / "dot_local/user_scripts/executable_codex_trust_stop_hook.py"  # personal only: trusts the agent-check Stop hook, importing TRUST
COMMAND = (ROOT / ".chezmoitemplates/codex_guard_command").read_text()
CODEX = shutil.which("codex") or next(iter(sorted(glob.glob(os.path.expanduser("~/.t3/tools/codex/*/bin/codex")))[::-1]), None)
STOP_COMMAND = (ROOT / ".chezmoitemplates/codex_agent_check_stop_command").read_text()
STOP_GROUP = {"hooks": [{"type": "command", "command": STOP_COMMAND, "timeout": 60}]}  # the personal profile's agent-check Stop group
REMIND_COMMAND = (ROOT / ".chezmoitemplates/codex_remind_command").read_text()
REMIND_GROUP = {"matcher": "compact", "hooks": [{"type": "command", "command": REMIND_COMMAND, "timeout": 30}]}  # the personal profile's role reminder group
PACE_COMMAND = (ROOT / ".chezmoitemplates/codex_pace_check_command").read_text()
PACE_GROUP = {"hooks": [{"type": "command", "command": PACE_COMMAND, "timeout": 15}]}
GATE_COMMAND = (ROOT / ".chezmoitemplates/codex_vouch_command").read_text()
GATE_GROUP = {"matcher": "^(Bash|apply_patch|mcp__shartifacts__create_artifact|mcp__shartifacts__update_artifact|mcp__plane__page)$", "hooks": [{"type": "command", "command": GATE_COMMAND, "timeout": 90, "onFailure": "block"}]}
with tempfile.TemporaryDirectory() as _home:  # the check of public text in T3's own tools (tests/t3-text-gate covers it)
    T3_TEXT_COMMAND = subprocess.run(["chezmoi", "--source", str(source_slice.source_for('{{ includeTemplate "t3_text_gate_command" . }}')), "execute-template"], input='{{ includeTemplate "t3_text_gate_command" (dict "harness" "codex") }}',
                                     capture_output=True, text=True, check=True, env=dict(os.environ, HOME=_home, XDG_CONFIG_HOME=_home)).stdout
T3_TEXT_GROUP = {"matcher": "^(mcp__t3[-_]code__(%s)|mcp__t3_code_direct__delegate_task)$" % (ROOT / ".chezmoitemplates/t3_text_tools").read_text(), "hooks": [{"type": "command", "command": T3_TEXT_COMMAND, "timeout": 60, "onFailure": "block"}]}
OWNER_GROUP = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "echo someone-elses-hook", "timeout": 5}]}
OURS = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": COMMAND, "timeout": 45, "onFailure": "block"}]}
PERSONAL_HUB = {"profile": "personal", "hub": {"enabled": True}, "t3Hub": {"enabled": False}}
WORK = {"profile": "axon-work-computer", "hub": {"enabled": False}}


def stop_groups(profile):
    """The Stop groups our script adds: the agent-check Stop group on the personal profile, nothing at all on work."""
    return [STOP_GROUP] if profile == "personal" else []


def session_start_groups(profile):
    """The SessionStart groups our script adds: the role reminder on the personal profile, nothing at all on work."""
    return [REMIND_GROUP] if profile == "personal" else []


def user_prompt_groups(profile):
    return [PACE_GROUP] if profile == "personal" else []


def adapter_pre(profile):
    """The PreToolUse groups the personal profile appends after the guard's; the work profile gets none."""
    return [GATE_GROUP, T3_TEXT_GROUP] if profile == "personal" else []


_RENDER_CACHE = {}


def render(template, data):
    key = (str(template), json.dumps(data, sort_keys=True))
    if key in _RENDER_CACHE:
        return _RENDER_CACHE[key]
    text = template.read_text()
    source = source_slice.source_for(text) if source_slice.closure(text) is not None else ROOT   # .chezmoiignore walks the source: the whole tree
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": data}))
        r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
                           input=text, capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=tmp))
    assert r.returncode == 0, r.stderr
    _RENDER_CACHE[key] = r.stdout
    return r.stdout


def run_script(script, existing, env=None):
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
        f.write(script)
    try:
        return subprocess.run(["sh", f.name], input=existing, capture_output=True, text=True, timeout=60, env=env)
    finally:
        os.unlink(f.name)


def modify(script, existing, env=None):
    r = run_script(script, existing, env)
    assert r.returncode == 0, r.stderr
    return r.stdout


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class HooksJson(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scripts = {"personal": render(HOOKS_TMPL, PERSONAL_HUB), "work": render(HOOKS_TMPL, WORK)}

    def test_upgrading_vouch_matcher_replaces_group_in_place(self):
        old_vouch = {
            "matcher": "^(Bash|mcp__shartifacts__create_artifact|mcp__shartifacts__update_artifact|mcp__plane__page)$",
            "hooks": GATE_GROUP["hooks"],
        }
        existing = json.dumps({
            "hooks": {
                "PreToolUse": [OURS, old_vouch, OWNER_GROUP, T3_TEXT_GROUP],
                "Stop": [STOP_GROUP],
                "SessionStart": [REMIND_GROUP],
                "UserPromptSubmit": [PACE_GROUP],
            }
        })
        upgraded = json.loads(modify(self.scripts["personal"], existing))
        self.assertEqual(upgraded["hooks"]["PreToolUse"], [OURS, GATE_GROUP, OWNER_GROUP, T3_TEXT_GROUP])
        self.assertEqual(modify(self.scripts["personal"], json.dumps(upgraded)), json.dumps(upgraded))

    def test_a_missing_or_empty_file_gets_only_our_group_and_both_profiles_share_one_command(self):
        for profile, script in self.scripts.items():
            for existing in ("", "  \n"):
                with self.subTest(profile=profile, existing=existing):
                    want = {"hooks": {"PreToolUse": [OURS] + adapter_pre(profile),
                                      **({"Stop": stop_groups(profile)} if stop_groups(profile) else {}),
                                      **({"SessionStart": session_start_groups(profile)} if session_start_groups(profile) else {}),
                                      **({"UserPromptSubmit": user_prompt_groups(profile)} if user_prompt_groups(profile) else {})}}
                    self.assertEqual(json.loads(modify(script, existing)), want)

    def test_ours_is_appended_last_and_everything_else_is_kept(self):
        owner = {"theme": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo done"}]}], "PreToolUse": [OWNER_GROUP]}}
        for profile, script in self.scripts.items():
            with self.subTest(profile=profile):
                out = json.loads(modify(script, json.dumps(owner)))
                self.assertEqual(out["hooks"]["PreToolUse"], [OWNER_GROUP, OURS] + adapter_pre(profile))  # appended: the owner's group keeps index 0
                self.assertEqual(out["hooks"]["Stop"], owner["hooks"]["Stop"] + stop_groups(profile))  # the owner's Stop group keeps index 0
                self.assertEqual(out["theme"], "x")

    def test_upgrade_removes_both_retired_handlers_but_preserves_mixed_groups(self):
        old = {"type": "command", "command": "$HOME/.local/share/agent-harness/hooks/comment_sync_adapter.py --harness codex"}
        mixed = {"hooks": [old, {"command": "echo user"}]}
        data = {"hooks": {"PreToolUse": [mixed], "UserPromptSubmit": [mixed]}}
        out = json.loads(modify(self.scripts["personal"], json.dumps(data)))
        self.assertNotIn("comment_sync", json.dumps(out))
        for event in data["hooks"]:
            self.assertEqual(out["hooks"][event][0]["hooks"], [{"command": "echo user"}])

    def test_when_ours_is_already_there_the_input_comes_back_byte_for_byte(self):
        for profile, script in self.scripts.items():
            stop = ', "Stop": [%s]' % ", ".join(json.dumps(g) for g in stop_groups(profile))
            ss = ', "SessionStart": [%s]' % ", ".join(json.dumps(g) for g in session_start_groups(profile))
            ups = ', "UserPromptSubmit": [%s]' % ", ".join(json.dumps(g) for g in user_prompt_groups(profile))
            extra = (stop if stop_groups(profile) else "") + (ss if session_start_groups(profile) else "") + (ups if user_prompt_groups(profile) else "")
            text = '{\n  "hooks": {"PreToolUse": [%s,   %s]%s}\n}\n' % (json.dumps(OWNER_GROUP), ", ".join([json.dumps(OURS)] + [json.dumps(g) for g in adapter_pre(profile)]), extra)
            with self.subTest(profile=profile):  # ours not last, odd spacing
                self.assertEqual(modify(script, text), text)

    def test_our_command_with_other_settings_is_brought_up_to_date_where_it_stands(self):
        """A machine that has our entries with the old 20 s and no `onFailure` must get the new settings at the same index: a second entry would run the check twice."""
        def old(group, timeout):
            return {**group, "hooks": [{"type": "command", "command": group["hooks"][0]["command"], "timeout": timeout}]}
        beside = {"type": "command", "command": "echo beside-ours"}
        for profile, script in self.scripts.items():
            guard = old(OURS, 20)
            guard["hooks"].append(beside)
            data = {"hooks": {"PreToolUse": [guard, OWNER_GROUP] + [old(g, 90) for g in adapter_pre(profile)],
                              **({"Stop": stop_groups(profile)} if stop_groups(profile) else {}),
                              **({"SessionStart": session_start_groups(profile)} if session_start_groups(profile) else {})}}
            for end in ("\n", ""):
                with self.subTest(profile=profile, end=end):
                    text = modify(script, json.dumps(data) + end)
                    self.assertEqual(json.loads(text)["hooks"]["PreToolUse"], [{**OURS, "hooks": OURS["hooks"] + [beside]}, OWNER_GROUP] + adapter_pre(profile))
                    self.assertEqual(text.endswith("\n"), bool(end))
                    self.assertEqual(modify(script, text), text)

    def test_second_run_is_idempotent_and_the_trailing_newline_follows_the_file(self):
        for profile, script in self.scripts.items():
            with self.subTest(profile=profile):
                once = modify(script, '{"hooks": {}}\n')
                self.assertTrue(once.endswith("\n"))
                self.assertEqual(modify(script, once), once)
                self.assertFalse(modify(script, '{"hooks": {}}').endswith("\n"))

    def test_the_agent_check_stop_group_is_personal_only_and_the_work_render_is_the_guard_installer_alone(self):
        self.assertIn("agent-check", self.scripts["personal"])
        self.assertNotIn("agent-check", self.scripts["work"])  # WORK-1: no agent-check text reaches the work profile
        self.assertNotIn("CODEX_HOOKS_GUARD_ONLY", self.scripts["work"])
        for existing in ("", '{"hooks": {}}\n'):
            self.assertNotIn("Stop", json.loads(modify(self.scripts["work"], existing) or "{}").get("hooks", {}))

    def test_an_owner_stop_hook_is_kept_and_ours_is_found_by_command_equality_not_position(self):
        loose = {"hooks": [{"type": "command", "command": "echo agent-check stop"}]}  # mentions agent-check but is not our command
        loose_ss = {"matcher": "startup", "hooks": [{"type": "command", "command": "python3 $HOME/.local/share/agent-harness/hooks/caller_limits.py --check-record"}]}
        out = json.loads(modify(self.scripts["personal"], json.dumps({"hooks": {"Stop": [loose], "SessionStart": [loose_ss]}})))
        self.assertEqual(out["hooks"]["Stop"], [loose, STOP_GROUP])
        self.assertEqual(out["hooks"]["SessionStart"], [loose_ss, REMIND_GROUP])
        again = modify(self.scripts["personal"], json.dumps(out))
        self.assertEqual(json.loads(again)["hooks"]["Stop"], [loose, STOP_GROUP])  # present: not added twice
        self.assertEqual(json.loads(again)["hooks"]["SessionStart"], [loose_ss, REMIND_GROUP])

    def test_the_stop_command_passes_exit_2_through_and_lets_everything_else_go(self):
        # The command Codex runs, with a stand-in agent-check: exit 2 keeps Codex going (its refusal on stderr), anything else lets the turn end.
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".local/bin").mkdir(parents=True)
            stub = Path(home) / ".local/bin/agent-check"
            run = lambda: subprocess.run(["sh", "-c", STOP_COMMAND], input='{"last_assistant_message":"x"}', capture_output=True, text=True,
                                         env=dict(os.environ, HOME=home), timeout=30)
            self.assertEqual(run().returncode, 0)  # not installed: nothing happens
            for code, want in ((0, 0), (1, 0), (2, 2), (127, 0)):
                stub.write_text("#!/bin/sh\ncat >/dev/null\necho refusal >&2\nexit %d\n" % code)
                stub.chmod(0o755)
                r = run()
                self.assertEqual(r.returncode, want, "agent-check exit %d" % code)
                self.assertEqual("refusal" in r.stderr, True)

    def test_a_loose_mention_of_the_script_is_not_ours(self):
        sneaky = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo agent-harness/hooks/refuse_pattern_kill.py", "statusMessage":
                                                "mentions refuse_pattern_kill.py"}]}
        for profile, script in self.scripts.items():
            with self.subTest(profile=profile):
                out = json.loads(modify(script, json.dumps({"hooks": {"PreToolUse": [sneaky]}})))
                self.assertEqual(out["hooks"]["PreToolUse"], [sneaky, OURS] + adapter_pre(profile))
                self.assertEqual(out["hooks"].get("Stop", []), stop_groups(profile))

    def test_not_json_or_not_an_object_or_no_jq_leaves_the_file_as_it_is(self):
        no_jq = dict(os.environ, PATH="/usr/bin:/bin")  # no jq on this PATH when jq lives elsewhere; checked below
        for profile, script in self.scripts.items():
            for bad in ("// comment\n{}", "[1, 2]", '"text"', "{ not json"):
                with self.subTest(profile=profile, bad=bad):
                    r = run_script(script, bad)
                    self.assertEqual((r.returncode, r.stdout), (0, bad))
                    self.assertIn("WARN", r.stderr)
        if not shutil.which("jq", path=no_jq["PATH"]):
            r = run_script(self.scripts["personal"], '{"a": 1}', env=no_jq)
            self.assertEqual((r.returncode, r.stdout), (0, '{"a": 1}'))
            self.assertIn("jq not found", r.stderr)


@unittest.skipUnless(shutil.which("chezmoi") and tomllib, "chezmoi and Python 3.11+ needed")
class StateAnchor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = render(CONFIG_TMPL, PERSONAL_HUB)
        cls.work = render(CONFIG_TMPL, WORK)

    def test_an_empty_state_header_is_added_above_the_first_table_or_managed_block_and_nothing_else(self):
        base = 'model = "x"\n\n# BEGIN CHEZMOI AGENT HARNESS MCP\n[mcp_servers.a]\nurl = "x"\n# END CHEZMOI AGENT HARNESS MCP\n\n[projects."/p"]\ntrust_level = "trusted"\n'
        for name, script in (("hub", self.hub), ("work", self.work)):
            with self.subTest(profile=name):
                out = modify(script, base)
                self.assertEqual(out.count("[hooks.state]"), 1)
                self.assertLess(out.index('model = "x"'), out.index("[hooks.state]"))
                self.assertLess(out.index("[hooks.state]"), out.index("# BEGIN CHEZMOI AGENT HARNESS MCP"))
                self.assertIn(base.split("\n\n", 1)[1], out)  # every other byte of the owner's file is still there
                self.assertEqual(modify(script, out), out)
                self.assertEqual(tomllib.loads(out)["hooks"], {"state": {}})

    def test_a_file_that_already_has_state_tables_is_left_exactly_as_it_is(self):
        text = 'model = "x"\n\n[projects."/p"]\nk = 1\n\n[hooks.state."/x/hooks.json:pre_tool_use:0:0"]\ntrusted_hash = "sha256:abc"\n'
        self.assertEqual(modify(self.work, text), text)  # byte for byte where nothing else is managed
        out = modify(self.hub, text)  # the hub profile adds its own provider block and key, and no second state header
        self.assertEqual(out.count("[hooks.state"), 1)
        self.assertIn('[projects."/p"]\nk = 1\n\n[hooks.state."/x/hooks.json:pre_tool_use:0:0"]\ntrusted_hash = "sha256:abc"\n', out)

    def test_trust_that_sat_inside_the_hub_block_moves_out_of_it_and_is_the_anchor(self):
        # A [hooks.state] table Codex wrote inside the hub block is moved to just after the block and counts as the anchor: no second header.
        inside = 'model = "x"\n\n# chezmoi:cliproxy-hub:begin\n[model_providers.cliproxy]\nname = "stale"\n[hooks.state]\n# chezmoi:cliproxy-hub:end\n'
        # The hub block is only written back on macOS (the template is "n/a" elsewhere, e.g. the Linux CI runner), but it is lifted everywhere.
        for name, script in (("hub", self.hub), ("work", self.work)):
            with self.subTest(profile=name):
                out = modify(script, inside)
                self.assertEqual(out.count("[hooks.state]"), 1)
                self.assertNotIn("stale", out)
                if "# chezmoi:cliproxy-hub:begin" in out:
                    self.assertLess(out.index("# chezmoi:cliproxy-hub:end"), out.index("[hooks.state]"))
                self.assertEqual(modify(script, out), out)


@unittest.skipUnless(CODEX and shutil.which("chezmoi") and shutil.which("jq") and tomllib, "needs a codex binary, chezmoi, jq and Python 3.11+")
class Trust(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hooks_script = render(HOOKS_TMPL, PERSONAL_HUB)
        cls.config_script = render(CONFIG_TMPL, PERSONAL_HUB)

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.env = dict(os.environ, CODEX_HOME=str(self.home), CODEX_BIN=CODEX)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def install(self, config='model = "x"\n', hooks=""):
        (self.home / "config.toml").write_text(modify(self.config_script, config))
        (self.home / "hooks.json").write_text(modify(self.hooks_script, hooks))

    def apply_again(self):
        """What the next full chezmoi apply does to the two files (the trust step is run separately)."""
        (self.home / "config.toml").write_text(modify(self.config_script, (self.home / "config.toml").read_text()))
        (self.home / "hooks.json").write_text(modify(self.hooks_script, (self.home / "hooks.json").read_text()))

    def trust(self, *args, command=COMMAND):
        return subprocess.run([sys.executable, str(TRUST), "--command", command, *args], capture_output=True, text=True, env=self.env, timeout=120)

    def test_untrusted_then_trusted_then_still_trusted_after_every_next_apply(self):
        self.install()
        self.assertEqual(self.trust("--check").returncode, 1)  # untrusted
        r = self.trust()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 trusted now", r.stdout)
        self.assertEqual(self.trust("--check").returncode, 0)
        before = (self.home / "config.toml").read_text()
        r = self.trust()
        self.assertIn("0 trusted now, 1 already were", r.stdout)  # nothing written when already trusted
        self.assertEqual((self.home / "config.toml").read_text(), before)
        for _ in range(2):
            self.apply_again()
            checked = self.trust("--check")
            self.assertEqual(checked.returncode, 0, checked.stdout)
            self.assertIn("hooks.json:pre_tool_use:0:0 trusted", checked.stdout)

    def test_the_entry_with_the_new_limit_must_be_trusted_again_and_the_trust_step_does_it(self):
        """The upgrade on a real machine: Codex trusted our entry with the old limit. The changed entry is untrusted until the trust step of the same apply runs."""
        old = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": COMMAND, "timeout": 20}]}
        (self.home / "config.toml").write_text(modify(self.config_script, 'model = "x"\n'))
        (self.home / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [old]}}))
        self.assertEqual(self.trust().returncode, 0)
        self.assertEqual(self.trust("--check").returncode, 0)
        self.apply_again()
        self.assertEqual(json.loads((self.home / "hooks.json").read_text())["hooks"]["PreToolUse"][0], OURS)
        changed = self.trust("--check")
        self.assertEqual(changed.returncode, 1, changed.stdout)
        granted = self.trust()
        self.assertEqual(granted.returncode, 0, granted.stdout + granted.stderr)
        self.assertIn("1 trusted now", granted.stdout)
        self.assertEqual(self.trust("--check").returncode, 0)

    def trust_stop(self, *args):
        shutil.copy(TRUST, self.home / "codex_trust_hooks.py")  # deployed side by side, as in ~/.local/user_scripts
        shutil.copy(TRUST_STOP, self.home / "codex_trust_stop_hook.py")
        return subprocess.run([sys.executable, str(self.home / "codex_trust_stop_hook.py"), "--command", STOP_COMMAND, *args], capture_output=True, text=True,
                              env=self.env, timeout=120)

    def test_real_codex_lists_and_trusts_the_stop_hook_alongside_the_guard_and_keeps_both_trusted_across_applies(self):
        self.install()
        before = self.trust_stop("--check")
        self.assertEqual(before.returncode, 1, before.stdout)
        self.assertEqual(self.trust().returncode, 0)  # the guard's own script, unchanged, trusts only the guard
        self.assertEqual(self.trust_stop("--check").returncode, 1)  # the Stop hook is still untrusted
        r = self.trust_stop()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 trusted now", r.stdout)
        self.assertIn("0 trusted now, 1 already were", self.trust_stop().stdout)  # nothing written when already trusted
        for _ in range(2):
            self.apply_again()
            checked = self.trust_stop("--check")
            self.assertEqual(checked.returncode, 0, checked.stdout)
            self.assertIn("hooks.json:stop:0:0 trusted", checked.stdout)
            self.assertEqual(self.trust("--check").returncode, 0)
        self.assertEqual(len(tomllib.loads((self.home / "config.toml").read_text())["hooks"]["state"]), 2)

    def test_the_shared_trust_script_knows_nothing_of_agent_check_so_the_work_profile_gets_it_unchanged(self):
        text = TRUST.read_text()
        for word in ("agent-check", "agent_check", "stop-command", "STOP"):
            self.assertNotIn(word, text)

    def test_a_missing_stop_hook_is_a_loud_failure_for_the_stop_script_only(self):
        (self.home / "config.toml").write_text(modify(self.config_script, 'model = "x"\n'))
        (self.home / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [OURS]}}))  # a hooks.json with the guard but no Stop group
        r = self.trust_stop()
        self.assertEqual(r.returncode, 1)
        self.assertIn("no agent-check Stop hook", r.stdout)
        self.assertEqual(self.trust().returncode, 0)  # the guard is trusted all the same

    def test_the_hub_block_last_in_config_toml_does_not_take_the_trust_with_it(self):
        # The comparer's finding: Codex wrote the trust tables before the file's last comment, inside the hub block, and the next apply
        # stripped that block. The [hooks.state] anchor above the first table keeps the trust outside every block we strip.
        self.install()
        self.assertEqual(self.trust().returncode, 0)
        text = (self.home / "config.toml").read_text()
        self.assertEqual(text.count("hooks.state."), 1)
        self.assertLess(text.index("hooks.state."), text.index("# chezmoi:cliproxy-hub:begin"))
        self.apply_again()
        self.assertEqual(self.trust("--check").returncode, 0)

    def test_the_owners_own_hooks_and_tables_survive_and_only_ours_is_trusted(self):
        many = ('model = "x"\n\n# BEGIN CHEZMOI AGENT HARNESS MCP\n[mcp_servers.a]\nurl = "x"\n[mcp_servers.node_repl]\ncommand = "n"\n'
                '# END CHEZMOI AGENT HARNESS MCP\n\n[desktop]\nk = 1\n\n[projects."/x"]\ntrust_level = "trusted"\n\n'
                '[[hooks.PreToolUse]]\nmatcher = "^Bash$"\n\n[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "echo mine-in-config"\n')
        self.install(many, json.dumps({"hooks": {"PreToolUse": [OWNER_GROUP]}}))
        self.assertEqual(self.trust().returncode, 0)
        before = tomllib.loads((self.home / "config.toml").read_text())
        self.assertEqual(len(before["hooks"]["state"]), 1)  # the owner's two hooks stay untrusted: we never trust them
        self.apply_again()
        after = tomllib.loads((self.home / "config.toml").read_text())
        for table in ("mcp_servers", "desktop", "projects"):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(after["hooks"]["state"], before["hooks"]["state"])
        self.assertEqual(self.trust("--check").returncode, 0)
        groups = json.loads((self.home / "hooks.json").read_text())["hooks"]["PreToolUse"]
        self.assertEqual(groups, [OWNER_GROUP, OURS, GATE_GROUP, T3_TEXT_GROUP])

    def test_a_hooks_json_without_our_hook_is_a_loud_failure_not_a_silent_one(self):
        (self.home / "config.toml").write_text(modify(self.config_script, 'model = "x"\n'))
        (self.home / "hooks.json").write_text("// a comment makes this invalid JSON\n{}")
        r = self.trust()
        self.assertEqual(r.returncode, 1)
        self.assertIn("WARN", r.stdout)
        self.assertIn("no guard hook", r.stdout)

    def test_a_missing_codex_binary_is_a_python_failure_that_the_wrapper_reports(self):
        # HOME is this test's own, so no T3-bundled codex is found and the fallback has nothing to try.
        env = dict(self.env, CODEX_BIN="/nonexistent/codex", HOME=str(self.home), PATH="/usr/bin:/bin")
        r = subprocess.run([sys.executable, str(TRUST), "--command", COMMAND], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1)  # the wrapper turns this into a failing script with an ERROR line (see Wrapper)
        self.assertIn("WARN", r.stdout)
        self.assertIn("no codex binary answered", r.stdout)


class CodexFallback(unittest.TestCase):
    """The default `codex` on PATH can be present but unable to start (the npm install whose native binary is gone). The helper then tries
    $CODEX_BIN, and then T3's bundled Codex, and fails only when none of them answers. Fake codex binaries; no model is called."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.bin = self.home / "bin"  # the only PATH entry: a `codex` here is the "default" one
        self.bin.mkdir()
        self.env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "CODEX_HOME": str(self.home / "codex-home"),
                    "GUARD_COMMAND": COMMAND}

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def fake(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        path.chmod(0o755)
        return path

    def broken(self, path):
        return self.fake(path, "#!/bin/sh\nexit 3\n")  # starts and exits at once: app-server never answers

    def working(self, path):
        return self.fake(path, FAKE_TRUSTED)  # answers initialize and hooks/list, with our hook already trusted

    def run_trust(self, env_extra=None):
        env = dict(self.env, **(env_extra or {}))
        return subprocess.run([sys.executable, str(TRUST), "--command", COMMAND, "--check"], capture_output=True, text=True, env=env, timeout=120)

    def t3(self, version):
        return self.home / ".t3/tools/codex" / version / "bin/codex"

    def test_the_default_codex_that_will_not_start_falls_back_to_t3_bundled_codex(self):
        self.broken(self.bin / "codex")
        self.working(self.t3("0.166.0"))
        r = self.run_trust()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("%s did not start" % (self.bin / "codex"), r.stdout)  # the skipped candidate is named
        self.assertIn("k trusted", r.stdout)  # the fake app-server's hook, listed as trusted
        self.assertIn(str(self.t3("0.166.0")), r.stdout)  # the one that answered is named

    def test_the_newest_t3_bundled_codex_is_tried_first(self):
        self.broken(self.bin / "codex")
        self.working(self.t3("0.156.1"))
        self.working(self.t3("0.166.0"))
        r = self.run_trust()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(str(self.t3("0.166.0")), r.stdout)
        self.assertNotIn(str(self.t3("0.156.1")), r.stdout)

    def test_codex_bin_when_set_is_used_before_t3_even_with_a_broken_default(self):  # CODEX_BIN is first in the order, then PATH, then T3
        self.broken(self.bin / "codex")
        self.working(self.home / "custom" / "codex")
        self.working(self.t3("0.166.0"))
        r = self.run_trust({"CODEX_BIN": str(self.home / "custom" / "codex")})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(str(self.home / "custom" / "codex"), r.stdout)
        self.assertNotIn(str(self.t3("0.166.0")), r.stdout)

    def test_when_no_candidate_answers_it_fails_and_names_each_one(self):
        self.broken(self.bin / "codex")
        self.broken(self.t3("0.166.0"))
        r = self.run_trust()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("WARN: no codex binary answered", r.stdout)
        self.assertIn(str(self.bin / "codex"), r.stdout)
        self.assertIn(str(self.t3("0.166.0")), r.stdout)


WRAPPER_TMPL = ROOT / "run_after_90_codex_hook_trust.sh.tmpl"
FAKE_TRUSTED = '''#!%s
import json, os, sys
# A fake `codex app-server`: answers initialize and hooks/list, with our guard hook already trusted.
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "hooks/list":
        hook = {"command": os.environ["GUARD_COMMAND"], "eventName": "preToolUse", "sourcePath": "/x/hooks.json", "key": "k",
                "currentHash": "h", "trustStatus": "trusted"}
        stop = dict(hook, command=os.environ.get("STOP_COMMAND", ""), eventName="stop", key="k2")
        gate = dict(hook, command=os.environ.get("GATE_COMMAND", ""), key="k3")
        t3_text = dict(gate, command=os.environ.get("T3_TEXT_COMMAND", ""), key="k4")
        remind = dict(hook, command=os.environ.get("REMIND_COMMAND", ""), eventName="sessionStart", key="k5")
        pace = dict(hook, command=os.environ.get("PACE_COMMAND", ""), eventName="userPromptSubmit", key="k6")
        result = {"data": [{"hooks": [hook, stop, gate, t3_text, remind, pace]}]}
    else:
        result = {}
    print(json.dumps({"id": msg["id"], "result": result}), flush=True)
''' % sys.executable


class Wrapper(unittest.TestCase):
    """run_after_90_codex_hook_trust.sh.tmpl, rendered by chezmoi and run as chezmoi runs it: its exit code is what decides whether later scripts run."""

    @classmethod
    def setUpClass(cls):
        cls.script = render(WRAPPER_TMPL, PERSONAL_HUB)

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        (self.home / ".local/user_scripts").mkdir(parents=True)
        shutil.copy(TRUST, self.home / ".local/user_scripts/codex_trust_hooks.py")
        shutil.copy(TRUST_STOP, self.home / ".local/user_scripts/codex_trust_stop_hook.py")
        self.wrapper = self.home / "wrapper.sh"
        self.wrapper.write_text(self.script)
        self.fake = self.home / "fake-codex"
        self.env = dict(os.environ, HOME=str(self.home), GUARD_COMMAND=COMMAND, STOP_COMMAND=STOP_COMMAND, GATE_COMMAND=GATE_COMMAND, T3_TEXT_COMMAND=T3_TEXT_COMMAND, REMIND_COMMAND=REMIND_COMMAND, PACE_COMMAND=PACE_COMMAND)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def run_wrapper(self, codex_body=None, codex_bin=None):
        if codex_body is not None:
            self.fake.write_text(codex_body)
            self.fake.chmod(0o755)
        env = dict(self.env, CODEX_BIN=codex_bin or str(self.fake))
        return subprocess.run(["sh", str(self.wrapper)], capture_output=True, text=True, env=env, timeout=120)

    def test_when_codex_app_server_will_not_start_the_wrapper_exits_1_with_an_error_naming_the_next_step(self):
        r = self.run_wrapper("#!/bin/sh\nexit 3\n")  # exits at once: app-server never answers
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ERROR: the Codex guard hook is not confirmed trusted", r.stdout)
        self.assertIn("codex app-server did not answer, make it start", r.stdout)  # the next step is named
        self.assertIn("then run dotfiles-update again", r.stdout)  # a step that needs no quoting, so pasting it works
        self.assertNotIn("$", r.stdout.split("ERROR", 1)[1])  # no shell variable left unexpanded in the printed step

    def test_a_missing_codex_binary_fails_the_wrapper_with_the_same_error(self):
        r = self.run_wrapper(codex_bin="/nonexistent/codex")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ERROR", r.stdout)

    def test_when_the_hook_is_trusted_the_wrapper_exits_0_with_no_error(self):
        r = self.run_wrapper(FAKE_TRUSTED)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("ERROR", r.stdout)
        self.assertIn("Codex guard hook trusted", r.stdout)
        self.assertIn("Codex agent-check Stop hook trusted", r.stdout)  # personal: all are confirmed
        self.assertIn("Codex T3 text gate hook trusted", r.stdout)
        self.assertIn("Codex role reminder hook trusted", r.stdout)

    def test_the_work_wrapper_has_no_stop_hook_step_at_all(self):
        work = render(WRAPPER_TMPL, WORK)
        self.assertNotIn("agent-check", work)
        self.assertNotIn("stop_hook", work)
        self.assertIn("codex_trust_stop_hook.py", self.script)

    def test_a_missing_stop_hook_fails_the_wrapper_loudly_but_the_guard_is_still_confirmed_first(self):
        r = self.run_wrapper(FAKE_TRUSTED.replace('[hook, stop, gate, t3_text, remind, pace]', '[hook, gate, t3_text, remind, pace]'))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Codex guard hook trusted", r.stdout)  # the guard step ran and passed before the Stop step failed
        self.assertIn("no agent-check Stop hook", r.stdout)
        self.assertIn("ERROR: the Codex agent-check Stop hook is not confirmed trusted", r.stdout)
        self.assertNotIn("ERROR: the Codex guard hook", r.stdout)


class ScriptOrder(unittest.TestCase):
    """Real chezmoi, scratch source and HOME. Scripts run in numeric order, so the trust script is numbered 90, after 30, 65 and 75, and a
    failing trust script must not stop them."""

    def test_the_trust_script_is_numbered_last_and_a_failure_there_skips_nothing_before_it(self):
        self.assertTrue((ROOT / "run_after_90_codex_hook_trust.sh.tmpl").is_file())
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, home = tmp / "src", tmp / "home"
            src.mkdir()
            home.mkdir()
            cfg = tmp / "chezmoi.yaml"
            cfg.write_text("sourceDir: %s\n" % src)
            for name, marker in (("run_onchange_after_30_a.sh", "30"), ("run_onchange_after_65_b.sh", "65"), ("run_after_75_c.sh", "75")):
                (src / name).write_text('#!/bin/sh\necho %s >> "$HOME/order.log"\n' % marker)
            (src / "run_after_90_d.sh").write_text('#!/bin/sh\necho 90 >> "$HOME/order.log"\necho "ERROR: simulated codex failure" >&2\nexit 1\n')
            env = dict(os.environ, HOME=str(home))
            r = subprocess.run(["chezmoi", "--no-tty", "--config", str(cfg), "--config-format", "yaml", "--source", str(src), "--destination", str(home),
                                "--persistent-state", str(tmp / "state.boltdb"), "apply"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               env=env, timeout=120)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertEqual((home / "order.log").read_text().split(), ["30", "65", "75", "90"], r.stdout)


class NoCodex(unittest.TestCase):
    def test_no_binary_at_all_is_info_and_exit_0_unless_checking(self):
        env = dict(os.environ, PATH="/usr/bin:/bin", HOME=tempfile.mkdtemp())
        env.pop("CODEX_BIN", None)
        if shutil.which("codex", path=env["PATH"]):
            self.skipTest("a codex binary is on the minimal PATH")
        r = subprocess.run([sys.executable, str(TRUST), "--command", COMMAND], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((r.returncode, "INFO" in r.stdout), (0, True))
        r = subprocess.run([sys.executable, str(TRUST), "--command", COMMAND, "--check"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1)


class IgnoredOnWork(unittest.TestCase):
    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
    def test_the_stop_trust_script_is_ignored_on_work_and_kept_on_personal(self):
        ignore = ROOT / ".chezmoiignore"
        work = render(ignore, WORK)
        personal = render(ignore, PERSONAL_HUB)
        self.assertIn(".local/user_scripts/codex_trust_stop_hook.py", work.split())
        self.assertNotIn(".local/user_scripts/codex_trust_stop_hook.py", personal.split())


if __name__ == "__main__":
    unittest.main()
