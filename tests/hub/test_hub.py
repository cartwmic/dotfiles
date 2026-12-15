"""The CLIProxy hub as the default of Claude Code, Codex and the T3 `codex` instance, behind one switch (hub.enabled).

    dot_claude/modify_settings.json.tmpl         env.ANTHROPIC_BASE_URL + apiKeyHelper (and env.CLAUDE_CODE_EXPERIMENTAL_CODE_MODE on the work profile)
    dot_codex/modify_private_config.toml.tmpl    top-level model_provider = "cliproxy"
    dot_t3/private_userdata/modify_private_settings.json.tmpl   providerInstances.codex -> setupMode existing

The hub applies to the personal profile on any OS and is n/a on every other profile. Templates are rendered with the real chezmoi and the
real gate text; the pretend OS (darwin or linux) is `--override-data '{"chezmoi":{"os":...}}'`, which reaches `includeTemplate` too (the
t3_hub cases, which still read the OS, would fail if it did not). They are then run as modify scripts. The ApplyPathTest class runs a
real `chezmoi apply` into a throwaway HOME on the OS the test runs on (macOS or Linux). No real HOME, no 1Password, no network.

    python3 -m unittest discover -s tests/hub -v
"""
import json
import re
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)
FIXTURE = (Path(__file__).parent / "settings.live-shape.json").read_text()  # a copy of the real ~/.t3/userdata/settings.json
CLAUDE, CODEX, T3 = ("dot_claude/modify_settings.json.tmpl", "dot_codex/modify_private_config.toml.tmpl",
                     "dot_t3/private_userdata/modify_private_settings.json.tmpl")
HOME = "/Users/hubtest"


def hard_coded(path, pattern):
    """A value a template hard-codes (a real internal host, a 1Password reference), read from the template itself so this public test holds no copy of it."""
    return re.search(pattern, (ROOT / path).read_text()).group(1)


URL = hard_coded(CLAUDE, r"HUB_URL='(https://[^']+)'")
assert re.fullmatch(r"https://[a-z0-9.-]+", URL), "the template's hub URL changed shape"
CODE_MODE = "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"  # set to "1" on the work profile only (dot_claude/modify_settings.json.tmpl)
CLAUDE_REF = hard_coded(CLAUDE, r"op_read_cached\.sh '(op://[^'\"]+/laptop-claude-code)'")
assert re.fullmatch(r"op://[\w-]+/[\w-]+/laptop-claude-code", CLAUDE_REF), "the template's Claude key reference changed shape"
HELPER = HOME + "/.local/user_scripts/op_read_cached.sh '%s'" % CLAUDE_REF
CODEX_VERSION = "9.9.9"
BINARY = "%s/.t3/tools/codex/%s/bin/codex" % (HOME, CODEX_VERSION)
ORIGINAL_CODEX = {"driver": "codex", "enabled": True, "config": {"setupMode": "managed"}}
HUB_CODEX = {"driver": "codex", "enabled": True, "config": {"setupMode": "existing", "binaryPath": BINARY}}
NAMES = {"claudeAgent": "Claude", "coordinator": "Claude (coordinator)", "codex": "Codex"}
KEY_REF = hard_coded(T3, r"KEY_REF='(op://[^']+)'")
assert re.fullmatch(r"op://[\w-]+/[\w-]+/management", KEY_REF), "the template's management key reference changed shape"
CODEX_REF = hard_coded(CODEX, r'args = \["(op://[^"]+)"\]')
assert re.fullmatch(r"op://[\w-]+/[\w-]+/laptop-codex", CODEX_REF), "the template's Codex key reference changed shape"
assert len({r.rsplit("/", 1)[0] for r in (CLAUDE_REF, KEY_REF, CODEX_REF)}) == 1, "the Claude, Codex and management key references name one vault item"
CODEX_BASE = hard_coded(CODEX, r'base_url = "(https://[^"]+)"')
assert CODEX_BASE == URL + "/v1", "the Codex provider points at the same hub as Claude Code"
KEY = "cpa_fake-management-key"
USAGE = {"kind": "cliproxy", "label": "CLIProxy hub", "url": URL, "enabled": True, "managementKey": KEY}
LEGACY_ONEPASSWORD = {"kind": "one_password", "label": "1Password", "config": {"account": "my"}}  # what #158 wrote
LEGACY_USAGE = {**USAGE, "managementKey": {"provider": "onepassword", "reference": KEY_REF}}
CASES = {  # name: (extra chezmoi data, pretend OS, profile)
    "on": ({}, "darwin", "personal"),
    "off": ({"hub": {"enabled": False}}, "darwin", "personal"),
    "work": ({}, "darwin", "axon-work-computer"),
    "linux": ({}, "linux", "personal"),
    "off_linux": ({"hub": {"enabled": False}}, "linux", "personal"),
    "on_t3hub_off": ({"t3Hub": {"enabled": False}}, "darwin", "personal"),
    "off_t3hub_off": ({"hub": {"enabled": False}, "t3Hub": {"enabled": False}}, "darwin", "personal"),
    "on_t3hub_on": ({"t3Hub": {"enabled": True}}, "darwin", "personal"),
    "off_t3hub_on": ({"hub": {"enabled": False}, "t3Hub": {"enabled": True}}, "darwin", "personal"),
}
SCRATCH = Path(tempfile.mkdtemp())


def fake_home(name, body):
    """A HOME holding a fake op_read_cached.sh (None: no script). It logs its arguments to .calls."""
    home = SCRATCH / name
    (home / ".local/user_scripts").mkdir(parents=True)
    if body is not None:
        script = home / ".local/user_scripts/op_read_cached.sh"
        script.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$(dirname "$0")/.calls"\n' + body + '\n')
        script.chmod(0o755)
    return home


KEY_HOME = fake_home("key-home", "printf %s " + KEY)
FAIL_HOME = fake_home("fail-home", "echo 'op: boom' >&2; exit 1")
JUNK_HOME = fake_home("junk-home", "printf 'not-a-hub-key-SECRETJUNK'")
NO_SCRIPT_HOME = fake_home("no-script-home", None)
HOME_DIR = SCRATCH / "home"
(HOME_DIR / ".t3/tools/codex").mkdir(parents=True)
(HOME_DIR / ".t3/tools/codex/active.json").write_text(json.dumps({"version": CODEX_VERSION}))
EMPTY_HOME = SCRATCH / "home-without-active-json"
EMPTY_HOME.mkdir()


def source():
    """A copy of the data and templates (a small source tree: chezmoi reads only what the tests need). The gates are the real ones."""
    dest = SCRATCH / "src"
    if not dest.exists():
        shutil.copytree(ROOT / ".chezmoitemplates", dest / ".chezmoitemplates")
        shutil.copytree(ROOT / ".texts", dest / ".texts")
        shutil.copy(ROOT / ".chezmoidata.toml", dest / ".chezmoidata.toml")
    return dest


def chezmoi(src, data, *args, stdin=None, home=None, cwd=None):
    if args[0] == "execute-template" and stdin is not None and src in (ROOT, source()):
        src = source_slice.source_for(stdin)  # only the templates this text reaches
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": data}))
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml", *args],
                           input=stdin, capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=str(home or HOME)))
    assert r.returncode == 0, r.stderr
    return r.stdout


_RENDER_CACHE = {}


def render(path, case, home=None):
    if home is None:  # the T3 script reads active.json through the HOME the template sees
        home = HOME_DIR
    key = (path, case, str(home))
    if os.environ.get("CI_OLD_SUITE") != "1" and key in _RENDER_CACHE:
        return _RENDER_CACHE[key]
    extra, os_name, profile = CASES[case]
    # a missing coordinator repo keeps the T3 hook out of the Claude settings
    data = dict({"profile": profile, "instances": {"coordinator": {"repo": "/nonexistent/coordinator"}}}, **extra)
    # the pretend OS reaches the gates (hub, t3_hub) and the template's own .chezmoi.os (the T3 script's worktrees directory depends on it)
    text = chezmoi(source(), data, "execute-template", "--override-data", json.dumps({"chezmoi": {"os": os_name}}), stdin=(ROOT / path).read_text(), home=home)
    # These tests are about the hub and the names. The "Auto-compact after" values and the "Compact idle threads" mode the T3 script also sets
    # are tests/t3-hub's; blank them here (an empty value adds nothing) so the fixture comparisons stay about the hub.
    if path != T3:
        if os.environ.get("CI_OLD_SUITE") != "1":
            _RENDER_CACHE[key] = text
        return text
    # The four seat-* instances are tests/t3-hub's too: take them out of WANT and OWNED.
    def drop_seats(m):
        data = json.loads(m.group(2))
        data = {k: v for k, v in data.items() if not k.startswith("seat-")} if isinstance(data, dict) else [k for k in data if not k.startswith("seat-")]
        return "%s='%s'" % (m.group(1), json.dumps(data, separators=(",", ":")))
    text = re.sub(r"(?m)^(WANT|OWNED)='(.*)'$", drop_seats, text)
    text = re.sub(r"(?m)^AUTO_COMPACT_WINDOWS=.*$", "AUTO_COMPACT_WINDOWS='{}'", text)
    text = re.sub(r"(?m)^ENV_VARS=.*$", "ENV_VARS='{}'", text)  # the CLAUDE_CODE_FIZZY_GROVE environment entry is tests/t3-hub's too
    text = text.replace("\n  | .workflowsEnabled = true", "")  # the personal merge's workflows switch is tests/t3-hub's too
    out = re.sub(r"(?m)^IDLE_COMPACTION=.*$", "IDLE_COMPACTION=''", text)
    if os.environ.get("CI_OLD_SUITE") != "1":
        _RENDER_CACHE[key] = out
    return out


def run(script, stdin, home=None, full=False):
    r = subprocess.run(["sh", "-c", script], input=stdin, capture_output=True, text=True, timeout=30, env=dict(os.environ, HOME=str(home or KEY_HOME)))
    assert r.returncode == 0, r.stderr
    return r if full else r.stdout


def tearDownModule():
    shutil.rmtree(SCRATCH, ignore_errors=True)


needs = unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq") and shutil.which("python3"), "chezmoi and jq needed")


def without_codex_guard(text):
    """The Codex config without the empty [hooks.state] anchor header that every render adds for the guard hook's trust."""
    text, dropped = re.subn(r"(?m)^\[hooks\.state\]\n\n?", "", text, count=1)
    return text.rstrip("\n") + "\n" if dropped and text.strip() else text


def without_lead_stop(settings):
    """The settings without the lead turn-end Stop group, which every render adds (tests/lead-turn-end covers it). Other Stop groups stay."""
    hooks = settings.get("hooks", {})
    stop = [g for g in hooks.get("Stop", []) if not any("lead_turn_end.py" in h.get("command", "") or "bin/agent-check" in h.get("command", "") for h in g.get("hooks", []))]
    if "Stop" in hooks:
        if stop:
            hooks["Stop"] = stop
        else:
            del hooks["Stop"]
        if not hooks:
            del settings["hooks"]
    return settings


def without_guard(settings):
    """The settings without the pattern-kill guard hook, which every render adds (tests/agent-kill-guard covers it), and without the lead Stop group."""
    settings = without_lead_stop(settings)
    pre = [g for g in settings.get("hooks", {}).get("PreToolUse", [])
           if not any("refuse_pattern_kill.py" in h.get("command", "") or "comment_sync_gate.py" in h.get("command", "") or "shartifact_vouch_gate.py" in h.get("command", "") or "browse_only_hook.py" in h.get("command", "") for h in g.get("hooks", []))]
    prompt = [g for g in settings.get("hooks", {}).get("UserPromptSubmit", [])  # the comment-sync injector, which every personal render adds (tests/comment-sync covers it)
              if not any("comment_sync_inject.py" in h.get("command", "") for h in g.get("hooks", []))]
    if "hooks" in settings:
        if prompt:
            settings["hooks"]["UserPromptSubmit"] = prompt
        else:
            settings["hooks"].pop("UserPromptSubmit", None)
        if pre:
            settings["hooks"]["PreToolUse"] = pre
        else:
            settings["hooks"].pop("PreToolUse", None)
        if not settings["hooks"]:
            del settings["hooks"]
    return settings


@needs
class ClaudeTest(unittest.TestCase):
    USER = {"theme": "dark", "env": {"FOO": "bar"}, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]}}

    @classmethod
    def setUpClass(cls):
        cls.scripts = {c: render(CLAUDE, c) for c in ("on", "off", "work", "linux", "off_linux")}
        # the helper path is built from the HOME chezmoi sees, which render() sets to a scratch dir; compare against that
        cls.helper = "%s/.local/user_scripts/op_read_cached.sh '%s'" % (HOME_DIR, CLAUDE_REF)

    def modify(self, case, settings):
        text = settings if isinstance(settings, str) else json.dumps(settings)
        return without_guard(json.loads(run(self.scripts[case], text)))

    def test_on_sets_both_keys_and_keeps_everything_else(self):
        s = self.modify("on", self.USER)
        self.assertEqual(s["env"], {"FOO": "bar", "ANTHROPIC_BASE_URL": URL})
        self.assertEqual(s["apiKeyHelper"], self.helper)
        self.assertEqual((s["theme"], s["hooks"]), ("dark", self.USER["hooks"]))
        for k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
            self.assertNotIn(k, s["env"])

    def test_personal_linux_is_on_and_the_switch_turns_it_off(self):
        on = self.modify("on", self.USER)
        self.assertEqual(self.modify("linux", self.USER), on)  # the same keys on macOS and Linux
        off = self.modify("off_linux", on)
        self.assertEqual(off["env"], {"FOO": "bar"})
        self.assertNotIn("apiKeyHelper", off)

    def test_on_is_idempotent_and_works_from_empty(self):
        once = self.modify("on", self.USER)
        self.assertEqual(self.modify("on", once), once)
        for text in ("", "{}"):
            s = self.modify("on", text)
            self.assertEqual((s["env"], s["apiKeyHelper"]), ({"ANTHROPIC_BASE_URL": URL}, self.helper))

    def expected_env(self, case, env):
        """The env a case leaves after the hub is off: the work profile also carries the Code Mode key (test_work_sets_code_mode...)."""
        return {**env, CODE_MODE: "1"} if case == "work" else env

    def test_off_removes_ours_and_keeps_a_users_env_keys(self):
        for case in ("off", "work", "off_linux"):
            s = self.modify(case, self.modify("on", self.USER))
            self.assertEqual(s["env"], self.expected_env(case, {"FOO": "bar"}), case)
            self.assertNotIn("apiKeyHelper", s, case)
            self.assertEqual(s["hooks"]["Stop"], self.USER["hooks"]["Stop"], case)  # work adds its own SessionStart hook
            self.assertEqual(self.modify(case, s), s, case)

    def test_off_prunes_env_when_we_emptied_it_and_never_adds_it(self):
        for case in ("off", "off_linux"):  # work keeps an env again for its Code Mode key: test_work_sets_code_mode...
            s = self.modify(case, self.modify("on", "{}"))
            self.assertNotIn("env", s, case)
            self.assertNotIn("apiKeyHelper", s, case)
            self.assertNotIn("env", self.modify(case, "{}"), case)
        self.assertEqual(self.modify("work", self.modify("on", "{}"))["env"], {CODE_MODE: "1"})

    def test_off_keeps_a_different_url_a_different_helper_and_an_env_the_user_left_empty(self):
        mine = {"env": {"ANTHROPIC_BASE_URL": "https://proxy.example/v1"}, "apiKeyHelper": "/bin/my-helper"}
        for case in ("off", "work", "off_linux"):
            self.assertEqual(self.modify(case, mine)["env"], self.expected_env(case, mine["env"]), case)
            self.assertEqual(self.modify(case, mine)["apiKeyHelper"], "/bin/my-helper", case)
            self.assertEqual(self.modify(case, {"env": {}})["env"], self.expected_env(case, {}), case)

    def test_work_sets_code_mode_to_one_and_keeps_every_other_key(self):
        self.assertEqual(self.modify("work", "{}")["env"], {CODE_MODE: "1"})
        s = self.modify("work", {"theme": "dark", "env": {"FOO": "bar", CODE_MODE: "0"}})
        self.assertEqual((s["env"], s["theme"]), ({"FOO": "bar", CODE_MODE: "1"}, "dark"))
        self.assertEqual(self.modify("work", s), s)  # idempotent

    def test_personal_never_has_code_mode_and_drops_one_left_in_env(self):
        for case in ("on", "linux", "off", "off_linux"):
            s = self.modify(case, {"env": {CODE_MODE: "1", "FOO": "bar"}})
            self.assertNotIn(CODE_MODE, s["env"], case)
            self.assertEqual(s["env"]["FOO"], "bar", case)
            self.assertNotIn(CODE_MODE, self.modify(case, "{}").get("env", {}), case)
        for case in ("off", "off_linux"):  # with the hub off, the key was the only thing in env: env goes too
            self.assertNotIn("env", self.modify(case, {"env": {CODE_MODE: "1"}}), case)

    def test_the_helper_prints_only_the_key(self):
        # op_read_cached.sh must write nothing but the value to stdout (messages go to stderr): fake op, then read twice (miss, hit).
        bindir = SCRATCH / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "op").write_text("#!/bin/sh\nprintf 'sk-test-key'\n")
        (bindir / "op").chmod(0o755)
        env = dict(os.environ, PATH=str(bindir) + ":" + os.environ["PATH"], HOME=str(SCRATCH),
                   OP_READ_CACHE_DIR=str(SCRATCH / "cache"), OP_SERVICE_ACCOUNT_TOKEN="ops_fake-token-for-tests-only")
        for _ in range(2):
            r = subprocess.run(["sh", str(ROOT / "dot_local/user_scripts/executable_op_read_cached.sh"), "op://vault/x/y"],
                               capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual((r.returncode, r.stdout), (0, "sk-test-key"))


@needs
class CodexTest(unittest.TestCase):
    BASE = 'model = "gpt-6"\n\n# BEGIN CHEZMOI AGENT HARNESS MCP\n[mcp_servers.a]\nurl = "x"\n# END CHEZMOI AGENT HARNESS MCP\n\n[projects."/x"]\ntrust_level = "trusted"\n'
    LINE = 'model_provider = "cliproxy"\n'

    @classmethod
    def setUpClass(cls):
        cls.scripts = {c: render(CODEX, c) for c in CASES}

    def modify(self, case, text):
        return without_codex_guard(run(self.scripts[case], text))

    def test_on_adds_the_top_level_key_the_block_and_keeps_the_rest(self):
        out = self.modify("on", self.BASE)
        toml = tomllib.loads(out)
        self.assertEqual((toml["model"], toml["model_provider"]), ("gpt-6", "cliproxy"))
        self.assertIn("cliproxy", toml["model_providers"])
        self.assertEqual(toml["projects"]["/x"], {"trust_level": "trusted"})
        self.assertEqual(out.count("model_provider ="), 1)
        self.assertTrue(out.startswith(self.LINE + 'model = "gpt-6"'))

    def test_on_is_idempotent_and_works_from_empty_and_a_table_first_file(self):
        once = self.modify("on", self.BASE)
        self.assertEqual(self.modify("on", once), once)
        for text in ("", "[projects.x]\na = 1\n"):
            out = self.modify("on", text)
            self.assertEqual(tomllib.loads(out)["model_provider"], "cliproxy")
            self.assertEqual(self.modify("on", out), out)

    def test_on_replaces_another_top_level_value_and_ignores_the_same_key_in_a_table(self):
        out = self.modify("on", 'model_provider = "openai"\n\n[profiles.x]\nmodel_provider = "keep"\n')
        toml = tomllib.loads(out)
        self.assertEqual((toml["model_provider"], toml["profiles"]["x"]["model_provider"]), ("cliproxy", "keep"))

    def test_off_removes_the_key_only_when_it_is_ours_and_restores_the_file(self):
        for case in ("off_t3hub_off", "work", "off_linux"):
            self.assertEqual(self.modify(case, self.modify("on", self.BASE)).replace(self.LINE, ""), self.modify(case, self.BASE), case)
            self.assertNotIn("model_provider =", self.modify(case, self.modify("on", self.BASE)).split("[", 1)[0], case)
            self.assertEqual(self.modify(case, 'model_provider = "openai"\n' + self.BASE), 'model_provider = "openai"\n' + self.BASE, case)
            self.assertEqual(self.modify(case, "model_provider = 'cliproxy'\na = 1\n"), "a = 1\n", case)
            nested = '[profiles.x]\nmodel_provider = "cliproxy"\n'
            self.assertEqual(self.modify(case, nested), nested, case)  # only the top-level key is ours

    def test_personal_linux_gets_the_default_and_the_block(self):
        toml = tomllib.loads(self.modify("linux", self.BASE))
        self.assertEqual((toml["model"], toml["model_provider"]), ("gpt-6", "cliproxy"))
        self.assertIn("cliproxy", toml["model_providers"])
        self.assertEqual(self.modify("linux", self.BASE), self.modify("on", self.BASE))

    def test_on_back_to_off_is_byte_for_byte(self):
        self.assertEqual(self.modify("off_t3hub_off", self.modify("on", self.BASE)), self.BASE)

    def test_the_provider_block_stays_while_either_switch_is_on(self):
        has = lambda case: "[model_providers.cliproxy]" in self.modify(case, self.BASE)
        self.assertEqual({c: has(c) for c in ("on", "off", "on_t3hub_off", "off_t3hub_off", "on_t3hub_on", "off_t3hub_on", "work", "linux", "off_linux")},
                         {"on": True, "off": False, "on_t3hub_off": True, "off_t3hub_off": False, "on_t3hub_on": True,
                          "off_t3hub_on": True, "work": False, "linux": True, "off_linux": False})
        # hub on and t3Hub off: the default needs the block, so the file stays valid for Codex
        toml = tomllib.loads(self.modify("on_t3hub_off", self.BASE))
        self.assertIn(toml["model_provider"], toml["model_providers"])


@needs
class T3Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scripts = {c: render(T3, c) for c in CASES}
        cls.scripts["on_no_binary"] = render(T3, "on_t3hub_off", home=EMPTY_HOME)

    def modify(self, case, text, home=None):
        return run(self.scripts[case], text, home)

    def instances(self, text):
        return json.loads(text)["providerInstances"]

    def test_on_changes_only_the_codex_instance(self):
        out = self.modify("on_t3hub_off", FIXTURE)
        before, after = self.instances(FIXTURE), self.instances(out)
        self.assertEqual(after["codex"], {"driver": "codex", "enabled": True, "displayName": "Codex",
                                          "config": {"setupMode": "existing", "binaryPath": "%s/.t3/tools/codex/%s/bin/codex" % (HOME_DIR, CODEX_VERSION)}})
        self.assertEqual(list(after), list(before))  # same ids in the same order
        for untouched in ("claudeAgent", "coordinator"):  # only the name changes
            self.assertEqual({k: v for k, v in after[untouched].items() if k != "displayName"}, before[untouched])
        self.assertEqual({k: v for k, v in json.loads(out).items() if k not in ("providerInstances", "secretProviders", "usageLimitSources")},
                         {k: v for k, v in json.loads(FIXTURE).items() if k != "providerInstances"})
        self.assertEqual(self.modify("on_t3hub_off", out), out)  # idempotent

    def test_off_restores_the_original_byte_for_byte(self):
        on = self.modify("on_t3hub_off", FIXTURE)
        self.assertNotEqual(on, FIXTURE)
        self.assertEqual(self.modify("off_t3hub_off", on), FIXTURE)
        self.assertEqual(self.modify("off_t3hub_off", FIXTURE), FIXTURE)  # nothing to restore
        self.assertEqual(self.instances(FIXTURE)["codex"], ORIGINAL_CODEX)

    def test_the_work_profile_leaves_hub_leftovers_alone_and_hub_off_linux_restores(self):
        # The work mode runs no restore: .t3 was never managed on that profile before, so the hub-on codex instance (and every
        # other leftover) passes through exactly as the input had it, and no "existing" is added over a file that lacked it.
        on = self.modify("on_t3hub_off", FIXTURE)
        self.assertEqual(self.instances(self.modify("work", on))["codex"], self.instances(on)["codex"])
        self.assertEqual(self.modify("work", on), on)  # nothing to change: the compaction keys are already set
        self.assertEqual(self.modify("work", FIXTURE).count('"existing"'), 0)
        # Hub-off Linux restores the codex instance to the original, as before.
        self.assertEqual(self.instances(self.modify("off_linux", on))["codex"], ORIGINAL_CODEX)
        self.assertEqual(self.modify("off_linux", FIXTURE).count('"existing"'), 0)

    def test_personal_linux_is_on_with_its_own_worktrees_directory(self):
        out = json.loads(self.modify("linux", FIXTURE))
        self.assertEqual(out["providerInstances"]["codex"], {"driver": "codex", "enabled": True, "displayName": "Codex", "config": {
            "setupMode": "existing", "binaryPath": "%s/.t3/tools/codex/%s/bin/codex" % (HOME_DIR, CODEX_VERSION)}})
        self.assertEqual(out["usageLimitSources"], {"cliproxy-hub": USAGE})
        self.assertEqual(out["worktreesDirectory"], "%s/t3-worktrees" % HOME_DIR)  # not the Mac's Workshop disk
        self.assertTrue({"pi"} <= set(out["providerInstances"]))
        self.assertNotIn("claude-hub", out["providerInstances"])  # the t3Hub pair stays on the Mac
        no_binary = json.loads(run(render(T3, "linux", home=EMPTY_HOME), FIXTURE))
        self.assertEqual(no_binary["providerInstances"]["codex"], {**ORIGINAL_CODEX, "displayName": "Codex"})  # no active.json on Linux T3

    def test_an_entry_edited_by_hand_is_not_restored_over(self):
        mine = json.loads(FIXTURE)
        mine["providerInstances"]["codex"] = {"driver": "codex", "enabled": True,
                                              "config": {"setupMode": "existing", "binaryPath": "/opt/codex"}}
        text = json.dumps(mine, indent=2)
        self.assertEqual(self.modify("off_t3hub_off", text), text)

    def test_without_active_json_the_codex_instance_keeps_its_config(self):
        codex = self.instances(self.modify("on_no_binary", FIXTURE))["codex"]
        self.assertEqual(codex, {**ORIGINAL_CODEX, "displayName": "Codex"})

    def test_names_set_only_displayName_and_off_removes_only_ours(self):
        out = self.modify("on_t3hub_off", FIXTURE)
        before, after = self.instances(FIXTURE), self.instances(out)
        for id_, name in NAMES.items():
            self.assertEqual(after[id_]["displayName"], name)
            if id_ != "codex":
                self.assertEqual({k: v for k, v in after[id_].items() if k != "displayName"}, before[id_])
        self.assertEqual(self.modify("on_t3hub_off", out), out)  # idempotent
        # A name edited in T3 is kept on the way out; ours goes.
        edited = json.loads(self.modify("on_t3hub_off", FIXTURE))
        edited["providerInstances"]["claudeAgent"]["displayName"] = "mine"
        kept = self.instances(self.modify("off_t3hub_off", json.dumps(edited, indent=2)))
        self.assertEqual(kept["claudeAgent"]["displayName"], "mine")
        self.assertNotIn("displayName", kept["coordinator"])
        self.assertNotIn("displayName", kept["codex"])

    def test_usage_source_on_off_and_idempotent(self):
        calls = KEY_HOME / ".local/user_scripts/.calls"
        calls.unlink(missing_ok=True)
        on = self.modify("on_t3hub_off", FIXTURE)
        data = json.loads(on)
        self.assertEqual(data["usageLimitSources"], {"cliproxy-hub": USAGE})
        self.assertNotIn("secretProviders", data)
        self.assertEqual(calls.read_text(), KEY_REF + "\n")  # the key is read through op_read_cached.sh, once
        self.assertEqual(self.modify("on_t3hub_off", on), on)
        # Neighbours in the same map survive both ways, and a changed entry of ours is kept on the way out.
        mine = json.loads(on)
        mine["usageLimitSources"]["other"] = {"kind": "cliproxy", "url": "https://x", "managementKey": "k", "enabled": True}
        off = json.loads(self.modify("off_t3hub_off", json.dumps(mine, indent=2)))
        self.assertEqual(list(off["usageLimitSources"]), ["other"])
        mine["usageLimitSources"]["cliproxy-hub"]["url"] = "https://changed"
        kept = json.loads(self.modify("off_t3hub_off", json.dumps(mine, indent=2)))
        self.assertIn("cliproxy-hub", kept["usageLimitSources"])
        # With nothing else there, off leaves the file as it was, and it does not read the key.
        calls.unlink()
        self.assertEqual(self.modify("off_t3hub_off", on), FIXTURE)
        self.assertFalse(calls.exists())

    def test_once_t3_has_moved_the_key_the_next_apply_leaves_it_and_reads_nothing(self):
        on = json.loads(self.modify("on_t3hub_off", FIXTURE))
        on["usageLimitSources"]["cliproxy-hub"]["managementKey"] = "\u2022\u2022\u2022\u2022\u2022\u2022"  # what T3 leaves after moving it
        text = json.dumps(on, indent=2, ensure_ascii=False)
        self.assertEqual(self.modify("on_t3hub_off", text), text)  # settled: no diff, so no preview can show the key
        r = run(self.scripts["on_t3hub_off"], text, FAIL_HOME, full=True)  # and the key is not read at all
        self.assertEqual(r.stdout, text)
        self.assertNotIn("WARN", r.stderr)
        self.assertEqual(self.modify("off_t3hub_off", text), FIXTURE)  # off removes it with the placeholder too

    def test_no_one_password_provider_after_apply(self):
        old = json.loads(FIXTURE)
        old["secretProviders"] = {"onepassword": LEGACY_ONEPASSWORD}
        old["usageLimitSources"] = {"cliproxy-hub": {**LEGACY_USAGE, "enabled": False}}
        for case in ("on_t3hub_off", "off_t3hub_off"):
            out = json.loads(self.modify(case, json.dumps(old, indent=2)))
            self.assertNotIn("secretProviders", out, case)
        on = json.loads(self.modify("on_t3hub_off", json.dumps(old, indent=2)))
        self.assertEqual(on["usageLimitSources"], {"cliproxy-hub": USAGE})  # the old reference and enabled:false are replaced
        # A provider of the same id that is not ours stays, and so does a neighbour.
        old["secretProviders"] = {"onepassword": {**LEGACY_ONEPASSWORD, "label": "Mine"}, "work": LEGACY_ONEPASSWORD}
        self.assertEqual(list(json.loads(self.modify("on_t3hub_off", json.dumps(old, indent=2)))["secretProviders"]), ["onepassword", "work"])

    def test_a_failed_or_wrong_read_leaves_the_entry_warns_and_prints_no_key(self):
        before = json.loads(FIXTURE)  # not settled yet: the legacy reference entry, as live before this PR
        before["usageLimitSources"] = {"cliproxy-hub": {**LEGACY_USAGE, "enabled": False}}
        text = json.dumps(before, indent=2)
        for name, home in (("fail", FAIL_HOME), ("junk", JUNK_HOME), ("no script", NO_SCRIPT_HOME)):
            r = run(self.scripts["on_t3hub_off"], text, home, full=True)
            self.assertEqual(json.loads(r.stdout)["usageLimitSources"], before["usageLimitSources"], name)
            self.assertIn("[modify_settings] WARN", r.stderr, name)
            self.assertNotIn("SECRETJUNK", r.stdout + r.stderr, name)
            fresh = json.loads(run(self.scripts["on_t3hub_off"], FIXTURE, home))  # no entry yet: none is made, the JSON is still valid
            self.assertNotIn("usageLimitSources", fresh, name)
            self.assertEqual(fresh["providerInstances"]["codex"]["config"]["setupMode"], "existing", name)
        ok = run(self.scripts["on_t3hub_off"], text, KEY_HOME, full=True)
        self.assertEqual(ok.stderr, "")

    def test_the_template_never_names_a_1password_account(self):
        text = (ROOT / T3).read_text()
        for bad in ("--account", '"account"'):
            self.assertNotIn(bad, text)

    def test_hub_off_leaves_usage_and_names_alone_that_were_never_ours(self):
        self.assertEqual(self.modify("off_t3hub_off", FIXTURE), FIXTURE)

    def test_missing_file_or_no_provider_instances_key(self):
        for text in ("", "not json", "[1]"):
            self.assertEqual(self.modify("on_t3hub_off", text), text)
        self.assertEqual(self.instances(self.modify("on_t3hub_off", '{"a": 1}'))["codex"]["config"]["setupMode"], "existing")
        self.assertEqual(json.loads(self.modify("off_t3hub_off", '{"a": 1}')), {"a": 1, "worktreesDirectory": "/Volumes/Workshop/macbook/t3-worktrees"})  # the one key the script always sets

    def test_the_two_switches_are_independent(self):
        ids = lambda out: [k for k in self.instances(out) if k.endswith("-hub")]
        self.assertEqual(ids(self.modify("on_t3hub_on", FIXTURE)), ["claude-hub", "codex-hub"])
        self.assertEqual(self.instances(self.modify("on_t3hub_on", FIXTURE))["codex"]["config"]["setupMode"], "existing")
        both = self.modify("on_t3hub_on", FIXTURE)
        off_default = self.modify("off_t3hub_on", both)  # hub off: codex back, the two test instances stay
        self.assertEqual(ids(off_default), ["claude-hub", "codex-hub"])
        self.assertEqual(self.instances(off_default)["codex"], ORIGINAL_CODEX)
        only_default = self.modify("on_t3hub_off", both)  # t3Hub off: test instances go, codex stays on the hub
        self.assertEqual(ids(only_default), [])
        self.assertEqual(self.instances(only_default)["codex"]["config"]["setupMode"], "existing")


@unittest.skipUnless(sys.platform in ("darwin", "linux") and shutil.which("chezmoi") and shutil.which("jq"), "the hub is on the personal profile on macOS and Linux")
class ApplyPathTest(unittest.TestCase):
    """chezmoi apply into a throwaway HOME: the same path a real apply takes, with exactly the three real targets."""
    CODEX_BASE = 'model = "gpt-6"\n\n[projects."/x"]\ntrust_level = "trusted"\n'
    TARGETS = (".claude/settings.json", ".codex/config.toml", ".t3/userdata/settings.json")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        (self.home / ".claude").mkdir()
        (self.home / ".codex").mkdir()
        (self.home / ".t3/tools/codex").mkdir(parents=True)
        (self.home / ".t3/tools/codex/active.json").write_text(json.dumps({"version": CODEX_VERSION}))
        (self.home / ".t3/userdata").mkdir(mode=0o700)  # T3 keeps userdata private; the source must not loosen it
        (self.home / ".local/user_scripts").mkdir(parents=True)  # a fake op_read_cached.sh: no 1Password here
        fake = self.home / ".local/user_scripts/op_read_cached.sh"
        fake.write_text("#!/bin/sh\nprintf %s " + KEY + "\n")
        fake.chmod(0o755)
        (self.home / ".claude/settings.json").write_text(json.dumps({"theme": "dark", "env": {"FOO": "bar", CODE_MODE: "1"}}))  # Code Mode left on: personal removes it
        (self.home / ".codex/config.toml").write_text(self.CODEX_BASE)
        (self.home / ".t3/userdata/settings.json").write_text(FIXTURE)
        self.cfg = Path(self.tmp.name) / "chezmoi.yaml"
        self.set_switch(True)

    def tearDown(self):
        self.tmp.cleanup()

    def set_switch(self, on):
        # t3Hub off: the two test instances and the Claude helper file are tests/t3-hub's; here only the default is under test
        self.cfg.write_text("data:\n  profile: personal\n  hub:\n    enabled: %s\n  t3Hub:\n    enabled: false\n" % ("true" if on else "false"))

    def apply(self, *paths):
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(self.cfg), "--config-format", "yaml",
                            "--destination", str(self.home), "apply", *paths], capture_output=True, text=True,
                           env=source_tree.chezmoi_env(self.home), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)

    def targets(self):
        return [str(self.home / t) for t in self.TARGETS]

    def read(self):
        return {t: without_codex_guard((self.home / t).read_text()) if t.endswith("config.toml") else (self.home / t).read_text() for t in self.TARGETS}

    def test_on_then_off_through_the_real_targets(self):
        self.set_switch(False)
        self.apply(*self.targets())
        baseline = self.read()  # what an apply leaves with the hub off: the other keys these scripts own are added here
        settled = json.loads(FIXTURE)  # plus the "Auto-compact after" values and idleCompaction the script sets (tests/t3-hub covers them)
        for i, w in (("claudeAgent", "300000"), ("coordinator", "200000")):
            settled["providerInstances"][i]["config"] = {**settled["providerInstances"][i].get("config", {}), "autoCompactWindow": w}
            settled["providerInstances"][i]["environment"] = [{"name": "CLAUDE_CODE_FIZZY_GROVE", "sensitive": False, "value": "1"}]  # tests/t3-hub covers it
        settled["idleCompaction"] = "beforeCacheExpires"
        settled["worktreesDirectory"] = "/Volumes/Workshop/macbook/t3-worktrees" if sys.platform == "darwin" else "%s/t3-worktrees" % self.home
        settled["workflowsEnabled"] = True  # the personal merge turns T3's workflows switch on (tests/t3-hub covers it)
        # the six seat-* instances are there too (tests/t3-hub covers them), and on Linux so are the two codex seats; everything else is byte for byte what the hub-off script leaves
        no_seats = json.loads(baseline[".t3/userdata/settings.json"])
        for sid in ("seat-lead", "seat-builder", "seat-planner", "seat-reviewer", "seat-scout", "seat-computer") + (("pi", "seat-homelab-chat", "claude-judge", "seat-lead-codex", "seat-builder-codex") if sys.platform == "linux" else ()):
            self.assertIn(sid, no_seats["providerInstances"])  # pi, seat-homelab-chat, claude-judge and the two codex seats are the Linux-only instances
            del no_seats["providerInstances"][sid]
        self.assertEqual(json.dumps(no_seats, indent=2, ensure_ascii=False), json.dumps(settled, indent=2, ensure_ascii=False))
        self.assertEqual(baseline[".codex/config.toml"], self.CODEX_BASE)
        self.set_switch(True)
        self.apply(*self.targets())
        claude = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(claude["env"], {"FOO": "bar", "ANTHROPIC_BASE_URL": URL})
        self.assertEqual(claude["apiKeyHelper"], "%s/.local/user_scripts/op_read_cached.sh '%s'" % (self.home, CLAUDE_REF))
        toml = tomllib.loads(without_codex_guard((self.home / ".codex/config.toml").read_text()))
        self.assertEqual((toml["model"], toml["model_provider"]), ("gpt-6", "cliproxy"))
        self.assertIn("cliproxy", toml["model_providers"])
        t3 = json.loads((self.home / ".t3/userdata/settings.json").read_text())["providerInstances"]
        self.assertEqual(t3["codex"], {"driver": "codex", "enabled": True, "displayName": "Codex", "config": {
            "setupMode": "existing", "binaryPath": "%s/.t3/tools/codex/%s/bin/codex" % (self.home, CODEX_VERSION)}})
        t3 = {k: v for k, v in t3.items() if not k.startswith("seat-") and k not in ("pi", "claude-judge")}  # pi and claude-judge: Linux only
        self.assertEqual({k: v["displayName"] for k, v in t3.items()}, NAMES)
        self.assertEqual(list(t3), ["codex", "claudeAgent", "coordinator"])
        top = json.loads((self.home / ".t3/userdata/settings.json").read_text())
        self.assertEqual(top["usageLimitSources"], {"cliproxy-hub": USAGE})
        self.assertNotIn("secretProviders", top)
        self.assertEqual(stat.S_IMODE((self.home / ".t3/userdata").stat().st_mode), 0o700)
        again = self.read()
        self.apply(*self.targets())
        self.assertEqual(self.read(), again)  # idempotent
        self.set_switch(False)  # rollback: one flip, same three targets
        self.apply(*self.targets())
        self.assertEqual(self.read(), baseline)
        self.assertEqual(stat.S_IMODE((self.home / ".t3/userdata").stat().st_mode), 0o700)

    def test_work_profile_real_apply_sets_code_mode_and_keeps_the_other_env_keys(self):
        self.cfg.write_text("data:\n  profile: axon-work-computer\n")
        (self.home / ".claude/settings.json").write_text(json.dumps({"theme": "dark", "env": {"FOO": "bar"}}))
        self.apply(self.targets()[0])
        claude = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual((claude["env"], claude["theme"]), ({"FOO": "bar", CODE_MODE: "1"}, "dark"))
        self.assertNotIn("apiKeyHelper", claude)

    def test_full_apply_of_t3_keeps_userdata_private(self):
        self.apply(str(self.home / ".t3"))
        self.assertEqual(stat.S_IMODE((self.home / ".t3/userdata").stat().st_mode), 0o700)
        self.assertEqual(json.loads((self.home / ".t3/userdata/settings.json").read_text())["providerInstances"]["codex"]["config"]["setupMode"], "existing")


@unittest.skipUnless(sys.platform in ("darwin", "linux") and shutil.which("chezmoi") and shutil.which("jq"), "the hub is on the personal profile on macOS and Linux")
class CodexTablesInHubBlockTest(unittest.TestCase):
    """Codex appends a table before the file's last comment, which is the hub block's end marker. A real apply keeps those tables."""
    # The nine lines in the live ~/.codex/config.toml: they sit inside the block, right after our own tables, and end at the end marker.
    NINE = '\n[tui]\nscreen_reader_detection_done = true\n\n[tui.model_availability_nux]\n"gpt-6.1-sol" = 4\n\n[projects."/fake/chezmoi"]\ntrust_level = "trusted"\n'
    TOP = 'model_provider = "cliproxy"\n\n[hooks.state]\n\n'
    BEGIN, END = "# chezmoi:cliproxy-hub:begin\n", "# chezmoi:cliproxy-hub:end\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        (self.home / ".codex").mkdir(parents=True)
        self.cfg = self.home / ".codex/config.toml"
        self.cfg_yaml = Path(self.tmp.name) / "chezmoi.yaml"
        self.set_switch(True)
        self.own = (self.BEGIN + '[model_providers.cliproxy]\nname = "CLIProxy hub"\nbase_url = "%s"\n'
                    'wire_api = "responses"\nsupports_websockets = true\n\n[model_providers.cliproxy.auth]\n'
                    'command = "%s/.local/user_scripts/op_read_cached.sh"\nargs = ["%s"]\n' % (CODEX_BASE, self.home, CODEX_REF))

    def set_switch(self, on):
        self.cfg_yaml.write_text("data:\n  profile: personal\n  hub:\n    enabled: %s\n  t3Hub:\n    enabled: false\n" % ("true" if on else "false"))

    def apply(self):
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(self.cfg_yaml), "--config-format", "yaml",
                            "--destination", str(self.home), "apply", str(self.cfg)], capture_output=True, text=True,
                           env=source_tree.chezmoi_env(self.home), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.cfg.read_text()

    def test_tables_codex_wrote_inside_the_block_move_after_it_and_stay_through_every_apply(self):
        self.cfg.write_text(self.TOP + self.own + self.NINE + self.END)
        want = self.TOP + self.own + self.END + self.NINE
        self.assertEqual(self.apply(), want)  # our block is exactly ours; the nine lines follow the end marker
        mtime = self.cfg.stat().st_mtime_ns
        self.assertEqual(self.apply(), want)  # a second apply changes nothing
        self.assertEqual(self.cfg.stat().st_mtime_ns, mtime)
        # Codex adds another table before the last comment (the end marker) of the settled file; both generations survive
        added = '[tui.notifications]\nenabled = true\n'
        self.cfg.write_text(want.replace(self.END, "\n" + added + self.END, 1))
        want = self.TOP + self.own + self.END + "\n" + added + self.NINE
        self.assertEqual(self.apply(), want)
        self.assertEqual(self.apply(), want)
        tomllib.loads(want)

    def test_two_hub_blocks_collapse_to_one_and_every_foreign_table_stays(self):
        first = self.own + "\n[one]\na = 1\n" + self.END
        second = self.own + "\n[two]\nb = 2\n" + self.END
        self.cfg.write_text(self.TOP + first + "\n[mid]\nc = 1\n\n" + second + "\n[z]\nq = 1\n")
        out = self.apply()
        toml = tomllib.loads(out)  # one apply leaves a file Codex can parse
        self.assertEqual((toml["one"], toml["mid"], toml["two"], toml["z"]), ({"a": 1}, {"c": 1}, {"b": 2}, {"q": 1}))
        self.assertEqual((out.count(self.BEGIN), out.count(self.END)), (1, 1))
        self.assertEqual(self.apply(), out)

    def test_hooks_state_lands_above_the_block_and_a_key_before_it_does_not_swallow_the_marker(self):
        # no [hooks.state] and no table before the block: the header goes above the block, not after it
        self.cfg.write_text('model = "x"\n\n' + self.own + self.END)
        out = self.apply()
        tomllib.loads(out)
        self.assertLess(out.index("[hooks.state]"), out.index(self.BEGIN))
        self.assertEqual(self.apply(), out)
        # the model_provider line sits on the line right before the marker: the block stays in place, not moved to the end
        self.cfg.write_text('model_provider = "cliproxy"\n' + self.own + self.END + '\n[projects.a]\ntrust_level = "trusted"\n')
        out = self.apply()
        tomllib.loads(out)
        self.assertLess(out.index(self.BEGIN), out.index("[projects.a]"))
        self.assertEqual(self.apply(), out)

    def test_with_the_switch_off_the_block_goes_and_those_tables_stay(self):
        self.cfg.write_text(self.TOP + self.own + self.NINE + self.END)
        self.set_switch(False)
        out = self.apply()
        self.assertNotIn("chezmoi:cliproxy-hub", out)
        self.assertNotIn("model_providers.cliproxy", out)
        self.assertIn(self.NINE.strip("\n"), out)
        self.assertEqual(self.apply(), out)


@needs
class GateTest(unittest.TestCase):
    """The real `hub` gate: on for the personal profile on any OS, n/a for every other profile, off with the switch off."""

    def gate(self, profile, os_name, **extra):
        data = dict({"profile": profile}, **extra)
        return chezmoi(source(), data, "execute-template", "--override-data", json.dumps({"chezmoi": {"os": os_name}}),
                       stdin='{{ includeTemplate "hub" . }}').strip()

    def test_personal_is_on_on_linux_and_darwin(self):
        self.assertEqual({os_name: self.gate("personal", os_name) for os_name in ("linux", "darwin")}, {"linux": "on", "darwin": "on"})

    def test_other_profiles_are_n_a_on_every_os(self):
        for profile in ("axon-work-computer", "termux"):
            for os_name in ("linux", "darwin"):
                self.assertEqual(self.gate(profile, os_name), "n/a", (profile, os_name))

    def test_the_switch_turns_personal_off_on_both_oses(self):
        for os_name in ("linux", "darwin"):
            self.assertEqual(self.gate("personal", os_name, hub={"enabled": False}), "off", os_name)
            self.assertEqual(self.gate("personal", os_name, hub={"enabled": True}), "on", os_name)


@needs
class SwitchTest(unittest.TestCase):
    def test_a_bad_switch_value_fails_the_render(self):
        with self.assertRaises(AssertionError):
            chezmoi(ROOT, {"profile": "personal", "hub": {"enabled": "maybe"}}, "execute-template", stdin=(ROOT / CLAUDE).read_text())


if __name__ == "__main__":
    unittest.main()
