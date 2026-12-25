"""Personal Pi standalone and terminal trim (status bars, token counters, automatic session names, stamps, goals, passage review, prompt inspection).

Verifies with real chezmoi renders and the real cleanup script in a throwaway HOME:
  1. Personal profile drops the retired terminal extras while keeping required hooks, memory, web search, model connections, and standalone passage-review CLI.
  2. Work profile (axon-work-computer) keeps every retired terminal extra unchanged.
  3. Both generations of personal extras are recoverable after the one-time cleanup.

    python3 -m unittest discover -s tests/pi-trim -v
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

SCRIPT = ROOT / "run_once_after_97_retire_personal_pi_standalone_extras.sh"
RETIRED_PERSONAL_PATHS = (
    ".pi/agent/pi-sub-bar-settings.json",
    ".pi/agent/pi-stamp.json",
    ".pi/agent/extensions/goal/index.ts",
    ".pi/agent/extensions/inspect-prompt/index.ts",
    ".pi/agent/extensions/passage-review/index.ts",
    ".pi/agent/extensions/catalog-overlay-nudge/index.ts",
    ".pi/agent/extensions/learnings-monitor/index.ts",
    ".pi/agent/extensions/subagent/config.json",
    ".pi/agent/extensions/system-one/README.md",
    ".pi/agent/extensions/winnow-local/index.ts",
)
DELETED_PERSONAL_ONLY_PATHS = (
    ".pi/agent/extensions/auto-session-name.json",
    ".pi/agent/extensions/openrouter-gate/index.ts",
    ".pi/agent/extensions/pi-codex-fast.json",
)
KEPT_PERSONAL_EXTENSIONS = (
    ".pi/agent/extensions/agent-check/index.ts",
    ".pi/agent/extensions/auto-compact/index.ts",
    ".pi/agent/extensions/bash-default-timeout/index.ts",
    ".pi/agent/extensions/browse-only/index.ts",
    ".pi/agent/extensions/claude-compat-guard/index.ts",
    ".pi/agent/extensions/coordinator-helper-gate/index.ts",
    ".pi/agent/extensions/hindsight/index.ts",
    ".pi/agent/extensions/lead-turn-end/index.ts",
    ".pi/agent/extensions/refuse-pattern-kill/index.ts",
    ".pi/agent/extensions/role-reminder/index.ts",
    ".pi/agent/extensions/shartifact-vouch/index.ts",
    ".pi/agent/extensions/t3-text-gate/index.ts",
    ".pi/agent/extensions/web-search/index.ts",
)
RETIRED_PACKAGES = (
    "https://github.com/cartwmic/pi-sub",
    "https://github.com/cartwmic/pi-token-usage",
    "git:github.com/patlux/pi-auto-session-name@19a83557d77638a25b065755be6779eaad901101",
    "npm:@narumitw/pi-stamp",
)
RETIRED_STANDALONE_PACKAGES = (
    "https://github.com/cartwmic/pi-rtk-optimizer",
    "https://github.com/cartwmic/pi-subagents",
    "https://github.com/hk-vk/pi-connect",
    "https://github.com/cartwmic/pi-cursor",
    "https://github.com/cartwmic/pi-codex-fast",
    "https://github.com/olixis/pi-openrouter-plus",
    "https://github.com/cartwmic/system-one-tools",
    "npm:@juicesharp/rpiv-ask-user-question",
    "npm:@injaneity/pi-computer-use",
)


def managed_for(profile: str) -> set[str]:
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        home.mkdir()
        cfg = Path(td) / "chezmoi.yaml"
        data = {"profile": profile, **(WORK_DATA if profile == "axon-work-computer" else {})}
        cfg.write_text(json.dumps({"data": data}))
        r = subprocess.run(
            ["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "json",
             "--destination", str(home), "managed", "--path-style=relative"],
            capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120,
        )
        assert r.returncode == 0, r.stderr
        return set(r.stdout.splitlines())


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class ProfileGatingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.personal = managed_for("personal")
        cls.work = managed_for("axon-work-computer")

    def test_personal_drops_retired_terminal_extras_and_keeps_hooks_memory_search_and_cli(self):
        for path in RETIRED_PERSONAL_PATHS + DELETED_PERSONAL_ONLY_PATHS:
            self.assertNotIn(path, self.personal, path)
        self.assertIn("97_retire_personal_pi_standalone_extras.sh", self.personal)
        for path in KEPT_PERSONAL_EXTENSIONS:
            self.assertIn(path, self.personal, path)
        # Standalone passage-review CLI stays intact on personal.
        self.assertIn(".local/bin/passage-review", self.personal)
        self.assertIn(".local/share/passage-review/passage_review.py", self.personal)

    def test_work_profile_keeps_all_retired_terminal_extras_and_skips_cleanup_script(self):
        for path in RETIRED_PERSONAL_PATHS:
            self.assertIn(path, self.work, path)
        self.assertNotIn("97_retire_personal_pi_standalone_extras.sh", self.work)


class RetireScriptTests(unittest.TestCase):
    def run_script(self, home: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "XDG_STATE_HOME": str(home / ".local/state")}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["sh", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=30)

    def test_removes_code_and_packages_while_preserving_user_configs_data_and_separate_agent_dir(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            other_agent = Path(td) / "other-pi-agent"
            agent = home / ".pi/agent"
            for rel in ("extensions/goal", "extensions/inspect-prompt", "extensions/passage-review", "extensions/refuse-pattern-kill", "sessions/s1"):
                (agent / rel).mkdir(parents=True)
            (agent / "extensions/goal/index.ts").write_text("// goal\n")
            (agent / "extensions/goal/helpers.ts").write_text("// helpers\n")
            (agent / "extensions/goal/config.json").write_text('{"judgeModel":"custom/judge","maxTurns":9}\n')
            (agent / "extensions/inspect-prompt/index.ts").write_text("// inspect\n")
            (agent / "extensions/passage-review/index.ts").write_text("// review\n")
            (agent / "extensions/refuse-pattern-kill/index.ts").write_text("// keep\n")
            # Locally editable config files and user data that must survive untouched:
            (agent / "extensions/auto-session-name.json").write_text('{"model":"custom"}\n')
            (agent / "pi-sub-bar-settings.json").write_text('{"display":{"barStyle":"custom"}}\n')
            (agent / "pi-stamp.json").write_text('{"toolStamps":false}\n')
            (agent / "token-usage-index-v1.sqlite").write_bytes(b"sqlite-data")
            (agent / "sessions/s1/chat.jsonl").write_text('{"type":"session"}\n')
            (agent / "auth.json").write_text("{}\n")
            settings = agent / "settings.json"
            original = {
                "theme": "omarchy-system",
                "defaultProvider": "claude-compat",
                "packages": [
                    "https://github.com/cartwmic/pi-rtk-optimizer",
                    *RETIRED_PACKAGES,
                    {"source": "npm:@narumitw/pi-stamp@0.54.12", "extensions": []},
                    "https://github.com/cartwmic/system-one-tools",
                    "npm:my-custom-pkg",
                ],
            }
            settings.write_text(json.dumps(original, indent=2) + "\n")
            settings.chmod(0o600)

            # Separate Pi setup referenced via PI_CODING_AGENT_DIR must never be touched:
            (other_agent / "extensions/goal").mkdir(parents=True)
            (other_agent / "extensions/goal/index.ts").write_text("// separate-setup\n")
            (other_agent / "settings.json").write_text(json.dumps({"packages": ["https://github.com/cartwmic/pi-sub"]}) + "\n")

            r = self.run_script(home, extra_env={"PI_CODING_AGENT_DIR": str(other_agent)})
            self.assertEqual(r.returncode, 0, r.stderr)

            # Retired code files gone; directories preserved for user's config.json:
            for rel in ("extensions/goal/index.ts", "extensions/goal/helpers.ts", "extensions/inspect-prompt/index.ts", "extensions/passage-review/index.ts"):
                self.assertFalse((agent / rel).exists(), rel)
            # Locally editable preferences & user data preserved untouched:
            self.assertEqual((agent / "extensions/goal/config.json").read_text(), '{"judgeModel":"custom/judge","maxTurns":9}\n')
            self.assertEqual((agent / "extensions/auto-session-name.json").read_text(), '{"model":"custom"}\n')
            self.assertEqual((agent / "pi-sub-bar-settings.json").read_text(), '{"display":{"barStyle":"custom"}}\n')
            self.assertEqual((agent / "pi-stamp.json").read_text(), '{"toolStamps":false}\n')
            self.assertTrue((agent / "extensions/refuse-pattern-kill/index.ts").is_file())
            self.assertEqual((agent / "token-usage-index-v1.sqlite").read_bytes(), b"sqlite-data")
            self.assertEqual((agent / "sessions/s1/chat.jsonl").read_text(), '{"type":"session"}\n')
            self.assertEqual((agent / "auth.json").read_text(), "{}\n")

            # Separate Pi setup under PI_CODING_AGENT_DIR completely untouched:
            self.assertTrue((other_agent / "extensions/goal/index.ts").is_file())
            self.assertEqual(json.loads((other_agent / "settings.json").read_text())["packages"], ["https://github.com/cartwmic/pi-sub"])

            # settings.json stripped only the retired packages, kept custom/kept ones, 0600 perms, trailing newline:
            raw = settings.read_text()
            self.assertTrue(raw.endswith("\n"))
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
            after = json.loads(raw)
            self.assertEqual(after["theme"], "omarchy-system")
            self.assertEqual(after["packages"], [
                "npm:my-custom-pkg",
            ])

            # Structured JSONL action log emitted with action_id and removed:
            log_file = home / ".local/state/agent-harness/retire-personal-pi-standalone-extras.jsonl"
            rows = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["action_id"])
            self.assertEqual((rows[0]["action"], rows[0]["outcome"], rows[0]["removed_paths"], rows[0]["removed_packages"]),
                             ("retire-personal-pi-standalone-extras", "ok", 4, 7))
            self.assertIn("extensions/goal/index.ts", rows[0]["removed"])
            self.assertIn("extensions/passage-review/index.ts", rows[0]["removed"])

            saved = log_file.parent / rows[0]["action"] / rows[0]["action_id"]
            self.assertEqual(json.loads((saved / ".pi/agent/settings.json").read_text()), original)
            self.assertEqual((saved / ".pi/agent/extensions/goal/helpers.ts").read_text(), "// helpers\n")

            # Second run is a clean idempotent no-op:
            r2 = self.run_script(home)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(settings.read_text(), raw)
            rows2 = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual((rows2[-1]["removed_paths"], rows2[-1]["removed_packages"], rows2[-1]["removed"]), (0, 0, []))

            # Restore a pinned selection and an edit, then retire again without collisions.
            subprocess.run(["cp", "-R", str(saved) + "/.", str(home)], check=True)
            self.assertEqual(json.loads(settings.read_text()), original)
            self.assertEqual((agent / "extensions/goal/helpers.ts").read_text(), "// helpers\n")
            self.assertEqual(self.run_script(home).returncode, 0)
            self.assertFalse((agent / "extensions/goal/index.ts").exists())

    def test_refuses_corrupt_settings_json_without_overwriting_and_logs_error(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            settings = home / ".pi/agent/settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text("{not valid json")
            r = self.run_script(home)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(settings.read_text(), "{not valid json")
            log_file = home / ".local/state/agent-harness/retire-personal-pi-standalone-extras.jsonl"
            rows = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual(rows[-1]["outcome"], "error")
            self.assertIn("settings.json", rows[-1]["reason"])

    def test_skips_symlinked_extension_dir_and_preserves_settings_without_trailing_newline(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            agent = home / ".pi/agent"
            dev_checkout = Path(td) / "dev-goal-checkout"
            dev_checkout.mkdir(parents=True)
            (dev_checkout / "index.ts").write_text("// local dev checkout\n")
            (agent / "extensions").mkdir(parents=True)
            (agent / "extensions/goal").symlink_to(dev_checkout)
            settings = agent / "settings.json"
            # No trailing newline:
            settings.write_text(json.dumps({"packages": ["https://github.com/cartwmic/pi-sub", "npm:keep-me"]}))

            r = self.run_script(home)
            self.assertEqual(r.returncode, 0, r.stderr)
            # Symlinked dev checkout completely untouched:
            self.assertTrue((agent / "extensions/goal").is_symlink())
            self.assertEqual((dev_checkout / "index.ts").read_text(), "// local dev checkout\n")
            # settings.json rewritten without trailing newline and intact:
            raw = settings.read_text()
            self.assertFalse(raw.endswith("\n"))
            self.assertEqual(json.loads(raw), {"packages": ["npm:keep-me"]})

    def test_skips_when_dot_pi_is_symlinked(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            other_pi = Path(td) / "other-pi"
            (other_pi / "agent/extensions/goal").mkdir(parents=True)
            (other_pi / "agent/extensions/goal/index.ts").write_text("// separate\n")
            (other_pi / "agent/settings.json").write_text(json.dumps({"packages": ["https://github.com/cartwmic/pi-sub"]}) + "\n")
            (home / ".pi").symlink_to(other_pi)

            r = self.run_script(home)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue((other_pi / "agent/extensions/goal/index.ts").is_file())
            self.assertEqual(json.loads((other_pi / "agent/settings.json").read_text())["packages"], ["https://github.com/cartwmic/pi-sub"])

    def test_clean_noop_on_fresh_home_without_settings(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            r = self.run_script(home)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse((home / ".pi/agent/settings.json").exists())


    def test_removes_standalone_code_and_9_packages_while_preserving_user_configs_and_separate_agent_dir(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            other_agent = Path(td) / "other-pi-agent"
            agent = home / ".pi/agent"
            for rel in (
                "extensions/catalog-overlay-nudge",
                "extensions/learnings-monitor/core",
                "extensions/openrouter-gate",
                "extensions/subagent",
                "extensions/system-one",
                "extensions/winnow-local",
                "extensions/refuse-pattern-kill",
                "sessions/s1",
            ):
                (agent / rel).mkdir(parents=True)
            managed = ("catalog-overlay-nudge/index.ts", "learnings-monitor/index.ts",
                       "learnings-monitor/core/index.mjs", "subagent/README.md",
                       "system-one/README.md", "winnow-local/index.ts")
            for rel in managed:
                shutil.copyfile(ROOT / "dot_pi/private_agent/extensions" / rel, agent / "extensions" / rel)
            (agent / "extensions/openrouter-gate/index.ts").write_text("// local edit")
            (agent / "extensions/openrouter-gate/config.json").write_text('{"enabled":true}\n')
            (agent / "extensions/subagent/config.json").write_text('{"maxSubagentDepth":2}\n')
            (agent / "extensions/pi-codex-fast.json").write_text('{"defaultEnabled":false}\n')
            (agent / "extensions/refuse-pattern-kill/index.ts").write_text("// keep\n")
            (agent / "sessions/s1/chat.jsonl").write_text('{"type":"session"}\n')
            settings = agent / "settings.json"
            compat = {"source": "git:github.com/cartwmic/pi-claude-request-compat@9ecb03a8cafa77b555f08f7d640762adeb89d219", "extensions": []}
            settings.write_text(json.dumps({
                "theme": "omarchy-system",
                "packages": [*RETIRED_STANDALONE_PACKAGES, compat, "npm:my-custom-pkg"],
            }, indent=2) + "\n")
            settings.chmod(0o600)

            (other_agent / "extensions/winnow-local").mkdir(parents=True)
            (other_agent / "extensions/winnow-local/index.ts").write_text("// other\n")
            (other_agent / "settings.json").write_text(json.dumps({"packages": ["https://github.com/cartwmic/pi-cursor"]}) + "\n")

            r = self.run_script(home, extra_env={"PI_CODING_AGENT_DIR": str(other_agent)})
            self.assertEqual(r.returncode, 0, r.stderr)

            for rel in managed:
                self.assertFalse((agent / "extensions" / rel).exists(), rel)
            self.assertFalse((agent / "extensions/openrouter-gate/index.ts").exists())
            # Preserved configs & data:
            self.assertEqual((agent / "extensions/openrouter-gate/config.json").read_text(), '{"enabled":true}\n')
            self.assertEqual((agent / "extensions/subagent/config.json").read_text(), '{"maxSubagentDepth":2}\n')
            self.assertEqual((agent / "extensions/pi-codex-fast.json").read_text(), '{"defaultEnabled":false}\n')
            self.assertTrue((agent / "extensions/refuse-pattern-kill/index.ts").is_file())
            self.assertEqual((agent / "sessions/s1/chat.jsonl").read_text(), '{"type":"session"}\n')
            # Separate setup untouched:
            self.assertTrue((other_agent / "extensions/winnow-local/index.ts").is_file())
            self.assertEqual(json.loads((other_agent / "settings.json").read_text())["packages"], ["https://github.com/cartwmic/pi-cursor"])

            after = json.loads(settings.read_text())
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
            self.assertEqual(after["packages"], [compat, "npm:my-custom-pkg"])

            log_file = home / ".local/state/agent-harness/retire-personal-pi-standalone-extras.jsonl"
            rows = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual((rows[0]["outcome"], rows[0]["removed_paths"], rows[0]["removed_packages"]), ("ok", len(managed) + 1, 9))
            saved = log_file.parent / rows[0]["action"] / rows[0]["action_id"] / ".pi/agent"
            self.assertEqual((saved / "extensions/openrouter-gate/index.ts").read_text(), "// local edit")

            # Idempotent second run:
            r2 = self.run_script(home)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            rows2 = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual((rows2[-1]["removed_paths"], rows2[-1]["removed_packages"]), (0, 0))

    def test_skips_symlinked_dot_pi_and_symlinked_extension_dir(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            other_pi = Path(td) / "other-pi"
            (other_pi / "agent/extensions/winnow-local").mkdir(parents=True)
            (other_pi / "agent/extensions/winnow-local/index.ts").write_text("// sep\n")
            (other_pi / "agent/settings.json").write_text(json.dumps({"packages": ["https://github.com/cartwmic/pi-cursor"]}))
            (home / ".pi").symlink_to(other_pi)
            r = self.run_script(home)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue((other_pi / "agent/extensions/winnow-local/index.ts").is_file())
            self.assertEqual(json.loads((other_pi / "agent/settings.json").read_text())["packages"], ["https://github.com/cartwmic/pi-cursor"])

    def test_both_generations_of_downloads_only_with_matching_identity(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            agent = home / ".pi/agent"
            git = agent / "git/github.com/cartwmic"
            npm = agent / "npm/node_modules"
            for repo in ("pi-sub", "pi-cursor", "pi-claude-request-compat", "pi-connect"):
                (git / repo / ".git").mkdir(parents=True)
                (git / repo / ".git/config").write_text(f'[remote "origin"]\n  url = https://github.com/cartwmic/{repo}\n')
            for name in ("@narumitw/pi-stamp", "@injaneity/pi-computer-use", "@juicesharp/rpiv-ask-user-question"):
                (npm / name).mkdir(parents=True)
                (npm / name / "package.json").write_text(json.dumps({"name": name if "ask-user" not in name else "local"}))
            (git / "pi-token-usage").symlink_to(git / "pi-claude-request-compat")
            manifest = agent / "npm/package.json"
            manifest.write_text(json.dumps({"name": "pi-extensions", "private": True,
                "dependencies": {"@narumitw/pi-stamp": "file:custom", "@juicesharp/rpiv-ask-user-question": "file:mine", "keep": "2"}}))
            (git / "pi-sub/local.txt").write_text("mine")
            result = self.run_script(home)
            self.assertEqual(result.returncode, 0, result.stderr)
            state = home / ".local/state/agent-harness"
            log = json.loads((state / "retire-personal-pi-standalone-extras.jsonl").read_text())
            self.assertEqual(json.loads(manifest.read_text())["dependencies"], {"@juicesharp/rpiv-ask-user-question": "file:mine", "keep": "2"})
            saved = state / log["action"] / log["action_id"] / ".pi/agent/npm/package.json"
            self.assertEqual(json.loads(saved.read_text())["dependencies"]["@narumitw/pi-stamp"], "file:custom")
            self.assertEqual(log["npm_dependencies"], ["@narumitw/pi-stamp"])
            self.assertEqual(set(log["moved"]), {"git/github.com/cartwmic/pi-sub", "git/github.com/cartwmic/pi-cursor",
                "npm/node_modules/@narumitw/pi-stamp", "npm/node_modules/@injaneity/pi-computer-use"})
            for rel in log["moved"]:
                self.assertFalse((agent / rel).exists())
            self.assertEqual((state / log["action"] / log["action_id"] / ".pi/agent/git/github.com/cartwmic/pi-sub/local.txt").read_text(), "mine")
            self.assertTrue((git / "pi-token-usage").is_symlink())
            self.assertTrue((git / "pi-claude-request-compat").is_dir())
            self.assertTrue((npm / "@juicesharp/rpiv-ask-user-question").is_dir())

    def test_only_unused_dependencies_and_identified_helpers_are_archived(self):
        import plistlib
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            agent = home / ".pi/agent"
            npm = agent / "npm"
            modules = npm / "node_modules"
            computer = "@injaneity/pi-computer-use"
            stamp = "@narumitw/pi-stamp"
            kit = "@narumitw/pi-tui-kit"
            graph = {computer: [], stamp: [kit], kit: ["diff", "highlight.js", "grok-mermaid"],
                     "diff": [], "highlight.js": [], "grok-mermaid": [], "keep": ["diff"]}
            packages = {}
            for name, children in graph.items():
                (modules / name).mkdir(parents=True)
                meta = {"name": name, "dependencies": dict.fromkeys(children, "1")}
                (modules / name / "package.json").write_text(json.dumps(meta))
                packages["node_modules/" + name] = meta
            packages[""] = {"dependencies": dict.fromkeys([computer, stamp, "keep"], "1")}
            (npm / "package.json").write_text(json.dumps(dict(packages[""], name="pi-extensions", private=True)))
            lock = npm / "package-lock.json"
            lock.write_text(json.dumps({"lockfileVersion": 3, "packages": packages}))
            bridge = agent / "helpers/pi-computer-use/linux-bridge"
            prebuilt = modules / computer / "prebuilt/linux/x64/linux-bridge"
            for path in (bridge, prebuilt):
                path.parent.mkdir(parents=True)
                path.write_bytes(b"helper")
            app = home / "Applications/pi-computer-use.app/Contents"
            (app / "MacOS").mkdir(parents=True)
            (app / "MacOS/bridge").write_bytes(b"app")
            (app / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.injaneity.pi-computer-use", "CFBundleExecutable": "bridge"}))
            result = self.run_script(home)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(bridge.exists())
            self.assertFalse(app.exists())
            self.assertEqual(set(json.loads(lock.read_text())["packages"]), {"", "node_modules/keep", "node_modules/diff"})
            for name in graph:
                self.assertEqual((modules / name).exists(), name in ("keep", "diff"), name)

    def test_helpers_outlive_the_npm_package(self):
        import plistlib
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            bridge = home / ".pi/agent/helpers/pi-computer-use/linux-bridge"
            bridge.parent.mkdir(parents=True)
            bridge.write_bytes(b"custom executable")
            app = home / "Applications/pi-computer-use.app/Contents"
            (app / "MacOS").mkdir(parents=True)
            (app / "MacOS/bridge").touch()
            (app / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.injaneity.pi-computer-use", "CFBundleExecutable": "bridge"}))
            result = self.run_script(home)
            self.assertEqual(result.returncode, 0, result.stderr)
            log = json.loads((home / ".local/state/agent-harness/retire-personal-pi-standalone-extras.jsonl").read_text())
            self.assertEqual(log["helpers"], ["Applications/pi-computer-use.app"])
            self.assertFalse(app.exists())
            self.assertIn(str(bridge.relative_to(home)), log["skipped"])
            self.assertEqual(bridge.read_bytes(), b"custom executable")

    def test_bad_download_stops_before_any_edit(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / ".pi/agent/npm/node_modules"
            for name in ("@juicesharp/rpiv-ask-user-question", "@injaneity/pi-computer-use", "@narumitw/pi-stamp"):
                (root / name).mkdir(parents=True)
                (root / name / "package.json").write_text("{" if "computer-use" in name else json.dumps({"name": name}))
            settings = root.parent.parent / "settings.json"
            settings.write_text('{"packages":["npm:@narumitw/pi-stamp@1"]}')
            helper = root.parent.parent / "extensions/goal/index.ts"
            helper.parent.mkdir(parents=True)
            helper.write_text("local edit")
            manifest = root.parent / "package.json"
            meta = {"private": True, "name": "pi-extensions", "dependencies": {"@juicesharp/rpiv-ask-user-question": "1"}}
            manifest.write_text(json.dumps(meta))
            result = self.run_script(home)
            self.assertNotEqual(result.returncode, 0)
            log = json.loads((home / ".local/state/agent-harness/retire-personal-pi-standalone-extras.jsonl").read_text())
            self.assertEqual(log["outcome"], "error")
            self.assertEqual(log["moved"] + log["updated"] + log["removed"], [])
            self.assertEqual(helper.read_text(), "local edit")
            self.assertEqual(settings.read_text(), '{"packages":["npm:@narumitw/pi-stamp@1"]}')
            self.assertEqual(json.loads(manifest.read_text()), meta)
            self.assertTrue((root / "@juicesharp/rpiv-ask-user-question").is_dir())
            self.assertIn("pi-computer-use", log["reason"])
            self.assertTrue((root / "@narumitw/pi-stamp").is_dir())

    def test_refuses_corrupt_settings_and_logs_error(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            settings = home / ".pi/agent/settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text("{bad json")
            r = self.run_script(home)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(settings.read_text(), "{bad json")
            log_file = home / ".local/state/agent-harness/retire-personal-pi-standalone-extras.jsonl"
            rows = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual(rows[-1]["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
