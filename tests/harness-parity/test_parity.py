"""Installed files, wiring and settings. Run with python3 -m unittest discover -s tests/harness-parity -v."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest import mock

REPO = Path(os.environ.get("DOTFILES_ROOT", Path(__file__).resolve().parents[2]))
SCRIPT = Path(__file__).resolve().parents[2] / "scripts/harness_parity.py"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPT.parent), str(REPO / "tests/support")]
import harness_parity as hp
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
        self.actual["claude-worker"] += RULE
        self.fault("instruction", "claude-worker")

    def test_only_guards_wired_somewhere_are_required_everywhere(self):
        table = {"claude": set(), "pi": set()}
        self.assertEqual(list(hp.guard_failures(WORK, table)), [])
        table["pi"].add("browse-only")
        self.assertEqual([(f["harness"], f["item"]) for f in hp.guard_failures(WORK, table)],
                         [("claude", "browse-only")])

    def test_which_guards_an_installed_group_counts_for(self):
        def group(matcher, *names):
            return {"enabled": True, "PreToolUse": [{"matcher": matcher, "hooks": [
                {"command": f'python3 -I "$HOME/.local/share/agent-harness/hooks/{name}"'} for name in names]}]}

        both = ("browse_only_antigravity.py", "vouch_adapter.py")
        for harness, matcher, installed, enabled, expected in (
            ("gemini", "*", both, True, {"browse-only", "shartifact-vouch"}),
            ("gemini", "run_command", both, True, set()),
            ("gemini", "*", both[:1], True, {"browse-only"}),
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

    def live(self, log, *flags, as_json=True):
        return subprocess.run([sys.executable, SCRIPT, "--live", "--home", self.home, "--source", self.source,
                               "--log", log, *(["--json"] if as_json else []), *flags], env=self.env, cwd=self.home, text=True,
                              capture_output=True, timeout=10)


CHAT = "seat-homelab-chat"
JUDGE = "claude-judge"
SCOUT = "seat-scout"
SCOUT_DENIES = ["Edit", "Write", "NotebookEdit", "CronCreate", "CronDelete",
                "ScheduleWakeup", "SendMessage", "mcp__t3-code"]
AGY_PROFILE = Path(".t3/userdata/providers/antigravity") / hashlib.sha256(b"antigravity").hexdigest()


def t3_inputs(home):
    fleet = home / ".claude/fleet"
    providers = {name: dict(driver=name, enabled=True)
                 for name in ("claudeAgent", "codex", "antigravity", "cursor", "pi")}
    providers[SCOUT] = dict(driver="claudeAgent", enabled=True, config=dict(
        launchArgs=f"--settings '{fleet}/seat-scout.json' --add-dir '{fleet}/worker'"))
    providers[JUDGE] = dict(driver="claudeAgent", enabled=True, config=dict(
        launchArgs=f"--bare --settings {fleet}/judge.json --tools NoTools --disallowedTools mcp__t3-code "
                   f"--strict-mcp-config --mcp-config {fleet}/mcp-scout.json --disable-slash-commands"))
    for key, args in (
        ("coordinator", f"--settings '{home}/external settings.json'"),
        (CHAT, f"--settings {fleet}/{CHAT}.json --strict-mcp-config --mcp-config {fleet}/mcp-homelab-chat.json"),
    ):
        env = [{"name": "CLAUDE_CODE_FIZZY_GROVE", "value": "hidden-env"}]
        if key == CHAT:
            env.append({"name": "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"})
        providers[key] = dict(driver="claudeAgent", enabled=True, environment=env,
                              displayName="Claude (coordinator)" if key == "coordinator" else "Claude (homelab-chat)",
                              config=dict(autoCompactWindow="200000", launchArgs=args))
    models = {name: {"instanceId": target} for name, target in (
        ("main", "antigravity"), ("lead", "antigravity"), ("coordinator", "coordinator"),
        ("builder", "codex"), ("computer", "codex"), ("scout", SCOUT))}
    models["reviewers"] = [{"name": "opus", "instanceId": "claudeAgent"},
                           {"name": "neon", "instanceId": "antigravity"},
                           {"name": "astra", "instanceId": "codex"}]
    return providers, models


class Wiring(unittest.TestCase):
    """The hook decisions with a stand-in installer: `script` is a function here, called with the installed hooks."""
    OURS = {"hooks": [{"command": "/hooks/browse_only_hook.py"}, {"command": "second"}]}
    USERS = {"hooks": [{"command": "a user's own"}]}

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        stub = mock.patch.object(hp, "modify_hooks", lambda script, hooks: script(hooks))
        stub.start()
        self.addCleanup(stub.stop)

    def installs(self, *replayed):
        """An installer that writes OURS into an empty file, and leaves an installed file alone or answers `replayed` for it."""
        def script(hooks):
            if hooks == {}:
                return {"hooks": {"PreToolUse": [self.OURS]}}
            return {"hooks": {"PreToolUse": list(replayed)}} if replayed else hooks
        return script

    def check(self, groups, script=None, harness="claude", **settings):
        path = self.home / hp.HOOK_MODIFIERS[harness][1]
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(settings, hooks={"PreToolUse": groups})))
        guards = set()
        found = list(hp.check_wiring(self.home, "personal", harness, script or self.installs(), {"browse_only_hook.py"}, guards))
        return [(f["kind"], f["item"], f["detail"]) for f in found], guards

    def test_each_managed_group_must_be_installed_exactly_once(self):
        drift = [("hooks", "wiring", "managed hooks missing, stale or changed")]
        for groups, expected, counted in (([self.OURS], [], True), ([self.USERS, self.OURS], [], True), ([self.USERS], drift, False),
                                          ([self.OURS, self.OURS], drift, False), (None, drift, False)):
            with self.subTest(groups=groups):
                self.assertEqual(self.check(groups), (expected, {"browse-only"} if counted else set()))

    def test_a_group_the_installer_would_remove_or_cannot_read_is_a_fault(self):
        self.assertEqual(self.check([self.USERS, self.OURS], self.installs(self.OURS))[0], [("hooks", "wiring", "managed hooks missing, stale or changed")])
        self.assertEqual(self.check([self.USERS, self.OURS], self.installs(self.OURS, self.USERS))[0], [])  # another order is no change

        def refuses(hooks):
            if hooks:
                raise subprocess.CalledProcessError(1, "installer")
            return self.installs()(hooks)

        self.assertEqual(self.check([self.OURS], refuses), ([("hooks", "wiring", "invalid installed hooks")], set()))
        with self.assertRaisesRegex(ValueError, "empty hook render"):
            self.check([self.OURS], lambda hooks: {})

    def test_hooks_switched_off_or_unreadable_count_for_nothing(self):
        off = [("hooks", "wiring", "missing, unreadable or disabled")]
        self.assertEqual(self.check([self.OURS], disableAllHooks=True), (off, set()))
        self.assertEqual(self.check([self.OURS], disableAllHooks=False), ([], {"browse-only"}))
        (self.home / hp.HOOK_MODIFIERS["claude"][1]).write_text("{")
        guards = set()
        found = list(hp.check_wiring(self.home, "personal", "claude", self.installs(), set(), guards))
        self.assertEqual(([f["detail"] for f in found], guards), ([off[0][2]], set()))

    def test_codex_must_trust_every_handler_at_its_installed_position(self):
        key = f"{self.home}/.codex/hooks.json:pre_tool_use:"
        untrusted = ("hook-trust", "PreToolUse", "Codex does not trust the installed hook, so it skips it")
        for trusted, expected in (({"1:0", "1:1"}, []), ({"0:0", "0:1"}, [untrusted] * 2), ({"1:0"}, [untrusted]), (set(), [untrusted] * 2)):
            answer = {key + place: place in trusted for place in ("0:0", "0:1", "1:0", "1:1")}
            with self.subTest(trusted=trusted), mock.patch.object(hp, "codex_trust", return_value=answer):
                self.assertEqual(self.check([self.USERS, self.OURS], harness="codex"), (expected, {"browse-only"}))
                self.assertEqual(self.check([self.USERS, self.OURS])[0], [])  # no other harness has a trust record
        with mock.patch.object(hp, "codex_trust", return_value=None):
            self.assertEqual(self.check([self.OURS], harness="codex")[0],
                             [("hook-trust", "trust", "could not be confirmed: no Codex program answered")])

    def test_the_name_codex_gives_an_event(self):
        for event, name in (("PreToolUse", "pre_tool_use"), ("UserPromptSubmit", "user_prompt_submit"), ("Stop", "stop")):
            self.assertEqual(hp.codex_trust_event(event), name)

    def test_which_installed_files_count_as_a_guard(self):
        extension, script = hp.PI_EXTENSIONS / "browse-only/index.ts", hp.SOURCE / "hooks/executable_guard.py"
        files = {extension: Path(".pi/agent/extensions/browse-only/index.ts"), script: hp.SHARE / "hooks/guard.py"}
        source, seen = self.home / "source", []
        for src, dest in files.items():
            for path in (source / src, self.home / dest):
                write_program(path, "same")

        def wiring(home, profile, harness, script, scripts, guards):
            seen.append((harness, set(scripts)))
            guards.add("browse-only")
            return ()

        def check(*variants):
            seen.clear()
            with mock.patch.multiple(hp, hook_files=lambda *_: files, check_wiring=wiring, render_files=lambda paths, _: dict.fromkeys(paths, "")):
                return [(f["kind"], f["harness"], f["item"]) for f in hp.check_hooks(source, self.home, "personal", variants, None)]

        self.assertEqual(check("cursor"), [])
        self.assertEqual(seen, [("claude", {"guard.py"}), ("cursor", {"guard.py"})])
        (self.home / files[extension]).write_text("changed")
        self.assertEqual(check(), [("hook-file", "pi", str(files[extension])), ("guard", "pi", "browse-only")])
        self.assertEqual(seen, [("claude", {"guard.py"})])
        (self.home / files[extension]).write_text("same")
        (self.home / files[script]).chmod(0o600)
        self.assertEqual(check(), [("hook-file", "hooks", str(files[script]))])
        self.assertEqual(seen, [("claude", set())])
        (self.home / files[script]).chmod(0o700)
        (self.home / ".pi/agent/settings.json").write_text('{"extensions": ["-extensions/browse-only/index.ts"]}')
        self.assertEqual(check(), [("guard", "pi", "browse-only")])

    def test_when_pi_settings_switch_an_extension_off(self):
        path = self.home / ".pi/agent/extensions/browse-only/index.ts"
        path.parent.mkdir(parents=True)
        exact = "extensions/browse-only/index.ts"
        for entries, off in (
            (None, False), ([], False), (["/other", exact, "+" + exact, 7, ""], False), (["-extensions/other/index.ts", "!extensions/other/**"], False),
            (["-" + exact], True), (["-./" + exact], True), ([f"-{path}"], True), (["-~/.pi/agent/" + exact], True),
            (["!extensions/**"], True), (["!index.ts"], True), (["!**/{browse-only,other}/*.ts"], True), (["!~/.pi/agent/extensions/browse-only/*"], True)):
            with self.subTest(entries=entries):
                (self.home / ".pi/agent/settings.json").write_text(json.dumps({"extensions": entries}))
                self.assertIs(hp.pi_switched_off(self.home, path), off)
        (self.home / ".pi/agent/settings.json").unlink()
        self.assertFalse(hp.pi_switched_off(self.home, path))

    def test_when_t3_is_checked(self):
        coordinated = []

        def inspect(profile="personal", deployment="personal", required=False):
            row = dict(failures=[], t3_checked=False)
            hp.inspect_t3(self.home, profile, dict(profile=deployment, os="linux"), required, row, None)
            return [f["item"] for f in row["failures"]], row["t3_checked"]

        def compare(*_, linux, **flags):
            coordinated.append(flags["coordinated"])
            return []

        partial = (["providerInstances"], False)
        settings, models, coordinator = (self.home / name for name in (hp.PROVIDERS, hp.MODELS, hp.COORDINATOR))
        for path in (settings, models, coordinator):
            path.parent.mkdir(parents=True)
        with mock.patch.multiple(hp, compare_t3_instances=compare, render_files=lambda paths, _: dict.fromkeys(paths, "{}")):
            self.assertEqual(inspect(), ([], False))
            self.assertEqual(inspect(required=True), partial)
            settings.write_text('{"providerInstances": {}}')
            self.assertEqual(inspect(), partial)
            settings.rename(self.home / "saved")
            models.write_text("{}")
            self.assertEqual(inspect(), partial)
            (self.home / "saved").rename(settings)
            self.assertEqual(inspect(), ([], True))
            coordinator.write_text("{}")
            self.assertEqual(inspect(), ([], True))
            self.assertEqual(coordinated, [False, True])
            for work in (dict(profile=WORK), dict(deployment=WORK)):
                self.assertEqual(inspect(**work, required=True), ([], False))


class Providers(unittest.TestCase):
    def setUp(self):
        self.home = Path("/home/fixture")
        self.providers, self.models = t3_inputs(self.home)
        self.chat = {"permissions": {"allow": ["WebSearch"]},
                     "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "hidden-hook"}]}]}}
        self.servers = {"hindsight": {"headers": {"Authorization": "hidden-header"}}}
        self.coordinator = {}
        self.scout = {"permissions": {"deny": SCOUT_DENIES + ["Artifact"]}}
        self.installed = {SCOUT: self.scout, CHAT: self.chat}
        self.expected = deepcopy(self.installed)
        self.assertEqual(self.compare(), [])

    def compare(self, profile="personal", linux=True, coordinated=True):
        instances = {key: hp.provider_snapshot(value) for key, value in self.providers.items()}
        failures = hp.compare_t3_instances(profile, self.home, instances, self.models, self.coordinator,
                                           self.installed, self.expected, self.servers, linux=linux, coordinated=coordinated)
        self.assertNotIn("hidden-", json.dumps(failures))
        return [(f["harness"], f["item"]) for f in failures]

    def test_required_defaults_and_special_instances(self):
        for key in list(self.providers):
            with self.subTest(key=key):
                value = self.providers.pop(key)
                self.assertIn((key, "providerInstances"), self.compare())
                self.providers[key] = dict(value, enabled=1, driver="hidden-driver")
                self.assertIn((key, "enabled"), self.compare())
                self.assertIn((key, "driver"), self.compare())
                self.providers[key] = value

    def test_codex_setup_mode(self):
        for config, expected in (({}, []), ({"setupMode": "existing"}, []),
                                 ({"setupMode": "managed"}, [("codex", "setupMode")])):
            with self.subTest(config=config):
                self.providers["codex"]["config"] = config
                self.assertEqual(self.compare(), expected)

    def test_every_retired_instance_fails_even_disabled(self):
        for key in ("seat-lead", "seat-builder", "seat-computer", "seat-reviewer", "seat-planner",
                    "seat-lead-codex", "seat-builder-codex", "pi-lead", "seat-hidden-new", "agy-seat-hidden-x",
                    "pi-seat-hidden-x", "cursor-seat-hidden-x", "codex-seat-hidden-x"):
            with self.subTest(key=key):
                self.providers[key] = {"enabled": False}
                self.assertEqual([item for _, item in self.compare()], ["retired"])
                del self.providers[key]

    def test_all_ordinary_seats_and_reviewers_must_use_enabled_defaults(self):
        self.providers["other"] = dict(driver="codex", enabled=True)
        for seat in ("main", "lead", "builder", "computer"):
            entry = self.models.pop(seat)
            self.assertIn(("seat-models", seat), self.compare())
            for target in ("other", "coordinator", CHAT, SCOUT, "agy-seat-x", "seat-" + seat):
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
            for target in ("seat-planner", "seat-builder", JUDGE, SCOUT):
                with self.subTest(name=name, target=target):
                    self.models[name] = {"instanceId": target}
                    failures = self.compare()
                    self.assertTrue(any(h == "seat-models" and i.startswith("row[") for h, i in failures))
                    self.assertEqual((JUDGE, "binding") in failures, target == JUDGE)
            self.models[name] = {"instanceId": "codex"}
        self.assertEqual(self.compare(), [])

    def test_builder_and_scout_rows_are_required_and_do_not_control_scout_protection(self):
        for profile in ("personal", POD):
            for seat in ("builder", "scout"):
                with self.subTest(profile=profile, seat=seat):
                    entry = self.models.pop(seat)
                    found = self.compare(profile)
                    self.models[seat] = entry
                    self.assertEqual([item for harness, item in found if harness == "seat-models"], [seat])
        del self.models["builder"], self.models["scout"]
        missing = [("seat-models", "builder"), ("seat-models", "scout")]
        self.scout["permissions"]["deny"].remove("Write")
        self.assertCountEqual(self.compare(), [*missing, (SCOUT, "settings")])
        del self.providers[SCOUT]
        self.assertCountEqual(self.compare(), [*missing, (SCOUT, "providerInstances")])

    def test_scout_binding_is_exclusive(self):
        self.models["coordinator"]["instanceId"] = SCOUT
        self.models["reviewers"][0]["instanceId"] = SCOUT
        self.assertEqual(self.compare(), [("seat-models", "coordinator"), ("seat-models", "reviewers.opus")])
        for target in ("claudeAgent", "codex", "antigravity", "cursor", "pi", "seat-builder", None):
            with self.subTest(target=target):
                self.models["scout"]["instanceId"] = target
                self.assertIn(("seat-models", "scout"), self.compare())

    def test_scout_settings_path_must_be_unambiguous(self):
        config = self.providers[SCOUT]["config"]
        for args in ("", "--settings /hidden-other/seat-scout.json", "--settings 'hidden-open",
                     config["launchArgs"] + " --settings=hidden-other"):
            config["launchArgs"] = args
            self.assertEqual(self.compare(), [(SCOUT, "--settings")])

    def test_scout_requires_each_write_lock_denial(self):
        required = self.expected[SCOUT]["permissions"]["deny"]
        for tool in SCOUT_DENIES:
            with self.subTest(tool=tool):
                self.scout["permissions"]["deny"] = [t for t in required if t != tool]
                self.assertEqual(self.compare(), [(SCOUT, "settings")])

    def test_scout_is_required_on_every_personal_platform(self):
        del self.providers[SCOUT]
        for profile, linux in (("personal", True), ("personal", False), (POD, True)):
            with self.subTest(profile=profile, linux=linux):
                self.assertIn((SCOUT, "providerInstances"), self.compare(profile, linux))
        self.assertEqual(self.compare(WORK), [])

    def test_bad_coordinator_binding_and_invalid_reviewers(self):
        self.models["coordinator"]["instanceId"] = "claudeAgent"
        self.assertIn(("seat-models", "coordinator"), self.compare())
        for entries in (None, [], [{}], [{"name": "hidden-x", "instanceId": "other"}],
                        [self.models["reviewers"][0]] * 2):
            self.models["reviewers"] = entries
            self.assertTrue(any(item.startswith("reviewers") for _, item in self.compare()))

    def test_isolated_judge(self):
        self.models["reviewers"][0]["instanceId"] = JUDGE
        self.assertIn(("seat-models", "reviewers.opus"), self.compare())
        self.assertIn((JUDGE, "binding"), self.compare())
        config = self.providers[JUDGE]["config"]
        args = config["launchArgs"]
        for token in args.split():
            config["launchArgs"] = args.replace(token, "hidden-value")
            self.assertIn((JUDGE, "launchArgs"), self.compare())

    def test_platform_gates(self):
        self.assertEqual(self.compare(WORK), [])
        del self.providers["pi"], self.providers[JUDGE]
        self.assertEqual(self.compare(POD), [])
        self.models["main"]["instanceId"] = "pi"
        self.assertIn(("seat-models", "main"), self.compare(POD))
        self.models["main"]["instanceId"] = "codex"
        del self.providers[CHAT]
        self.assertEqual(self.compare(linux=False), [])
        self.providers["pi-lead"] = dict(driver="pi", enabled=True)
        self.assertIn(("pi-lead", "retired"), self.compare(linux=False))
        self.assertIn(("pi-lead", "retired"), self.compare(POD))
        del self.providers["pi-lead"]

    def test_a_computer_without_the_coordinators_files_needs_no_such_instance(self):
        saved = self.providers.pop("coordinator")
        self.assertEqual(self.compare(), [("seat-models", "coordinator"), ("coordinator", "providerInstances")])
        self.assertEqual(self.compare(coordinated=False), [])
        for target in ("claudeAgent", None):  # another binding is wrong with or without the files
            self.models["coordinator"]["instanceId"] = target
            self.assertEqual(self.compare(coordinated=False), [("seat-models", "coordinator")])
        self.models["coordinator"]["instanceId"] = "coordinator"
        self.models["lead"]["instanceId"] = "coordinator"
        self.assertEqual(self.compare(coordinated=False), [("seat-models", "lead")])
        self.models["lead"]["instanceId"] = "antigravity"
        self.providers["coordinator"] = dict(saved, enabled=False)  # an instance that exists is checked as everywhere else
        self.assertEqual(self.compare(coordinated=False), [("seat-models", "coordinator"), ("coordinator", "enabled")])

    def test_the_pod_needs_no_codex_or_cursor_instance(self):
        del self.providers["pi"], self.providers[JUDGE], self.providers["cursor"]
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

    def test_short_flag_stops_previous_option_values(self):
        self.assertEqual(hp.launch_options(["--settings", "one", "-v", "extra", "--tools=NoTools"]),
                         {"--settings": ["one"], "--tools": ["NoTools"]})
        self.providers["coordinator"]["config"]["launchArgs"] += " -v extra"
        self.assertEqual(self.compare(), [])

    def test_special_settings(self):
        self.providers["coordinator"]["displayName"] = "hidden-name"
        self.assertIn(("coordinator", "displayName"), self.compare())
        for key in ("coordinator", CHAT):
            self.providers[key]["environment"] = []
            self.providers[key]["config"]["autoCompactWindow"] = 200000
            self.assertIn((key, "autoCompactWindow"), self.compare())
            self.assertIn((key, "CLAUDE_CODE_FIZZY_GROVE"), self.compare())
        self.assertIn((CHAT, "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"), self.compare())

    def test_coordinator_permissions_are_independent_of_provider_parity(self):
        self.coordinator = {"permissions": {"deny": ["Artifact"]}}
        self.assertEqual(self.compare(), [])

    def test_homelab_flags_and_settings(self):
        config = self.providers[CHAT]["config"]
        args = config["launchArgs"]
        for flag in ("--settings", "--strict-mcp-config", "--mcp-config"):
            config["launchArgs"] = args.replace(flag, "--other")
            self.assertIn((CHAT, flag), self.compare())
            config["launchArgs"] = args + " " + flag
            self.assertIn((CHAT, flag), self.compare())
        config["launchArgs"] = args.replace("homelab-chat", "hidden-other")
        self.assertIn((CHAT, "--settings"), self.compare())
        self.assertIn((CHAT, "--mcp-config"), self.compare())
        config["launchArgs"] = args
        for hooks in ([{"hooks": "hidden-invalid"}], []):
            self.chat["hooks"]["PreToolUse"] = hooks
            self.assertEqual(self.compare(), [(CHAT, "settings")])
        self.chat["hooks"] = self.expected[CHAT]["hooks"]
        self.chat["permissions"]["allow"] = []
        self.assertEqual(self.compare(), [(CHAT, "settings")])
        self.chat["permissions"] = self.expected[CHAT]["permissions"]
        for servers in ({}, {"hindsight": {}, "hidden-server": {}}, {"hidden-server": {}}):
            self.servers = servers
            self.assertIn((CHAT, "mcpServers"), self.compare())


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
                          *(hp.PI_EXTENSIONS / name for name in (*hp.GUARDS, "lead-turn-end"))):
            shutil.copytree(cls.offline / directory, root / directory)
        for file in (*WRAPPERS.values(), ".chezmoidata.toml", source_tree.EXTERNALS,
                     *(src for src, _ in hp.HOOK_MODIFIERS.values()), "dot_local/bin/executable_agent-check",
                     "dot_claude/fleet/seat-scout.json.tmpl", "dot_claude/fleet/seat-homelab-chat.json.tmpl",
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

    def test_json_nested_too_deeply_is_a_fault_with_a_record(self):
        home = self.homes["personal", "skills"]
        path = home.home / ".claude/settings.json"
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.write_text("[" * 200_000)
        row = self.check_live(home, 2)
        self.assertEqual([(f["kind"], f["item"]) for f in row["failures"]], [("runtime", "check the hooks")])
        self.assertTrue(row["failures"][0]["detail"].startswith("RecursionError"))

    def test_guard_missing_even_when_installer_agrees(self):
        source = self.private_source("no-browse")
        modifier = source / "dot_cursor/modify_hooks.json.tmpl"
        modifier.write_text(modifier.read_text().replace("| add_browse_guard", ""))
        fixture = self.scratch_home(source=source)
        fixture.install("skills")
        row = self.check_live(fixture, 1)
        self.assertEqual([(f["kind"], f["harness"], f["item"]) for f in row["failures"]],
                         [("guard", "cursor", "browse-only")])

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
                         [("guard", "gemini", "browse-only"), ("guard", "gemini", "shartifact-vouch")])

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
        files = [".pi/agent/extensions/browse-only/index.ts", ".local/share/agent-harness/hooks/bash_rules.py",
                 ".cursor/hooks/shell_guard.py", ".pi/agent/extensions/lead-turn-end/config.json"]
        for name in files:
            path = home.home / name
            self.addCleanup(path.write_bytes, path.read_bytes())
            path.write_text("hidden-content")
        row = self.check_live(home, 1)
        self.assertNotIn("hidden-", json.dumps(row))
        self.assertEqual({f["item"] for f in row["failures"] if f["kind"] == "hook-file"}, set(files))
        self.assertIn(("pi", "browse-only"), [(f["harness"], f["item"]) for f in row["failures"]])

    def test_codex_user_prompt_submit_requires_its_own_trust_record(self):
        source = self.private_source("prompt-hook")
        home = self.scratch_home(source=source)
        home.install("skills")
        modifier = source / "dot_codex/modify_hooks.json.tmpl"
        extra = '.hooks.UserPromptSubmit = [{hooks: [{type: "command", command: "true"}]}]'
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
        providers, models = t3_inputs(home)
        fleet = home / ".claude/fleet"
        if not sys.platform.startswith("linux"):
            for key in (CHAT, JUDGE, "pi"):
                del providers[key]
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
        (fleet / "seat-scout.json").write_text(fixture.templates(["dot_claude/fleet/seat-scout.json.tmpl"])[0])
        (fleet / (CHAT + ".json")).write_text(fixture.templates(["dot_claude/fleet/seat-homelab-chat.json.tmpl"])[0])
        (fleet / "mcp-homelab-chat.json").write_text(json.dumps({
            "mcpServers": {"hindsight": {"headers": {"Authorization": "hidden-header"}}}}))
        external = home / "external settings.json"
        external.write_text("{}")
        return fixture, providers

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

    def test_scout_checks_the_installed_file_and_the_selected_path(self):
        fixture, providers = self.t3_home()
        path = fixture.home / ".claude/fleet/seat-scout.json"
        log = fixture.home / "scout.jsonl"

        def check(code):
            result = fixture.live(log, "--require-t3")
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn("hidden-", result.stdout + result.stderr + log.read_text())
            return [(f["harness"], f["item"]) for f in json.loads(result.stdout)["failures"]]

        self.assertEqual(check(0), [])
        settings = json.loads(path.read_bytes())
        self.assertTrue(set(SCOUT_DENIES) <= set(settings["permissions"]["deny"]))
        other = path.with_name("hidden-other.json")
        other.write_bytes(path.read_bytes())
        path.unlink()
        self.assertEqual(check(1), [(SCOUT, "--settings")])
        settings["permissions"]["deny"].remove("Write")
        path.write_text(json.dumps(settings))
        self.assertEqual(check(1), [(SCOUT, "settings")])
        providers[SCOUT]["config"]["launchArgs"] = f"--settings '{other}'"
        (fixture.home / hp.PROVIDERS).write_text(json.dumps({"providerInstances": providers}))
        self.assertEqual(check(1), [(SCOUT, "--settings")])

    def test_installed_seat_settings_must_match_the_full_policy(self):
        fixture, _ = self.t3_home()
        fleet = fixture.home / ".claude/fleet"
        seats = [SCOUT, CHAT] if sys.platform.startswith("linux") else [SCOUT]
        for name in seats:
            path = fleet / (name + ".json")
            policy = json.loads(path.read_bytes())
            policy["permissions"]["allow"] = ["*"]
            if name == CHAT:
                policy["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = "true"
            path.write_text(json.dumps(policy))
        result = fixture.live(fixture.home / "policies.jsonl")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual([(f["harness"], f["item"]) for f in json.loads(result.stdout)["failures"]],
                         [(name, "settings") for name in seats])


    def test_removing_builder_and_scout_briefs_keeps_their_model_rows(self):
        fixture, _ = self.t3_home()
        fixture.source = self.private_source("reduced-roster")
        # The retained scout policy now stands on its own, independent of the removed playbook.
        (fixture.source / "dot_claude/fleet/seat-scout.json.tmpl").write_bytes(
            (fixture.home / ".claude/fleet/seat-scout.json").read_bytes())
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

    def test_t3_launch_settings_and_log(self):
        fixture, providers = self.t3_home()
        home = fixture.home
        path = home / hp.PROVIDERS
        fleet = home / ".claude/fleet"
        external = home / "external settings.json"
        log = home / "t3.jsonl"

        def check(code):
            result = fixture.live(log, "--require-t3")
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn("hidden-", result.stdout + result.stderr + log.read_text())
            self.assertEqual(log.read_text().splitlines()[-1], result.stdout.strip())
            return json.loads(result.stdout)

        self.assertTrue(check(0)["t3_checked"])
        (fleet / "seat-coordinator.json").write_bytes(external.read_bytes())
        external.write_text(json.dumps({"permissions": {"deny": ["hidden-tool"]}}))
        self.assertEqual(check(0)["failures"], [])
        config = providers["coordinator"]["config"]
        for args in (config["launchArgs"] + " --settings=hidden-path", "--settings 'hidden-open", "", "--settings /absent"):
            config["launchArgs"] = args
            path.write_text(json.dumps({"providerInstances": providers}))
            self.assertIn("--settings", [f["item"] for f in check(1)["failures"]])
        path.write_text("hidden-bad-json")
        self.assertFalse(check(1)["t3_checked"])
        path.unlink()
        partial = fixture.live(log)
        self.assertEqual(partial.returncode, 1)
        self.assertEqual([f["kind"] for f in json.loads(partial.stdout)["failures"]], ["t3"])
        self.assertEqual(len(log.read_text().splitlines()), 8)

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


if __name__ == "__main__":
    unittest.main()
