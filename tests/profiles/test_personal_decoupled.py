"""The personal profile reads no coordinator checkout, merge script, ledger or state folder, outside a short allowlist.

Two checks:
- Tripwire: a scratch HOME holds ~/git/coordinator and ~/.local/share/coordinator* with stand-ins that write a marker file when they are run (the merge script, the claims
  command, the record script, the ledger, `node` itself). The real hook script (rendered for personal), `pr-record` and `review-intent` run as the personal profile; no marker
  may appear, and no refusal text may send the agent to a coordinator path. The homelab merge keeps naming its own script.
- Allowlist: every source file that names a coordinator path is in ALLOWLIST with the reason it still does. A new file that names one fails here until it is decoupled or listed.

    python3 tests/profiles/test_personal_decoupled.py
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_coverage  # noqa: E402,F401  (puts tests/support on the path)
import hooks_render  # noqa: E402
import source_slice  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
PERSONAL = "personal"
COORDINATOR_PATHS = re.compile(r"git/coordinator|share/coordinator|\.local/state/coordinator|coordinator-state")

# Source files that still name a coordinator path, each with why (other work owns them, or the work profile needs them).
ALLOWLIST = {
    # the NAS backup backs up the coordinator's state and workspace folders; it runs no coordinator code
    "dot_local/share/mac-backup/executable_mac_backup.py": "backs up the coordinator's state and workspace folders as data; runs no coordinator code",
    "dot_local/share/mac-backup/executable_rustic.toml.tmpl": "lists the coordinator's state and workspace folders as backup sources; runs no coordinator code",
    # the work profile's own text, gated on the profile at run time or by the template
    "dot_local/share/agent-harness/hooks/bash_rules.py.tmpl": "work-profile rules and refusal text; the personal profile skips them at run time (tests/agent-kill-guard)",
    "dot_local/bin/executable_ci-main-status": "work profile ledger and journal; the personal journal and owner log under ~/.local/state/coordinator-ci stay",
    "dot_local/bin/executable_review-intent": "work profile ledger; the personal path reads the intent file instead",
    "dot_local/bin/executable_kgate.tmpl": "work-profile brake folder; the personal render has none",
    "dot_local/bin/executable_pr-body-check.tmpl": "work render runs the checkout's script; the personal render never does",
    "dot_local/bin/executable_pr-record": "work path runs the checkout's script; the personal path and src-path never do",
    "dot_local/bin/executable_main-batch-run": "work keeps its measures under the coordinator folder; personal uses the state folder",
    "dot_local/bin/executable_workstream-rank": "work keeps its rank file under the coordinator folder; personal uses the state folder",
    "dot_local/bin/executable_dotfiles-apply": "same measures-path rule as main-batch-run",
    "dot_local/bin/executable_heavy-gate": "a comment only",
    "dot_t3/workflows/watchdog.ts": "the personal watchdog reads the Coordinator hand-over and existing ledger workstreams to suppress parked threads",
    "dot_t3/workflows/stewards.ts": "the two x-list stewards run tools/x-list from the coordinator checkout on the agent-host pod; the tool has no other home yet",
    "dot_local/share/agent-harness/rules/seats/coordinator.md": "source of the personal playbook that names its own hand-over note",
    "dot_local/share/agent-harness/seats/coordinator.md": "the Coordinator's own seat playbook; it names the Coordinator's hand-over note in its workspace (S5), which is personal by design and off the work profile",
    "dot_t3/workflows/coordinator-clear.ts": "the personal Coordinator's scheduled context clear (S5); it runs on omarchy only and is kept off the work profile",
    "dot_local/user_scripts/executable_t3_pin_check.py": "an explicit --coordinator-state or COORDINATOR_STATE_DIR only; no default folder",
    # other work owns these (the coordinator instance, claims and alerts, the T3/Claude/Cursor hook installers, the door)
    "dot_local/bin/executable_claims": "the claims command is the coordinator's (the issue rule is work-only now)",
    "dot_local/bin/executable_intent-review-check": "runs the coordinator checkout's script; other work owns it",
    "dot_local/bin/executable_coordinatord-keeper": "keeps the coordinator daemon up; seat infrastructure",
    "dot_local/bin/symlink_coordinator.tmpl": "the `coordinator` command itself",
    "dot_local/bin/executable_homelab-chat-live-check": "OPEN DECISION for the owner: the family #homelab chat seat reads leads/homelab-chat.json; removing it changes what other people see",
    "dot_local/share/agent-harness/coordinator-instance.tmpl": "the coordinator-instance file names the checkout; other work owns it",
    "dot_local/share/agent-harness/hooks/door.json.tmpl": "names the coordinator's hook.ts for the work profile and the agent host pod; the personal desktop renders it disabled (coordinator_hook_off, HookInstallers below)",
    "dot_local/share/agent-harness/hooks/homelab_chat_allowlist.py": "OPEN DECISION for the owner: the #homelab chat seat's tool allowlist names the coordinator's ledger and lead commands; removing it changes what other people see",
    "dot_local/share/agent-harness/bin/executable_log-probe": "reads the coordinator's logs",
    "dot_local/share/agent-harness/public-text-classes.json": "a private-detail pattern list, not a read",
    "dot_local/share/agent-harness/reviewer-brief.md": "text for reviewers",
    "dot_local/share/agent-harness/README.md": "documentation",
    "dot_local/share/agent-alert/core/executable_agent-alert": "still writes coordinator/inbox.jsonl; do not re-route callers until it moves",
    "dot_local/share/agent-alert/README.md": "documentation",
    "dot_local/share/agent-alert/SPEC.md": "documentation",
    "dot_local/share/agent-alert/tests/test_packaging.py": "agent-alert still writes the coordinator inbox",
    "dot_local/share/instances/launchd/local.coordinatord.work.plist.tmpl": "work daemon",
    "dot_local/share/token-efficiency/README.md": "documentation",
    "dot_local/user_scripts/executable_instances_reconcile.sh": "coordinator instance reconcile",
    "dot_claude/modify_settings.json.tmpl": "installs the coordinator's T3 hook and lead turn-end hook for the work profile and the agent host pod; the personal desktop removes them (coordinator_hook_off, HookInstallers below)",
    "dot_cursor/modify_hooks.json.tmpl": "installs the coordinator's Cursor T3 hook for the work profile and the agent host pod; the personal desktop removes it (coordinator_hook_off, HookInstallers below)",
    "dot_pi/private_agent/extensions/coordinator-helper-gate/config.json.tmpl": "a coordinator extension",
    "dot_pi/private_agent/extensions/coordinator-helper-gate/index.test.ts": "a coordinator extension",
    "dot_pi/private_agent/extensions/coordinator-helper-gate/README.md": "a coordinator extension",
    "dot_pi/private_agent/extensions/lead-turn-end/config.json.tmpl": "a coordinator extension",
    "dot_pi/private_agent/extensions/lead-turn-end/README.md": "a coordinator extension",
    # T3 project-path lookup and read-only state files; reads the T3 CLI and runs no coordinator code
    "dot_local/bin/executable_fleet-view": "names the T3 personal hq project path ~/.local/share/coordinator-workspace for t3 thread list --project; reads T3 and the agent-ops state files (open-items.json, the Coordinator thread id) and runs no coordinator code",
    "dot_local/share/agent-harness/workflow_clients/fleet_sources.py": "reads statev2.sqlite?mode=ro and local coordinator state files (actions.jsonl, STATE.md) read-only for fleet-view and coordinator-digest; runs no coordinator code and writes nothing",
    # vouch waive checks the owner's answer in the ledger; it opens the file read-only and runs no coordinator code
    "dot_local/share/vouch/vouch/vouch_ledger.py": "vouch waive reads one owner-answered ask from coordinator/ledger.sqlite under the data folder, opened read-only (mode=ro); it runs no coordinator code and writes nothing there",
    "dot_local/share/vouch/vouch/CONTRACT.md": "documents the ledger path vouch_ledger.py reads read-only for vouch waive",
}
SCAN_DIRS = ("dot_local", "dot_claude", "dot_cursor", "dot_codex", "dot_t3", "dot_config", "dot_pi")


class Allowlist(unittest.TestCase):
    def test_every_source_file_that_names_a_coordinator_path_is_listed_with_a_reason(self):
        found = set()
        for top in SCAN_DIRS:
            for path in (REPO / top).rglob("*"):
                if path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts:
                    try:
                        if COORDINATOR_PATHS.search(path.read_text(encoding="utf-8")):
                            found.add(str(path.relative_to(REPO)))
                    except (UnicodeDecodeError, OSError):
                        continue
        self.assertEqual(sorted(found - set(ALLOWLIST)), [], "decouple these from the coordinator, or list them in ALLOWLIST with the reason")

    def test_the_allowlist_holds_no_stale_row(self):
        gone = [name for name in ALLOWLIST if not (REPO / name).exists()]
        self.assertEqual(gone, [])


class Tripwire(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="personal-decoupled-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.home = self.dir / "home"
        self.marker = self.dir / "coordinator-ran"
        trap = '#!/bin/sh\necho "$0 $*" >> "%s"\nexit 1\n' % self.marker
        for rel in ("git/coordinator/scripts/merge-pr.sh", "git/coordinator/scripts/pr-record.ts", "git/coordinator/src/claims/cli.ts",
                    ".local/share/coordinator/pane-bin/ledger", ".local/share/coordinator-work/pane-bin/ledger"):
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(trap)
            path.chmod(0o755)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        for name in ("node", "ledger"):
            (self.bin / name).write_text(trap)
            (self.bin / name).chmod(0o755)
        (self.bin / "agent-refuse").symlink_to(REPO / "dot_local/bin/executable_agent-refuse")
        self.hooks = self.dir / "hooks"
        shutil.copytree(hooks_render.hooks_dir(PERSONAL), self.hooks)
        (self.hooks / "profile").write_text("personal\n")

    def env(self, **extra):
        env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % self.bin, "AGENT_HARNESS_GUARD_LOG": str(self.dir / "guard.jsonl"),
               "XDG_STATE_HOME": str(self.dir / "state"), "AGENT_HARNESS_PROFILE": PERSONAL}
        env.update(extra)
        return env

    def hook(self, command, **env):
        payload = {"tool_name": "Bash", "cwd": str(self.home), "tool_input": {"command": command}}
        return subprocess.run([sys.executable, str(self.hooks / "refuse_pattern_kill.py")], input=json.dumps(payload),
                              capture_output=True, text=True, env=self.env(**env), timeout=30)

    def run_script(self, argv):
        return subprocess.run(argv, capture_output=True, text=True, env=self.env(), timeout=60)

    def tripped(self):
        return self.marker.read_text() if self.marker.exists() else ""

    def test_the_hook_sends_a_merge_to_the_generic_gate_and_never_to_a_coordinator_path(self):
        for command in ("gh pr merge 12 -R acme/app", "gh pr merge 12 -R cartwmic/coordinator"):
            with self.subTest(command=command):
                r = self.hook(command, LAND_RAW_MERGE="0")
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("ci-main-status --merge-gate", r.stderr)
                for gone in ("git/coordinator", "share/coordinator", "ledger", "--owner-approved"):
                    self.assertNotIn(gone, r.stderr)
        self.assertEqual(self.tripped(), "")

    def test_the_homelab_merge_still_names_its_own_script(self):
        r = self.hook("gh pr merge 12 -R cartwmic/cartwmic-homelab-v2", LAND_RAW_MERGE="0")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("~/git/cartwmic-homelab-v2/scripts/merge-pr.sh", r.stderr)

    def test_the_hook_does_not_guard_a_coordinator_checkout_or_arm_the_issue_rule(self):
        for command in ("git -C %s/git/coordinator merge origin/main" % self.home, "gh issue create --title t --body x"):
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.tripped(), "")

    def test_pr_record_answers_path_without_running_the_checkout_script_or_node(self):
        shim = str(REPO / "dot_local/bin/executable_pr-record")
        for verb in ("path", "src-path"):
            r = self.run_script(["/bin/sh", shim, verb, "cartwmic/dotfiles#1"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.startswith(str(self.home / ".local/share/agent-traces/emitted/review/dotfiles#1/")), r.stdout)
        self.assertEqual(self.run_script(["/bin/sh", shim, "import", "cartwmic/dotfiles#1"]).returncode, 2)
        self.assertEqual(self.tripped(), "")

    def test_review_intent_quotes_the_intent_file_and_never_runs_the_ledger(self):
        intent = self.dir / "intent.md"
        intent.write_text("Decouple personal from the coordinator.\n")
        script = str(REPO / "dot_local/bin/executable_review-intent")
        r = self.run_script([sys.executable, script, "--intent-file", str(intent)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("asks=none decisions=none", r.stdout)
        self.assertIn("> Decouple personal from the coordinator.", r.stdout)
        self.assertEqual(self.run_script([sys.executable, script, "--ask", "5"]).returncode, 2)
        self.assertEqual(self.tripped(), "")

    def test_workstream_rank_reads_the_state_folder_and_never_the_coordinators_rank_file(self):
        (self.home / ".local/share/coordinator").mkdir(parents=True, exist_ok=True)
        (self.home / ".local/share/coordinator/rank").write_text("3|Coordinator row|pD\n")
        r = self.run_script(["sh", str(REPO / "dot_local/bin/executable_workstream-rank"), "of", "--pane", "pD"])
        self.assertEqual((r.returncode, r.stdout), (0, "1000\n"), r.stderr)
        self.assertIn("state/workstream-rank/rank", r.stderr)
        self.assertEqual(self.tripped(), "")

    def test_ci_main_status_lists_no_coordinator_and_runs_no_ledger(self):
        r = self.run_script([sys.executable, str(REPO / "dot_local/bin/executable_ci-main-status")])
        self.assertNotIn("coordinator", r.stdout + r.stderr)
        self.assertEqual(self.tripped(), "")

    def test_session_cost_workstreams_reads_no_ledger_unless_one_is_named(self):
        import sqlite3
        db = sqlite3.connect(self.home / ".local/share/coordinator/ledger.sqlite")
        db.close()
        env = {k: v for k, v in self.env().items() if k != "COORDINATOR_STATE_DIR"}
        r = subprocess.run([sys.executable, str(REPO / "dot_local/share/token-efficiency/session_cost.py"), "workstreams", "--help"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("share/coordinator", r.stdout)
        module = load_script("session_cost", REPO / "dot_local/share/token-efficiency/session_cost.py")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            os.environ.pop("COORDINATOR_STATE_DIR", None)
            self.assertIsNone(module.default_ledger())
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "COORDINATOR_STATE_DIR": "/named"}):
            self.assertEqual(module.default_ledger(), "/named/ledger.sqlite")

    def test_the_measures_file_of_main_batch_run_and_dotfiles_apply_is_the_same_state_file_and_not_the_coordinators(self):
        mine = {"HOME": str(self.home), "XDG_STATE_HOME": str(self.dir / "state"), "AGENT_HARNESS_PROFILE": PERSONAL}
        paths = []
        for name in ("executable_main-batch-run", "executable_dotfiles-apply"):
            module = load_script(name.replace("-", "_"), REPO / "dot_local/bin" / name)
            with mock.patch.dict(os.environ, mine):
                os.environ.pop("MAIN_BATCH_MEASURES", None)
                paths.append(module.measures_path())
        self.assertEqual(paths[0], paths[1])
        self.assertEqual(paths[0], str(self.dir / "state/main-batch-run/measures.jsonl"))
        self.assertNotIn("coordinator", paths[0])

    def test_t3_pin_check_names_no_inbox_and_connects_to_none(self):
        module = load_script("t3_pin_check", REPO / "dot_local/user_scripts/executable_t3_pin_check.py")
        said = module.notify_inbox("", "drift", "sig")
        self.assertEqual(said, "not posted: no coordinator inbox is named (set COORDINATOR_STATE_DIR or --coordinator-state)")
        self.assertEqual(self.tripped(), "")

    def test_ci_main_status_owner_approved_without_a_ledger_is_refused_and_runs_none(self):
        module = load_script("ci_main_status", REPO / "dot_local/bin/executable_ci-main-status")
        bare = self.dir / "bare-bin"
        bare.mkdir()
        env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % bare, "AGENT_HARNESS_PROFILE": PERSONAL, "COORDINATOR_STATE_DIR": str(self.home / ".local/share/coordinator")}
        with mock.patch.dict(os.environ, env, clear=True):
            ok, why = module.owner_waiver("12", "cartwmic/dotfiles", "3")
        self.assertFalse(ok)
        self.assertIn("--owner-approved is not available on this profile", why)
        self.assertIn("merge-gate", why)
        self.assertNotIn("ledger", why.lower())
        self.assertEqual(self.tripped(), "")

    def test_decisions_scan_personal_hint_names_no_ledger(self):
        module = load_script("decisions_scan", REPO / "dot_local/bin/executable_decisions-scan")
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "AGENT_HARNESS_PROFILE": PERSONAL}):
            self.assertTrue(module.is_personal())
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "AGENT_HARNESS_PROFILE": "axon-work-computer"}):
            self.assertFalse(module.is_personal())
        self.assertEqual(self.tripped(), "")

    def test_the_personal_kgate_render_has_no_brake_folder_and_never_reads_the_coordinators(self):
        (self.home / ".local/share/coordinator/brake").mkdir(parents=True)
        (self.home / ".local/share/coordinator/brake/lag").write_text("held\n")
        module = load_script("kgate_personal", render_to_file(self.dir / "kgate-personal", "dot_local/bin/executable_kgate.tmpl", PERSONAL))
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "COORDINATOR_STATE_DIR": ""}):
            self.assertIsNone(module.brake_dir())
            self.assertEqual(module.brake_reasons(), [])
        self.assertEqual(self.tripped(), "")


def load_script(name, path):
    """A script without a .py name, loaded as a module (its `main` is behind __name__ == "__main__")."""
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def render(template, profile, home, extra_data="", env=None):
    """One template through real chezmoi with a throwaway config (the user's own config and its hooks are never read) and HOME set to `home`."""
    text = (REPO / template).read_text()
    source = REPO if os.environ.get("CI_OLD_SUITE") == "1" else source_slice.source_for(text)
    with tempfile.TemporaryDirectory(prefix="personal-render-") as tmp:
        config = Path(tmp) / "chezmoi.yaml"
        config.write_text("data:\n  profile: %s\n%s" % (profile, "".join("  " + line + "\n" for line in extra_data.splitlines())))
        r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(config), "--config-format", "yaml", "--destination", str(home),
                            "--persistent-state", str(Path(tmp) / "state.boltdb"), "--no-tty", "execute-template"],
                           input=text, capture_output=True, text=True, timeout=180, env=dict(os.environ, HOME=str(home), **(env or {})))
    assert r.returncode == 0, r.stderr
    return r.stdout


def render_to_file(path, template, profile):
    path.write_text(render(template, profile, path.parent / "render-home"))
    return path


class HookInstallers(unittest.TestCase):
    """The coordinator's hooks (T3 hook entries in Claude and Cursor, the lead turn-end Stop hook, the door, the two Pi extension configs) are off on the personal desktop and on
    where it is asked for: the work profile, the agent host pod (container mode) and a personal machine whose local data names a coordinator checkout. A stub hook.ts that writes a marker
    when node runs it stands where the checkout would be: the personal desktop render must never run it."""
    TEMPLATES = {"claude": "dot_claude/modify_settings.json.tmpl", "cursor": "dot_cursor/modify_hooks.json.tmpl", "door": "dot_local/share/agent-harness/hooks/door.json.tmpl",
                 "lead": "dot_pi/private_agent/extensions/lead-turn-end/config.json.tmpl", "gate": "dot_pi/private_agent/extensions/coordinator-helper-gate/config.json.tmpl"}

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="hook-installers-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.home = self.dir / "home"
        self.marker = self.dir / "hook-ran"
        stub = self.home / "git/coordinator/src/t3-hook/hook.ts"
        stub.parent.mkdir(parents=True)
        stub.write_text('import fs from "node:fs";\nfs.appendFileSync(process.env.HOOK_MARKER, "ran\\n");\nconsole.log(JSON.stringify({schema: 1, entries: []}));\n')

    def go(self, name, profile, data=""):
        return render(self.TEMPLATES[name], profile, self.home, data, {"HOOK_MARKER": str(self.marker)})

    def test_the_personal_desktop_installs_none_and_runs_no_coordinator_checkout(self):
        claude = self.go("claude", PERSONAL)
        self.assertIn("T3_WANT=false", claude)
        self.assertIn("LEAD_STOP_WANT=false", claude)
        self.assertIn("T3_WANT=false", self.go("cursor", PERSONAL))
        self.assertEqual(json.loads(self.go("door", PERSONAL))["enabled"], False)
        self.assertEqual(json.loads(self.go("lead", PERSONAL))["enabled"], False)
        self.assertEqual(json.loads(self.go("gate", PERSONAL))["enabled"], False)
        self.assertFalse(self.marker.exists(), "a render ran the coordinator's hook.ts on the personal desktop")

    def test_a_personal_machine_that_names_a_coordinator_checkout_keeps_them_and_so_does_the_work_profile(self):
        named = "instances:\n  coordinator:\n    repo: %s\n" % (self.home / "git/coordinator")
        for profile, data in ((PERSONAL, named), ("axon-work-computer", named)):
            with self.subTest(profile=profile):
                self.marker.unlink(missing_ok=True)
                self.assertIn("T3_WANT=true", self.go("claude", profile, data))
                self.assertIn("LEAD_STOP_WANT=true", self.go("claude", profile, data))
                self.assertIn("T3_WANT=true", self.go("cursor", profile, data))
                self.assertEqual(json.loads(self.go("door", profile, data))["enabled"], True)
                self.assertEqual(json.loads(self.go("lead", profile, data))["enabled"], True)
                self.assertEqual(json.loads(self.go("gate", profile, data))["enabled"], True)
                self.assertTrue(self.marker.exists(), "the hook was not asked for its entries")

    @unittest.skipUnless(sys.platform.startswith("linux"), "container mode is Linux only")
    def test_the_agent_host_pod_keeps_them(self):
        data = "container:\n  enabled: true\n"
        self.assertIn("T3_WANT=true", self.go("claude", PERSONAL, data))
        self.assertEqual(json.loads(self.go("door", PERSONAL, data))["enabled"], True)

    def test_the_remove_switch_still_wins_everywhere(self):
        data = "agentHost:\n  removeCoordinatorHook: true\ninstances:\n  coordinator:\n    repo: %s\n" % (self.home / "git/coordinator")
        self.assertIn("T3_WANT=false", self.go("claude", PERSONAL, data))
        self.assertEqual(json.loads(self.go("door", PERSONAL, data))["enabled"], False)



if __name__ == "__main__":
    unittest.main()
