"""Container mode (the agent host pod): what a personal Linux home keeps when `container.enabled` is true. docs/container-mode.md.

The real chezmoi renders the real source into a throwaway HOME (`apply --exclude=scripts,externals`: files only, no run script, no network). Nothing
touches the real HOME. The checks are the pod's own: the Claude settings the c5 check reads, the exact run scripts that stay (so plain `chezmoi verify`
has no always-pending script), the paths left out, the lean mise set, and the hook entries (which need node at render time).

    python3 -m unittest discover -s tests/container-mode -v
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import source_slice  # noqa: E402
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)
from work_data import WORK_DATA  # noqa: E402
LEAN = {"node", "python", "gh", "jq", "chezmoi", "aqua:1password/cli"}
SCRIPTS = {"05_container_tools.sh", "20_apply_harness_config.sh", "47_install-gh-wrapper.sh", "64_retire_rust_lean_change_skill.sh", "65_agent_kit_install.sh", "68_blood.sh", "69_gitea_cli.sh", "69_retire_research_mise_install.sh", "76_git_credential_linux.sh", "77_git_identity_linux.sh"}
CODEX_PIN, CODEX_FILE = ".config/mise/conf.d/agent-host-codex.toml", ".config/codex-system/config.toml"
URL = "http://cliproxyapi.cliproxyapi.svc.cluster.local"
KEY_FILE = "/run/secrets/cliproxy/api-key"
LEFT_OUT = [".config/systemd", ".config/hypr", ".config/udiskie", ".config/kitty", ".config/zellij", ".config/nvim", ".local/share/instances", ".ssh", "Library",
            ".config/mise/config.toml", ".config/mise/conf.d/00-personal.toml", ".config/mise/conf.d/linux.toml", ".config/mise/conf.d/macos.toml", ".local/bin/agent-desktop", ".local/bin/agent-session-copy", ".local/bin/browser-1password", ".local/share/chromium-policies",
            ".local/share/initramfs-ssh-unlock",
            ".config/mise/conf.d/browse.toml", ".local/bin/agent-download", ".local/share/agent-harness/canonical/skills/using-browse"]
HOOK_PRINT = json.dumps({"schema": 1, "entries": [{"event": "PreToolUse", "matcher": "^AskUserQuestion$", "args": [], "failClosed": False, "t3Only": False}]})
HOOK = "console.log(process.argv.includes('--print-settings-json') ? %s : '');\n" % json.dumps(HOOK_PRINT)
IMAGE_TOOLS = ("sh bash cat sed awk grep egrep tr head tail cut sort uniq dirname basename mktemp rm mkdir cp mv chmod ln wc tee uname env date sleep tar gzip find xargs "
               "readlink realpath expr test true false printf echo id whoami printenv diff cmp od sha256sum stat touch rmdir ls git curl jq unzip chezmoi mise").split()
CONFIG = "data:\n  profile: %s\n  container:\n    enabled: true\n%s"
FOLLOWS, FOLLOWS_NOT = ("  agentHostSync:\n    follow: %s\n" % value for value in ("true", "false"))   # docs/agent-host-sync.md; Codex comes with it


def chezmoi(config, home, *args, path=None, steward=None):
    env = source_tree.chezmoi_env(home, **({"STEWARD_HOSTNAME": steward} if steward else {}))
    env.pop("OP_SERVICE_ACCOUNT_TOKEN", None)   # no 1Password token: the hub key read fails and warns, as on a CI runner
    if path is not None:
        env["PATH"] = path
    src = source_slice.source_for(args[1]) if (len(args) == 2 and args[0] == "execute-template" and os.environ.get("CI_OLD_SUITE") != "1") else source_tree.source()
    return subprocess.run(["chezmoi", "--source", str(src), "--config", str(config), "--config-format", "yaml", "--destination", str(home), *args],
                          capture_output=True, text=True, env=env, timeout=180)


class Scratch(unittest.TestCase):
    """One throwaway HOME with a stub coordinator checkout, applied once with container mode on: a steward's pod, or with STEWARD the agent host."""
    STEWARD = None
    MORE = ""   # more chezmoi data

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.home = cls.tmp / "home"
        (cls.home / "git/coordinator/src/t3-hook").mkdir(parents=True)
        (cls.home / "git/coordinator/src/t3-hook/hook.ts").write_text(HOOK)
        cls.config = cls.tmp / "chezmoi.yaml"
        cls.config.write_text(CONFIG % ("personal", cls.MORE))
        r = cls.chezmoi("apply", "--exclude=scripts,externals")
        assert r.returncode == 0, r.stderr
        cls.settings = json.loads((cls.home / ".claude/settings.json").read_text())
        cls.managed = set(cls.chezmoi("managed").stdout.split())

    @classmethod
    def chezmoi(cls, *args):
        return chezmoi(cls.config, cls.home, *args, steward=cls.STEWARD)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)


class ContainerHome(Scratch):
    def test_claude_goes_through_the_in_cluster_cliproxy_with_the_key_read_from_a_file(self):   # c5, files side
        self.assertEqual(self.settings["env"]["ANTHROPIC_BASE_URL"], URL)
        self.assertEqual(self.settings["apiKeyHelper"], "cat '%s'" % KEY_FILE)
        self.assertNotIn("ANTHROPIC_API_KEY", self.settings["env"])
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", self.settings["env"])
        self.assertFalse((self.home / ".claude/.credentials.json").exists())

    def test_only_the_listed_run_scripts_stay_and_none_runs_on_every_apply(self):   # c6: plain `chezmoi verify` has no always-pending script
        scripts = {p for p in self.managed if p[:2].isdigit() and p.endswith(".sh") and "/" not in p}
        self.assertEqual(scripts, SCRIPTS)
        for name in SCRIPTS:   # run_onchange or run_once: recorded after the first success, so `chezmoi verify` is clean after it
            self.assertTrue(list(ROOT.glob("run_o*_after_" + name.removesuffix(".sh") + ".sh*")), name)

    def test_the_gitea_credential_helper_is_in_the_pod_beside_the_run_scripts(self):   # the pod's git finds `git credential-gitea-op` on PATH; script 76 (kept) names it
        self.assertIn(".local/bin/git-credential-gitea-op", self.managed)
        helper = self.home / ".local/bin/git-credential-gitea-op"
        self.assertTrue(os.access(helper, os.X_OK))
        self.assertIn(".local/user_scripts/op_read_cached.sh", self.managed)   # the cache script the helper calls

    def test_desktop_systemd_launchd_and_unused_tool_files_are_left_out(self):
        for left in LEFT_OUT:
            self.assertFalse([p for p in self.managed if p == left or p.startswith(left + "/")], left)
        self.assertNotIn(".local/bin/git-author-guard", self.managed)   # the pre-push author guard is personal Linux only; script 82 is not among the pod's

    def test_the_steward_checks_are_in_the_pod(self):   # the pod runs the stewards, and they run these checks from ~/.local/share/steward-checks
        self.assertLessEqual({".local/share/steward-checks/burn-check.ts", ".local/share/steward-checks/package.json"}, self.managed)

    def test_agent_refuse_is_in_the_pod_beside_the_shims_that_refuse_through_it(self):   # a shim without it prints exit 127 and no message
        self.assertLessEqual({".local/bin/agent-report", ".local/bin/agent-refuse", ".local/bin/pr-body-check", ".local/bin/pr-record"}, self.managed)
        for retired in ("claims", "intent-review-check"):  # they render empty on personal, so the applied home has no file
            self.assertFalse((self.home / ".local/bin" / retired).exists(), retired)

    def test_blood_wrappers_and_manifest_are_in_the_pod(self):
        self.assertLessEqual(
            {".local/bin/blood-exec", ".local/bin/design-matrix", ".local/share/blood/expected.txt"},
            self.managed,
        )

    def test_the_files_that_stay_verify_clean(self):
        r = chezmoi(self.config, self.home, "verify", "--exclude=scripts,externals")
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertIn("could not read the hub management key", r.stderr)   # the hub switch is on (f1): the read ran, failed and only warned
        for line in r.stderr.splitlines():   # the hub switch stays on in container mode; its key read cannot succeed here and only warns (f1)
            self.assertTrue(line.startswith(("[modify_settings] WARN: could not read the hub management key", "[op_read_cached.sh]")), line)
        status = chezmoi(self.config, self.home, "status", "--exclude=externals").stdout.split("\n")
        self.assertEqual({line.split()[-1] for line in status if line}, SCRIPTS)   # exactly the kept scripts are still to run

    def test_one_claude_set_up_exists_with_its_window_on_a_pod_where_t3_has_not_written_its_settings_yet(self):   # playbook 05f37568
        instances = json.loads((self.home / ".t3/userdata/settings.json").read_text())["providerInstances"]
        self.assertNotIn("autoResumeLimitedThreads", json.loads((self.home / ".t3/userdata/settings.json").read_text()))   # the agent host only
        self.assertEqual(sorted(instances), ["claudeAgent"])   # Pi is not in the pod's tool set
        self.assertEqual((instances["claudeAgent"]["driver"], instances["claudeAgent"]["enabled"], instances["claudeAgent"]["config"]), ("claudeAgent", True, {"autoCompactWindow": "500000"}))
        self.assertFalse((self.home / ".claude/fleet").exists())

    def test_a_stewards_pod_has_nothing_of_codex(self):   # test_codex_is_all_that_the_agent_host_has_more compares it with the agent host
        self.assertFalse([p for p in self.managed if p.split("/")[0] == ".codex" or p.startswith(".config/codex-system") or p in (CODEX_PIN, "96_container_codex.sh")])
        for name in ("run_onchange_after_05_container_tools.sh.tmpl", "dot_config/mise/conf.d/container.toml.tmpl"):
            self.assertNotIn("codex", self.chezmoi("execute-template", (ROOT / name).read_text()).stdout.lower())

    def test_linked_environments_is_on_in_a_fresh_pods_t3_settings_with_no_script_run(self):   # a peer's `t3 environment link` fails while it is off
        self.assertIs(json.loads((self.home / ".t3/userdata/settings.json").read_text())["linkedEnvironmentsEnabled"], True)

    def test_the_pod_refuses_heavy_jobs_the_guard_runs_and_the_container_file_says_true(self):   # the heavy-job rule in bash_rules.py runs only where this file reads true
        self.assertEqual((self.home / ".local/share/agent-harness/hooks/container").read_text().strip(), "true")
        guards = [g for g in self.settings["hooks"]["PreToolUse"] if "refuse_pattern_kill.py" in json.dumps(g)]
        self.assertTrue(guards, "Claude's Bash guard hook is in the pod's settings")
        payload = json.dumps({"tool_name": "Bash", "cwd": str(self.home), "tool_input": {"command": "npx vitest run"}})
        env = dict(os.environ, HOME=str(self.home), AGENT_HARNESS_GUARD_LOG=os.devnull)
        env.pop("AGENT_HARNESS_CONTAINER", None)
        run = subprocess.run([sys.executable, str(self.home / ".local/share/agent-harness/hooks/refuse_pattern_kill.py")], input=payload, capture_output=True, text=True, env=env)
        self.assertEqual(run.returncode, 2)
        self.assertIn("kgate", run.stderr)

    def test_suite_receipt_is_on_the_pod_and_a_wrapped_kgate_job_passes_the_heavy_job_rule(self):   # AGENT-38: the builder brief tells a pod builder to run `run-and-wake -- suite-receipt run ... -- kgate -- CMD`
        helper = self.home / ".local/bin/suite-receipt"
        self.assertTrue(helper.is_file() and os.access(helper, os.X_OK), "suite-receipt is deployed to the pod's home")
        line = "run-and-wake -- suite-receipt run --suite tests/x -- kgate -- python3 -m unittest discover -s tests/x"
        payload = json.dumps({"tool_name": "Bash", "cwd": str(self.home), "tool_input": {"command": line}})
        env = dict(os.environ, HOME=str(self.home), AGENT_HARNESS_GUARD_LOG=os.devnull)
        env.pop("AGENT_HARNESS_CONTAINER", None)
        run = subprocess.run([sys.executable, str(self.home / ".local/share/agent-harness/hooks/refuse_pattern_kill.py")], input=payload, capture_output=True, text=True, env=env)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_the_coordinators_hook_entries_are_not_installed_although_a_checkout_is_there(self):
        self.assertTrue((self.home / "git/coordinator/src/t3-hook/hook.ts").is_file())
        self.assertNotIn("hook.ts", json.dumps(self.settings["hooks"]))


class CodexSteward(Scratch):
    MORE = "  containerCodex: true\n" + FOLLOWS_NOT

    def test_managed_codex_without_agent_host_duties(self):
        self.assertTrue({CODEX_PIN, CODEX_FILE, "96_container_codex.sh", ".codex/AGENTS.md"} <= self.managed)
        self.assertFalse({"95_agent_host_coordinator_thread_id.sh", ".codex/config.toml", ".codex/hooks.json"} & self.managed)
        settings = json.loads((self.home / ".t3/userdata/settings.json").read_text())
        self.assertEqual(settings["providerInstances"]["codex"]["config"], {"setupMode": "existing"})
        config = tomllib.loads((self.home / CODEX_FILE).read_text())
        self.assertTrue(config["hooks"])
        self.assertIn(KEY_FILE, config["model_providers"][config["model_provider"]]["auth"]["args"][-1])

    def test_no_management_key_lookup_on_apply_or_verify(self):
        for action in ("apply", "verify"):
            result = self.chezmoi(action, "--exclude=scripts,externals")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("management key", result.stderr)
            self.assertNotIn("op_read_cached.sh", result.stderr)


class AgentHost(Scratch):
    """The agent host itself while it follows this computer: a container where STEWARD_HOSTNAME is agent-host. It gets Codex without an explicit opt-in."""
    STEWARD, MORE = "agent-host", FOLLOWS

    def test_codex_is_all_that_the_agent_host_has_more(self):
        steward = set(chezmoi(self.config, self.home, "managed").stdout.split())
        more = self.managed - steward
        self.assertEqual(more, {CODEX_PIN, ".config/codex-system", CODEX_FILE, "95_agent_host_coordinator_thread_id.sh", "96_container_codex.sh",
                                ".codex", ".codex/AGENTS.md", ".codex/rules", ".codex/rules/agent-guard.rules"})   # config.toml and hooks.json in ~/.codex are Codex's own
        self.assertEqual(steward - self.managed, set())
        # the agent host's home, read as a steward's: every file they share has the same content, T3's settings too (what only the agent host writes there is left alone)
        same = chezmoi(self.config, self.home, "verify", "--exclude=scripts,externals")
        self.assertEqual((same.returncode, same.stdout), (0, ""), same.stderr)

    def test_a_chat_stopped_by_a_usage_limit_goes_on_by_itself(self):
        self.assertIs(json.loads((self.home / ".t3/userdata/settings.json").read_text())["autoResumeLimitedThreads"], True)

    def test_codex_runs_the_installed_program_through_the_hub_with_the_pods_key_file_and_no_login(self):
        self.assertEqual(json.loads((self.home / ".t3/userdata/settings.json").read_text())["providerInstances"]["codex"],
                         {"driver": "codex", "enabled": True, "config": {"setupMode": "existing"}, "displayName": "Codex"})
        text = (self.home / CODEX_FILE).read_text()
        config = tomllib.loads(text)
        self.assertEqual(sorted(config), ["hooks", "model_provider", "model_providers"])   # both in one file, so there is no Codex without the hooks
        provider = config["model_providers"][config["model_provider"]]
        self.assertEqual((provider["base_url"], provider["wire_api"], provider["auth"]), (URL + "/v1", "responses", {"command": "sh", "args": ["-c", provider["auth"]["args"][1]]}))
        self.assertIn(KEY_FILE, provider["auth"]["args"][1])   # the key's file, not the key
        self.assertNotIn("op://", text)
        self.assertFalse((self.home / ".codex/auth.json").exists())

    def test_codex_gets_no_key_when_the_script_of_the_safety_check_is_missing(self):
        key = self.tmp / "key"
        key.write_text("a-key")
        auth = next(iter(tomllib.loads((self.home / CODEX_FILE).read_text())["model_providers"].values()))["auth"]
        get = lambda home: subprocess.run([auth["command"], *(word.replace(KEY_FILE, str(key)) for word in auth["args"])], capture_output=True, text=True, env={"HOME": str(home), "PATH": os.environ["PATH"]}, timeout=30)
        self.assertEqual((get(self.home).returncode, get(self.home).stdout), (0, "a-key"))
        without = get(self.tmp / "nobody")
        self.assertEqual((without.returncode != 0, without.stdout), (True, ""))

    def test_codex_has_the_hooks_of_every_other_machine(self):
        installer = self.chezmoi("execute-template", (ROOT / "dot_codex/modify_hooks.json.tmpl").read_text())
        self.assertEqual(installer.returncode, 0, installer.stderr)
        script = self.tmp / "hooks-installer"
        script.write_text(installer.stdout)
        elsewhere = subprocess.run(["sh", str(script)], input="", capture_output=True, text=True, timeout=30)   # a machine with no hooks.json yet
        hooks = json.loads(elsewhere.stdout)["hooks"]
        self.assertEqual((len(hooks["PreToolUse"]), len(hooks["Stop"])), (3, 1), elsewhere.stderr)
        self.assertEqual(tomllib.loads((self.home / CODEX_FILE).read_text())["hooks"], hooks)

    def test_a_codex_that_does_not_install_or_never_ends_is_loud_stops_nothing_and_is_tried_again_by_every_apply_until_it_is_there(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        home, config, name = tmp / "home", tmp / "chezmoi.yaml", "96_container_codex.sh"
        shutil.copytree(self.home, home, symlinks=True)
        shutil.copy(self.config, config)
        (home / ".local/bin/mise").write_text('#!/bin/sh\necho "$@" >> "$HOME/mise-ran"\n[ ! -e "$HOME/hangs" ] || exec cat "$HOME/hangs"\n[ ! -e "$HOME/no-codex" ]\n')
        (home / ".local/bin/mise").chmod(0o755)
        script = lambda *command: chezmoi(config, home, *command, "--include=scripts", str(home / name), steward="agent-host")
        failure = home / ".local/state/agent-ops/codex-last-failure"
        (home / "no-codex").touch()
        for _ in range(2):   # as the pod's start does
            done = script("apply")
            self.assertEqual((done.returncode, "[container_codex] ERROR" in done.stdout, failure.exists(), bool(script("status").stdout)), (0, True, True, True), done.stdout + done.stderr)
        (home / "no-codex").unlink()
        done = script("apply")
        self.assertEqual((done.returncode, "ERROR" in done.stdout, script("status").stdout), (0, False, ""), done.stdout + done.stderr)   # it went well, so it is not due once more
        self.assertEqual((home / "mise-ran").read_text(), "install codex\n" * 3)
        os.mkfifo(home / "hangs")   # nobody writes into it, so the install never ends by itself
        text = self.chezmoi("execute-template", (ROOT / "run_onchange_after_96_container_codex.sh.tmpl").read_text()).stdout
        self.assertEqual(text.count("timeout -k 5 120 "), 1)
        failure.unlink()
        done = subprocess.run(["sh", "-c", text.replace("timeout -k 5 120 ", "timeout -k 5 1 ")], capture_output=True, text=True, env={"HOME": str(home), "PATH": os.environ["PATH"]}, timeout=30)
        self.assertEqual((done.returncode, failure.exists()), (0, True), done.stdout + done.stderr)

    def test_switched_off_codexs_file_and_its_program_line_go_away_and_t3s_own_things_stay(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        home, config = tmp / "home", tmp / "chezmoi.yaml"
        shutil.copytree(self.home, home, symlinks=True)
        shutil.copy(self.config, config)
        config.write_text(CONFIG % ("personal", FOLLOWS_NOT))
        entry = lambda: json.loads((home / ".t3/userdata/settings.json").read_text())["providerInstances"]["codex"]
        before = entry()
        off = chezmoi(config, home, "apply", "--exclude=scripts,externals", steward="agent-host")
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertEqual([(home / name).exists() for name in (CODEX_FILE, CODEX_PIN, ".codex/AGENTS.md")], [False, False, True])
        self.assertEqual(entry(), before)


class AgentHostThatDoesNotFollow(Scratch):
    STEWARD, MORE = "agent-host", FOLLOWS_NOT

    def test_it_has_nothing_of_codex_and_keeps_what_does_not_hang_on_the_switch(self):
        more = self.managed - set(chezmoi(self.config, self.home, "managed").stdout.split())   # than a steward's pod, which has no Codex
        self.assertEqual({p for p in more if p.endswith(".sh") or (self.home / p).is_file()}, {"95_agent_host_coordinator_thread_id.sh"})
        path = self.home / ".t3/userdata/settings.json"
        settings = json.loads(path.read_text())
        self.assertEqual((sorted(settings["providerInstances"]), settings["autoResumeLimitedThreads"]), (["claudeAgent"], True))
        settings["providerInstances"]["codex"] = {"driver": "codex", "enabled": False, "config": {"setupMode": "managed"}, "displayName": "Codex"}   # T3's own entry
        path.write_text(json.dumps(settings))
        self.assertEqual(json.loads(self.chezmoi("cat", str(path)).stdout), settings)


class FirstApplyHasNoNode(unittest.TestCase):
    """A fresh pod has no node and no python3 when chezmoi renders for the first time: the apply must succeed all the same."""
    def test_the_first_apply_succeeds_before_node_and_python_are_there(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        home, bare = tmp / "home", tmp / "bin"
        home.mkdir()
        bare.mkdir()
        for tool in IMAGE_TOOLS:   # what the first apply's PATH has here: shell, coreutils, git, curl, jq, unzip, chezmoi, mise. No node, no python3.
            if shutil.which(tool) and not os.path.lexists(bare / tool):
                (bare / tool).symlink_to(shutil.which(tool))
        config = tmp / "chezmoi.yaml"
        config.write_text(CONFIG % ("personal", FOLLOWS))
        first = chezmoi(config, home, "apply", "--exclude=scripts,externals", path=str(bare), steward="agent-host")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("hooks", json.loads((home / ".claude/settings.json").read_text()))
        self.assertTrue((home / CODEX_FILE).exists())
        self.assertNotIn(".codex/AGENTS.md", chezmoi(config, home, "managed", path=str(bare), steward="agent-host").stdout.split())   # its script needs python3, so it comes with the second apply
        second = chezmoi(config, home, "apply", "--exclude=scripts,externals", steward="agent-host")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertTrue((home / ".codex/AGENTS.md").exists())


class T3SettingsMerge(unittest.TestCase):
    """The T3 settings file is merge-managed: what T3 wrote stays, and linkedEnvironmentsEnabled is turned on whatever T3 or someone set."""
    def cat(self, config, home):
        r = chezmoi(config, home, "cat", str(home / ".t3/userdata/settings.json"))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def setup_home(self, extra, live):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        config, home = tmp / "chezmoi.yaml", tmp / "home"
        config.write_text("data:\n  profile: personal\n" + extra)
        (home / ".t3/userdata").mkdir(parents=True)
        (home / ".t3/userdata/settings.json").write_text(json.dumps(live))
        return config, home

    def test_t3s_own_keys_stay_and_a_switched_off_setting_is_turned_back_on(self):
        config, home = self.setup_home("  container:\n    enabled: true\n", {"linkedEnvironmentsEnabled": False, "compactIdleThreads": True, "usageLimitSources": {"x": {"kind": "cliproxy"}}})
        out = self.cat(config, home)
        self.assertIs(out["linkedEnvironmentsEnabled"], True)
        self.assertIs(out["compactIdleThreads"], True)
        self.assertEqual(out["usageLimitSources"]["x"], {"kind": "cliproxy"})

    def test_a_switched_off_workflows_switch_is_turned_back_on_in_the_pod(self):   # the pod's T3 runs the approved schedules that name its host
        config, home = self.setup_home("  container:\n    enabled: true\n", {"workflowsEnabled": False})
        self.assertIs(self.cat(config, home)["workflowsEnabled"], True)

    def test_outside_container_mode_the_key_is_not_added(self):
        config, home = self.setup_home("", {"compactIdleThreads": True})
        self.assertNotIn("linkedEnvironmentsEnabled", self.cat(config, home))


class ContainerFileOutsideThePod(unittest.TestCase):
    """The container file reads false on a personal home that is not the pod and on the work profile, so the heavy-job rule does nothing there."""
    def render(self, profile, container):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        config = tmp / "chezmoi.yaml"
        config.write_text("data:\n  profile: %s\n%s" % (profile, container))
        r = chezmoi(config, tmp / "home", "execute-template", (ROOT / "dot_local/share/agent-harness/hooks/container.tmpl").read_text())
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_false_unless_container_mode_is_on(self):
        self.assertEqual(self.render("personal", ""), "false")
        self.assertEqual(self.render("personal", "  container:\n    enabled: false\n"), "false")
        self.assertEqual(self.render("personal", "  container:\n    enabled: true\n"), "true")

    def test_false_on_the_work_profile(self):
        keys = "".join("  %s: %s\n" % item for item in WORK_DATA.items())
        self.assertEqual(self.render("axon-work-computer", keys), "false")


FAKE_REAL_GH = """#!/bin/sh
echo "$@" >> "$FAKE_GH_LOG"
case "$1 $2" in "issue view") echo '{"state":"OPEN","url":"https://github.com/o/r/issues/5"}' ;; *) echo "real gh ran: $*" ;; esac
"""


class GhWrapperInThePod(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.home = cls.tmp / "home"
        cls.home.mkdir()
        cls.config = cls.tmp / "chezmoi.yaml"
        cls.config.write_text(CONFIG % ("personal", ""))
        rendered = chezmoi(cls.config, cls.home, "execute-template", (ROOT / "run_onchange_after_47_install-gh-wrapper.sh.tmpl").read_text())
        assert rendered.returncode == 0, rendered.stderr
        (cls.tmp / "install.sh").write_text(rendered.stdout)
        cls.install = subprocess.run(["sh", str(cls.tmp / "install.sh")], capture_output=True, text=True, env={**os.environ, "HOME": str(cls.home)}, timeout=60)
        cls.fake = cls.tmp / "fakebin"
        cls.fake.mkdir()
        (cls.fake / "gh").write_text(FAKE_REAL_GH)
        (cls.fake / "gh").chmod(0o755)
        cls.log = cls.tmp / "fake-gh.log"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def sh(self, command, shell="sh"):
        env = {"HOME": str(self.home), "PATH": "%s/.local/bin:%s:%s" % (self.home, self.fake, os.path.dirname(sys.executable) + ":/usr/bin:/bin"), "FAKE_GH_LOG": str(self.log), "GH_TOKEN": ""}
        return subprocess.run([shell, "-c", command], capture_output=True, text=True, env=env, cwd=str(self.tmp), timeout=60)

    def test_gh_in_the_pods_plain_sh_is_the_wrapper_through_a_link_in_the_first_path_directory(self):
        link = self.home / ".local/bin/gh"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(self.home / ".local/share/gh-wrapper/bin/gh"))
        done = self.sh("command -v gh")
        self.assertEqual(done.stdout.strip(), str(link), done.stderr)

    def test_a_merge_commit_is_refused_by_the_wrapper_and_logged(self):
        self.log.write_text("")
        done = self.sh("gh pr merge 1 --repo cartwmic/dotfiles --merge")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("gh-wrapper: refused `gh pr merge`: merges are squash only", done.stderr)
        self.assertNotIn("pr merge", self.log.read_text())
        rows = [json.loads(line) for line in (self.home / ".local/state/gh-wrapper/policy.jsonl").read_text().splitlines()]
        self.assertEqual([(r["rule"], r["outcome"]) for r in rows], [("squash-only", "refused")])

    def test_the_link_is_container_only_and_an_unrelated_gh_there_is_left_alone(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        for container, name in (("", "desktop"), ("  container:\n    enabled: true\n", "pod")):
            home = tmp / name
            (home / ".local/bin").mkdir(parents=True)
            if name == "pod":
                (home / ".local/bin/gh").write_text("#!/bin/sh\n# somebody else's gh\n")
            cfg = tmp / (name + ".yaml")
            cfg.write_text("data:\n  profile: personal\n" + container)
            rendered = chezmoi(cfg, home, "execute-template", (ROOT / "run_onchange_after_47_install-gh-wrapper.sh.tmpl").read_text())
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            (tmp / (name + ".sh")).write_text(rendered.stdout)
            done = subprocess.run(["sh", str(tmp / (name + ".sh"))], capture_output=True, text=True, env={**os.environ, "HOME": str(home)}, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            if name == "desktop":
                self.assertFalse((home / ".local/bin/gh").exists(), "a desktop home gets no link: its PATH comes from .zshenv, the mise file and the service units")
            else:
                self.assertFalse((home / ".local/bin/gh").is_symlink())
                self.assertIn("is not the gh wrapper's link; left alone", done.stderr)


class LeanMiseSet(Scratch):
    def lean(self):
        return tomllib.loads((self.home / ".config/mise/conf.d/container.toml").read_text())

    def test_the_set_is_exactly_the_lean_tools_with_the_pins_of_config_toml(self):
        lean = self.lean()
        full = tomllib.loads((ROOT / "dot_config/mise/config.toml").read_text())
        self.assertEqual(set(lean["tools"]), LEAN)
        for name in LEAN - {"aqua:1password/cli"}:
            self.assertEqual(lean["tools"][name], full["tools"][name], name)
        self.assertEqual(lean["tool_alias"], {k: v for k, v in full["tool_alias"].items() if k in LEAN})
        self.assertEqual(lean["tasks"]["install-claude"], full["tasks"]["install-claude"])

    @unittest.skipUnless(shutil.which("mise"), "mise is not installed")
    def test_mise_reads_exactly_the_lean_tools_from_the_one_file_on_an_empty_home(self):   # c6: `mise ls --missing` lists these until the install, then nothing
        home = self.tmp / "misehome"
        (home / ".config/mise/conf.d").mkdir(parents=True)
        shutil.copy(self.home / ".config/mise/conf.d/container.toml", home / ".config/mise/conf.d/container.toml")
        env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / "data"), "XDG_CACHE_HOME": str(home / "cache"),
               "XDG_STATE_HOME": str(home / "state"), "MISE_CONFIG_DIR": str(home / ".config/mise"), "MISE_SYSTEM_CONFIG_DIR": str(home / "sys"), "MISE_OFFLINE": "1"}
        r = subprocess.run(["mise", "config", "ls"], capture_output=True, text=True, env=env, cwd=home, timeout=120)
        rows = [line.split(None, 1) for line in r.stdout.splitlines() if line.strip() and not line.startswith("mise ")]
        self.assertEqual([row[0] for row in rows], ["~/.config/mise/conf.d/container.toml"], r.stdout + r.stderr)
        self.assertEqual({t.strip() for t in rows[0][1].split(",")}, LEAN)


class SetupScript(Scratch):
    """Script 05 from start to end, as the agent host and the homelab steward run it at their start (one image, one container mode). Stand-ins for mise and the T3 installer download nothing."""
    MISE = """#!%s
import os, sys, tomllib
from pathlib import Path
wanted = {t for f in Path.home().glob(".config/mise/conf.d/*.toml") for t in tomllib.loads(f.read_text()).get("tools", {})}
installed = Path.home() / "installed"
wanted.discard(os.environ.get("MISE_DISABLE_TOOLS"))
if sys.argv[1:] == ["install"]:
    installed.write_text(" ".join(sorted(wanted - {os.environ.get("NOT_INSTALLED")})))
elif sys.argv[1:] == ["ls", "--missing"]:
    print("".join(t + " (missing)\\n" for t in sorted(wanted - set(installed.read_text().split()))), end="")
elif sys.argv[1:] == ["reshim"]:
    (Path.home() / "rebuilt").touch()
elif sys.argv[1:] != ["run", "install-claude"]:
    sys.exit("unexpected: %%s" %% sys.argv[1:])
""" % sys.executable

    def setup_script(self, **env):
        for rel, text in ((".local/bin/mise", self.MISE), (".local/user_scripts/install_t3.sh", '#!/bin/sh\n[ "$*" = --container ]\n')):
            path = self.home / rel
            path.unlink(missing_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        script = self.chezmoi("execute-template", (ROOT / "run_onchange_after_05_container_tools.sh.tmpl").read_text())
        self.assertEqual(script.returncode, 0, script.stderr)
        return subprocess.run(["sh", "-c", script.stdout], capture_output=True, text=True, env={"HOME": str(self.home), "PATH": os.environ["PATH"], **env}, timeout=60)

    def test_the_setup_ends_well_with_exactly_the_lean_tools(self):
        done = self.setup_script()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("[container_tools] INFO: done", done.stdout)
        self.assertEqual((self.home / "rebuilt").exists(), self.STEWARD == "agent-host")
        self.assertEqual(set((self.home / "installed").read_text().split()), LEAN | {"antigravity-cli"})

    def test_a_listed_tool_that_did_not_install_stops_the_setup(self):
        done = self.setup_script(NOT_INSTALLED="gh")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("gh (missing)", done.stderr)


class SetupScriptOnTheAgentHost(SetupScript):
    """The same script where Codex belongs: the same tools and no complaint, because script 96 installs Codex."""
    STEWARD, MORE = "agent-host", FOLLOWS

    @unittest.skipUnless(shutil.which("mise") and shutil.which("codex"), "needs installed mise and Codex")
    def test_with_the_real_mise_codex_runs_by_name_after_the_setup_ran_again(self):
        home = self.tmp / "realmise"
        source = self.tmp / "tool-source"
        source.mkdir()
        step = source / "run_onchange_after_05_container_tools.sh"
        rendered = self.chezmoi("execute-template", (ROOT / (step.name + ".tmpl")).read_text())
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        binary = subprocess.check_output(["mise", "which", "codex"], text=True).strip()
        version = subprocess.check_output([binary, "--version"], text=True)
        tools = home / ".config/mise/conf.d"
        tools.mkdir(parents=True)
        shutil.copy(self.home / ".config/mise/conf.d/agent-host-codex.toml", tools)
        task = tomllib.loads((self.home / ".config/mise/conf.d/container.toml").read_text())["tasks"]["install-claude"]["run"]
        (tools / "container.toml").write_text('[tools]\njq = "1.0.0"\n[tasks.install-claude]\nrun = %s\n' % json.dumps(task))
        mise = home / ".local/share/mise"
        for name, path, release in (("codex", binary, version.split()[1]), ("jq", shutil.which("jq"), "1.0.0")):
            folder = mise / "installs" / name / release / "bin"
            folder.mkdir(parents=True)
            (folder / name).symlink_to(path)
        def program(name, body):
            path = home / ".local" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)
        program("bin/claude", "exit 0")
        program("user_scripts/install_t3.sh", "exit 0")
        (home / ".local/bin/mise").symlink_to(shutil.which("mise"))
        env = {"HOME": str(home), "PATH": f"{home}/.local/bin:{mise}/shims:/usr/bin:/bin", "MISE_OFFLINE": "1", "MISE_SYSTEM_CONFIG_DIR": str(home / "sys")}
        def run(*args):
            result = subprocess.run(args, capture_output=True, text=True, env=env, cwd=home, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout
        run(shutil.which("mise"), "reshim")
        self.assertEqual(run("codex", "--version"), version)
        failure = home / ".local/state/agent-ops/codex-last-failure"
        for fail in (False, True, False):
            before = failure.read_text() if failure.exists() else ""
            script = rendered.stdout.replace("mise reshim ||", "false ||") if fail else rendered.stdout
            step.write_text(script + f"\necho changed-{fail}\n")
            result = run(shutil.which("chezmoi"), "--source", str(source), "--destination", str(home), "apply")
            self.assertIn(f"changed-{fail}", result)
            self.assertEqual("mise reshim failed" in result, fail)
            after = failure.read_text() if failure.exists() else ""
            self.assertEqual(before != after, fail)
            self.assertEqual(run("codex", "--version"), version)


class OffAndWrong(unittest.TestCase):
    def render(self, profile, extra="", os_name=None):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        config = tmp / "chezmoi.yaml"
        config.write_text(CONFIG % (profile, extra))
        return chezmoi(config, tmp / "home", "managed", *(["--override-data", json.dumps({"chezmoi": {"os": os_name}})] if os_name else []))

    def test_without_the_setting_nothing_changes_for_personal(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        config = tmp / "chezmoi.yaml"
        config.write_text("data:\n  profile: personal\n")
        managed = set(chezmoi(config, tmp / "home", "managed").stdout.split())
        self.assertNotIn(".config/mise/config.toml", managed)
        self.assertIn(".config/mise/conf.d/00-personal.toml", managed)
        self.assertNotIn(".config/mise/conf.d/container.toml", managed)
        self.assertNotIn("05_container_tools.sh", managed)
        self.assertTrue({"10_mise_bootstrap.sh", "99_remove_pi_patches.sh"} <= managed)
        self.assertNotIn("75_instances_reconcile.sh", managed)   # macOS only: the Linux unit it ran is retired

    def test_the_work_profile_refuses_container_mode(self):
        r = self.render("axon-work-computer")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("container.enabled needs profile personal", r.stderr)

    def test_a_typo_in_the_settings_fails_the_render(self):
        r = self.render("personal", "    cliproxyUrll: x\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("container.cliproxyUrll is not a setting", r.stderr)

    def test_the_url_and_key_file_can_be_set(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        config = tmp / "chezmoi.yaml"
        config.write_text(CONFIG % ("personal", "    cliproxyUrl: http://cp.test:8317\n    cliproxyKeyFile: /k/key\n"))
        home = tmp / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude/settings.json").write_text("{}")
        r = chezmoi(config, home, "cat", str(home / ".claude/settings.json"))
        settings = json.loads(r.stdout)
        self.assertEqual((settings["env"]["ANTHROPIC_BASE_URL"], settings["apiKeyHelper"]), ("http://cp.test:8317", "cat '/k/key'"))


if __name__ == "__main__":
    unittest.main()
