"""dot_codex/modify_hooks.json.tmpl wires the browse-only guard into ~/.codex/hooks.json on both desktop profiles by way of
.chezmoitemplates/codex_guard_command: ONE PreToolUse hook command that runs both guards, the pattern-kill classifier first
and then browse_only_hook.py --harness codex, failing open on errors and preserving exit 2 from either. One command keeps the
trust handling unchanged: Codex skips a hook it has not trusted, and codex_trust_hooks.py (run after every apply by
run_after_90_codex_hook_trust.sh.tmpl) trusts the hook whose command EQUALS the rendered guard command, so the new command is
re-granted by the existing step and no second trust entry is needed. When the command itself changes, the previous texts move to
.chezmoitemplates/codex_guard_command_previous and the installer replaces a group holding one of them in place with the new one (same
position, owner groups untouched, never a second group); CodexAdapterUpgrade proves that upgrade. The rendered command is run against the shared cases file
with a scratch HOME and XDG_STATE_HOME: refuse exits 2 with the reason on stderr, allow exits 0. Real chezmoi and jq, no real
HOME, no browser, and no live Codex session: the hook is proven
with the rendered command and real Codex-shaped payloads only, the same way tests/agent-kill-guard/test_codex_hook.py does it.

tests/browse-only/cases.json (owned by the core step) is a JSON list of cases
    {"name": str, "tool_name": str, "tool_input": {...}, "expect": "refuse" | "allow"}
with tool_name in the Claude shape the core decides. Every adapter module in this directory runs the same file. Codex's hook
only fires on its Bash tool (the matcher is ^Bash$), so only the Bash cases reach the command; the wiring test asserts the
matcher, which is what keeps every other tool away from it. Cursor translates the cases into its own shapes; Claude and Pi see
them as they are.

Hook-path substitution, documented: the command reads
    $HOME/.local/share/agent-harness/hooks/refuse_pattern_kill.py and .../browse_only_hook.py
with $HOME expanded when it runs. The test points HOME at a scratch dir and copies the clone's hook scripts into
<scratch>/.local/share/agent-harness/hooks/ - exactly where chezmoi deploys dot_local/share/agent-harness/hooks/* - so the
command runs the clone's hooks under the rendered wiring. XDG_STATE_HOME points at a second scratch dir, so the refusal log
lands outside the real home.
"""
import functools
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("AGENT_HARNESS_GUARD_LOG", os.devnull)  # the classifier logs each refusal; a test run leaves no record in the real state dir

try:
    import tomllib
except ImportError:  # Python before 3.11
    tomllib = None

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tests/support"))
import _runner  # noqa: E402
import hooks_render  # noqa: E402  (the hooks folder as a profile renders it: bash_rules.py is a template)
import old_suite  # noqa: E402

HOOKS_TMPL = ROOT / "dot_codex/modify_hooks.json.tmpl"
CONFIG_TMPL = ROOT / "dot_codex/modify_private_config.toml.tmpl"
TRUST_TMPL = ROOT / "run_after_90_codex_hook_trust.sh.tmpl"
COMMAND = (ROOT / ".chezmoitemplates/codex_guard_command").read_text().strip()
PREVIOUS_COMMANDS = [line for line in (ROOT / ".chezmoitemplates/codex_guard_command_previous").read_text().splitlines() if line.strip()]
OLD_COMMAND = PREVIOUS_COMMANDS[0]  # the pattern-kill-only command a live hooks.json made before the browse-only guard was added
CLASSIFIER = ROOT / "dot_local/share/agent-harness/hooks/refuse_pattern_kill.py"
PERSONAL = {"profile": "personal", "hub": {"enabled": True}, "t3Hub": {"enabled": False}}
WORK = {"profile": "axon-work-computer", "hub": {"enabled": False}}
PROFILES = {"personal": PERSONAL, "axon-work-computer": WORK}
BROWSER_SERVER = re.compile(r"playwright|puppeteer|selenium|chrome|chromium|browser", re.IGNORECASE)


@functools.lru_cache(maxsize=None)
def _render_cached(template_str, data_json):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": json.loads(data_json)}))
        r = subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
                           input=Path(template_str).read_text(), capture_output=True, text=True, timeout=120, env=dict(os.environ, HOME=tmp))
    assert r.returncode == 0, r.stderr
    return r.stdout


def render(template, data):
    return _render_cached(str(template), json.dumps(data, sort_keys=True))


def run_rendered(script, existing):
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
        f.write(script)
    try:
        return subprocess.run(["sh", f.name], input=existing, capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(f.name)


def modify(profile, existing):
    r = run_rendered(render(HOOKS_TMPL, PROFILES[profile]), existing)
    assert r.returncode == 0, r.stderr
    return r.stdout


def our_groups(hooks_json):
    return [g for g in hooks_json.get("hooks", {}).get("PreToolUse", [])
            if any(h.get("command") == COMMAND for h in g.get("hooks", []))]


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class CodexAdapterWiring(unittest.TestCase):
    def test_both_profiles_get_one_guard_group_whose_command_is_exactly_the_shared_command(self):
        # Equality, never a substring, is what codex_trust_hooks.py trusts by; the group is appended last.
        for profile in PROFILES:
            with self.subTest(profile=profile):
                out = json.loads(modify(profile, ""))
                groups = our_groups(out)
                self.assertEqual(len(groups), 1, groups)
                self.assertEqual(groups[0]["matcher"], "^(Bash|mcp__.*)$")
                self.assertEqual([h["command"] for g in groups for h in g["hooks"]], [COMMAND])

    def test_a_reapply_is_idempotent_and_owner_hooks_are_kept(self):
        owner = {"hooks": {"PreToolUse": [{"matcher": "^Bash$", "hooks": [{"type": "command", "command": "echo someone-elses-hook", "timeout": 5}]}]}}
        for profile in PROFILES:
            with self.subTest(profile=profile):
                once = json.loads(modify(profile, json.dumps(owner)))
                self.assertEqual([h["command"] for h in once["hooks"]["PreToolUse"][0]["hooks"]], ["echo someone-elses-hook"])
                self.assertEqual(our_groups(once), our_groups(json.loads(modify(profile, json.dumps(once)))))


def old_group():
    """The group a live hooks.json holds from before the command changed: the old installer's exact output."""
    return {"matcher": "^Bash$", "hooks": [{"type": "command", "command": OLD_COMMAND, "timeout": 20}]}

def new_group():
    return {"matcher": "^(Bash|mcp__.*)$", "hooks": [{"type": "command", "command": COMMAND, "timeout": 45, "onFailure": "block"}]}

def bash_only_group():
    """A live hooks.json from before Codex hooked MCP tools: the current command, still on ^Bash$ only."""
    return {"matcher": "^Bash$", "hooks": [{"type": "command", "command": COMMAND, "timeout": 45, "onFailure": "block"}]}

@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class CodexAdapterUpgrade(unittest.TestCase):
    """The installer's upgrade path: a hooks.json holding a previous guard command is upgraded in place, never appended to."""

    def owner_group(self, command):
        return {"matcher": "^Read$", "hooks": [{"type": "command", "command": command, "timeout": 9}]}

    def assert_upgraded(self, profile, groups_in):
        """One group of ours, the new command, in the old group's position; every other group back exactly as it went in."""
        before = json.loads(modify(profile, json.dumps({"hooks": {"PreToolUse": groups_in}})))
        out_groups = before["hooks"]["PreToolUse"]
        ours = [i for i, g in enumerate(out_groups) if any(h.get("command") == COMMAND for h in g.get("hooks", []))]
        stale = [i for i, g in enumerate(out_groups) if any(h.get("command") in PREVIOUS_COMMANDS for h in g.get("hooks", []))]
        self.assertEqual(ours, [groups_in.index(old_group())], out_groups)
        self.assertEqual(stale, [], out_groups)
        self.assertEqual(out_groups[ours[0]], new_group(), out_groups)
        for i, g in enumerate(groups_in):
            if i != ours[0]:
                self.assertEqual(out_groups[i], g, out_groups)
        # A second render of the upgraded file is the identity.
        self.assertEqual(json.loads(modify(profile, json.dumps(before))), before)
        return before

    def test_an_old_group_between_owner_groups_is_replaced_in_place(self):
        for profile in PROFILES:
            with self.subTest(profile=profile):
                self.assert_upgraded(profile, [self.owner_group("echo before"), old_group(), self.owner_group("echo after")])

    def test_an_old_group_beside_an_unrelated_owner_group_is_replaced_in_place(self):
        for profile in PROFILES:
            with self.subTest(profile=profile):
                self.assert_upgraded(profile, [old_group(), self.owner_group("echo someone-elses-hook")])

    def test_a_file_already_holding_the_new_group_is_left_byte_for_byte(self):
        owner = self.owner_group("echo someone-elses-hook")
        for profile in PROFILES:
            with self.subTest(profile=profile):
                once = json.loads(modify(profile, json.dumps({"hooks": {"PreToolUse": [owner, new_group()]}})))
                self.assertEqual(json.loads(modify(profile, json.dumps(once))), once)

    def test_an_existing_bash_only_group_with_the_current_command_upgrades_its_matcher_in_place(self):
        before_owner = self.owner_group("echo before")
        after_owner = self.owner_group("echo after")
        for profile in PROFILES:
            with self.subTest(profile=profile):
                upgraded = json.loads(modify(profile, json.dumps({"hooks": {"PreToolUse": [before_owner, bash_only_group(), after_owner]}})))
                groups = upgraded["hooks"]["PreToolUse"]
                self.assertEqual(groups[:3], [before_owner, new_group(), after_owner])
                self.assertEqual(json.loads(modify(profile, json.dumps(upgraded))), upgraded)

@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class CodexAdapterCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        rendered = hooks_render.hooks_dir()  # the classifier and its bash_rules, as a profile renders them
        for profile in PROFILES:
            home = cls.tmp / ("home-" + profile)
            deployed = home / ".local/share/agent-harness/hooks"
            deployed.mkdir(parents=True)
            for src in sorted(rendered.iterdir()):
                if src.is_file():
                    shutil.copy(src, deployed / src.name)
            for name in ("browse_only_hook.py", "browse_only.py"):
                shutil.copy(_runner.hook_of(profile).with_name(name), deployed / name)
            (cls.tmp / ("state-" + profile)).mkdir(parents=True)
        # Load rendered refuse_pattern_kill.py once for in-process fast-path replay.
        rendered_cls = rendered / CLASSIFIER.name
        old_path = list(sys.path)
        sys.path.insert(0, str(rendered))
        try:
            spec = importlib.util.spec_from_file_location("_codex_classifier_inproc", rendered_cls)
            cls._classifier_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls._classifier_mod)
        finally:
            sys.path[:] = old_path

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run_classifier_inproc(self, raw, home, state):
        old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
        old_home, old_state = os.environ.get("HOME"), os.environ.get("XDG_STATE_HOME")
        old_path = list(sys.path)
        out_buf, err_buf = io.StringIO(), io.StringIO()
        try:
            os.environ["HOME"] = str(home)
            os.environ["XDG_STATE_HOME"] = str(state)
            sys.stdin = io.StringIO(raw)
            sys.stdout = out_buf
            sys.stderr = err_buf
            try:
                rc = self._classifier_mod.main([])
            except SystemExit as exc:
                rc = 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
            return subprocess.CompletedProcess([str(CLASSIFIER)], int(rc or 0), out_buf.getvalue(), err_buf.getvalue())
        finally:
            sys.path[:] = old_path
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_state is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_state
            sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err

    def run_command(self, profile, payload, force_subprocess=False):
        raw = json.dumps(payload)
        home = self.tmp / ("home-" + profile)
        state = self.tmp / ("state-" + profile)
        if old_suite.OLD or force_subprocess:
            return subprocess.run(["sh", "-c", COMMAND], input=raw, capture_output=True, text=True, timeout=30,
                                  env=dict(os.environ, HOME=str(home), XDG_STATE_HOME=str(state)))
        r1 = self._run_classifier_inproc(raw, home, state)
        if r1.returncode == 2:
            return r1
        return _runner.run_hook_inproc(raw, harness="codex", home=home, state=state, profile=profile)

    def test_the_rendered_hook_command_refuses_and_allows_the_shared_bash_and_mcp_cases(self):
        # Codex's guard matcher is ^(Bash|mcp__.*)$ (asserted in CodexAdapterWiring), so both Bash and MCP calls reach it.
        for profile in PROFILES:
            seen_expect = set()
            for case in (c for c in _runner.cases(profile=profile) if c["tool_name"] == "Bash" or c["tool_name"].startswith("mcp__")):
                tool_name = case["tool_name"]
                if tool_name.startswith("mcp__t3-code__"):
                    tool_name = "mcp__t3_code__" + tool_name[len("mcp__t3-code__"):]
                with self.subTest(profile=profile, case=case.get("name", case), tool=tool_name):
                    first = (case["tool_name"] == "Bash", case["expect"]) not in seen_expect
                    seen_expect.add((case["tool_name"] == "Bash", case["expect"]))
                    r = self.run_command(profile, {"tool_name": tool_name, "tool_input": case["tool_input"]}, force_subprocess=first)
                    if case["expect"] == "refuse":
                        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                        self.assertIn("Browse", r.stderr)
                    else:
                        self.assertEqual(case["expect"], "allow", case.get("expect"))
                        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_card_examples_codex_mcp_tools(self):
        """The three examples of card fc91a66a: T3 preview refused naming Browse; Browse opens a page; Plane project list works."""
        for profile in PROFILES:
            matcher = our_groups(json.loads(modify(profile, "")))[0]["matcher"]
            for tool_name, tool_input in (
                ("mcp__t3_code__preview_open", {"url": "https://example.com"}),
                ("mcp__t3_code__tool_call", {"name": "preview_open", "arguments": {"url": "https://example.com"}}),
            ):
                with self.subTest(profile=profile, refused=tool_name):
                    self.assertRegex(tool_name, matcher)
                    r = self.run_command(profile, {"tool_name": tool_name, "tool_input": tool_input}, force_subprocess=True)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn("Browse", r.stderr)
            for tool_name, tool_input in (
                ("mcp__browse__execute", {"command": "pkill -f fake", "code": "await page.goto('https://example.com')"}),
                ("mcp__plane__project", {"action": "list"}),
                ("mcp__shartifacts__create_artifact", {"title": "t"}),
                ("mcp__t3_code__t3_preview_close", {}),
                ("mcp__t3_code__tool_call", {"name": "t3_thread_read", "arguments": {"threadId": "x"}}),
            ):
                with self.subTest(profile=profile, allowed=tool_name):
                    self.assertRegex(tool_name, matcher)
                    r = self.run_command(profile, {"tool_name": tool_name, "tool_input": tool_input}, force_subprocess=True)
                    self.assertEqual((r.returncode, r.stderr), (0, ""))


class CodexGuardCommand(unittest.TestCase):
    """The combined command itself: both guards in one hook command, exit 2 preserved from either, fail open on everything else."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.hooks = self.tmp / ".local/share/agent-harness/hooks"
        self.hooks.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_command(self, payload):
        return subprocess.run(["sh", "-c", COMMAND], input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, HOME=str(self.tmp), XDG_STATE_HOME=str(self.tmp / "state")))

    def deploy(self, name, text):
        (self.hooks / name).write_text(text)

    def test_with_neither_guard_present_the_command_allows(self):
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "open -a 'Google Chrome'"}})
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_the_pattern_kill_refusal_comes_through_as_exit_2(self):
        shutil.copy(CLASSIFIER, self.hooks / CLASSIFIER.name)
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "pkill -f x"}})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("pkill is refused", r.stderr)

    def test_the_browse_hook_refusal_comes_through_as_exit_2_with_its_stderr(self):
        self.deploy("browse_only_hook.py", "import sys\nsys.stdin.read()\nprint('browse says no', file=sys.stderr)\nsys.exit(2)\n")
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("browse says no", r.stderr)

    def test_the_browse_hook_allowing_leaves_exit_0(self):
        self.deploy("browse_only_hook.py", "import sys\nsys.stdin.read()\nsys.exit(0)\n")
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_a_crashing_browse_hook_fails_open(self):
        self.deploy("browse_only_hook.py", "import sys\nsys.exit(1)\n")
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_the_payload_reaches_the_browse_hook_unchanged(self):
        self.deploy("browse_only_hook.py",
                    "import json, sys\npayload = json.load(sys.stdin)\nassert payload == {'tool_name': 'Bash', 'tool_input': {'command': 'open -a Chrome'}}, payload\n")
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "open -a Chrome"}})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_each_guard_decides_when_the_other_is_missing(self):
        self.deploy("browse_only_hook.py", "import sys\nsys.stdin.read()\nsys.exit(0)\n")
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "pkill -f x"}})
        self.assertEqual((r.returncode, r.stderr), (0, ""))  # no classifier deployed: the browse hook alone decides, and it allows
        (self.hooks / "browse_only_hook.py").unlink()
        shutil.copy(CLASSIFIER, self.hooks / CLASSIFIER.name)
        r = self.run_command({"tool_name": "Bash", "tool_input": {"command": "pkill -f x"}})
        self.assertEqual(r.returncode, 2, r.stderr)  # no browse hook deployed: the classifier alone decides, and it refuses


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
@unittest.skipUnless(tomllib, "tomllib needed (Python 3.11+)")
class CodexConfigNoBrowserMcpServer(unittest.TestCase):
    def rendered_config(self, profile):
        r = run_rendered(render(CONFIG_TMPL, PROFILES[profile]), "")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_the_rendered_codex_config_configures_no_browser_mcp_server(self):
        # No [mcp_servers.*] table whose name names a browser, except browse; the hook and the rules file are the enforcement,
        # so a browser-driving MCP server in the config would be a route the guard cannot close.
        for profile in PROFILES:
            with self.subTest(profile=profile):
                config = tomllib.loads(self.rendered_config(profile))
                servers = [name.removeprefix("mcp_servers.") for name in config if name.startswith("mcp_servers.")]
                bad = [s for s in servers if BROWSER_SERVER.search(s) and s != "browse"]
                self.assertEqual(bad, [], bad)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class CodexTrustTargetsTheGuardCommand(unittest.TestCase):
    def trust_cmd(self, profile):
        rendered = render(TRUST_TMPL, PROFILES[profile])
        line = next(l for l in rendered.splitlines() if l.startswith("CMD="))
        return shlex.split(line)[0][len("CMD="):]  # the value the template shquote()d onto the CMD= line

    def test_the_trust_step_re_grants_exactly_the_rendered_hook_command(self):
        # Codex skips an untrusted hook; codex_trust_hooks.py trusts the hook whose command equals the one this template passes.
        # The real app-server flow that grants it is exercised by tests/agent-kill-guard/test_codex_hook.py against the same template.
        for profile in PROFILES:
            with self.subTest(profile=profile):
                self.assertEqual(self.trust_cmd(profile), COMMAND)


if __name__ == "__main__":
    unittest.main()
