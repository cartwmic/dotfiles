"""T3 hub provider instances: dot_t3/private_userdata/modify_private_settings.json.tmpl, the Codex provider block, the Claude settings file.

Everything runs through chezmoi against the real source with a minimal personal config and a throwaway HOME, so it needs
chezmoi and jq but no 1Password and no network to the hub. settings.live-shape.json is a copy of the real
~/.t3/userdata/settings.json (three instances, no trailing newline).
"""
import atexit
import copy
import difflib
import json
import re
import shutil
import stat
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import old_suite  # noqa: E402
from old_suite import pruned  # noqa: E402
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)
import golden_effects  # noqa: E402  (records each run of the work-mode settings script when GOLDEN_EFFECTS_DIR is set)
golden_effects.install()
CODEX_BASE = 'model = "gpt-6"\n\n[projects."/x"]\ntrust_level = "trusted"\n'
FIXTURE = (Path(__file__).parent / "settings.live-shape.json").read_text()
OURS = ("claude-hub", "codex-hub")
DARWIN = sys.platform == "darwin"  # the hub is gated to macOS; the chezmoi OS cannot be faked, so "on" and "off" run on macOS only
on_mac = unittest.skipUnless(DARWIN, "the T3 hub is gated to personal macOS")


def hard_coded(path, pattern):
    """A value a template hard-codes (a real internal host, a 1Password reference), read from the template itself so this public test holds no copy of it."""
    return re.search(pattern, (REPO / path).read_text()).group(1)


HUB_URL = hard_coded("dot_t3/private_userdata/modify_private_settings.json.tmpl", r'"ANTHROPIC_BASE_URL" "value" "(https://[^"]+)"')
assert re.fullmatch(r"https://[a-z0-9.-]+", HUB_URL), "the template's hub URL changed shape"
CLAUDE_REF = hard_coded("dot_claude/modify_settings.json.tmpl", r"op_read_cached\.sh '(op://[^'\"]+/laptop-claude-code)'")
CODEX_REF = hard_coded("dot_codex/modify_private_config.toml.tmpl", r'args = \["(op://[^"]+/laptop-codex)"\]')
assert re.fullmatch(r"op://[\w-]+/[\w-]+/laptop-claude-code", CLAUDE_REF), "the template's Claude key reference changed shape"
assert re.fullmatch(r"op://[\w-]+/[\w-]+/laptop-codex", CODEX_REF), "the template's Codex key reference changed shape"
CLAUDE_FILE = ".config/t3-hub-claude-settings.json"
TARGETS = (".t3/userdata/settings.json", CLAUDE_FILE, ".codex/config.toml")
CODEX_VERSION = "9.9.9"
WORKTREES = "/Volumes/Workshop/macbook/t3-worktrees"
WINDOWS = {"claudeAgent": "300000", "coordinator": "200000"}  # T3's "Auto-compact after" (autoCompactWindow), strings; Michael's picks, 2026-11-13
WINDOW_IDS = tuple(WINDOWS)
IDLE = "beforeCacheExpires"  # T3's "Compact idle threads: Before the cache expires (beta)" (top-level idleCompaction)
# One claudeAgent instance per agent seat: id, window, and whether the advisor tool is switched off. Restated here on purpose, not read from the template.
SEAT_TABLE = (("seat-lead", "200000", False), ("seat-builder", "300000", True), ("seat-planner", "300000", True), ("seat-reviewer", "300000", False), ("seat-scout", "200000", False), ("seat-computer", "200000", False))
# The seats whose helpers (sub-agents started with the Agent tool) default to Haiku 5.5 through CLAUDE_CODE_SUBAGENT_MODEL. Restated here on purpose.
HELPER_SEATS = ("seat-lead", "seat-builder", "seat-planner")
HELPER_MODEL = {"name": "CLAUDE_CODE_SUBAGENT_MODEL", "sensitive": False, "value": "claude-haiku-5-5"}
SEATS = tuple(i for i, _, _ in SEAT_TABLE)
# T3 interrupts a running session to deliver a message; Claude Code then reports a call it skipped as a user decline unless this variable is set (see the template header). Restated here on purpose.
FIZZY = {"name": "CLAUDE_CODE_FIZZY_GROVE", "sensitive": False, "value": "1"}
# Reviewer seat only (audit-1116 proposal 2.2): 5-minute prompt cache writes, and no T3 idle compaction (a 5-minute cache would make it fire about 3 minutes after a run). Restated here on purpose.
FIVE_MIN = {"name": "FORCE_PROMPT_CACHING_5M", "sensitive": False, "value": "1"}
# The durable lead that answers #homelab: a seat-like instance on personal Linux only (where the coordinator runs), with a hook-enforced tool list. Restated here on purpose.
HOMELAB_CHAT = "seat-homelab-chat"
FIZZY_IDS = ("claudeAgent", "coordinator", "claude-hub") + SEATS  # every Claude instance the template owns or finds
# The builder, planner and reviewer seats load their user instructions from ~/.claude/fleet/worker (the same text without the hindsight guide; the canonical skill hindsight-memory has the guide and its fuller notes)
# instead of ~/.claude/CLAUDE.md. The instance adds the folder and the variable that makes Claude Code read CLAUDE.md from an added folder; the seat file excludes CLAUDE.md.
WORKER_SEATS = ("builder", "planner", "reviewer", "computer", "scout")
WORKER_ENV = {"name": "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", "sensitive": False, "value": "1"}


def seat_instances(home):
    """The six seat instances as the script writes them (key order is the template's: config, displayName, driver, enabled, environment; inside config the keys are alphabetical, because chezmoi's toJson sorts a dict)."""
    out = {}
    for sid, window, advisor in SEAT_TABLE:
        fleet = "%s/.claude/fleet" % home
        worker = sid.split("-", 1)[1] in WORKER_SEATS
        inst = {"config": {"autoCompactWindow": window,
                           "launchArgs": "--settings %s/%s.json %s--strict-mcp-config --mcp-config %s/%s.json" % (fleet, sid, "--add-dir %s/worker " % fleet if worker else "", fleet, {"seat-computer": "mcp-computer", "seat-scout": "mcp-scout"}.get(sid, "mcp"))},
                "displayName": "Claude (%s)" % sid.split("-", 1)[1], "driver": "claudeAgent", "enabled": True}
        inst["environment"] = ([] if advisor else [{"name": "CLAUDE_CODE_DISABLE_ADVISOR_TOOL", "sensitive": False, "value": "1"}]) + [FIZZY]
        if sid == "seat-reviewer":
            inst["environment"].append(FIVE_MIN)
            inst["config"] = {"autoCompactWindow": window, "idleCompaction": "off", "launchArgs": inst["config"]["launchArgs"]}  # alphabetical: idleCompaction sits before launchArgs
        if worker:
            inst["environment"].append(WORKER_ENV)
        if sid in HELPER_SEATS:
            inst["environment"].append(HELPER_MODEL)
        out[sid] = inst
    return out


def with_window(data):
    """data with each instance's autoCompactWindow added to its config (appended last, the way the script does) and idleCompaction set."""
    out = json.loads(json.dumps(data))
    for i, w in WINDOWS.items():
        if isinstance(out.get("providerInstances", {}).get(i), dict):
            out["providerInstances"][i]["config"] = {**out["providerInstances"][i].get("config", {}), "autoCompactWindow": w}
            out["providerInstances"][i]["environment"] = [*out["providerInstances"][i].get("environment", []), FIZZY]
    out["idleCompaction"] = IDLE
    return out


# The live-shape settings once the window is in place: what every apply after the first sees, and what the switch-off tests expect back.
SETTLED = json.dumps(with_window(json.loads(FIXTURE)), indent=2, ensure_ascii=False)


def seated(home):
    """SETTLED plus the six seat instances: what the settings file holds once the hub is off (the seats are not part of the hub switch)."""
    data = json.loads(SETTLED)
    data["providerInstances"].update(seat_instances(str(home)))
    data["workflowsEnabled"] = True  # the personal merge turns T3's workflows switch on, after the keys T3 wrote
    return json.dumps(data, indent=2, ensure_ascii=False)


def without_codex_guard(text):
    """The Codex config without the empty [hooks.state] anchor header that every render adds for the guard hook's trust."""
    text, dropped = re.subn(r"(?m)^\[hooks\.state\]\n\n?", "", text, count=1)
    return text.rstrip("\n") + "\n" if dropped and text.strip() else text


class Env:
    """A throwaway HOME plus a chezmoi config for one profile."""

    def __init__(self, profile="personal", codex_active=True, enabled=True, hub_enabled=False):  # t3Hub is off by default now; these tests are about it being on
        self.hub_enabled = hub_enabled  # the default-provider switch (hub.enabled): False keeps the config every other suite here renders byte for byte
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.cfg = Path(self._tmp.name) / "chezmoi.yaml"
        self.write_config(profile, enabled)
        self.profile = profile
        if codex_active:
            tools = self.home / ".t3/tools/codex"
            tools.mkdir(parents=True)
            (tools / "active.json").write_text(json.dumps({"version": CODEX_VERSION}))

    def write_config(self, profile, enabled=None):
        extra = "" if enabled is None else "  t3Hub:\n    enabled: %s\n" % ("true" if enabled else "false")
        extra += "  hub:\n    enabled: %s\n" % ("true" if self.hub_enabled else "false")  # the default-provider switch is tests/hub-default's; this suite is about the two test instances, except for the usageAccess tests (LinuxSettingsTest), which turn it on to reach the codex on-assignment
        self.cfg.write_text("data:\n  profile: %s\n%s" % (profile, extra))

    def set_enabled(self, enabled):
        self.write_config(self.profile, enabled)

    def chezmoi(self, *args, stdin=None):
        source = source_slice.source_for(stdin) if args[0] == "execute-template" else source_tree.source()
        r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(self.cfg), "--config-format", "yaml",
                            "--destination", str(self.home), *args],
                           input=stdin, capture_output=True, text=True, env=source_tree.chezmoi_env(self.home), timeout=120)
        if r.returncode:
            raise AssertionError("chezmoi %s failed: %s" % (" ".join(args), r.stderr))
        return r.stdout

    def render(self, source):
        return self.chezmoi("execute-template", stdin=(REPO / source).read_text())

    def close(self):
        self._tmp.cleanup()


_SCRIPT_RUNS = {}  # (script text, stdin, the environment it ran in) -> stdout of a run_script that succeeded


def run_script(script, stdin, want=None, window=None, idle=None, envvars=None):
    """Run a rendered modify script. want replaces the one-line WANT definition; window (one value for both instances) the AUTO_COMPACT_WINDOWS one; idle the IDLE_COMPACTION one; envvars the ENV_VARS one."""
    if want is not None:
        lines = script.splitlines(keepends=True)
        script = "".join("WANT='%s'\n" % want if l.startswith("WANT=") else l for l in lines)
    if window is not None:
        script = "".join("AUTO_COMPACT_WINDOWS='%s'\n" % json.dumps({i: window for i in WINDOW_IDS}) if l.startswith("AUTO_COMPACT_WINDOWS=") else l for l in script.splitlines(keepends=True))
    if idle is not None:
        script = "".join("IDLE_COMPACTION='%s'\n" % idle if l.startswith("IDLE_COMPACTION=") else l for l in script.splitlines(keepends=True))
    if envvars is not None:
        script = "".join("ENV_VARS='%s'\n" % envvars if l.startswith("ENV_VARS=") else l for l in script.splitlines(keepends=True))
    # The output is a function of the script text, the input and the environment (a scratch HOME): a run another test already made is not made again.
    key = (script, stdin, tuple(sorted(os.environ.items())))
    # Not while golden_effects records (GOLDEN_EFFECTS_DIR): the locked golden holds one record per run of each test, so every run must happen then.
    if not golden_effects.DIR and key in _SCRIPT_RUNS:
        return _SCRIPT_RUNS[key]
    # A scratch HOME and state dir: a modify script that logs (the work mode) must never write to the real user's log.
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run(["sh", "-c", script], input=stdin, capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=tmp, XDG_STATE_HOME=os.path.join(tmp, "state")))
    assert r.returncode == 0, r.stderr
    _SCRIPT_RUNS[key] = r.stdout
    return r.stdout


@on_mac
class SettingsScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = Env()
        cls.script = cls.env.render("dot_t3/private_userdata/modify_private_settings.json.tmpl")

    @classmethod
    def tearDownClass(cls):
        cls.env.close()

    def apply(self, stdin, **kw):
        return run_script(self.script, stdin, **kw)

    def test_instance_shapes(self):
        inst = json.loads(self.apply(FIXTURE))["providerInstances"]
        home = str(self.env.home)
        self.assertEqual(inst["claude-hub"], {
            "driver": "claudeAgent", "displayName": "Claude (hub)", "enabled": True,
            "environment": [{"name": "ANTHROPIC_BASE_URL", "value": HUB_URL, "sensitive": False},
                            {"name": "ANTHROPIC_API_KEY", "value": "", "sensitive": False}, FIZZY],
            "config": {"launchArgs": "--settings %s/%s" % (home, CLAUDE_FILE)}})
        self.assertEqual(inst["codex-hub"], {
            "driver": "codex", "displayName": "Codex (hub)", "enabled": True,
            "config": {"setupMode": "existing", "launchArgs": "-c model_provider=cliproxy",
                       "binaryPath": "%s/.t3/tools/codex/%s/bin/codex" % (home, CODEX_VERSION)}})

    def test_no_trailing_newline_stays_none_and_one_stays_one(self):
        self.assertFalse(FIXTURE.endswith("\n"))
        self.assertFalse(self.apply(FIXTURE).endswith("\n"))
        self.assertTrue(self.apply(FIXTURE + "\n").endswith("}\n"))

    def test_auto_compact_window_does_not_depend_on_the_hub_switch(self):
        inst = json.loads(self.apply(FIXTURE, want="{}"))["providerInstances"]
        self.assertEqual({i: inst[i]["config"]["autoCompactWindow"] for i in WINDOW_IDS}, WINDOWS)

    def test_builders_and_the_coordinator_get_different_windows(self):
        """Leads and builders share claudeAgent at 300000; the coordinator is 200000. The two are separate values."""
        inst = json.loads(self.apply(FIXTURE))["providerInstances"]
        self.assertEqual((inst["claudeAgent"]["config"]["autoCompactWindow"], inst["coordinator"]["config"]["autoCompactWindow"]), ("300000", "200000"))

    def test_idle_compaction_is_added_when_absent_and_an_empty_value_leaves_it_alone(self):
        data = json.loads(FIXTURE)
        del data["idleCompaction"]
        self.assertEqual(json.loads(self.apply(json.dumps(data, indent=2), want="{}"))["idleCompaction"], IDLE)
        self.assertNotIn("idleCompaction", json.loads(self.apply(json.dumps(data, indent=2), want="{}", idle="")))
        self.assertEqual(json.loads(self.apply(FIXTURE, want="{}", idle=""))["idleCompaction"], "onReturn")

    def test_auto_compact_window_does_not_create_an_absent_instance(self):
        data = json.loads(FIXTURE)
        del data["providerInstances"]["coordinator"]
        inst = json.loads(self.apply(json.dumps(data, indent=2), want="{}"))["providerInstances"]
        self.assertNotIn("coordinator", inst)
        self.assertEqual(json.loads(self.apply('{"a": 1}', want="{}")), {"a": 1, "idleCompaction": IDLE, "worktreesDirectory": WORKTREES, "workflowsEnabled": True})

    def test_empty_auto_compact_window_removes_only_our_key(self):
        data = json.loads(self.apply(FIXTURE))
        data["providerInstances"]["coordinator"]["config"]["other"] = 1
        out = json.loads(self.apply(json.dumps(data, indent=2), window="", idle=""))["providerInstances"]
        self.assertEqual(out["coordinator"]["config"], {"launchArgs": data["providerInstances"]["coordinator"]["config"]["launchArgs"], "other": 1})
        self.assertEqual(out["claudeAgent"].get("config"), {})
        # With no window ever set, an empty value leaves the file exactly as T3 wrote it (no config key invented). The environment entry is switched off here too: it is not what this test is about.
        self.assertEqual(json.loads(self.apply(FIXTURE, want="{}", window="", idle="", envvars="{}"))["providerInstances"], json.loads(FIXTURE)["providerInstances"])

    def test_stale_hub_entries_are_replaced_in_place(self):
        data = json.loads(FIXTURE)
        data["providerInstances"] = {"claude-hub": {"driver": "claudeAgent", "displayName": "old"},
                                     **data["providerInstances"], "codex-hub": {"driver": "codex", "displayName": "old"}}
        out = json.loads(self.apply(json.dumps(data, indent=2)))["providerInstances"]
        self.assertEqual(list(out), list(data["providerInstances"]) + list(SEATS))
        self.assertEqual(out["claude-hub"]["displayName"], "Claude (hub)")
        self.assertEqual(out["codex-hub"]["displayName"], "Codex (hub)")

    def test_removing_the_definition_removes_only_these_two(self):
        with_ours = self.apply(FIXTURE)
        self.assertEqual(json.loads(self.apply(with_ours, want="{}")), {**with_window(json.loads(FIXTURE)), "workflowsEnabled": True})
        only_claude = json.loads(self.apply(with_ours, want=json.dumps({"claude-hub": {"driver": "claudeAgent"}})))
        self.assertEqual(list(only_claude["providerInstances"]), ["codex", "claudeAgent", "coordinator", "claude-hub"])

    def test_missing_or_invalid_input_is_unchanged(self):
        for text in ("", "not json", '{"a": ', "[1, 2]", "null"):
            self.assertEqual(self.apply(text), text)

    def test_without_active_json_binary_path_is_left_out(self):
        env = Env(codex_active=False)
        try:
            script = env.render("dot_t3/private_userdata/modify_private_settings.json.tmpl")
        finally:
            env.close()
        cfg = json.loads(run_script(script, FIXTURE))["providerInstances"]["codex-hub"]["config"]
        self.assertNotIn("binaryPath", cfg)


@on_mac
class ApplyPathTest(unittest.TestCase):
    """chezmoi apply into a throwaway HOME: the same path a real apply takes, with exactly the three real targets."""

    def fresh(self, **kw):
        """A HOME as the real Mac has it before the first apply: ~/.config, T3 and Codex files exist, the hub file does not.
        chezmoi can only target a path whose parent directory exists, which is why the hub file sits directly in ~/.config."""
        env = Env(**kw)
        (env.home / ".config").mkdir()
        (env.home / ".t3").mkdir(exist_ok=True)
        (env.home / ".t3/userdata").mkdir(mode=0o700)  # T3 keeps userdata private; the source must not loosen it
        (env.home / ".codex").mkdir()
        (env.home / ".t3/userdata/settings.json").write_text(FIXTURE)
        (env.home / ".codex/config.toml").write_text(CODEX_BASE)
        return env

    def targets(self, env):
        return [str(env.home / p) for p in TARGETS]

    def test_full_apply_keeps_userdata_private(self):
        """A full apply of ~/.t3 (as chezmoi apply or update does) leaves T3's userdata directory at 0700, on and off."""
        for enabled in (True, False):
            env = self.fresh(**({} if enabled else {"enabled": False}))
            try:
                env.chezmoi("apply", str(env.home / ".t3"))
                self.assertEqual(stat.S_IMODE((env.home / ".t3/userdata").stat().st_mode), 0o700)
                self.assertEqual(env.chezmoi("diff", str(env.home / ".t3")), "")
            finally:
                env.close()

    def test_apply_into_a_fresh_home(self):
        env = self.fresh()
        try:
            self.assertFalse((env.home / CLAUDE_FILE).exists())
            env.chezmoi("apply", *self.targets(env))
            settings = json.loads((env.home / ".t3/userdata/settings.json").read_text())
            self.assertEqual(list(settings["providerInstances"]), ["codex", "claudeAgent", "coordinator", *OURS, *SEATS])
            helper = json.loads((env.home / CLAUDE_FILE).read_text())
            self.assertEqual(list(helper), ["apiKeyHelper"])
            self.assertEqual(helper["apiKeyHelper"], "%s/.local/user_scripts/op_read_cached.sh '%s'" % (env.home, CLAUDE_REF))
            toml = tomllib.loads(without_codex_guard((env.home / ".codex/config.toml").read_text()))
            self.assertEqual(toml["model"], "gpt-6")
            self.assertNotIn("model_provider", toml)
            self.assertEqual(toml["model_providers"]["cliproxy"]["wire_api"], "responses")
            self.assertIs(toml["model_providers"]["cliproxy"]["supports_websockets"], True)
            self.assertNotIn("requires_openai_auth", toml["model_providers"]["cliproxy"])
            self.assertNotIn("env_key", toml["model_providers"]["cliproxy"])
            self.assertEqual(toml["model_providers"]["cliproxy"]["auth"]["args"], [CODEX_REF])
            # A second apply changes nothing.
            before = [Path(t).read_bytes() for t in self.targets(env)]
            env.chezmoi("apply", *self.targets(env))
            self.assertEqual([Path(t).read_bytes() for t in self.targets(env)], before)
        finally:
            env.close()

    def test_switch_off_retires_everything_and_nothing_else(self):
        env = self.fresh()
        try:
            env.chezmoi("apply", *self.targets(env))
            self.assertTrue((env.home / CLAUDE_FILE).exists())
            env.set_enabled(False)
            env.chezmoi("apply", *self.targets(env))
            self.assertEqual((env.home / ".t3/userdata/settings.json").read_text(), seated(env.home))
            self.assertEqual(without_codex_guard((env.home / ".codex/config.toml").read_text()), CODEX_BASE)
            self.assertFalse((env.home / CLAUDE_FILE).exists())
            # Off is stable, and back on restores all three.
            env.chezmoi("apply", *self.targets(env))
            self.assertEqual((env.home / ".t3/userdata/settings.json").read_text(), seated(env.home))
            env.set_enabled(True)
            env.chezmoi("apply", *self.targets(env))
            self.assertEqual(list(json.loads((env.home / ".t3/userdata/settings.json").read_text())["providerInstances"])[-2:], list(OURS))
            self.assertTrue((env.home / CLAUDE_FILE).exists())
        finally:
            env.close()

    def test_reapply_restores_instances_edited_in_t3(self):
        env = self.fresh()
        try:
            env.chezmoi("apply", *self.targets(env))
            path = env.home / ".t3/userdata/settings.json"
            data = json.loads(path.read_text())
            data["providerInstances"]["claude-hub"]["displayName"] = "edited in the T3 UI"
            data["providerInstances"]["mine"] = {"driver": "codex"}
            path.write_text(json.dumps(data, indent=2))
            env.chezmoi("apply", *self.targets(env))
            out = json.loads(path.read_text())["providerInstances"]
            self.assertEqual(out["claude-hub"]["displayName"], "Claude (hub)")
            self.assertIn("mine", out)
        finally:
            env.close()

    def test_missing_settings_file_is_not_created(self):
        env = Env()
        try:
            (env.home / ".t3/userdata").mkdir(parents=True, exist_ok=True)
            env.chezmoi("apply", str(env.home / ".t3/userdata/settings.json"))
            self.assertFalse((env.home / ".t3/userdata/settings.json").exists())
        finally:
            env.close()


_MANAGED_CACHE = {}  # (profile, os_name) -> list of managed paths from chezmoi managed


def cached_managed(profile, os_name=None):
    """`chezmoi managed` for `(profile, os_name)` on an empty home, cached per process unless CI_OLD_SUITE=1."""
    key = (profile, os_name)
    if os.environ.get("CI_OLD_SUITE") != "1" and key in _MANAGED_CACHE:
        return list(_MANAGED_CACHE[key])
    env = Env(profile=profile, codex_active=False)
    try:
        args = ("managed", "--override-data", json.dumps({"chezmoi": {"os": os_name}})) if os_name else ("managed",)
        out = env.chezmoi(*args).split()
    finally:
        env.close()
    if os.environ.get("CI_OLD_SUITE") != "1":
        _MANAGED_CACHE[key] = out
    return list(out)


class CodexBlockTest(unittest.TestCase):
    SRC = "dot_codex/modify_private_config.toml.tmpl"
    BLOCK = 'a = 1\n\n# chezmoi:cliproxy-hub:begin\n[model_providers.cliproxy]\nname = "stale"\n# chezmoi:cliproxy-hub:end\n'
    _rendered = {}

    def render(self, profile, enabled=True):
        key = (profile, enabled)
        if os.environ.get("CI_OLD_SUITE") != "1" and key in self._rendered:
            return self._rendered[key]
        env = Env(profile, enabled=enabled)
        try:
            out = env.render(self.SRC)
        finally:
            env.close()
        if os.environ.get("CI_OLD_SUITE") != "1":
            self._rendered[key] = out
        return out

    @on_mac
    def test_personal_adds_block_once_and_keeps_the_rest(self):
        script = self.render("personal")
        base = 'model = "gpt-6"\n\n# BEGIN CHEZMOI AGENT HARNESS MCP\n[mcp_servers.a]\nurl = "x"\n# END CHEZMOI AGENT HARNESS MCP\n\n[projects."/x"]\ntrust_level = "trusted"\n'
        once = run_script(script, base)
        self.assertTrue(without_codex_guard(once).startswith(base))
        self.assertEqual(once.count("chezmoi:cliproxy-hub:begin"), 1)
        self.assertEqual(run_script(script, once), once)
        self.assertNotIn("model_provider", tomllib.loads(once))

    @on_mac
    def test_block_is_replaced_not_duplicated(self):
        out = run_script(self.render("personal"), self.BLOCK)
        self.assertNotIn("stale", out)
        self.assertEqual(out.count("[model_providers.cliproxy]"), 1)

    def test_other_profiles_add_nothing_and_drop_a_stale_block(self):
        script = self.render("axon-work-computer")
        self.assertEqual(without_codex_guard(run_script(script, 'a = 1\n')), 'a = 1\n')
        self.assertEqual(without_codex_guard(run_script(script, self.BLOCK)), 'a = 1\n')

    def test_caveman_strip_still_works(self):
        out = run_script(self.render("axon-work-computer"), '# chezmoi:caveman-style:begin\nx\n# chezmoi:caveman-style:end\nb = 2\n')
        self.assertNotIn("caveman", out)
        self.assertIn("b = 2", out)


class ProfileGateTest(unittest.TestCase):
    def hub_paths(self, profile):
        managed = set(cached_managed(profile))
        # .t3/workflows (personal only) is tests/t3-workflows' to check, not the hub's
        return {p for p in managed if (p == ".t3" or p.startswith(".t3/") or p == CLAUDE_FILE) and not (p == ".t3/workflows" or p.startswith(".t3/workflows/"))}

    def test_only_personal_macos_manages_the_hub_files(self):
        for profile in ("axon-work-computer", "termux"):
            # work manages the settings file in the restricted work mode (WorkModeTest); termux gets no .t3 at all
            self.assertEqual(self.hub_paths(profile), set() if profile == "termux" else {".t3", ".t3/userdata", ".t3/userdata/settings.json"}, profile)
        if DARWIN:
            self.assertEqual(self.hub_paths("personal"), {".t3", ".t3/userdata", ".t3/userdata/settings.json", ".t3/userdata/client-settings.json", CLAUDE_FILE})
        elif sys.platform.startswith("linux"):
            # personal Linux manages the settings file (worktreesDirectory), not the hub's Claude settings file; LinuxSettingsTest runs it.
            # It also manages client-settings.json, the picker hiding for the adapter seat instances (AGENT-41 run 3).
            # The Codex seat homes (AGENT-41 run 4, Slice 2) are the lead and builder trees under ~/.t3/codex-seats, named exactly.
            codex_homes = {".t3/codex-seats"}
            for seat in ("lead", "builder"):
                base = ".t3/codex-seats/" + seat
                codex_homes |= {base, base + "/AGENTS.md", base + "/config.toml", base + "/hooks.json", base + "/seat.lock", base + "/rules",
                                base + "/rules/agent-guard.rules"}
            self.assertEqual(self.hub_paths("personal"), {".t3", ".t3/userdata", ".t3/userdata/settings.json", ".t3/userdata/client-settings.json"} | codex_homes, "personal on Linux")
        else:
            self.assertEqual(self.hub_paths("personal"), set())

    def test_bad_switch_value_fails_the_render(self):
        env = Env()
        env.cfg.write_text("data:\n  profile: personal\n  t3Hub:\n    enabled: maybe\n")
        try:
            with self.assertRaises(AssertionError):
                env.chezmoi("managed")
        finally:
            env.close()


class LinuxSettingsTest(unittest.TestCase):
    """Personal Linux applies the settings script with the hub n/a: worktreesDirectory in the home directory, the window, no hub instance, and the pi instance.

    The chezmoi OS is overridden to linux, so this runs the same on the Mac's CI job.
    """

    _rendered = {}

    def render(self, chezmoi_os="linux", enabled=True, hub_enabled=False):
        key = (chezmoi_os, enabled, hub_enabled)
        if key not in self._rendered:
            env = Env(codex_active=hub_enabled, enabled=enabled, hub_enabled=hub_enabled)
            try:
                data = json.dumps({"chezmoi": {"os": chezmoi_os}})
                home = str(env.home)
                script = env.chezmoi("execute-template", "--override-data", data, stdin=(REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text())
            finally:
                env.close()
            self._rendered[key] = (script, home)
        return self._rendered[key]

    def test_worktrees_go_to_the_home_directory_and_no_hub_instance_appears(self):
        script, home = self.render()
        out = json.loads(run_script(script, FIXTURE))
        self.assertEqual(out["worktreesDirectory"], home + "/t3-worktrees")
        self.assertFalse(set(OURS) & set(out["providerInstances"]))
        self.assertEqual(out["providerInstances"]["codex"], json.loads(FIXTURE)["providerInstances"]["codex"], "the codex instance is left alone without the hub")
        for i in WINDOW_IDS:
            self.assertEqual(out["providerInstances"][i]["config"]["autoCompactWindow"], WINDOWS[i])
        self.assertEqual(out["idleCompaction"], IDLE)
        self.assertNotIn("displayName", out["providerInstances"]["coordinator"])
        self.assertNotIn("usageLimitSources", out)

    @pruned
    def test_the_workflows_switch_is_turned_on_and_a_switched_off_one_is_turned_back_on(self):
        """Personal desktops turn T3's Workflows switch (Settings -> Labs) on, so the approved schedules in ~/.t3/workflows can run."""
        script, _ = self.render()
        self.assertIs(json.loads(run_script(script, FIXTURE))["workflowsEnabled"], True)
        off = json.loads(FIXTURE)
        off["workflowsEnabled"] = False
        self.assertIs(json.loads(run_script(script, json.dumps(off)))["workflowsEnabled"], True)

    def reordered(self, script, **edit):
        """The script's own output as T3 would rewrite it: other key order and indent, same data. edit sets top-level keys first."""
        data = json.loads(run_script(script, FIXTURE))
        data.update(edit)
        return json.dumps(dict(reversed(list(data.items()))), indent=4, ensure_ascii=False)

    @pruned
    def test_same_data_in_another_key_order_comes_back_byte_for_byte(self):
        """T3 rewrites the file in its own key order; when the merge changes nothing as data the input is printed as it is (no chezmoi drift)."""
        script, _ = self.render()
        text = self.reordered(script)
        self.assertNotEqual(text, run_script(script, FIXTURE))
        self.assertEqual(run_script(script, text), text)
        self.assertEqual(run_script(script, text + "\n"), text + "\n")

    def test_a_retired_pi_lead_entry_is_deleted_and_pi_stays(self):
        """pi-lead is retired: an entry left in settings.json by an earlier apply is deleted (it is still owned, no longer wanted); pi is written, every other instance stays."""
        script, _ = self.render()
        data = json.loads(FIXTURE)
        data["providerInstances"]["pi-lead"] = {"driver": "pi", "displayName": "Pi (lead)", "enabled": True, "config": {"binaryPath": "/x/.local/user_scripts/pi_lead.sh"}}
        out = json.loads(run_script(script, json.dumps(data)))["providerInstances"]
        self.assertNotIn("pi-lead", out)
        self.assertEqual(out["pi"], {"driver": "pi", "enabled": True})
        self.assertTrue(set(json.loads(FIXTURE)["providerInstances"]) <= set(out), "an instance the apply does not own was lost")

    def test_the_work_profile_keeps_the_settings_file_but_not_the_wrapper(self):
        """Work manages the T3 settings file (the restricted work mode, WorkModeTest) on either OS, and still no wrapper."""
        for os_name in ("linux", "darwin"):
            managed = cached_managed("axon-work-computer", os_name)
            self.assertEqual([m for m in managed if m.endswith("pi_lead.sh")], [], os_name)
            self.assertEqual([m for m in managed if m.startswith(".t3")], [".t3", ".t3/userdata", ".t3/userdata/settings.json"], os_name)

    def usage_input(self, ids):
        """FIXTURE with a "usageAccess": "allowed" on each instance named in ids that it holds (T3 writes it per instance), and a seat-lead the apply owns."""
        data = json.loads(FIXTURE)
        data["providerInstances"].update(seat_instances("/x"))
        data["providerInstances"].update({"pi": {"driver": "pi", "enabled": True}})
        for i in ids:
            data["providerInstances"][i]["usageAccess"] = "allowed"
        return data

    def test_usage_access_survives_every_instance_the_apply_writes(self):
        """T3 keeps "usageAccess" per instance; an apply replaces whole owned instances and codex, and must never strip it (hub switch on, the codex on-assignment; and off, the restore)."""
        for hub_enabled in (False, True):
            script, _ = self.render(chezmoi_os="darwin" if hub_enabled else "linux", hub_enabled=hub_enabled)
            self.assertEqual(("HUB_MODE='on'" in script), hub_enabled, "the render does not reach the codex on-assignment" if hub_enabled else "hub mode leaked")
            data = self.usage_input(["claudeAgent", "coordinator", "codex", "pi", *[s for s in seat_instances("/x")]])
            out = json.loads(run_script(script, json.dumps(data)))["providerInstances"]
            for i in ("claudeAgent", "coordinator", "codex", "pi", *seat_instances("/x")):
                self.assertEqual(out[i].get("usageAccess"), "allowed", "%s lost usageAccess (hub %s)" % (i, hub_enabled))
            if hub_enabled:
                self.assertEqual(out["codex"]["config"]["setupMode"], "existing", "codex was not reassigned, so the test proves nothing")
            # the second apply on that output is stable: the key is still there
            again = json.loads(run_script(script, json.dumps({"providerInstances": out})))["providerInstances"]
            self.assertTrue(all(again[i].get("usageAccess") == "allowed" for i in ("codex", "seat-lead")))

    def test_the_codex_restore_keeps_usage_access(self):
        """Hub switched off after it was on: codex goes back to the managed original, and keeps "usageAccess"."""
        on_script, _ = self.render(chezmoi_os="darwin", hub_enabled=True)
        off_script = on_script.replace("HUB_MODE='on'", "HUB_MODE='off'")  # same HOME, so the codex binary prefix the restore recognises is the one the on-assignment wrote
        self.assertNotEqual(on_script, off_script)
        data = self.usage_input(["codex"])
        turned_on = run_script(on_script, json.dumps(data))
        self.assertEqual(json.loads(turned_on)["providerInstances"]["codex"]["config"]["setupMode"], "existing")
        restored = json.loads(run_script(off_script, turned_on))["providerInstances"]["codex"]
        self.assertEqual(restored, {"driver": "codex", "enabled": True, "config": {"setupMode": "managed"}, "usageAccess": "allowed"})

    def test_an_instance_without_usage_access_is_given_none(self):
        for hub_enabled in (False, True):
            script, _ = self.render(chezmoi_os="darwin" if hub_enabled else "linux", hub_enabled=hub_enabled)
            data = self.usage_input([])
            data["providerInstances"]["seat-lead"]["usageAccess"] = "allowed"  # one instance has it, the rest do not
            out = json.loads(run_script(script, json.dumps(data)))["providerInstances"]
            self.assertEqual(out["seat-lead"]["usageAccess"], "allowed")
            self.assertEqual([i for i, v in out.items() if "usageAccess" in v], ["seat-lead"])

    def test_the_mac_still_gets_workshop(self):
        script, _ = self.render("darwin")
        self.assertIn("WORKTREES_DIR='%s'" % WORKTREES, script)


class WorkModeTest(unittest.TestCase):
    """The work profile's restricted mode (docs/profiles.md): a small standalone script that owns no provider instance and writes
    only the compaction keys.

    claudeAgent and coordinator keep their autoCompactWindow (the same values as personal), each only when the instance is already
    there, and idleCompaction goes to beforeCacheExpires. It adds no seat-*, no pi, no hub instance, no worktreesDirectory, no
    displayName, no usageLimitSources and no CLAUDE_CODE_FIZZY_GROVE environment entry, and it runs no restore: .t3 was never
    managed on the work profile before, so nothing this script wrote there can need undoing and hub leftovers (a codex instance in
    its hub state, a displayName, a usageLimitSources entry) are not ours to delete - they pass through untouched. Everything else
    passes through byte for byte. The chezmoi OS cannot be faked here, but the work mode has no OS branch, so one run covers it."""

    @classmethod
    def setUpClass(cls):
        env = Env(profile="axon-work-computer", codex_active=False)
        try:
            cls.script = env.chezmoi("execute-template", stdin=(REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text())
        finally:
            env.close()

    def apply(self, stdin):
        assert "Work mode (axon-work-computer)" in self.script and "log_apply" in self.script, "the render is not the work mode"
        assert "WANT=" not in self.script and "worktreesDirectory = $worktrees" not in self.script, "the render is not the standalone work script"
        return run_script(self.script, stdin)

    @pruned
    def test_sets_exactly_the_three_keys_on_a_realistic_file(self):
        before = json.loads(FIXTURE)
        out = json.loads(self.apply(FIXTURE))
        expected = json.loads(json.dumps(before))
        expected["providerInstances"]["claudeAgent"]["config"] = dict(expected["providerInstances"]["claudeAgent"].get("config", {}), autoCompactWindow=WINDOWS["claudeAgent"])
        expected["providerInstances"]["coordinator"]["config"] = dict(expected["providerInstances"]["coordinator"]["config"], autoCompactWindow=WINDOWS["coordinator"])
        expected["idleCompaction"] = IDLE
        self.assertEqual(out, expected)
        self.assertEqual(out["providerInstances"]["claudeAgent"]["config"]["autoCompactWindow"], "300000")
        self.assertEqual(out["providerInstances"]["coordinator"]["config"]["autoCompactWindow"], "200000")

    def test_the_workflows_switch_is_never_written_and_never_changed(self):
        """Workflows must not run on the work computer: the work mode adds no workflowsEnabled and leaves one the person set exactly as it is."""
        self.assertNotIn("workflowsEnabled", json.loads(self.apply(FIXTURE)))
        for value in (True, False):
            data = json.loads(FIXTURE)
            data["workflowsEnabled"] = value
            self.assertIs(json.loads(self.apply(json.dumps(data)))["workflowsEnabled"], value)

    @pruned
    def test_a_present_claude_agent_keeps_its_other_config_fields(self):
        data = json.loads(FIXTURE)
        data["providerInstances"]["claudeAgent"]["config"] = {"launchArgs": "--x", "binaryPath": "/b/claude"}
        inst = json.loads(self.apply(json.dumps(data, indent=2)))["providerInstances"]
        self.assertEqual(inst["claudeAgent"]["config"], {"launchArgs": "--x", "binaryPath": "/b/claude", "autoCompactWindow": WINDOWS["claudeAgent"]})

    @pruned
    def test_an_absent_coordinator_is_not_created(self):
        data = json.loads(FIXTURE)
        del data["providerInstances"]["coordinator"]
        out = json.loads(self.apply(json.dumps(data, indent=2)))
        self.assertNotIn("coordinator", out["providerInstances"])
        self.assertEqual(out["providerInstances"]["claudeAgent"]["config"]["autoCompactWindow"], WINDOWS["claudeAgent"])
        self.assertEqual(json.loads(self.apply('{"a": 1}')), {"a": 1, "idleCompaction": IDLE})

    @pruned
    def test_idle_compaction_on_return_becomes_before_cache_expires(self):
        self.assertEqual(json.loads(FIXTURE)["idleCompaction"], "onReturn")
        self.assertEqual(json.loads(self.apply(FIXTURE))["idleCompaction"], IDLE)
        data = json.loads(FIXTURE)
        del data["idleCompaction"]
        self.assertEqual(json.loads(self.apply(json.dumps(data, indent=2)))["idleCompaction"], IDLE)

    def test_no_seat_pi_hub_worktrees_displayname_usage_or_fizzy_keys_appear(self):
        data = json.loads(FIXTURE)
        data["providerInstances"]["seat-lead"] = {"driver": "claudeAgent", "displayName": "Claude (lead)", "enabled": True,
                                                 "config": {"autoCompactWindow": "999999"}, "environment": [FIZZY]}
        data["providerInstances"]["pi"] = {"driver": "pi", "enabled": False}
        data["usageLimitSources"] = {"cliproxy-hub": {"kind": "cliproxy", "label": "CLIProxy hub", "enabled": True}}
        del data["worktreesDirectory"]
        text = json.dumps(data, indent=2)
        out = json.loads(self.apply(text))
        self.assertNotIn("worktreesDirectory", out)
        self.assertEqual(out["providerInstances"]["seat-lead"], data["providerInstances"]["seat-lead"], "a seat instance is touched")
        self.assertEqual(out["providerInstances"]["pi"], {"driver": "pi", "enabled": False}, "pi is touched")
        self.assertEqual(out["usageLimitSources"], data["usageLimitSources"], "usageLimitSources is touched")
        for i in ("claudeAgent", "coordinator"):
            self.assertNotIn("displayName", out["providerInstances"][i])
            self.assertNotIn("environment", out["providerInstances"][i])
        self.assertEqual(json.dumps(out).count("CLAUDE_CODE_FIZZY_GROVE"), json.dumps(data).count("CLAUDE_CODE_FIZZY_GROVE"), "a FIZZY entry was added or removed")
        self.assertNotIn("seat-", json.dumps({k: v for k, v in out["providerInstances"].items() if k not in data["providerInstances"]}))

    @pruned
    def test_a_hub_leftover_file_keeps_every_leftover_and_gets_the_three_keys(self):
        """The hub-on state: the codex instance stays EXACTLY as the input had it (no restore - the work mode never managed .t3
        before, so the leftovers are not ours to delete), the displayNames, usageLimitSources and secretProviders entries stay,
        and only the three compaction keys are set on top."""
        data = json.loads(FIXTURE)
        inst = data["providerInstances"]
        hub_codex = {"driver": "codex", "enabled": True, "displayName": "Codex",
                     "config": {"setupMode": "existing", "binaryPath": "/opt/codex/bin/codex", "launchArgs": "-c model_provider=cliproxy"}}
        inst["codex"] = hub_codex
        inst["claudeAgent"]["displayName"] = "Claude"
        inst["coordinator"]["displayName"] = "Claude (coordinator)"
        data["usageLimitSources"] = {"cliproxy-hub": {"kind": "cliproxy", "label": "CLIProxy hub",
                                                      "url": HUB_URL, "enabled": True,
                                                      "managementKey": "cpa_x"}}
        data["secretProviders"] = {"onepassword": {"kind": "one_password", "label": "1Password", "config": {"account": "my"}}}
        text = json.dumps(data, indent=2)
        out = json.loads(self.apply(text))
        self.assertEqual(out["providerInstances"]["codex"], hub_codex, "the codex instance was touched")
        for i in ("claudeAgent", "coordinator"):
            self.assertEqual(out["providerInstances"][i]["displayName"], data["providerInstances"][i]["displayName"])
        self.assertEqual(out["usageLimitSources"], data["usageLimitSources"])
        self.assertEqual(out["secretProviders"], data["secretProviders"])
        self.assertEqual(out["providerInstances"]["claudeAgent"]["config"]["autoCompactWindow"], WINDOWS["claudeAgent"])
        self.assertEqual(out["providerInstances"]["coordinator"]["config"]["autoCompactWindow"], WINDOWS["coordinator"])
        self.assertEqual(out["idleCompaction"], IDLE)
        self.assertEqual(out["worktreesDirectory"], data["worktreesDirectory"], "worktreesDirectory is touched")

    @pruned
    def test_a_file_without_hub_leftovers_still_changes_only_the_three_keys(self):
        """Nothing to restore: the codex instance T3 wrote itself (setupMode managed) is left alone, and the diff is the three keys."""
        before = json.loads(FIXTURE)
        self.assertEqual(before["providerInstances"]["codex"], {"driver": "codex", "enabled": True, "config": {"setupMode": "managed"}})
        out = json.loads(self.apply(FIXTURE))
        expected = json.loads(json.dumps(before))
        expected["providerInstances"]["claudeAgent"]["config"] = dict(expected["providerInstances"]["claudeAgent"].get("config", {}), autoCompactWindow=WINDOWS["claudeAgent"])
        expected["providerInstances"]["coordinator"]["config"] = dict(expected["providerInstances"]["coordinator"]["config"], autoCompactWindow=WINDOWS["coordinator"])
        expected["idleCompaction"] = IDLE
        self.assertEqual(out, expected)

    def test_the_output_stays_pretty_and_diffs_only_on_the_changed_lines(self):
        """The work script prints jq's default pretty JSON (the form T3 writes), so over the pretty fixture the apply differs
        from the input only on the changed lines: the idleCompaction value and the two instance blocks gaining their
        autoCompactWindow. No line carrying any other key or value is removed or added."""
        out = self.apply(FIXTURE)
        r = subprocess.run(["jq", "."], input=out, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        self.assertEqual(r.stdout.rstrip("\n"), out.rstrip("\n"))  # the output is jq's own pretty form
        diff = list(difflib.unified_diff(FIXTURE.splitlines(), out.splitlines(), lineterm=""))
        minus = [l[1:] for l in diff if l.startswith("-") and not l.startswith("---")]
        plus = [l[1:] for l in diff if l.startswith("+") and not l.startswith("+++")]
        self.assertIn('  "idleCompaction": "onReturn",', minus)
        self.assertIn('  "idleCompaction": "beforeCacheExpires",', plus)
        self.assertIn('        "autoCompactWindow": "300000"', plus)
        self.assertIn('        "autoCompactWindow": "200000"', plus)
        for line in minus + plus:
            for key in ("driver", "favorites", "worktreesDirectory", "linkedEnvironments", "sidebar",
                        "projectSettingsFolded", "codex", "setupMode", "defaultModelSelection", "instanceId"):
                self.assertNotIn(key, line, line)

    @pruned
    def test_a_second_run_is_idempotent_over_a_hub_leftover_file(self):
        data = json.loads(FIXTURE)
        data["providerInstances"]["codex"] = {"driver": "codex", "enabled": True, "displayName": "Codex",
                                              "config": {"setupMode": "existing", "binaryPath": "/opt/codex/bin/codex"}}
        once = self.apply(json.dumps(data, indent=2))
        self.assertEqual(self.apply(once), once)

    @pruned
    def test_an_input_already_holding_the_values_prints_unchanged(self):
        once = self.apply(FIXTURE)
        self.assertEqual(self.apply(once), once)

    def test_empty_and_non_object_input_print_unchanged(self):
        self.assertEqual(self.apply(""), "")
        self.assertEqual(self.apply("not json"), "not json")
        self.assertEqual(self.apply("[]"), "[]")

    def test_a_non_object_provider_instances_is_refused_unchanged(self):
        """An array or a string where the object should be: the input passes through unchanged, so one apply cannot wipe the file."""
        for bad in ('{"providerInstances": [1, 2], "x": 1}', '{"providerInstances": "oops", "x": 1}'):
            self.assertEqual(self.apply(bad), bad)

    def test_a_non_object_config_is_refused_unchanged(self):
        bad = '{"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "config": "oops"}}}'
        self.assertEqual(self.apply(bad), bad)

    def test_a_multi_value_input_is_refused_unchanged(self):
        """Two JSON values in one file: a guard that judged only the last value has already let the merge drop the first, so the
        input is refused unless it is exactly one JSON object, and passes through byte for byte (both values kept). Empty input is
        refused by the same guard and logged as skipped with the same reason."""
        for bad in ('{"a": 1} {"keep": "me"}', '{} {}', '{"a": 1} {"keep": "me"}\n', '{} {}\n'):
            self.assertEqual(self.apply(bad), bad)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            out = self.apply_logged('{"a": 1} {"keep": "me"}', state)
            self.assertEqual(out, '{"a": 1} {"keep": "me"}')
            record = json.loads(self.logged_lines(state)[0])
            self.assertEqual(record["action"], "skipped")
            self.assertEqual(record["reason"], "input is not a single JSON object")

    def test_a_non_object_instance_is_refused_unchanged(self):
        """An instance entry that is a string, null or false, or a config that is false: refused up front with a clean skip and
        the input unchanged, not through a failing merge (apply_logged asserts nothing reaches stderr)."""
        for bad in ('{"providerInstances": {"claudeAgent": "oops"}}',
                    '{"providerInstances": {"claudeAgent": null}}',
                    '{"providerInstances": {"claudeAgent": false}}',
                    '{"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "config": false}}}'):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                out = self.apply_logged(bad, state)
                self.assertEqual(out, bad)
                record = json.loads(self.logged_lines(state)[0])
                self.assertEqual(record["action"], "skipped")
                self.assertIn(record["reason"], ("an instance is not an object", "an instance config is not an object"), bad)

    ALLOWED_PATHS = [["idleCompaction"],
                     ["providerInstances", "claudeAgent", "config", "autoCompactWindow"],
                     ["providerInstances", "coordinator", "config", "autoCompactWindow"]]
    ALLOWED_KEYS = {"idleCompaction", "claudeAgent.autoCompactWindow", "coordinator.autoCompactWindow"}

    @classmethod
    def strip_allowed(cls, doc):
        """The test's own check, independent of the script's post-condition: delete the three allowed paths, then an empty config
        object under a provider instance (the merge creates one only to hold a compaction key), and return what must be equal."""
        doc = copy.deepcopy(doc)

        def delpath(d, path):
            if isinstance(d, dict) and path[0] in d:
                if len(path) == 1:
                    del d[path[0]]
                else:
                    delpath(d[path[0]], path[1:])

        for path in cls.ALLOWED_PATHS:
            delpath(doc, path)
        instances = doc.get("providerInstances")
        if isinstance(instances, dict):
            for inst in instances.values():
                if isinstance(inst, dict) and inst.get("config") == {}:
                    del inst["config"]
        return doc

    def corpus(self):
        """Input shapes: the bad ones the guards name, the ones only the post-condition can catch, and the good ones that must
        still write. Shapes may be str or bytes (the invalid-UTF-8 shape is bytes: it has no valid UTF-8 spelling)."""
        f = json.loads(FIXTURE)
        set_vals = json.loads(json.dumps(f))
        set_vals["providerInstances"]["claudeAgent"].setdefault("config", {})["autoCompactWindow"] = WINDOWS["claudeAgent"]
        set_vals["providerInstances"]["coordinator"]["config"]["autoCompactWindow"] = WINDOWS["coordinator"]
        set_vals["idleCompaction"] = IDLE
        only_claude = {"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "enabled": True}}}
        only_coord = {"providerInstances": {"coordinator": {"driver": "claudeAgent", "enabled": True, "config": {"launchArgs": "--x"}}}}
        leftovers = json.loads(json.dumps(f))
        leftovers["providerInstances"]["codex"] = {"driver": "codex", "displayName": "Codex (hub)", "enabled": True,
                                                   "config": {"setupMode": "managed"}}
        leftovers["providerInstances"]["seat-lead"] = {"driver": "claudeAgent", "displayName": "Claude (lead)", "enabled": True}
        leftovers["usageLimitSources"] = {"cliproxy-hub": {"kind": "cliproxy", "label": "hub", "enabled": True}}
        deep = current = {}
        for _ in range(300):
            current["a"] = {}
            current = current["a"]
        return [
            "", "   ", "\n", "not json", "[]", '"x"', "42", "null", "true", "{}",
            '{"a": NaN, "keep": 1}', json.dumps(deep),
            '{"a": "x"}\x00\n', '{"a": "x"}\x00',
            '{"providerInstances": false}', '{"providerInstances": null}', '{"providerInstances": 0}',
            '{"providerInstances": ""}', '{"providerInstances": []}', '{"providerInstances": "x"}', '{"providerInstances": 3.5}',
            '{"providerInstances": {"claudeAgent": false}}', '{"providerInstances": {"claudeAgent": null}}',
            '{"providerInstances": {"claudeAgent": 0}}', '{"providerInstances": {"claudeAgent": ""}}',
            '{"providerInstances": {"claudeAgent": []}}', '{"providerInstances": {"claudeAgent": "x"}}',
            '{"providerInstances": {"claudeAgent": {"driver": "c", "config": false}}}',
            '{"providerInstances": {"claudeAgent": {"driver": "c", "config": null}}}',
            '{"providerInstances": {"claudeAgent": {"driver": "c", "config": 0}}}',
            '{"providerInstances": {"claudeAgent": {"driver": "c", "config": ""}}}',
            '{"providerInstances": {"claudeAgent": {"driver": "c", "config": []}}}',
            '{"providerInstances": {"claudeAgent": {"driver": "c", "config": "x"}}}',
            '{"a": 1} {"keep": "me"}', '{} {}', '{"a":1,"a":2}',
            '{"x":{"a":1,"a":2},"providerInstances":{}}',  # a duplicate nested in an object
            b'{"s":"\xff\xfe","providerInstances":{}}',  # not valid UTF-8: jq would rewrite the bytes to U+FFFD
            b'{"s":"\xf4\x90\x80\x80","providerInstances":{}}',  # above U+10FFFF: macOS iconv accepts it, jq still rewrites
            b'{"s":"\xf8\x88\x80\x80\x80","providerInstances":{}}',  # old 5-byte form
            b'{"s":"\xfc\x84\x80\x80\x80\x80","providerInstances":{}}',  # old 6-byte form
            b'{"s":"\xed\xa0\x80","providerInstances":{}}',  # lone surrogate
            b'{"s":"\xf4\xbf\xbf\xbf","providerInstances":{}}',  # F4 BF BF BF: raw BF bytes a byte-count guard miscounts
            '{"a":{"b":1},"providerInstances":{"a":{"b":2}}}',  # a name repeated at different levels is NOT a duplicate
            '{"s":"\ufffd","providerInstances":{}}',  # a real U+FFFD, raw, is valid and must still merge
            '{"s":"\\ufffd","providerInstances":{}}',  # so is the \ufffd escape, which jq decodes to the raw character
            '{"s":"\\u00bf","e":"\\uFFFD","providerInstances":{}}',  # other escapes and any hex case must not be refused
            '{"providerInstances": {"claudeAgent": {"config": {}}}}',
            '{"idleCompaction": "onReturn"}',
            FIXTURE, json.dumps(set_vals, indent=2), json.dumps(only_claude), json.dumps(only_coord),
            json.dumps(leftovers, indent=2),
        ]

    def test_no_input_shape_loses_data(self):
        """Every input shape in the corpus ends in exactly one of two ways: the input comes back byte for byte with the log saying
        skipped or unchanged, or the log says proposed and the output differs from the input only at the three allowed paths (checked
        here by deleting those paths from both documents, independently of the script's own post-condition). Nothing reaches
        stderr, and a proposed log names only allowed keys."""
        for shape in self.corpus():
            with self.subTest(shape=shape[:40]):
                with tempfile.TemporaryDirectory() as tmp:
                    state = Path(tmp)
                    binary = isinstance(shape, bytes)
                    r = subprocess.run(["sh", "-c", self.script], input=shape, capture_output=True, text=not binary, timeout=30,
                                       env=dict(os.environ, HOME=str(state), XDG_STATE_HOME=str(state / "state"), CHEZMOI_COMMAND="apply"))
                    self.assertEqual(r.returncode, 0, shape[:80])
                    self.assertEqual(r.stderr, b"" if binary else "", shape[:80])
                    lines = self.logged_lines(state)
                    self.assertEqual(len(lines), 1, shape[:80])
                    record = json.loads(lines[0])
                    if r.stdout == shape:
                        self.assertIn(record["action"], ("skipped", "unchanged"), shape[:80])
                    else:
                        self.assertEqual(record["action"], "proposed", shape[:80])
                        self.assertTrue(set(record["keys"]) <= self.ALLOWED_KEYS, shape[:80])
                        self.assertEqual(self.strip_allowed(json.loads(shape)), self.strip_allowed(json.loads(r.stdout)), shape[:80])

    def test_the_utf8_and_duplicate_key_guards_refuse_before_the_merge(self):
        """The two byte-level guards refuse before jq can rewrite anything: input that is not valid UTF-8 (jq would replace every
        invalid byte with U+FFFD - including sequences macOS iconv wrongly accepts, like code points above U+10FFFF and old
        5/6-byte forms, which is why the U+FFFD-count guard exists beside iconv) and input holding duplicate keys (a write
collapses {"a":1,"a":2} to {"a":2,...} and the first
        value's bytes are gone) come back byte for byte, logged skipped with their own reason, nothing on stderr - so removing
        either guard fails here, because the post-condition alone would pass the UTF-8 case and refuse the duplicate case only
        with the generic reason. A name repeated at different levels is not a duplicate and is still merged."""
        for shape, reason in ((b'{"s":"\xff\xfe","providerInstances":{}}', "input is not valid UTF-8"),
                              (b'{"s":"\xf4\x90\x80\x80","providerInstances":{}}', "input is not valid UTF-8"),
                              (b'{"s":"\xf4\xbf\xbf\xbf","providerInstances":{}}', "input is not valid UTF-8"),
                              (b'{"s":"\xf8\x88\x80\x80\x80","providerInstances":{}}', "input is not valid UTF-8"),
                              (b'{"s":"\xed\xa0\x80","providerInstances":{}}', "input is not valid UTF-8"),
                              ('{"a":1,"a":2,"providerInstances":{}}', "input has duplicate keys"),
                              ('{"x":{"a":1,"a":2},"providerInstances":{}}', "input has duplicate keys"),
                              ('{"a":[{"k":1,"k":2}],"providerInstances":{}}', "input has duplicate keys")):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                binary = isinstance(shape, bytes)
                r = subprocess.run(["sh", "-c", self.script], input=shape, capture_output=True, text=not binary, timeout=30,
                                   env=dict(os.environ, HOME=str(state), XDG_STATE_HOME=str(state / "state"), CHEZMOI_COMMAND="apply"))
                self.assertEqual(r.returncode, 0, reason)
                self.assertEqual(r.stderr, b"" if binary else "", reason)
                self.assertEqual(r.stdout, shape, reason)
                record = json.loads(self.logged_lines(state)[0])
                self.assertEqual((record["action"], record["reason"]), ("skipped", reason), reason)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            shape = '{"a":{"b":1},"providerInstances":{"a":{"b":2}}}'
            r = subprocess.run(["sh", "-c", self.script], input=shape, capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, HOME=str(state), XDG_STATE_HOME=str(state / "state"), CHEZMOI_COMMAND="apply"))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stderr, "", r.stderr)
            self.assertNotEqual(r.stdout, shape, "a name repeated at different levels was refused as a duplicate")
            self.assertEqual(json.loads(self.logged_lines(state)[0])["action"], "proposed")

    def run_with_command(self, stdin, command, args, state, state_home=None):
        """Run the rendered script with CHEZMOI_COMMAND and CHEZMOI_ARGS set by hand, the way chezmoi sets them (CHEZMOI_ARGS holds
        the program name and all arguments joined by spaces), with HOME and XDG_STATE_HOME in the scratch dir."""
        env = dict(os.environ, HOME=str(state), XDG_STATE_HOME=str(state_home or (state / "state")))
        if command is not None:
            env["CHEZMOI_COMMAND"] = command
        if args is not None:
            env["CHEZMOI_ARGS"] = args
        return subprocess.run(["sh", "-c", self.script], input=stdin, capture_output=True, text=True, timeout=30, env=env)

    def test_the_inverted_gate_logs_every_writing_command_and_the_word_is_proposed(self):
        """The gate is inverted: apply, update, init and edit each log one line naming their command, with the action proposed (the
        script cannot see whether chezmoi wrote the file); --dry-run=false logs too. A dry run in any spelling - --dry-run,
        --dry-run=true, --dry-run=1, -n, -vn, a global -n before the subcommand, update -n - logs nothing, a -- word ends the scan
        (apply -- -n logs), the read-only commands and a direct run log nothing, and a read-only log file or a state path that is
        a regular file leaves stdout exact, exit 0 and nothing on stderr."""
        for command in ("apply", "update", "init", "edit"):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                out = self.run_with_command(FIXTURE, command, "chezmoi " + command, state)
                self.assertEqual(out.returncode, 0, command)
                self.assertEqual(out.stderr, "", command)
                lines = self.logged_lines(state)
                self.assertEqual(len(lines), 1, command)
                record = json.loads(lines[0])
                self.assertEqual(record["command"], command, command)
                self.assertEqual(record["action"], "proposed", command)
        for command, args in (("apply", "chezmoi apply --dry-run=false"), ("apply", "chezmoi apply -- -n"),
                              ("apply", "chezmoi apply -n=false"), ("apply", "chezmoi apply -j4")):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                out = self.run_with_command(FIXTURE, command, args, state)
                self.assertEqual(out.returncode, 0, args)
                self.assertEqual(len(self.logged_lines(state)), 1, args)
                self.assertEqual(json.loads(self.logged_lines(state)[0])["command"], "apply", args)
        for command, args in (("apply", "chezmoi apply --dry-run"), ("apply", "chezmoi apply --dry-run=true"),
                              ("apply", "chezmoi apply --dry-run=1"), ("apply", "chezmoi apply -n"),
                              ("apply", "chezmoi apply -vn"), ("apply", "chezmoi -n apply"),
                              ("apply", "chezmoi apply -n=true"), ("apply", "chezmoi apply -n=1"),
                              ("apply", "chezmoi apply -vn=true"),
                              ("update", "chezmoi update -n"), ("diff", "chezmoi diff"), ("status", "chezmoi status"),
                              ("cat", "chezmoi cat"), ("verify", "chezmoi verify"), ("dump", "chezmoi dump"),
                              ("archive", "chezmoi archive"), ("merge", "chezmoi merge"), (None, None)):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                out = self.run_with_command(FIXTURE, command, args, state)
                self.assertEqual(out.returncode, 0, args)
                self.assertEqual(out.stderr, "", args)
                self.assertEqual(json.loads(out.stdout)["idleCompaction"], IDLE, args)
                self.assertFalse((state / "state/t3-settings/log.jsonl").exists(), args)
        # a read-only log.jsonl: the second run's stdout is byte for byte the first output, exit 0, nothing on stderr, no new line
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            first = self.run_with_command(FIXTURE, "apply", "chezmoi apply", state).stdout
            log = state / "state/t3-settings/log.jsonl"
            log.chmod(0o444)
            out = self.run_with_command(first, "apply", "chezmoi apply", state)
            self.assertEqual(out.returncode, 0)
            self.assertEqual(out.stderr, "")
            self.assertEqual(out.stdout, first)
            self.assertEqual(len(self.logged_lines(state)), 1)
            log.chmod(0o644)
        # a state path that is a regular file: same stdout as a control run with a writable state dir, nothing on stderr
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            control = self.run_with_command(FIXTURE, "apply", "chezmoi apply", state).stdout
            blocked = Path(tmp) / "blocked"
            blocked.write_text("not a directory")
            out = self.run_with_command(FIXTURE, "apply", "chezmoi apply", state, state_home=blocked)
            self.assertEqual(out.returncode, 0)
            self.assertEqual(out.stderr, "")
            self.assertEqual(out.stdout, control)

    def test_the_trailing_newline_follows_the_input(self):
        """The output ends with a newline exactly when the input does (jq . always adds one; the script re-applies the input's),
        so changing the code to always or never add one fails here."""
        self.assertFalse(FIXTURE.endswith("\n"))
        self.assertFalse(self.apply(FIXTURE).endswith("\n"))
        self.assertTrue(self.apply(FIXTURE + "\n").endswith("\n"))

    def test_the_helpers_never_touch_the_real_home_log(self):
        """run_script and apply_logged run with a scratch HOME and state dir: a test run neither creates nor appends to the real
        user's apply log."""
        real_log = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "t3-settings" / "log.jsonl"
        before = real_log.read_text() if real_log.exists() else ""
        self.apply_logged(FIXTURE, Path(tempfile.mkdtemp()))
        run_script(self.script, FIXTURE)
        after = real_log.read_text() if real_log.exists() else ""
        self.assertEqual(before, after)

    def test_the_corpus_would_catch_a_broken_post_condition(self):
        """Mutation check that test_no_input_shape_loses_data exercises the post-condition: with the post-condition's skip forced
        off (the simplest honest mutant - `if false; then` in place of its ok test), a shape the guards let through but the merge
        corrupts (a NaN value, which jq reprints as null) reaches the output changed, and the corpus check - output equal to the
        input once the allowed paths are deleted from both documents - fails on it."""
        mutant = self.script.replace('if [ "$ok" != "true" ]; then', 'if false; then')
        self.assertNotEqual(mutant, self.script, "the post-condition's ok test was not found")
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            r = subprocess.run(["sh", "-c", mutant], input='{"a": NaN, "keep": 1}', capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, HOME=str(state), XDG_STATE_HOME=str(state / "state"), CHEZMOI_COMMAND="apply"))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotEqual(r.stdout, '{"a": NaN, "keep": 1}', "the mutant printed the input unchanged")
            with self.assertRaises(AssertionError):
                self.assertEqual(self.strip_allowed(json.loads('{"a": NaN, "keep": 1}')),
                                 self.strip_allowed(json.loads(r.stdout)), "the corpus check passed on a corrupted output")

        # A second injected fault: the merge itself deletes a non-allowed key. With the post-condition intact the script refuses
        # the wrong merge (output byte for byte, logged skipped); with the post-condition also forced off the corruption reaches
        # stdout, and the corpus check fails on it.
        wrong_merge = self.script.replace("  | $new, $log'", "  | ($new | del(.theme)), $log'")
        self.assertNotEqual(wrong_merge, self.script, "the merge's emit line was not found")
        for script, expect_input_back in ((wrong_merge, True), (wrong_merge.replace('if [ "$ok" != "true" ]; then', 'if false; then'), False)):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                r = subprocess.run(["sh", "-c", script], input='{"theme": "dark", "keep": 1}', capture_output=True, text=True,
                                   timeout=30,
                                   env=dict(os.environ, HOME=str(state), XDG_STATE_HOME=str(state / "state"), CHEZMOI_COMMAND="apply"))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stderr, "", r.stderr)
                if expect_input_back:
                    self.assertEqual(r.stdout, '{"theme": "dark", "keep": 1}', "the post-condition did not refuse the wrong merge")
                    self.assertEqual(json.loads(self.logged_lines(state)[0])["action"], "skipped")
                else:
                    self.assertNotEqual(r.stdout, '{"theme": "dark", "keep": 1}', "the corruption did not reach stdout")
                    with self.assertRaises(AssertionError):
                        self.assertEqual(self.strip_allowed(json.loads('{"theme": "dark", "keep": 1}')),
                                         self.strip_allowed(json.loads(r.stdout)), "the corpus check passed on a corrupted output")

    def test_the_work_literals_equal_the_personal_ones(self):
        """The work branch duplicates the personal body's two literals (the personal body must stay byte for byte what main has,
        so the work branch cannot read the values from there); this test keeps the copies equal."""
        personal = self.render_personal(REPO, "darwin")
        for name in ("AUTO_COMPACT_WINDOWS=", "IDLE_COMPACTION="):
            w = [line for line in self.script.splitlines() if line.startswith(name)]
            p = [line for line in personal.splitlines() if line.startswith(name)]
            self.assertEqual(len(w), 1, name)
            self.assertEqual(len(p), 1, name)
            self.assertEqual(w[0], p[0], name)

    def apply_logged(self, stdin, state):
        """Run the rendered script as a real apply (CHEZMOI_COMMAND=apply, as chezmoi sets it) with HOME and XDG_STATE_HOME in the
        scratch dir, so the log line lands there. No path may print to stderr: every refusal happens up front, before the merge
        can fail."""
        r = subprocess.run(["sh", "-c", self.script], input=stdin, capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HOME=str(state), XDG_STATE_HOME=str(state / "state"),
                                    CHEZMOI_COMMAND="apply", CHEZMOI_ARGS="chezmoi apply"))
        assert r.returncode == 0, r.stderr
        assert r.stderr == "", r.stderr
        return r.stdout

    # Sentinels planted in an input file: file content that must never reach the log, whether the merge keeps it or deletes it.
    SENTINELS = ("sentinel-display-name", "https://sentinel.example/url", "sentinel-account", "cpa_sentinel-key", "sentinel-launch-arg")

    def logged_lines(self, state):
        return (state / "state/t3-settings/log.jsonl").read_text().splitlines()

    def test_the_apply_leaves_one_json_log_line_with_keys_and_values_only(self):
        """Design principle 14: one line per run - proposed with the compaction keys that changed and their new values, skipped with a
        reason - and no file content in it: sentinels planted in the input (a kept displayName, a kept usage source with its URL, a
        kept 1Password account, a management key, a launchArgs value) appear nowhere, and no removed: or restored: key is ever
        named because the work mode removes and restores nothing. A second run of the same input logs unchanged."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            data = json.loads(FIXTURE)
            data["providerInstances"]["claudeAgent"]["displayName"] = "sentinel-display-name"
            data["providerInstances"]["claudeAgent"]["config"] = {"launchArgs": "sentinel-launch-arg"}
            data["usageLimitSources"] = {"cliproxy-hub": {"kind": "cliproxy", "label": "CLIProxy hub",
                                                          "url": HUB_URL, "enabled": True,
                                                          "managementKey": "cpa_sentinel-key"},
                                          "sentinel-hub": {"kind": "cliproxy", "label": "sentinel", "enabled": True,
                                                           "url": "https://sentinel.example/url"}}
            data["secretProviders"] = {"onepassword": {"kind": "one_password", "label": "1Password",
                                                       "config": {"account": "sentinel-account"}}}
            out = self.apply_logged(json.dumps(data, indent=2), state)
            lines = self.logged_lines(state)
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["mode"], "work")
            self.assertEqual(record["command"], "apply")
            self.assertEqual(record["action"], "proposed")
            self.assertEqual(record["keys"], ["idleCompaction", "claudeAgent.autoCompactWindow", "coordinator.autoCompactWindow"])
            self.assertEqual(record["values"], {"idleCompaction": IDLE,
                                                "claudeAgent.autoCompactWindow": WINDOWS["claudeAgent"],
                                                "coordinator.autoCompactWindow": WINDOWS["coordinator"]})
            self.assertIn("utc", record)
            for sentinel in self.SENTINELS:
                for line in lines:
                    self.assertNotIn(sentinel, line)
            self.apply_logged('{"providerInstances": [1]}', state)
            skipped = json.loads(self.logged_lines(state)[1])
            self.assertEqual((skipped["action"], skipped["reason"]), ("skipped", "providerInstances is not an object"))
            self.apply_logged(out, state)  # the first output already holds the values
            self.assertEqual(json.loads(self.logged_lines(state)[2])["action"], "unchanged")

    def test_the_log_names_only_the_compaction_keys_when_hub_leftovers_are_present(self):
        """A hub-leftover file: the leftovers are kept, so the log names the three compaction keys and nothing else - no
        removed:displayName, no removed:usageLimitSources, no restored:codex."""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            data = json.loads(FIXTURE)
            inst = data["providerInstances"]
            inst["codex"] = {"driver": "codex", "enabled": True, "displayName": "Codex",
                             "config": {"setupMode": "existing", "binaryPath": "/opt/codex/bin/codex"}}
            inst["claudeAgent"]["displayName"] = "Claude"
            data["usageLimitSources"] = {"cliproxy-hub": {"kind": "cliproxy", "label": "CLIProxy hub", "enabled": True}}
            self.apply_logged(json.dumps(data, indent=2), state)
            lines = self.logged_lines(state)
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["action"], "proposed")
            self.assertEqual(record["keys"], ["idleCompaction", "claudeAgent.autoCompactWindow", "coordinator.autoCompactWindow"])
            self.assertEqual(record["values"], {"idleCompaction": IDLE,
                                                "claudeAgent.autoCompactWindow": WINDOWS["claudeAgent"],
                                                "coordinator.autoCompactWindow": WINDOWS["coordinator"]})
            for name in ("removed:", "restored:", "Codex", "cliproxy"):
                self.assertNotIn(name, lines[0])


    _renders = {}  # (source, os) -> the personal render; the two merge-base tests share them (see render_personal)
    _base_dir = None
    _home = None

    @classmethod
    def render_personal(cls, source, os_name):
        """Render the template from `source` for the personal profile with the hub off, pretending to be os_name, in an empty home.
        A render depends only on the source, the OS and that empty home (the same for every call, so a head and a base render are comparable),
        so each (source, OS) pair is rendered once however many tests ask for it."""
        key = (str(source), os_name)
        if key not in cls._renders:
            if cls._home is None:
                cls._home = Path(tempfile.mkdtemp()) / "home"
                cls._home.mkdir()
                cls.addClassCleanup(shutil.rmtree, cls._home.parent, ignore_errors=True)
            home = cls._home
            with tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "c.yaml"
                cfg.write_text("""data:
  profile: personal
  hub:
    enabled: false
""")
                folder = Path(source) / "dot_t3/private_userdata"
                # The merge base may be older than the rename to modify_private_settings.json.tmpl (the file mode fix): take whichever name it has.
                tpl = next(f for f in (folder / "modify_private_settings.json.tmpl", folder / "modify_settings.json.tmpl") if f.exists()).read_text()
                src = source_slice.source_for(tpl) if Path(source) == REPO else source
                r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml",
                                    "--destination", str(home), "execute-template", "--override-data",
                                    json.dumps({"chezmoi": {"os": os_name}})],
                                   input=tpl,
                                   capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=str(home)))
                assert r.returncode == 0, r.stderr
            cls._renders[key] = r.stdout
        return cls._renders[key]

    def merge_base_source(self):
        """A scratch copy of origin/main's source tree, for rendering the merge-base template; one copy for both tests. Skips when origin/main is absent."""
        r = subprocess.run(["git", "rev-parse", "--verify", "origin/main"], cwd=REPO, capture_output=True)
        if r.returncode:
            self.skipTest("origin/main is not available")
        if WorkModeTest._base_dir is None:
            base = Path(tempfile.mkdtemp()) / "base"
            base.mkdir()
            WorkModeTest.addClassCleanup(shutil.rmtree, base.parent, ignore_errors=True)  # the cache is WorkModeTest's: any class that asks for it must not delete it early
            subprocess.run("git -C " + str(REPO) + " archive origin/main | tar -x -C " + str(base), shell=True, check=True)
            policy = base / "dot_local/share/agent-harness/seats/seats.json"  # the base is off on both sides of every flags-off comparison
            data = json.loads(policy.read_text(encoding="utf-8"))
            data["t3_adapters"]["codex"]["enabled"] = False
            policy.write_text(json.dumps(data, indent=2), encoding="utf-8")
            WorkModeTest._base_dir = base
        return WorkModeTest._base_dir

    @staticmethod
    def without_workflows_switch(script):
        """The personal script minus the one line that turns T3's workflows switch on: that line is the change this guard knew was coming (the work mode never writes it)."""
        script = script.replace("\n  | .workflowsEnabled = true", "")
        # and the usageAccess carry-over (keep), the other change this guard knows about: put the merge base's three whole-instance writes back
        script = re.sub(r"(?m)^  def keep\(\$before\):.*\n", "", script)
        script = script.replace(".[$id] = ($want[$id] + keep(.[$id]))", ".[$id] = $want[$id]")
        script = script.replace("= ($original + keep(.providerInstances.codex))", "= $original")
        script = script.replace("= ({driver:", "= {driver:").replace("binaryPath: $bin}} + keep(.providerInstances.codex))", "binaryPath: $bin}}")
        # and the retired pi-lead instance (the merge base still wants it; OWNED keeps its id so an apply deletes a deployed entry)
        script = re.sub(r'"pi-lead":\{"config":\{"binaryPath":"[^"]*"\},"displayName":"Pi \(lead\)","driver":"pi","enabled":true\},', "", script)
        # and the judge instance (claude-judge, personal Linux): the head wants it, the merge base does not yet
        script = re.sub(r'"claude-judge":\{"config":\{"launchArgs":"[^"]*"\},"displayName":"Claude \(judge\)","driver":"claudeAgent","enabled":true\},', "", script)
        return script

    @staticmethod
    def outcome(done):
        """(return code, stdout, stderr) of a personal run, with the workflows switch the personal merge adds and the retired pi-lead instance taken out of a JSON answer."""
        try:
            out = json.loads(done.stdout)
            out.pop("workflowsEnabled", None)
            if isinstance(out.get("providerInstances"), dict):
                out["providerInstances"].pop("pi-lead", None)  # the merge base still writes the retired instance
                out["providerInstances"].pop("claude-judge", None)  # the merge base does not write the judge yet
        except (ValueError, AttributeError):
            out = done.stdout
        return done.returncode, out, done.stderr

    @staticmethod
    def owned_ids(script):
        """The ids on a personal script's OWNED= line."""
        return json.loads(re.search(r"(?m)^OWNED='(.*)'$", script).group(1))

    def test_personal_ownership_matches_the_adapter_policy(self):
        """Check the actual seat IDs even when origin/main is absent or already owns them."""
        adapters = json.loads((REPO / "dot_local/share/agent-harness/seats/seats.json").read_text())["t3_adapters"]
        for os_name in ("darwin", "linux"):
            with self.subTest(os=os_name):
                owned = self.owned_ids(self.render_personal(REPO, os_name))
                actual = [name for name in owned if is_adapter_shaped(name)]
                # Test-edit (AGENT-41 run 4, Slice 2): codex owns its seat-<seat>-codex instance and its legacy codex-seat-<seat> id.
                expected = adapter_ids(adapters, SeatInstanceFlagTest.SEATS, os_name)
                self.assertCountEqual(actual, expected)

    def run_personal_over_malformed(self, script, bad='{"usageLimitSources": "x"}'):
        """Run a personal script over a malformed section and return the result."""
        return subprocess.run(["sh", "-c", script], input=bad, capture_output=True, text=True,
                              timeout=30, env=dict(os.environ, HOME="/nonexistent-home-for-test"))

    def test_the_personal_renders_match_the_merge_base(self):
        """Compare the personal scripts including OWNED, and their handling of malformed input."""
        base = self.merge_base_source()
        for os_name in ("darwin", "linux"):
            head = self.render_personal(REPO, os_name)
            base_script = self.render_personal(base, os_name)
            self.assertIn("WANT=", head, os_name)  # sanity: this is the unrestricted personal script
            self.assertNotIn("Work mode (axon-work-computer)", head, os_name)
            marker = "\nset -eu\n"
            head_body = head[head.index(marker) + 1:]
            base_body = base_script[base_script.index(marker) + 1:]
            # Before merge, main lacks both Linux IDs. After merge, main already owns both.
            # In either case, keep every other ID and compare the rest of the script as before.
            block = json.loads((REPO / "dot_local/share/agent-harness/seats/seats.json").read_text(encoding="utf-8"))["t3_adapters"]
            listed = block["codex"]["seats"]
            expected = {instance_of(block, "codex", s) for s in listed} if os_name == "linux" else set()
            judge = {"claude-judge"} if os_name == "linux" else set()  # personal Linux only; absent from main before merge
            base_owned, head_owned = set(self.owned_ids(base_script)), set(self.owned_ids(head))
            self.assertIn(base_owned & expected, (set(), expected), os_name)
            self.assertIn(base_owned & judge, (set(), judge), os_name)
            self.assertEqual(head_owned, base_owned | expected | judge, os_name)
            drop_owned = lambda body: re.sub(r"(?m)^OWNED='.*'\n", "", body)
            self.assertEqual(self.without_workflows_switch(drop_owned(head_body)), self.without_workflows_switch(drop_owned(base_body)), os_name)
            r = self.run_personal_over_malformed(head)
            base_r = self.run_personal_over_malformed(base_script)
            self.assertEqual(self.outcome(r), self.outcome(base_r), os_name)

    def test_the_personal_stderr_matches_the_merge_base_on_a_malformed_section(self):
        """The personal script over a malformed section prints exactly what the merge base printed: over a bad usageLimitSources
        both run to completion with nothing on stderr, and over a string providerInstances both fail with the same jq error."""
        base = self.merge_base_source()
        for os_name in ("darwin", "linux"):
            for bad in ('{"usageLimitSources": "x"}', '{"providerInstances": "x"}'):
                outs = [self.run_personal_over_malformed(self.render_personal(source, os_name), bad) for source in (REPO, base)]
                self.assertEqual(self.outcome(outs[0]), self.outcome(outs[1]), os_name)
            r = self.run_personal_over_malformed(self.render_personal(REPO, os_name), '{"providerInstances": "x"}')
            self.assertIn("jq: error", r.stderr, os_name)

    def test_the_ignore_list_for_work_vs_personal(self):
        """Work manages .t3 (the settings file) but not the hub's Claude settings file; personal macOS manages both (the hub's
        Claude settings file is gated to macOS, so personal Linux manages only .t3); termux neither."""
        for profile, expect_t3, expect_claude in (("axon-work-computer", True, False), ("personal", True, DARWIN), ("termux", False, False)):
            managed = set(cached_managed(profile))
            t3 = {m for m in managed if m == ".t3" or m.startswith(".t3/")}
            self.assertEqual(bool(t3), expect_t3, profile)
            self.assertEqual((CLAUDE_FILE in managed), expect_claude, profile)


# --- agent seat instances, the per-seat settings files, the shared MCP file and the reader helper ---

WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}
# The skills each seat keeps (restated; the template holds the same lists and the reasons for them).
KEEP = {
    "coordinator": {"auditing-obligations", "correcting-repeated-mistakes", "deriving-readable-docs", "hindsight-memory", "no-ai-slop", "omarchy", "running-a-design-trial", "using-shartifacts"},
    "lead": {"auditing-obligations", "correcting-repeated-mistakes", "creating-formal-verification", "deriving-readable-docs", "hill-climb", "hindsight-memory", "no-ai-slop", "omarchy", "reading-review", "research-method", "running-a-design-trial", "statechart", "using-shartifacts"},
    "builder": {"correcting-repeated-mistakes", "creating-formal-verification", "deriving-readable-docs", "hill-climb", "hindsight-memory", "no-ai-slop", "omarchy", "research-method", "statechart", "systematic-debugging"},
    "planner": {"correcting-repeated-mistakes", "designing-the-smallest-version", "hindsight-memory", "no-ai-slop", "research-method"},
    "reviewer": {"correcting-repeated-mistakes", "designing-the-smallest-version", "hindsight-memory", "review-plans", "reviewing-prs"},
    "computer": {"correcting-repeated-mistakes", "hindsight-memory", "using-browse", "using-computer"},
    "scout": {"correcting-repeated-mistakes", "hindsight-memory"},
}
for _seat in ("lead", "builder"):  # the seats that drive PRs also keep the review-bot loop and reviewing-prs, which its last step runs
    KEEP[_seat] = KEEP[_seat] | {"reviewing-prs", "triaging-automated-review"}
# The tools every seat file but the homelab chat seat's denies (restated from .chezmoitemplates/fleet_seat). The coordinator lost them in dotfiles#807 and the lead in ask #1549 (no session of either called one).
UNUSED_TOOLS = {"ListAgents", "ReportFindings", "ScheduleWakeup", "Workflow"}
UNUSED_TOOL_SEATS = {"lead", "coordinator", "builder", "planner", "reviewer", "computer", "scout"}
# What the scout seat file denies on top of the four tools above: the tools that write files or start or change work (restated from .chezmoitemplates/fleet_seat). Bash stays: searching runs through it.
SCOUT_DENY = ["Edit", "Write", "NotebookEdit", "EnterWorktree", "ExitWorktree", "CronCreate", "CronDelete", "SendMessage", "TaskStop", "DesignSync", "mcp__t3-code"]
# What the coordinator seat file denies on top of the four tools above: it changes no file (decision #6154). It keeps task_status and task_cancel: its seat text tracks and stops its delegates with them.
# AskUserQuestion is denied: playbook rule 8c5b8ab2 says the coordinator never uses the question tool (it blocks every inbox event); asks go through the ledger.
COORDINATOR_DENY = ["AskUserQuestion", "Edit", "Write"]
# What the coordinator keeps of the tools its measured window never called.
COORDINATOR_KEEPS = ["Agent", "Read", "Skill", "mcp__t3-code__request_secret", "mcp__t3-code__task_status", "mcp__t3-code__task_cancel"]
# Claude Code's bundled skills that every seat file turns off (restated from .chezmoitemplates/fleet_seat). workflow-authoring stays on only for the homelab chat seat, and is off for the seats that deny the Workflow tool.
BUNDLED_OFF = {"artifact-design", "artifact-diagramming", "claude-api", "code-review", "dataviz", "fewer-permission-prompts", "init", "keybindings-help", "loop",
               "plugin-authoring", "run", "security-review", "simplify", "update-config"}
INSTALLED = sorted({s for k in KEEP.values() for s in k} | {"omarchy-app", "writing-skills"})
# The skills this source tree ships (the seat files list them even before apply_harness_config.sh has linked them into ~/.claude/skills).
# The skills the seat files name from the source because this apply links them later: the archive externals (.chezmoiexternal.toml) review-map and statechart; model-fit only where the coordinator checkout has it (these tests have none).
FROM_SOURCE = {"review-map", "statechart"}
CANONICAL = sorted({p.parent.name for pat in ("*/SKILL.md", "*/SKILL.md.tmpl") for p in (REPO / "dot_local/share/agent-harness/canonical/skills").glob(pat)})  # reviewing-prs ships SKILL.md.tmpl


def fleet_env(profile):
    env = Env(profile=profile, codex_active=False)
    if profile == "axon-work-computer":
        env.cfg.write_text(env.cfg.read_text() + "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()))
    skills = env.home / ".claude/skills"
    for name in INSTALLED:
        (skills / name).mkdir(parents=True)
        (skills / name / "SKILL.md").write_text("---\nname: %s\n---\n" % name)
    (skills / "synced").mkdir()  # a directory without a SKILL.md is not a skill
    return env


_FLEET_ENVS = {}  # profile -> cached read-only fleet_env(profile)
_FLEET_OUT = {}  # (profile, args) -> chezmoi's stdout in a fleet_env(profile) home


def _fleet_env_cached(profile):
    if profile not in _FLEET_ENVS:
        env = fleet_env(profile)
        atexit.register(env.close)
        _FLEET_ENVS[profile] = env
    return _FLEET_ENVS[profile]


def fleet_chezmoi(profile, *args):
    """`chezmoi ARGS` in a fleet_env(profile) home, run once however many tests ask for the same call (the source, the config and the home are the same each time).
    An argument that starts with "~/" names a file in that home."""
    if (profile, args) not in _FLEET_OUT:
        if old_suite.OLD:
            env = fleet_env(profile)
            try:
                _FLEET_OUT[(profile, args)] = env.chezmoi(*[str(env.home / a[2:]) if a.startswith("~/") else a for a in args])
            finally:
                env.close()
        else:
            env = _fleet_env_cached(profile)
            _FLEET_OUT[(profile, args)] = env.chezmoi(*[str(env.home / a[2:]) if a.startswith("~/") else a for a in args])
    return _FLEET_OUT[(profile, args)]


# A canonical skill that tells the agent to "Load the `X` skill" needs X on every seat that keeps it. The map is read from the
# SKILL.md files, so a new such line is checked without anyone adding it here. EXEMPT is {(skill, dependency): reason} for an optional one.
EXEMPT = {}
LOADS = re.compile(r"\b(?:Load|Run|Use|Invoke)\s+the\s+`([a-z0-9-]+)`\s+skill")


def skill_requires():
    out = {}
    for pat in ("*/SKILL.md", "*/SKILL.md.tmpl"):
        for p in (REPO / "dot_local/share/agent-harness/canonical/skills").glob(pat):
            needs = sorted(set(LOADS.findall(p.read_text())) - {p.parent.name})
            if needs:
                out[p.parent.name] = needs
    return out


class SkillRequiresTest(unittest.TestCase):
    def test_the_map_is_read_from_the_skills(self):
        self.assertTrue(skill_requires(), "no 'Load the `X` skill' line found in any canonical SKILL.md: has the wording or the path changed?")

    def test_a_seat_that_keeps_a_skill_keeps_what_it_requires(self):
        missing = ["seat %s keeps %s but not %s, which that skill says to load: add %s to the %s keep list in .chezmoitemplates/fleet_seat"
                   % (seat, skill, need, need, seat)
                   for seat, keep in sorted(KEEP.items()) for skill, needs in sorted(skill_requires().items()) if skill in keep
                   for need in needs if need not in keep and (skill, need) not in EXEMPT]
        self.assertEqual(missing, [])


class SeatInstanceTest(unittest.TestCase):
    """The six seat instances in the settings script, on personal Linux and on the Mac."""

    def script(self, chezmoi_os, enabled=True):
        return LinuxSettingsTest().render(chezmoi_os, enabled)

    @pruned
    def test_switch_off_text_is_exactly_the_seated_settings(self):
        """The byte-for-byte text of the Mac's file once the hub switch is off (what ApplyPathTest checks, but that one runs on macOS only): the seats stay, and their config keys come out alphabetical."""
        script, home = self.script("darwin", enabled=False)
        out = run_script(script, SETTLED)
        self.assertEqual(json.loads(out), json.loads(seated(home)))
        self.assertEqual(out.rstrip("\n"), seated(home).rstrip("\n"))


class FizzyGroveTest(unittest.TestCase):
    """CLAUDE_CODE_FIZZY_GROVE=1 in the `environment` of every Claude instance, merged by name with what is already there."""

    def script(self, chezmoi_os="linux"):
        return LinuxSettingsTest().render(chezmoi_os)

    def fizzy(self, inst):
        return [e for e in inst.get("environment", []) if e["name"] == "CLAUDE_CODE_FIZZY_GROVE"]

    def test_the_hub_instance_has_it_too(self):
        # claude-hub is written on personal macOS only (test_instance_shapes checks its exact shape there); on any OS the template text must carry it.
        src = (REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text()
        self.assertIn('(dict "name" "ANTHROPIC_API_KEY" "value" "" "sensitive" false) $fizzy)', src)


class SeatFilesFirstApplyTest(unittest.TestCase):
    """One apply is enough for the seat files. chezmoi writes ~/.claude/fleet/seat-*.json before run script 20 links the skills into
    ~/.claude/skills, so a file that read only that folder came out one skill short on a first apply (review-map, model-fit) and `chezmoi status`
    showed it until the next apply. This applies the files only (no run scripts, no externals) into an empty home, then runs the real skill-link
    step of script 20 (apply_harness_config.sh skills), then asks chezmoi what is still different."""

    def test_a_first_apply_leaves_the_seat_files_clean(self):
        for profile in ("personal", "axon-work-computer"):
            env = Env(profile=profile, codex_active=False)
            if profile == "axon-work-computer":
                env.cfg.write_text(env.cfg.read_text() + "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()))
            try:
                home = env.home
                for d in (".claude/skills", ".claude/fleet", ".local/share/agent-harness"):
                    (home / d).mkdir(parents=True)
                # what lives outside this source: the coordinator checkout's skill (model-fit) and the review-map archive external, as chezmoi extracts it.
                # The checkout is named in the data, because its default path depends on the OS (a Mac with a Workshop SSD defaults to /Volumes/Workshop).
                env.cfg.write_text(env.cfg.read_text() + "  instances:\n    coordinator:\n      repo: %s\n" % (home / "coordinator-stub"))
                for skill, root in (("model-fit", home / "coordinator-stub" / "skills"),
                                    ("review-map", home / ".local/share/agent-harness/external-skills/accountable-review/skills")):
                    (root / skill).mkdir(parents=True)
                    (root / skill / "SKILL.md").write_text("---\nname: %s\n---\n" % skill)
                targets = [str(home / (".claude/fleet/seat-%s.json" % seat)) for seat in KEEP] + [str(home / ".local/share/agent-harness/canonical"), str(home / ".local/share/agent-harness/external-skills/coordinator")]
                env.chezmoi("apply", "--no-tty", "--exclude", "scripts,externals", *targets)
                link = subprocess.run(["sh", str(REPO / "dot_local/user_scripts/executable_apply_harness_config.sh"), "skills"],
                                      capture_output=True, text=True, env=dict(os.environ, HOME=str(home)))
                self.assertEqual(link.returncode, 0, link.stderr)
                linked = {p.name for p in (home / ".claude/skills").iterdir()}
                self.assertTrue({"review-map", "model-fit"} <= linked, linked)
                self.assertEqual(env.chezmoi("status", "--no-tty", *targets[:len(KEEP)]), "", profile)
            finally:
                env.close()


class SeatFilesRefreshTest(unittest.TestCase):
    """A skill that only arrives in this apply, and that the template cannot name from the source (a git-repo external's clone or pull: the work
    profile's private playbook), still reaches every seat file in the same apply. chezmoi writes the files first, script 20 links the skills, and
    refresh_seat_files.sh (run by script 20 last) renders the files again. The skill is staged where a clone puts it, after the files are written."""

    def apply_and_link(self, env):
        home = env.home
        for d in (".claude/skills", ".claude/fleet", ".local/share/agent-harness"):
            (home / d).mkdir(parents=True)
        seats = [str(home / ".claude/fleet" / p.name.removesuffix(".tmpl")) for p in sorted((REPO / "dot_claude/fleet").glob("seat-*.json.tmpl"))]  # every seat file, as the helper finds them
        env.chezmoi("apply", "--no-tty", "--exclude", "scripts,externals", *seats, str(home / ".local/share/agent-harness/canonical"))
        skill = home / ".local/share/agent-harness/external-skills/stand-in-playbook/skills/stand-in-skill"  # <repo>/skills/<skill>, as the playbook repo has it
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: stand-in-skill\n---\n")
        link = subprocess.run(["sh", str(REPO / "dot_local/user_scripts/executable_apply_harness_config.sh"), "skills"],
                              capture_output=True, text=True, env=dict(os.environ, HOME=str(home)))
        self.assertEqual(link.returncode, 0, link.stderr)
        self.assertIn("stand-in-skill", {p.name for p in (home / ".claude/skills").iterdir()})
        return seats

    def refresh(self, env):
        run_env = source_tree.chezmoi_env(env.home, CHEZMOI_SOURCE_DIR=str(source_tree.source()), CHEZMOI_CONFIG_FILE=str(env.cfg), CHEZMOI_DEST_DIR=str(env.home))
        # the config file is YAML but chezmoi infers the format from the name, which here is chezmoi.yaml
        return subprocess.run(["sh", str(REPO / "dot_local/user_scripts/executable_refresh_seat_files.sh")], capture_output=True, text=True, env=run_env, timeout=120)

    @pruned
    def test_the_skill_is_in_every_seat_file_and_a_second_apply_has_nothing_to_do(self):
        for profile in ("personal", "axon-work-computer"):
            env = Env(profile=profile, codex_active=False)
            if profile == "axon-work-computer":
                env.cfg.write_text(env.cfg.read_text() + "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()))
            try:
                seats = self.apply_and_link(env)
                # without the refresh the files are one skill short: this is the gap, so the test fails if it stops being one
                self.assertNotEqual(env.chezmoi("status", "--no-tty", *seats), "", profile)
                for seat in seats:
                    self.assertNotIn("stand-in-skill", json.loads(Path(seat).read_text())["skillOverrides"], profile)
                r = self.refresh(env)
                self.assertEqual(r.returncode, 0, r.stderr)
                for seat in seats:
                    self.assertEqual(json.loads(Path(seat).read_text())["skillOverrides"].get("stand-in-skill"), "off", (profile, seat))
                self.assertEqual(env.chezmoi("status", "--no-tty", *seats), "", profile)
                # the next apply neither rewrites them nor stops to ask whether to overwrite a file "changed since chezmoi last wrote it"
                before = [Path(s).read_bytes() for s in seats]
                env.chezmoi("apply", "--no-tty", *seats)
                self.assertEqual([Path(s).read_bytes() for s in seats], before, profile)
                again = self.refresh(env)
                self.assertEqual((again.returncode, again.stdout), (0, ""), profile)  # nothing to update: no output
            finally:
                env.close()

    def test_it_refuses_to_run_outside_a_chezmoi_script(self):
        r = subprocess.run(["sh", str(REPO / "dot_local/user_scripts/executable_refresh_seat_files.sh")], capture_output=True, text=True,
                           env={k: v for k, v in os.environ.items() if not k.startswith("CHEZMOI")})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("CHEZMOI_SOURCE_DIR", r.stderr)

    def test_script_21_links_then_refreshes_stays_quiet_and_stops_when_linking_fails(self):
        env = Env(codex_active=False)
        try:
            script = REPO / "run_after_21_link_skills_and_refresh_seat_files.sh"
            scripts_dir, log = env.home / ".local/user_scripts", env.home / "order.log"
            scripts_dir.mkdir(parents=True)
            # stand-ins for the two scripts it runs: the link step logs its argument, prints a line only when asked, and fails when asked
            for name, body in (("apply_harness_config.sh", 'echo "link $1" >> "$HOME/order.log"; echo "[apply_harness_config] Linking canonical skills (skills only; MCP settings untouched)"; '
                                '[ ! -e "$HOME/new-link" ] || echo "[apply_harness_config] Linked skill: x"; [ ! -e "$HOME/fail-link" ]'),
                               ("refresh_seat_files.sh", 'echo refresh >> "$HOME/order.log"')):
                (scripts_dir / name).write_text("#!/bin/sh\n" + body + "\n")
                (scripts_dir / name).chmod(0o755)
            run = lambda: subprocess.run(["sh", str(script)], capture_output=True, text=True, env=dict(os.environ, HOME=str(env.home)), timeout=30)
            r = run()
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))  # nothing changed: nothing printed
            self.assertEqual(log.read_text().split(), ["link", "skills", "refresh"])
            log.unlink()
            (env.home / "new-link").write_text("")
            self.assertEqual(run().stdout, "[apply_harness_config] Linked skill: x\n")  # what it linked is shown
            log.unlink()
            (env.home / "fail-link").write_text("")
            r = run()
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(log.read_text().split(), ["link", "skills"])  # a failed link leaves the files alone and fails the script
            self.assertIn("Linked skill: x", r.stderr)
        finally:
            env.close()

    def test_a_skill_that_arrives_by_a_later_pull_reaches_the_seat_files_in_that_apply(self):
        """The work Mac already has the playbook clone, so a new playbook skill arrives by a pull, which changes no input of script 20.
        A real chezmoi apply of a pruned copy of this source (the files that matter here, plus script 21 and the real link script, and the
        git-repo external only: no network) against a real local git repo that gains a skill between two applies."""
        env = Env(profile="axon-work-computer", codex_active=False)
        try:
            tmp = env.home.parent
            # Test-edit (AGENT-41 run 4): the global pre-push author guard refuses the placeholder identity t <t@t>, so the fixture uses a real-looking one.
            git = lambda *a, cwd=None: subprocess.run(["git", "-c", "user.email=playbook-fixture@playbook.test", "-c", "user.name=Playbook fixture", *a], cwd=cwd, check=True, capture_output=True, text=True)
            upstream, bare = tmp / "upstream", tmp / "playbook.git"
            upstream.mkdir()
            git("init", "-q", cwd=upstream)
            add_skill = lambda name: ((upstream / "skills" / name).mkdir(parents=True, exist_ok=True), (upstream / "skills" / name / "SKILL.md").write_text("---\nname: %s\n---\n" % name),
                                      git("add", "-A", cwd=upstream), git("commit", "-qm", name, cwd=upstream))
            add_skill("playbook-one")
            git("clone", "-q", "--bare", str(upstream), str(bare))
            env.cfg.write_text(env.cfg.read_text() + "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()) + "  axonPlaybook:\n    repo: file://%s\n" % bare)
            src = tmp / "src"
            # Only what the seat files, run script 21 and the link script it runs read: the seat-file template and its helpers, the two scripts, and a few
            # canonical skills (their SKILL.md only: the template reads each skill's name and the link script each SKILL.md, so a skill's other files, and the
            # skills past these, only cost copying, rendering and link passes in every apply). A skill no seat keeps, skills some seats keep, and one a
            # template renders are all here.
            for rel in (".chezmoidata.toml", ".chezmoiignore", ".chezmoitemplates", "dot_local/share/agent-harness/seats/seats.json",  # seats.json: the seat files' data (fleet_seat includes it)
                        "dot_local/user_scripts/executable_apply_harness_config.sh", "dot_local/user_scripts/executable_refresh_seat_files.sh",
                        "run_after_21_link_skills_and_refresh_seat_files.sh"):
                dest = src / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                (shutil.copytree if (REPO / rel).is_dir() else shutil.copy2)(REPO / rel, dest)
            (src / "dot_claude/fleet").mkdir(parents=True)  # the seat files only: the mcp files and the worker folder beside them read more of the source
            for tmpl in (REPO / "dot_claude/fleet").glob("seat-*.json.tmpl"):
                shutil.copy2(tmpl, src / "dot_claude/fleet" / tmpl.name)
            canonical = "dot_local/share/agent-harness/canonical/skills"
            for skill in ("correcting-repeated-mistakes", "hill-climb", "no-ai-slop", "reviewing-prs", "writing-skills"):
                for f in ("SKILL.md", "SKILL.md.tmpl"):
                    if (REPO / canonical / skill / f).is_file():
                        (src / canonical / skill).mkdir(parents=True, exist_ok=True)
                        shutil.copy2(REPO / canonical / skill / f, src / canonical / skill / f)
            externals = (REPO / ".chezmoiexternal.toml").read_text()
            (src / ".chezmoiexternal.toml").write_text(externals[externals.index("# Private Axon"):])  # the git-repo external; the archive one needs the network
            seats = [env.home / ".claude/fleet" / p.name.removesuffix(".tmpl") for p in sorted((src / "dot_claude/fleet").glob("seat-*.json.tmpl"))]
            self.assertEqual(len(seats), len(KEEP) + 1)  # the seats plus homelab-chat

            def chez(*args):
                r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(env.cfg), "--config-format", "yaml", "--destination", str(env.home),
                                    "--cache", str(tmp / "cache"), *args], capture_output=True, text=True, env=dict(os.environ, HOME=str(env.home)), cwd=str(tmp), timeout=120)
                self.assertEqual(r.returncode, 0, r.stderr)
                return r.stdout + r.stderr

            # chezmoi stats a parent that is missing in an empty home: make the parents once (the managed set does not change between the applies)
            for d in {os.path.dirname(p) for p in chez("managed", "--path-style=absolute").split()}:
                os.makedirs(d, exist_ok=True)
            apply = lambda *extra: chez("apply", "--no-tty", "--include", "files,externals,scripts", *extra)

            def skill_everywhere(name):
                self.assertTrue((env.home / ".claude/skills" / name).is_symlink(), name)
                for seat in seats:
                    self.assertEqual(json.loads(seat.read_text())["skillOverrides"].get(name), "off", (name, seat.name))
                self.assertEqual(chez("status", "--include=files", *map(str, seats)), "", name)

            apply()
            skill_everywhere("playbook-one")  # a first clone
            add_skill("playbook-two")
            git("push", "-q", str(bare), "HEAD:master", cwd=upstream)
            out = apply("--refresh-externals=always")
            self.assertTrue((env.home / ".local/share/agent-harness/external-skills/axon-agents-playbook/skills/playbook-two/SKILL.md").is_file())  # the pull happened
            skill_everywhere("playbook-two")  # in the same apply, and script 20 (not in this copy) did not run
            self.assertIn("[refresh_seat_files] Updated", out)
            before = [s.read_bytes() for s in seats]
            quiet = apply("--refresh-externals=always")
            self.assertEqual([s.read_bytes() for s in seats], before)
            self.assertNotIn("[refresh_seat_files]", quiet)
            self.assertNotIn("Linked skill", quiet)
        finally:
            env.close()


class FleetFilesTest(unittest.TestCase):
    """~/.claude/fleet/*.json and ~/.claude/agents/reader.md, rendered for both desktop profiles."""

    def render(self, env, source):
        return json.loads(env.render("dot_claude/fleet/%s.tmpl" % source))

    @pruned
    def test_every_seat_file_denies_artifact_trims_skills_and_keeps_only_its_list(self):
        for profile in ("personal", "axon-work-computer"):
            env = fleet_env(profile)
            try:
                for seat, keep in KEEP.items():
                    f = self.render(env, "seat-%s.json" % seat)
                    # the builder seat also carries its Stop hook (tests/stop-running-jobs) and the lead seat its turn-end Stop hook (tests/lead-turn-end); the coordinator seat carries its auto-compact window
                    # every seat file also names its seat in env (COORDINATOR_SEAT)
                    self.assertEqual(set(f), {"permissions", "syncClaudeAiSkills", "disableBundledSkills", "skillOverrides", "env"} | ({"hooks"} if seat in ("builder", "computer") else set()) | ({"advisorModel"} if seat == "builder" else set()) | ({"model", "modelSettings"} if seat == "scout" else set())
                                     | ({"claudeMdExcludes"} if seat in WORKER_SEATS else set())
                                     | ({"autoCompactWindow"} if seat == "coordinator" else set()), (profile, seat))
                    if seat == "coordinator":
                        self.assertEqual(f["autoCompactWindow"], 200000, profile)
                    # every seat but homelab-chat also denies the four tools nobody calls
                    self.assertEqual(f["permissions"], {"deny": ["Artifact"] + (sorted(UNUSED_TOOLS) if seat in UNUSED_TOOL_SEATS else []) + (SCOUT_DENY if seat == "scout" else []) + (COORDINATOR_DENY if seat == "coordinator" else [])}, (profile, seat))
                    for tool in COORDINATOR_KEEPS:
                        self.assertNotIn(tool, f["permissions"]["deny"], (profile, seat, tool))
                    self.assertIs(f["syncClaudeAiSkills"], False)
                    # bundled skills stay on so the Workflow tool keeps its short text (workflow-authoring carries the reference); every other bundled skill is off
                    self.assertIs(f["disableBundledSkills"], False)
                    self.assertEqual(set(f["skillOverrides"].values()), {"off"})
                    # a seat that denies the Workflow tool has no use for workflow-authoring, so it is off there; the homelab chat seat keeps both
                    self.assertEqual("workflow-authoring" in f["skillOverrides"], seat in UNUSED_TOOL_SEATS, (profile, seat))
                    # main-inbox is personal only: the work seat files do not name it (.chezmoitemplates/fleet_seat)
                    canonical = set(CANONICAL) - (set() if profile == "personal" else {"main-inbox"})
                    self.assertEqual(set(f["skillOverrides"]), ((set(INSTALLED) | canonical | FROM_SOURCE) - keep) | BUNDLED_OFF | ({"workflow-authoring"} if seat in UNUSED_TOOL_SEATS else set()), (profile, seat))
                    self.assertNotIn("synced", f["skillOverrides"])
            finally:
                env.close()

    @pruned
    def test_main_inbox_is_listed_off_in_every_personal_seat_file_and_absent_from_the_work_seat_files(self):
        # main-inbox is the personal Main inbox skill (canonical/skills/main-inbox). Every personal seat file lists it off, since no seat keeps it;
        # the work profile's seat files do not name it at all, so the work profile's files do not change for this skill.
        for profile in ("personal", "axon-work-computer"):
            env = fleet_env(profile)
            try:
                for seat in sorted(KEEP):
                    f = self.render(env, "seat-%s.json" % seat)
                    self.assertEqual(f["skillOverrides"].get("main-inbox"), "off" if profile == "personal" else None, (profile, seat))
            finally:
                env.close()

    @pruned
    def test_every_seat_file_names_its_seat_in_env_and_only_there(self):
        # The coordinator repo's rules hook reads COORDINATOR_SEAT (Claude Code puts a settings `env` into the session's process environment) instead of asking T3 which seat the thread is.
        for profile in ("personal", "axon-work-computer"):
            env = fleet_env(profile)
            try:
                for seat in sorted(KEEP) + ["homelab-chat"]:
                    f = self.render(env, "seat-%s.json" % seat)
                    self.assertEqual(f["env"], {"COORDINATOR_SEAT": seat}, (profile, seat))
            finally:
                env.close()

    @pruned
    def test_no_seat_keeps_a_skill_named_like_a_bundled_one_that_every_seat_turns_off(self):
        # skillOverrides is by name: a kept personal skill called "loop" or "run" would be switched off with the bundled one
        for seat, keep in KEEP.items():
            self.assertEqual(sorted(keep & BUNDLED_OFF), [], seat)
        # and the template refuses to render a seat that keeps one: render a copy of fleet_seat whose data (seats.json, which the template includes) gives the planner "loop"
        text = (REPO / ".chezmoitemplates/fleet_seat").read_text()
        include = 'include "dot_local/share/agent-harness/seats/seats.json"'
        self.assertIn(include, text)
        policy = json.loads((REPO / "dot_local/share/agent-harness/seats/seats.json").read_text())

        def with_keep(**extra):
            """A copy of fleet_seat that reads the data with `extra` ({seat: [skills]}) added to the seats' keep-lists, as a template definition."""
            data = copy.deepcopy(policy)
            for seat, skills in extra.items():
                data["seats"][seat]["skills"]["keep"] += skills
            return '{{ define "fleet_seat_clash" }}' + text.replace(include, "`" + json.dumps(data) + "`") + "{{ end }}"

        env = fleet_env("personal")
        try:
            call = '{{ template "fleet_seat_clash" (dict "seat" "%s" "ctx" .) }}'
            define = with_keep(planner=["loop"])
            with self.assertRaises(AssertionError) as raised:
                env.chezmoi("execute-template", stdin=define + call % "planner")
            self.assertIn('seat planner keeps "loop"', str(raised.exception))
            # the same copy renders for a seat that does not keep "loop": the failure is the clash, not the copy
            self.assertEqual(set(json.loads(env.chezmoi("execute-template", stdin=define + call % "reviewer"))["skillOverrides"]) >= BUNDLED_OFF, True)
            # workflow-authoring is off for every seat that denies the Workflow tool, so the refusal covers the planner and the lead (and not the homelab chat seat, which keeps the tool and the skill listed)
            wfdef = with_keep(**{"planner": ["workflow-authoring"], "lead": ["workflow-authoring"], "homelab-chat": ["workflow-authoring"]})
            for seat in ("planner", "lead"):
                with self.assertRaises(AssertionError) as raised:
                    env.chezmoi("execute-template", stdin=wfdef + call % seat)
                self.assertIn('seat %s keeps "workflow-authoring"' % seat, str(raised.exception))
            homelab = json.loads(env.chezmoi("execute-template", stdin=wfdef + call % "homelab-chat"))
            self.assertNotIn("workflow-authoring", homelab["skillOverrides"])
        finally:
            env.close()

    def test_the_first_apply_of_a_new_skill_already_leaves_the_seat_files_final(self):
        """Chezmoi writes ~/.claude/fleet before apply_harness_config.sh links the canonical skills into ~/.claude/skills. After both, the seat files must equal a fresh render
        (the work Mac's 2026-11-13 apply left seat files without the "off" of two skills it had just linked, and `chezmoi diff` kept showing them)."""
        for profile in ("personal", "axon-work-computer"):
            env = fleet_env(profile)
            try:
                skills = env.home / ".claude/skills"
                shutil.rmtree(skills)  # a machine that has not linked the new skills yet
                for d in (".claude", ".local/share/agent-harness", ".local/user_scripts"):
                    (env.home / d).mkdir(parents=True, exist_ok=True)
                env.chezmoi("apply", "--include=dirs,files,symlinks", str(env.home / ".claude/fleet"), str(env.home / ".local/share/agent-harness/canonical"),
                            str(env.home / ".local/user_scripts/apply_harness_config.sh"))
                self.assertFalse(skills.exists(), "the skills are not linked yet when the seat files are written")
                r = subprocess.run(["sh", str(env.home / ".local/user_scripts/apply_harness_config.sh"), "claude"], capture_output=True, text=True, timeout=120,
                                   env=dict(os.environ, HOME=str(env.home), AGENT_HARNESS_APPLY_CLAUDE_MCP="0"))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue((skills / "hill-climb/SKILL.md").exists())
                self.assertEqual(env.chezmoi("diff", "--recursive", str(env.home / ".claude/fleet")), "", profile)
            finally:
                env.close()

    def test_the_mcp_file_has_hindsight_and_shartifacts_and_plane_on_personal(self):
        for profile, bank, origin in (("personal", "cartwmic", "personal"), ("axon-work-computer", "work", "work")):
            env = fleet_env(profile)
            try:
                servers = self.render(env, "mcp.json")["mcpServers"]
                self.assertEqual(set(servers), {"hindsight", "shartifacts"} | ({"plane"} if profile == "personal" else set()), profile)
                self.assertTrue(servers["hindsight"]["url"].endswith("/mcp/%s/" % bank))
                self.assertEqual(servers["shartifacts"]["headers"], {"X-Origin": origin, "X-Thread": "${T3CODE_THREAD_ID:-}"})
            finally:
                env.close()

    def test_fleet_files_and_reader_deploy_on_both_profiles(self):
        want = {".claude/agents/reader.md", ".claude/fleet/mcp.json", *(".claude/fleet/seat-%s.json" % s for s in KEEP),
                ".claude/fleet/worker/CLAUDE.md", ".local/share/agent-harness/canonical/skills/hindsight-memory/SKILL.md"}
        for profile in ("personal", "axon-work-computer"):
            self.assertTrue(want <= set(fleet_chezmoi(profile, "managed", "--include=files").split()), profile)

    def test_reader_is_a_haiku_read_only_helper(self):
        text = (REPO / "dot_claude/agents/reader.md").read_text()
        front = dict(l.split(": ", 1) for l in text.split("---\n")[1].strip().splitlines())
        self.assertEqual((front["name"], front["model"], front["tools"]), ("reader", "claude-haiku-5-5", "Read, Grep, Glob"))
        self.assertIn("100,000 tokens", text)
        self.assertIn("file:line", text)

    def test_the_reader_instruction_is_in_the_canonical_instructions(self):
        text = (REPO / "dot_local/share/agent-harness/canonical/instructions/AGENTS.md").read_text()
        self.assertIn("Leads and the coordinator delegate wide searches and long reads because they fill their context: in Claude Code they ask the `reader` helper", text)
        self.assertIn("They read small known files themselves.", text)
        self.assertIn("in another harness they use its cheapest read-only helper, or read directly if it has none", text)
        self.assertIn("Wait for CI with `gh run watch <id> --exit-status --interval 60` (the default 3 s poll costs ~3,300 API calls an hour) and for long jobs with `run-and-wake`. Never poll by hand in a loop.", text)
        self.assertIn("Builders read the files they edit and reviewers the diffs they judge.", text)
        self.assertIn("Advisor tool. If you have it, call it once per session, early, before you commit to an approach. This replaces the tool's own advice to call it again before declaring done", text)


class WorkerInstructionsTest(unittest.TestCase):
    """Builder, planner and reviewer sessions start without the hindsight memory guide; the canonical skill hindsight-memory (the guide plus fuller notes) loads when they use the memory tools.

    Three pieces must stay together, or a worker loses all its user instructions and a "no guide" check still passes: the seat file excludes ~/.claude/CLAUDE.md,
    the T3 instance adds the worker folder, and the T3 instance sets the variable that makes Claude Code read CLAUDE.md from an added folder."""

    GUIDE = REPO / "dot_local/share/agent-harness/canonical/instructions/hindsight-guidance.md"

    def worker_file(self, profile):
        return fleet_chezmoi(profile, "cat", "~/.claude/fleet/worker/CLAUDE.md")

    def full_file(self, profile):
        return fleet_chezmoi(profile, "cat", "~/.claude/CLAUDE.md")

    def test_the_worker_file_is_the_full_file_minus_exactly_the_guide(self):
        guide = self.GUIDE.read_text()
        for profile in ("personal", "axon-work-computer"):
            full, worker = self.full_file(profile), self.worker_file(profile)
            self.assertEqual(full.count(guide), 1, profile)
            self.assertEqual(full.replace(guide, "", 1), worker, profile)
            self.assertNotIn("Memory: `hindsight` MCP server", worker)
            self.assertIn("## Working style", worker)  # the rest of the instructions is still there

    def test_the_default_file_still_carries_the_guide_and_matches_the_other_harnesses(self):
        guide = self.GUIDE.read_text()
        self.assertIn(guide, self.full_file("personal"))
        self.assertIn(guide, fleet_chezmoi("personal", "cat", "~/.codex/AGENTS.md"))

    SKILL = "~/.local/share/agent-harness/canonical/skills/hindsight-memory/SKILL.md"

    def test_the_skill_holds_the_guide_and_the_reference_notes(self):
        guide = self.GUIDE.read_text()
        for profile in ("personal", "axon-work-computer"):
            skill = fleet_chezmoi(profile, "cat", self.SKILL)
            front, body = skill.split("---\n", 2)[1:]
            self.assertTrue(body.lstrip("\n").startswith(guide), profile)
            for heading in ("### Auto-recall (Pi only)", "### recall or reflect", "### What to retain", "### What not to retain", "### Style"):
                self.assertIn(heading, body, profile)
            meta = dict(l.split(": ", 1) for l in front.strip().splitlines())
            self.assertEqual(meta["name"], "hindsight-memory")
            for tool in ("recall", "reflect", "retain", "sync_retain"):
                self.assertIn(tool, meta["description"])

    def test_the_guide_keeps_what_the_hindsight_contract_needs(self):
        """The always-loaded guide is the whole contract for a seat that cannot load skills (homelab chat), so these terms must stay in it."""
        guide = self.GUIDE.read_text()
        for term in ("recall", "reflect", "retain", "sync_retain", "#remember", "#skip", "project:", "Never store secrets", "hindsight-memory", "Why:", "Skip it", "memory_type:", "harness:"):
            self.assertIn(term, guide)
        self.assertNotIn("At the start of any non-trivial request", guide)  # the old ritual; the when-and-why rule replaced it

    def test_the_skill_is_canonical_and_kept_by_the_seats_that_load_skills(self):
        self.assertIn("hindsight-memory", CANONICAL)
        for seat, keep in KEEP.items():
            self.assertIn("hindsight-memory", keep, seat)
        policy = json.loads((REPO / "dot_local/share/agent-harness/seats/seats.json").read_text())
        for seat in KEEP:
            self.assertIn("hindsight-memory", policy["seats"][seat]["skills"]["keep"], seat)
        self.assertNotIn("hindsight-memory", policy["seats"]["homelab-chat"]["skills"]["keep"])  # its hook denies the Skill tool
        self.assertEqual(list((REPO / "dot_claude/fleet/worker").rglob("hindsight-memory")), [])  # the old worker-only copy is gone

    def test_no_canonical_skill_is_also_listed_in_chezmoiremove(self):
        """A revert of a skill adds its canonical path to .chezmoiremove; a later re-land must take the line out, or apply deletes the skill again."""
        listed = {l.strip() for l in (REPO / ".chezmoiremove").read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")}
        for name in CANONICAL:
            self.assertNotIn(".local/share/agent-harness/canonical/skills/" + name, listed, name)

    def test_the_old_worker_skill_is_removed_from_hosts(self):
        listed = {l.strip() for l in (REPO / ".chezmoiremove").read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")}
        self.assertIn(".claude/fleet/worker/.claude/skills/hindsight-memory", listed)

    def test_the_worker_files_deploy_on_both_profiles(self):
        for profile in ("personal", "axon-work-computer"):
            managed = set(fleet_chezmoi(profile, "managed", "--include=files").split())
            self.assertTrue({".claude/fleet/worker/CLAUDE.md", ".local/share/agent-harness/canonical/skills/hindsight-memory/SKILL.md"} <= managed, profile)


class HindsightSkillLinkTest(unittest.TestCase):
    """The canonical hindsight-memory skill is a SKILL.md.tmpl: one scoped apply renders it and apply_harness_config.sh links it into every harness."""

    LINKS = (".claude/skills", ".agents/skills", ".codex/skills", ".pi/agent/skills", ".gemini/config/skills")
    SKILL = ".local/share/agent-harness/canonical/skills/hindsight-memory"
    SCRIPT_20 = "run_onchange_after_20_apply_harness_config.sh.tmpl"
    SKILLS_DIR = "dot_local/share/agent-harness/canonical/skills"

    @staticmethod
    def _hash_line(src, profile, cfg_path, home, tpl):
        cfg_path.write_text("data:\n  profile: %s\n" % profile)
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg_path), "--config-format", "yaml",
                            "--destination", str(home), "execute-template"],
                           input=tpl, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
        if r.returncode != 0:
            raise AssertionError(r.stderr)
        lines = [l for l in r.stdout.splitlines() if l.startswith("# canonical/skills:")]
        if len(lines) != 1:
            raise AssertionError(r.stdout)
        return lines[0]

    @classmethod
    def setUpClass(cls):
        if old_suite.OLD:
            return
        cls._tmp = Path(tempfile.mkdtemp(prefix="hindsight-skill-link-"))
        cls.addClassCleanup(shutil.rmtree, cls._tmp, True)
        cls._tpl = (REPO / cls.SCRIPT_20).read_text()
        cls._home = cls._tmp / "home"
        cls._home.mkdir()
        cls._base = cls._tmp / "base"
        shutil.copytree(source_slice.source_for(cls._tpl), cls._base, symlinks=True)
        cls._personal_hash = cls._hash_line(cls._base, "personal", cls._tmp / "c.yaml", cls._home, cls._tpl)

    def test_one_apply_and_the_link_step_link_the_rendered_skill_in_every_harness(self):
        env = fleet_env("personal")
        try:
            (env.home / self.SKILL).parent.mkdir(parents=True)  # a scoped apply makes the folder itself, not its parents
            (env.home / ".local/share/agent-harness/canonical/mcp").mkdir(parents=True)
            if old_suite.OLD:
                env.chezmoi("apply", str(env.home / self.SKILL))
                env.chezmoi("apply", str(env.home / ".local/share/agent-harness/canonical/mcp/antigravity-exclude.txt"))  # the file that turns the Antigravity link step on
            else:
                env.chezmoi("apply", str(env.home / self.SKILL), str(env.home / ".local/share/agent-harness/canonical/mcp/antigravity-exclude.txt"))  # the file that turns the Antigravity link step on
            shutil.rmtree(env.home / ".claude/skills/hindsight-memory")  # fleet_env installs a stand-in for every kept skill; this test wants the link
            self.assertTrue((env.home / self.SKILL / "SKILL.md").is_file())
            self.assertFalse((env.home / self.SKILL / "SKILL.md.tmpl").exists())
            run = subprocess.run(["sh", str(REPO / "dot_local/user_scripts/executable_apply_harness_config.sh"), "skills"], env=dict(os.environ, HOME=str(env.home)),
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)
            for root in self.LINKS:
                link = env.home / root / "hindsight-memory"
                self.assertTrue(link.is_symlink(), root)
                self.assertTrue((link / "SKILL.md").is_file(), root)
        finally:
            env.close()

    def test_adding_a_skill_template_alone_changes_script_20s_hash_list(self):
        """Render script 20 from scratch source trees that differ only by one skill: the rendered `# canonical/skills:` line must change.
        A skill that is only a template must trigger the script that links it, the same as a plain SKILL.md skill does."""
        tpl = (REPO / self.SCRIPT_20).read_text() if old_suite.OLD else self._tpl
        skills = self.SKILLS_DIR
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            if old_suite.OLD:
                home = tmp / "home"
                home.mkdir()
                base = tmp / "base"
                shutil.copytree(source_slice.source_for(tpl), base, symlinks=True)
                cfg = tmp / "c.yaml"
                before = self._hash_line(base, "personal", cfg, home, tpl)
            else:
                home, base, cfg = self._home, self._base, tmp / "c.yaml"
                before = self._personal_hash

            def variant(name, edit):
                dest = tmp / name
                shutil.copytree(base, dest, symlinks=True)
                edit(dest / skills)
                return dest

            def add_template_skill(root):
                (root / "zz-probe").mkdir()
                (root / "zz-probe/SKILL.md.tmpl").write_text("---\nname: zz-probe\ndescription: probe\n---\n")

            def drop_template_skill(root):
                (root / "hindsight-memory/SKILL.md.tmpl").unlink()

            def add_plain_skill(root):
                (root / "zz-probe").mkdir()
                (root / "zz-probe/SKILL.md").write_text("---\nname: zz-probe\ndescription: probe\n---\n")

            self.assertTrue((base / skills / "hindsight-memory/SKILL.md.tmpl").is_file())
            added = self._hash_line(variant("added", add_template_skill), "personal", cfg, home, tpl)
            dropped = self._hash_line(variant("dropped", drop_template_skill), "personal", cfg, home, tpl)
            plain = self._hash_line(variant("plain", add_plain_skill), "personal", cfg, home, tpl)
            self.assertNotEqual(before, added)  # a templated skill alone changes the hash
            self.assertNotEqual(before, dropped)  # so does removing one
            self.assertNotEqual(before, plain)  # a plain skill still counts

    def test_script_20_hashes_main_inbox_for_personal_only(self):
        """main-inbox is personal only (the skills loop in script 20, and .chezmoitemplates/fleet_seat). A work render must hash the same list
        with the skill or without it; a personal render must hash a list that has it."""
        tpl = (REPO / self.SCRIPT_20).read_text() if old_suite.OLD else self._tpl
        skills = self.SKILLS_DIR
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            if old_suite.OLD:
                home = tmp / "home"
                home.mkdir()
                base = tmp / "base"
                shutil.copytree(source_slice.source_for(tpl), base, symlinks=True)
            else:
                home, base = self._home, self._base
            self.assertTrue((base / skills / "main-inbox/SKILL.md").is_file())
            without = tmp / "without"
            shutil.copytree(base, without, symlinks=True)
            shutil.rmtree(without / skills / "main-inbox")
            cfg = tmp / "c.yaml"
            work = self._hash_line(base, "axon-work-computer", cfg, home, tpl)
            self.assertEqual(work, self._hash_line(without, "axon-work-computer", cfg, home, tpl))  # the work render does not list main-inbox
            personal = self._hash_line(base, "personal", cfg, home, tpl) if old_suite.OLD else self._personal_hash
            self.assertNotEqual(personal, work)  # the personal render lists it


# --- the homelab chat seat: instance, settings file, MCP file, and the hook command's fail-closed shape (the hook's own rules are tests/homelab-chat) ---

HOOK_SCRIPT = REPO / "dot_local/share/agent-harness/hooks/homelab_chat_allowlist.py"
def bash_call(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


ALLOWED_CALL = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "python3 ~/git/cartwmic-homelab-v2/scripts/homelab-bot/homelab_bot.py queue"}}
DENIED_CALL = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": "/x", "old_string": "a", "new_string": "b"}}


class HomelabChatSeatTest(unittest.TestCase):
    """seat-homelab-chat: one instance on personal Linux only, a settings file whose hook command denies when anything is wrong, an MCP file with hindsight only."""

    def instance(self, os_name):
        script, home = LinuxSettingsTest().render(os_name)
        return json.loads(run_script(script, FIXTURE))["providerInstances"], home, script

    def test_the_instance_is_written_on_personal_linux_exactly(self):
        inst, home, script = self.instance("linux")
        fleet = "%s/.claude/fleet" % home
        self.assertEqual(inst[HOMELAB_CHAT], {
            "config": {"autoCompactWindow": "200000",
                       "launchArgs": "--settings %s/seat-homelab-chat.json --strict-mcp-config --mcp-config %s/mcp-homelab-chat.json" % (fleet, fleet)},
            "displayName": "Claude (homelab-chat)", "driver": "claudeAgent", "enabled": True,
            "environment": [{"name": "CLAUDE_CODE_DISABLE_ADVISOR_TOOL", "sensitive": False, "value": "1"}, FIZZY]})
        self.assertIn(HOMELAB_CHAT, json.loads(script.split("OWNED='")[1].split("'")[0]))

    def pod_render(self):
        """The settings script as the agent host pod renders it: personal Linux with `container.enabled` true."""
        env = Env(codex_active=False)
        try:
            env.cfg.write_text(env.cfg.read_text() + "  container:\n    enabled: true\n")
            data = json.dumps({"chezmoi": {"os": "linux"}})
            script = env.chezmoi("execute-template", "--override-data", data, stdin=(REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text())
            return script, str(env.home)
        finally:
            env.close()

    def test_the_pod_in_container_mode_gets_the_same_instance_and_still_no_pi(self):
        # The pod's T3 hosts the #homelab lead, and nothing else writes its instance: the homelab kit cannot be the only place (dotfiles#719 finding).
        script, home = self.pod_render()
        out = json.loads(run_script(script, "{}"))["providerInstances"]
        _, _, linux_script = self.instance("linux")
        outside = json.loads(run_script(linux_script, FIXTURE))["providerInstances"][HOMELAB_CHAT]
        fleet = "%s/.claude/fleet" % home
        self.assertEqual(out[HOMELAB_CHAT]["config"]["launchArgs"], "--settings %s/seat-homelab-chat.json --strict-mcp-config --mcp-config %s/mcp-homelab-chat.json" % (fleet, fleet))
        self.assertEqual({k: v for k, v in out[HOMELAB_CHAT].items() if k != "config"}, {k: v for k, v in outside.items() if k != "config"})
        self.assertEqual(out[HOMELAB_CHAT]["config"]["autoCompactWindow"], "200000")
        self.assertIn(HOMELAB_CHAT, json.loads(script.split("OWNED='")[1].split("'")[0]))
        self.assertFalse({"pi", "pi-lead"} & set(out), "Pi is not in the pod's tool set")
        self.assertEqual(sorted(k for k in out if k.startswith("seat-")), sorted(["seat-%s" % s for s in ("lead", "builder", "planner", "reviewer", "scout", "homelab-chat")]))

    def run_hook_command(self, command, payload, path=None, home=None):
        r = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, PATH=path if path is not None else os.environ["PATH"], HOMELAB_CHAT_HOOK_LOG=str(Path(home or tempfile.gettempdir()) / "hook.jsonl")))
        return r.returncode, r.stderr

    @pruned
    def test_the_hook_command_denies_when_the_script_python_or_the_input_is_wrong(self):
        """In Claude Code only exit 2 blocks a tool call. The command from the rendered seat file must exit 2 whenever it cannot say yes."""
        env = fleet_env("personal")
        try:
            command = json.loads(env.render("dot_claude/fleet/seat-homelab-chat.json.tmpl"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            home = env.home
            target = home / ".local/share/agent-harness/hooks/homelab_chat_allowlist.py"
            self.assertIn(str(target), command)
            # no script on disk
            rc, err = self.run_hook_command(command, ALLOWED_CALL, home=home)
            self.assertEqual(rc, 2, err)
            self.assertIn("hook script is missing", err)
            # the real script: allows the call on the list, denies one off it
            target.parent.mkdir(parents=True)
            shutil.copy(HOOK_SCRIPT, target)
            self.assertEqual(self.run_hook_command(command, ALLOWED_CALL, home=home)[0], 0)
            rc, err = self.run_hook_command(command, DENIED_CALL, home=home)
            self.assertEqual((rc, "not on the homelab-chat tool list" in err), (2, True), err)
            # no python3 on PATH (the shell finds nothing: exit 127 from the child becomes 2)
            self.assertEqual(self.run_hook_command(command, ALLOWED_CALL, path="/nonexistent", home=home)[0], 2)
            # a script that crashes, and one that cannot be parsed
            target.write_text("raise SystemExit(1)\n")
            self.assertEqual(self.run_hook_command(command, ALLOWED_CALL, home=home)[0], 2)
            target.write_text("def broken(:\n")
            self.assertEqual(self.run_hook_command(command, ALLOWED_CALL, home=home)[0], 2)
        finally:
            env.close()


_SCRATCH = {}  # flag set -> the scratch copy of this tree (module level: every class that asks gets a live copy, whichever classes run)


def scratch_source(**flags):
    """A scratch copy of this tree with t3_adapters.<harness>.enabled set from flags (one copy per flag set). The copy leaves out .git and
    tests/ (a render reads only the dot_ folders and the templates they include). Each copy is removed at module cleanup."""
    key = tuple(sorted(flags.items()))
    if key not in _SCRATCH:
        tmp = Path(tempfile.mkdtemp()) / "src"
        unittest.addModuleCleanup(_forget_scratch, key, tmp.parent)
        if old_suite.OLD:
            shutil.copytree(REPO, tmp, ignore=lambda d, names: [n for n in names if n in (".git", "tests") and Path(d) == REPO])
        else:
            settings_tpl = (REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text(encoding="utf-8")
            client_tpl = (REPO / "dot_t3/private_userdata/modify_client-settings.json.tmpl").read_text(encoding="utf-8")
            base_slice = source_slice.source_for(
                settings_tpl,
                client_tpl,
                keep=("dot_t3/private_userdata/modify_private_settings.json.tmpl", "dot_t3/private_userdata/modify_client-settings.json.tmpl"),
            )
            shutil.copytree(base_slice, tmp, symlinks=True)
        policy = tmp / "dot_local/share/agent-harness/seats/seats.json"
        data = json.loads(policy.read_text(encoding="utf-8"))
        for harness, on in flags.items():
            data["t3_adapters"][harness]["enabled"] = on
        policy.unlink(missing_ok=True)
        policy.write_text(json.dumps(data, indent=2), encoding="utf-8")
        _SCRATCH[key] = tmp
    return _SCRATCH[key]


def _forget_scratch(key, root):
    """Module cleanup: drop the cached copy for `key` and remove its directory, so no caller is handed a deleted path."""
    src = str(_SCRATCH.pop(key, ""))
    if src:
        for k in [k for k in _RENDER_TEMPLATE_CACHE if k[0] == src]:
            _RENDER_TEMPLATE_CACHE.pop(k, None)
    shutil.rmtree(root, ignore_errors=True)


def listed_seats(block, harness, default):
    """The seats a harness writes T3 instances for: its "seats" list when it has one (codex: t3_adapters.codex.seats, lead and builder),
    else every adapter seat (default). Test-edit (AGENT-41 run 4, Slice 2): codex is the one harness with a list, so its picker and dispatch
    checks name only the listed seats; every other harness keeps the full seat list."""
    listed = block[harness].get("seats")
    return list(listed) if listed is not None else list(default)


def instance_of(block, harness, seat):
    """The T3 instance id a harness gives a seat: its instance_pattern with {seat} filled in (codex: seat-<seat>-codex), else prefix + seat.
    Test-edit (AGENT-41 run 4, Slice 2): codex is named by pattern, so its instance no longer starts with the legacy codex-seat- prefix."""
    ad = block[harness]
    if "instance_pattern" in ad:
        return ad["instance_pattern"].replace("{seat}", seat)
    return ad["prefix"] + seat


def adapter_ids(block, seats, os_name):
    """Every id the adapter harnesses own for `seats` on `os_name`: the instance id (for a harness with a "seats" list, only its listed
    seats), and the legacy id of every seat where a harness has one. Test-edit (AGENT-41 run 4, Slice 2): seat-reviewer-codex is not owned."""
    ids = set()
    for harness, ad in block.items():
        if harness == "claude" or ad["driver"] is None or os_name not in ad["os"]:
            continue
        for seat in seats:
            if "seats" not in ad or seat in ad["seats"]:
                ids.add(instance_of(block, harness, seat))
            if "legacy_prefix" in ad:
                ids.add(ad["legacy_prefix"] + seat)
    return ids


def carries_seat_name(seat_env):
    """Whether a harness's seat_env puts the seat name on its instance: T3_SEAT (alone, or in the list of identities codex uses), or a
    launch-argument flag (pi's --name). Test-edit (AGENT-41 run 4, Slice 2): codex's seat_env is now a list."""
    names = seat_env if isinstance(seat_env, list) else [seat_env]
    return "T3_SEAT" in names or any(str(n).startswith("--") for n in names)


def is_adapter_shaped(name):
    """An id an adapter harness can own: a legacy prefix (codex-seat-, agy-seat-, pi-seat-, cursor-seat-) or codex's seat-<seat>-codex pattern."""
    return name.startswith(SeatInstanceFlagTest.ADAPTER_PREFIXES) or (name.startswith("seat-") and name.endswith("-codex"))


class SeatInstanceFlagTest(unittest.TestCase):
    """AGENT-41 run 3: the T3 seat instances for the adapter harnesses (t3_adapters in seats.json) are written only while their flag is on.
    Each render is of a scratch copy of the source with one flag changed, so the live tree is never touched. Personal Linux only (every
    adapter here lists linux, and the gate is the same in every OS)."""

    SEATS = ["lead", "builder", "planner", "reviewer", "scout", "computer"]

    @staticmethod
    def want_of(script):
        return json.loads(re.search(r"(?m)^WANT='(.*)'$", script).group(1))

    def test_a_flag_on_writes_one_instance_per_listed_seat_carrying_the_seat_name(self):
        """Codex writes instances only for t3_adapters.codex.seats (lead and builder). The other seats keep their adapter id out of the
        wanted set; a legacy codex-seat-<seat> entry is still owned, so an upgrade removes it (next test)."""
        want = self.want_of(WorkModeTest.render_personal(scratch_source(codex=True), "linux"))
        # Test-edit (AGENT-41 run 4, Slice 2): codex instances are seat-<seat>-codex, and carry both seat names plus CODEX_HOME (test_codex_seat_instances.py).
        self.assertEqual(sorted(k for k, v in want.items() if v.get("driver") == "codex"), ["seat-builder-codex", "seat-lead-codex"])
        for seat in ("lead", "builder"):
            entry = want[f"seat-{seat}-codex"]
            self.assertEqual((entry["driver"], entry["enabled"]), ("codex", True), seat)
            self.assertEqual(entry["environment"][:2], [{"name": "T3_SEAT", "value": seat, "sensitive": False},
                                                        {"name": "COORDINATOR_SEAT", "value": seat, "sensitive": False}], seat)
        self.assertEqual([k for k in want if k.startswith(("agy-seat-", "pi-seat-", "codex-seat-"))], [], "only the flagged harness writes")

    def test_legacy_codex_seat_ids_stay_owned_so_an_upgrade_removes_them(self):
        owned = WorkModeTest.owned_ids(WorkModeTest.render_personal(REPO, "linux"))
        for seat in self.SEATS:
            self.assertIn(f"codex-seat-{seat}", owned, seat)

    def test_all_flags_off_writes_no_adapter_instance(self):
        want = self.want_of(WorkModeTest.render_personal(REPO, "linux"))
        self.assertEqual([k for k in want if k.startswith(("codex-seat-", "agy-seat-", "pi-seat-"))], [])

    def test_the_claude_entry_forced_on_generates_nothing(self):
        off = set(self.want_of(WorkModeTest.render_personal(REPO, "linux")))
        forced = set(self.want_of(WorkModeTest.render_personal(scratch_source(claude=True), "linux")))
        self.assertEqual(forced, off)

    ADAPTER_PREFIXES = ("codex-seat-", "agy-seat-", "pi-seat-", "cursor-seat-")

    def test_container_mode_with_every_flag_on_renders_the_same_as_all_off(self):
        """Container mode (the pod has only Claude) owns and writes nothing for the adapter harnesses, whatever the flags say."""
        flagged = scratch_source(codex=True, antigravity=True, pi=True, cursor=True)
        off = render_template(REPO, "modify_private_settings.json.tmpl", container=True)
        self.assertEqual(render_template(flagged, "modify_private_settings.json.tmpl", container=True), off)
        self.assertEqual([i for i in WorkModeTest.owned_ids(off) if i.startswith(self.ADAPTER_PREFIXES)], [])

    def test_work_mode_with_every_flag_on_is_byte_identical(self):
        """The work profile gets no seat instances: its render is the same script whatever the adapter flags are."""
        flagged = scratch_source(codex=True, antigravity=True, pi=True, cursor=True)
        work = {"profile": "axon-work-computer"}
        self.assertEqual(render_template(flagged, "modify_private_settings.json.tmpl", **work), render_template(REPO, "modify_private_settings.json.tmpl", **work))

    def test_macos_with_every_flag_on_writes_and_owns_no_adapter_instance(self):
        """Every adapter lists linux only, so on macOS a flag changes nothing: no pi-seat-*, no codex-seat-*, no agy-seat-*."""
        flagged = scratch_source(codex=True, antigravity=True, pi=True, cursor=True)
        script = render_template(flagged, "modify_private_settings.json.tmpl", os_name="darwin")
        self.assertEqual([k for k in self.want_of(script) if k.startswith(self.ADAPTER_PREFIXES)], [])
        self.assertEqual([i for i in WorkModeTest.owned_ids(script) if i.startswith(self.ADAPTER_PREFIXES)], [])
        self.assertEqual(script, render_template(REPO, "modify_private_settings.json.tmpl", os_name="darwin"))

    def test_the_claude_entry_forced_on_owns_nothing_either(self):
        off = WorkModeTest.owned_ids(WorkModeTest.render_personal(REPO, "linux"))
        forced = WorkModeTest.owned_ids(WorkModeTest.render_personal(scratch_source(claude=True), "linux"))
        self.assertEqual(forced, off)

    SEED = REPO / "dot_config/private_agent-harness/create_seat-models.json"

    def test_pi_flag_on_writes_one_instance_per_seat_carrying_the_seat_name_in_launch_args(self):
        """Pi's seat_env is the launch argument --name (seats/CONTRACT.md, "T3 adapters"), so with the flag on each pi-seat-<seat> instance carries "--name seat:<seat> --extension <the seat guard's absolute path under the render's home>" in its launchArgs and no environment. Pi's driver takes launchArgs as a string passed to pi --mode rpc; the live check is AGENT-223."""
        want = self.want_of(WorkModeTest.render_personal(scratch_source(pi=True), "linux"))
        guard = f"{WorkModeTest._home}/.pi/agent/extensions/seat-guard/index.ts"
        for seat in self.SEATS:
            with self.subTest(seat=seat):
                entry = want[f"pi-seat-{seat}"]
                self.assertEqual((entry["driver"], entry["enabled"]), ("pi", True))
                self.assertEqual(entry["config"], {"launchArgs": f"--name seat:{seat} --extension {guard}"})
                self.assertNotIn("environment", entry)
        self.assertEqual([k for k in want if k.startswith("codex-seat-") or k.startswith("agy-seat-")], [])

    def test_the_adapter_seat_map_covers_every_seed_seat_except_main_and_coordinator(self):
        """Every seed seat's instance (seat-<x>, read from create_seat-models.json, lists included) is one of the adapter seats in the template, and
        main and coordinator sit outside the map. The only hand-made id in the seed is antigravity (the Neon reviewer, on purpose); a new hand-made id fails here."""
        seed = json.loads(self.SEED.read_text(encoding="utf-8"))
        def instance_ids(value):
            if isinstance(value, list):
                return [i for v in value for i in instance_ids(v)]
            if isinstance(value, dict):
                return [value["instanceId"]] if "instanceId" in value else []
            return []
        seeded = {key: instance_ids(seed[key]) for key in seed if key not in ("version", "main", "coordinator")}
        all_ids = {i for ids in seeded.values() for i in ids}
        seat_names = {i[len("seat-"):] for i in all_ids if i.startswith("seat-")}
        hand_made = all_ids - {f"seat-{s}" for s in seat_names}
        self.assertEqual(seat_names, set(self.SEATS))
        self.assertEqual(hand_made, {"antigravity"}, "a new hand-made id must be left out of the adapter map on purpose")
        self.assertEqual((seed["main"]["instanceId"], seed["coordinator"]["instanceId"]), ("antigravity", "coordinator"))
        want = self.want_of(WorkModeTest.render_personal(scratch_source(codex=True), "linux"))
        owned = WorkModeTest.owned_ids(WorkModeTest.render_personal(REPO, "linux"))
        # Test-edit (AGENT-41 run 4, Slice 2): codex instances are named seat-<seat>-codex, so the codex writes are found by driver, not by prefix.
        self.assertEqual({k for k, v in want.items() if v.get("driver") == "codex"}, {"seat-lead-codex", "seat-builder-codex"},
                         "codex writes instances only for t3_adapters.codex.seats")
        for main_or_coordinator in ("main", "coordinator"):
            self.assertNotIn(f"codex-seat-{main_or_coordinator}", owned)
            self.assertNotIn(f"seat-{main_or_coordinator}-codex", owned)

    @staticmethod
    def run_script_over(script, text):
        """A personal script run over `text` on stdin, in an empty home (the same env as WorkModeTest's malformed-input runs)."""
        return subprocess.run(["sh", "-c", script], input=text, capture_output=True, text=True,
                              timeout=30, env=dict(os.environ, HOME="/nonexistent-home-for-test"))

    def test_flags_off_the_personal_script_answers_every_fixture_as_the_merge_base_does(self):
        """With all flags off the settings the personal script writes are the merge base's, for every t3-hub fixture (stdout, stderr and
        return code). The live file is checked by hand after apply (see the run's proof output), not here: this test is hermetic."""
        head = WorkModeTest.render_personal(REPO, "linux")
        base = WorkModeTest.render_personal(WorkModeTest.merge_base_source(self), "linux")
        fixtures = sorted((REPO / "tests/t3-hub").rglob("*.json"))
        self.assertGreater(len(fixtures), 0)
        for path in fixtures:
            text = path.read_text(encoding="utf-8")
            with self.subTest(fixture=str(path.relative_to(REPO))):
                self.assertEqual(WorkModeTest.outcome(self.run_script_over(head, text)), WorkModeTest.outcome(self.run_script_over(base, text)))

    POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"
    LOADER = REPO / "dot_local/share/agent-harness/seats/load-seat-models.ts"
    NODE_HARNESS_OF = ('import { pathToFileURL } from "node:url";\n'
                       '// This fixture is Linux, whatever host runs it: the linux-only adapters below are routed as on personal Linux (an isolated child process).\n'
                       'Object.defineProperty(process, "platform", { value: "linux" });\n'
                       'const mod = await import(pathToFileURL(process.argv[1]).href);\n'
                       'console.log(JSON.stringify(process.argv.slice(2).map((id) => mod.harnessOfInstance(id))));')

    def harness_of(self, instance_ids, policy=None):
        """harnessOfInstance (load-seat-models.ts) for each id, run under node with `policy` (default: the repo's seats.json) as the policy."""
        done = subprocess.run(["node", "--input-type=module", "-e", self.NODE_HARNESS_OF, str(self.LOADER), *instance_ids],
                              env=dict(os.environ, SEATS_POLICY_PATH=str(policy or self.POLICY)), capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return dict(zip(instance_ids, json.loads(done.stdout)))

    def test_dispatch_proof_every_linux_adapter_seat_resolves_and_carries_its_seat_name(self):
        """Resolution and render level (not a change or stewards run: that is not covered here). The adapters are read from seats.json:
        every harness with a non-null driver that lists linux. Each <prefix><seat> resolves to its harness and the personal Linux render (every
        flag on in a scratch copy) carries the seat name: in its environment as T3_SEAT (seat_env T3_SEAT, codex and antigravity), or in its
        launchArgs as "<flag> <seat>" (seat_env a launch-argument flag), and for Pi as "--name seat:<seat> --extension <the seat guard's absolute path under the render's home>". Hand-made ids (antigravity, pi, codex) carry no seat name and are
        excluded. Claude: each seat-<seat> instance names seat-<seat>.json in its launchArgs."""
        policy = json.loads(self.POLICY.read_text(encoding="utf-8"))
        block = policy["t3_adapters"]
        adapters = [h for h, e in block.items() if e["driver"] is not None and "linux" in e["os"]]
        # Test-edit (AGENT-41 run 4, Slice 2): codex's seat_env is the list ["T3_SEAT", "COORDINATOR_SEAT"] and its instances are seat-<seat>-codex.
        carried = [h for h in adapters if carries_seat_name(block[h]["seat_env"])]
        self.assertEqual(sorted(carried), sorted(adapters), "every linux adapter needs a seat-name carrier")
        self.assertTrue(carried, "no linux adapter with a seat-name carrier: the proof would pass vacuously")
        want = self.want_of(WorkModeTest.render_personal(scratch_source(**{h: True for h in adapters}), "linux"))
        cases = [(h, instance_of(block, h, seat), seat) for h in carried for seat in listed_seats(block, h, self.SEATS)]
        self.assertEqual(len(cases), sum(len(listed_seats(block, h, self.SEATS)) for h in carried))
        # Resolution is read against the flags-on policy copy, so codex's dedicated routes are live there (the shipped policy has codex off,
        # where they are unrouteable: checked below). A codex seat not in its seats list has no route on either.
        enabled_policy = scratch_source(**{h: True for h in adapters}) / "dot_local/share/agent-harness/seats/seats.json"
        unlisted = [f"seat-{s}-codex" for s in self.SEATS if s not in block["codex"]["seats"]]
        if old_suite.OLD:
            resolved = self.harness_of([iid for _, iid, _ in cases] + [f"seat-{s}" for s in self.SEATS] + ["antigravity", "pi", "codex"], policy=enabled_policy)
            self.assertEqual(list(self.harness_of(unlisted, policy=enabled_policy).values()), [None] * len(unlisted))
        else:
            resolved = self.harness_of([iid for _, iid, _ in cases] + [f"seat-{s}" for s in self.SEATS] + ["antigravity", "pi", "codex"] + unlisted, policy=enabled_policy)
            self.assertEqual([resolved[iid] for iid in unlisted], [None] * len(unlisted))
        self.assertEqual(list(self.harness_of(["seat-lead-codex", "seat-builder-codex"]).values()), [None, None], "codex is off in the shipped policy")
        for harness, iid, seat in cases:
            with self.subTest(instance=iid):
                seat_env = block[harness]["seat_env"]
                if isinstance(seat_env, list):
                    self.assertIn({"name": "T3_SEAT", "value": seat, "sensitive": False}, want[iid]["environment"])
                    self.assertIn({"name": "COORDINATOR_SEAT", "value": seat, "sensitive": False}, want[iid]["environment"])
                elif seat_env == "T3_SEAT":
                    self.assertEqual(want[iid]["environment"], [{"name": "T3_SEAT", "value": seat, "sensitive": False}])
                else:
                    expected = f"{seat_env} {seat}"
                    if harness == "pi":
                        guard = f"{WorkModeTest._home}/.pi/agent/extensions/seat-guard/index.ts"
                        expected = f"{seat_env} seat:{seat} --extension {guard}"
                    self.assertEqual(want[iid]["config"]["launchArgs"], expected)
        for harness, iid, _ in cases:
            with self.subTest(resolves=iid):
                self.assertEqual(resolved[iid], harness)
        for seat in self.SEATS:
            with self.subTest(claude=seat):
                self.assertEqual(resolved[f"seat-{seat}"], "claude")
                self.assertIn(f"seat-{seat}.json", want[f"seat-{seat}"]["config"]["launchArgs"])
        for hand_made in ("antigravity", "pi", "codex"):
            with self.subTest(hand_made=hand_made):
                self.assertNotIn("T3_SEAT", json.dumps(want.get(hand_made, {})))


_RENDER_TEMPLATE_CACHE = {}


def render_template(source, name, profile="personal", os_name="linux", container=False):
    """The T3 template `name` (under dot_t3/private_userdata) rendered from `source` for one profile, OS and container switch. The scratch
    config holds only the data each mode needs, and every render shares one fixed home, so a render depends on the source alone."""
    key = (str(source), name, profile, os_name, container)
    if not old_suite.OLD and key in _RENDER_TEMPLATE_CACHE:
        return _RENDER_TEMPLATE_CACHE[key]
    home = Path(tempfile.gettempdir()) / "run3-gate-home"
    home.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "c.yaml"
        extra = "  container:\n    enabled: true\n" if container else ""
        cfg.write_text("data:\n  profile: %s\n%s  hub:\n    enabled: false\n" % (profile, extra))
        tpl = (Path(source) / "dot_t3/private_userdata" / name).read_text()
        src = source_slice.source_for(tpl) if (Path(source) == REPO and not old_suite.OLD) else source
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "execute-template", "--override-data",
                            json.dumps({"chezmoi": {"os": os_name}})],
                           input=tpl, capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=str(home)))
        assert r.returncode == 0, r.stderr
        if not old_suite.OLD:
            _RENDER_TEMPLATE_CACHE[key] = r.stdout
        return r.stdout


def run_modify(script, text):
    """Run a rendered modify script over `text` (its input) and return what it writes.

    The script is executed directly, as chezmoi runs a modify_ template, so a missing `#!/bin/sh` line fails here too
    (run through bash, it passed and the real apply failed with 'exec format error')."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "modify.sh"
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        r = subprocess.run([str(path)], input=text, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        return r.stdout


class PickerHidingTest(unittest.TestCase):
    """AGENT-41 run 3: the picker hides the models of each adapter seat instance. T3 keeps that list per instance in client-settings.json
    (providerModelPreferences[<instanceId>]), so modify_client-settings.json.tmpl owns the same ids as modify_private_settings.json.tmpl. These
    tests render the template from scratch copies (flags on) and from the live tree (flags off)."""

    POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"
    CLIENT = "modify_client-settings.json.tmpl"
    SEATS = ["lead", "builder", "planner", "reviewer", "scout", "computer"]

    def test_the_seat_list_is_the_seats_json_seats_that_run_on_a_harness(self):
        """The templates derive the adapter seats from seats.json (.chezmoitemplates/t3_adapter_seats); SEATS must match that rule."""
        seats = json.loads(self.POLICY.read_text(encoding="utf-8"))["seats"]
        derived = sorted(name for name, seat in seats.items() if "variant_of" not in seat and seat["capability"] in ("lead", "worker", "read-only"))
        self.assertEqual(sorted(self.SEATS), derived)

    def test_a_flag_on_hides_each_seat_instances_models_per_instance(self):
        block = json.loads(self.POLICY.read_text(encoding="utf-8"))["t3_adapters"]
        drivers = [h for h, e in block.items() if e["driver"] is not None]
        self.assertTrue(drivers, "no harness with a driver: the test would pass vacuously")
        for harness in drivers:
            with self.subTest(harness=harness):
                script = render_template(scratch_source(**{harness: True}), self.CLIENT)
                out = json.loads(run_modify(script, json.dumps({"favorites": [1], "providerModelPreferences": {"claude-hub": {"hiddenModels": ["x"], "modelOrder": []}}})))
                prefs = out["providerModelPreferences"]
                wanted = listed_seats(block, harness, self.SEATS)
                for seat in self.SEATS:
                    iid = instance_of(block, harness, seat)  # Test-edit (AGENT-41 run 4, Slice 2): codex's id is seat-<seat>-codex (instance_pattern)
                    if seat in wanted:
                        self.assertEqual(prefs[iid], {"hiddenModels": block[harness]["hidden_models"], "modelOrder": []}, seat)
                    else:
                        self.assertNotIn(iid, prefs, "a seat outside the harness's seats list gets no picker entry: " + seat)
                self.assertEqual(prefs["claude-hub"], {"hiddenModels": ["x"], "modelOrder": []}, "keys it does not own pass through")
                self.assertEqual(out["favorites"], [1])

    def test_all_flags_off_passes_every_fixture_and_the_live_copy_through_byte_for_byte(self):
        script = render_template(REPO, self.CLIENT)
        inputs = sorted((REPO / "tests/t3-hub").glob("*.json"))
        live = Path.home() / ".t3/userdata/client-settings.json"
        if live.exists():
            inputs.append(live)
        self.assertTrue(inputs, "no input to pass through")
        for path in inputs:
            with self.subTest(input=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertEqual(run_modify(script, text), text)

    def test_all_flags_off_passes_blank_input_through_unchanged(self):
        """A fresh machine has no client-settings.json. With nothing hidden, zero bytes or whitespace only comes out as it went in (not {})."""
        script = render_template(REPO, self.CLIENT)
        for text in ("", " \n\t\n"):
            with self.subTest(text=repr(text)):
                self.assertEqual(run_modify(script, text), text)

    def test_a_flag_on_with_blank_input_still_writes_the_hidden_models(self):
        block = json.loads(self.POLICY.read_text(encoding="utf-8"))["t3_adapters"]
        drivers = [h for h, e in block.items() if e["driver"] is not None]
        self.assertTrue(drivers, "no harness with a driver: the test would pass vacuously")
        for harness in drivers:
            script = render_template(scratch_source(**{harness: True}), self.CLIENT)
            for text in ("", " \n\t\n"):
                with self.subTest(harness=harness, text=repr(text)):
                    prefs = json.loads(run_modify(script, text))["providerModelPreferences"]
                    wanted = listed_seats(block, harness, self.SEATS)
                    for seat in self.SEATS:
                        iid = instance_of(block, harness, seat)  # Test-edit (AGENT-41 run 4, Slice 2): see test_a_flag_on_hides_each_...
                        if seat in wanted:
                            self.assertEqual(prefs[iid], {"hiddenModels": block[harness]["hidden_models"], "modelOrder": []}, seat)
                        else:
                            self.assertNotIn(iid, prefs, seat)

    def test_the_rendered_script_emits_no_comment_lines_but_its_shebang(self):
        """Template notes are Go comments ({{- /* */}}), never emitted # lines: the only # line the script may print is its #!/bin/sh."""
        script = render_template(REPO, self.CLIENT)
        comments = [line for line in script.splitlines() if line.lstrip().startswith("#")]
        self.assertEqual(comments, ["#!/bin/sh"])

    def test_turning_a_flag_off_again_removes_its_instances_hiding_and_keeps_the_rest(self):
        script = render_template(REPO, self.CLIENT)
        text = json.dumps({"providerModelPreferences": {"codex-seat-builder": {"hiddenModels": ["gpt-6.2-sol"], "modelOrder": []}, "claude-hub": {"hiddenModels": [], "modelOrder": []}}})
        out = json.loads(run_modify(script, text))
        self.assertEqual(out, {"providerModelPreferences": {"claude-hub": {"hiddenModels": [], "modelOrder": []}}})

    def test_container_mode_with_every_flag_on_renders_the_same_script_as_all_off(self):
        flagged = scratch_source(codex=True, antigravity=True, pi=True, cursor=True)
        self.assertEqual(render_template(flagged, self.CLIENT, container=True), render_template(REPO, self.CLIENT, container=True))

    def test_macos_with_every_flag_on_hides_no_adapter_instance(self):
        flagged = scratch_source(codex=True, antigravity=True, pi=True, cursor=True)
        script = render_template(flagged, self.CLIENT, os_name="darwin")
        self.assertEqual(script, render_template(REPO, self.CLIENT, os_name="darwin"))

    def test_the_owned_ids_are_the_same_set_as_the_settings_script_owns(self):
        """Both templates own the same <prefix><seat> ids, so an id is never hidden by one and left to the other."""
        for source, os_name in ((scratch_source(codex=True, pi=True, antigravity=True), "linux"),
                                (scratch_source(codex=True, pi=True, antigravity=True), "darwin")):
            with self.subTest(os=os_name):
                settings = WorkModeTest.owned_ids(render_template(source, "modify_private_settings.json.tmpl", os_name=os_name))
                client = json.loads(re.search(r"(?m)^OWNED_PREFS='(.*)'$", render_template(source, self.CLIENT, os_name=os_name)).group(1))
                # Test-edit (AGENT-41 run 4, Slice 2): codex's ids are seat-<seat>-codex as well as codex-seat-<seat>, so the filter is by shape.
                self.assertEqual(sorted(i for i in settings if is_adapter_shaped(i)), sorted(client))


if __name__ == "__main__":
    unittest.main()
