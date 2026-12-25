"""Personal Pi terminal-extras trim (status bars, token counters, automatic session names, stamps, goals, passage review, prompt inspection).

Verifies with real chezmoi renders and real execution of run_once_after_98_retire_personal_pi_extras.sh in a throwaway HOME:
  1. Personal profile drops the retired terminal extras while keeping required hooks, memory, web search, model connections, and standalone passage-review CLI.
  2. Work profile (axon-work-computer) keeps every retired terminal extra unchanged.
  3. The one-time personal cleanup script strips the 4 retired package entries and 6 deployed paths, preserves user data and kept/custom packages, is idempotent, refuses invalid JSON, and writes a structured action log line.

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

SCRIPT = ROOT / "run_once_after_98_retire_personal_pi_extras.sh"
RETIRED_PERSONAL_PATHS = (
    ".pi/agent/pi-sub-bar-settings.json",
    ".pi/agent/pi-stamp.json",
    ".pi/agent/extensions/goal/index.ts",
    ".pi/agent/extensions/inspect-prompt/index.ts",
    ".pi/agent/extensions/passage-review/index.ts",
)
KEPT_PERSONAL_EXTENSIONS = (
    ".pi/agent/extensions/agent-check/index.ts",
    ".pi/agent/extensions/auto-compact/index.ts",
    ".pi/agent/extensions/bash-default-timeout/index.ts",
    ".pi/agent/extensions/browse-only/index.ts",
    ".pi/agent/extensions/claude-compat-guard/index.ts",
    ".pi/agent/extensions/hindsight/index.ts",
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
        # Covers example 1 & 2: terminal Pi runs without status bars/terminal extras while memory, web search, and safety checks stay.
        for path in RETIRED_PERSONAL_PATHS:
            self.assertNotIn(path, self.personal, path)
        self.assertNotIn(".pi/agent/extensions/auto-session-name.json", self.personal)
        self.assertIn("98_retire_personal_pi_extras.sh", self.personal)
        for path in KEPT_PERSONAL_EXTENSIONS:
            self.assertIn(path, self.personal, path)
        # Standalone passage-review CLI stays intact on personal.
        self.assertIn(".local/bin/passage-review", self.personal)
        self.assertIn(".local/share/passage-review/passage_review.py", self.personal)

    def test_work_profile_keeps_all_retired_terminal_extras_and_skips_cleanup_script(self):
        for path in RETIRED_PERSONAL_PATHS:
            self.assertIn(path, self.work, path)
        self.assertNotIn("98_retire_personal_pi_extras.sh", self.work)


@unittest.skipUnless(shutil.which("jq"), "jq needed")
class RetireScriptTests(unittest.TestCase):
    def run_script(self, home: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "XDG_STATE_HOME": str(home / ".local/state")}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["sh", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=30)

    def test_removes_retired_paths_and_packages_while_preserving_data_kept_packages_and_logging(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            agent = home / ".pi/agent"
            for rel in ("extensions/goal", "extensions/inspect-prompt", "extensions/passage-review", "extensions/refuse-pattern-kill", "sessions/s1"):
                (agent / rel).mkdir(parents=True)
            (agent / "extensions/goal/index.ts").write_text("// goal\n")
            (agent / "extensions/inspect-prompt/index.ts").write_text("// inspect\n")
            (agent / "extensions/passage-review/index.ts").write_text("// review\n")
            (agent / "extensions/refuse-pattern-kill/index.ts").write_text("// keep\n")
            (agent / "extensions/auto-session-name.json").write_text("{}\n")
            (agent / "pi-sub-bar-settings.json").write_text("{}\n")
            (agent / "pi-stamp.json").write_text("{}\n")
            # User data that must never be touched:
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

            r = self.run_script(home)
            self.assertEqual(r.returncode, 0, r.stderr)

            # Retired paths gone:
            for rel in ("pi-sub-bar-settings.json", "pi-stamp.json", "extensions/auto-session-name.json",
                        "extensions/goal", "extensions/inspect-prompt", "extensions/passage-review"):
                self.assertFalse((agent / rel).exists(), rel)
            # Kept hooks and user data intact:
            self.assertTrue((agent / "extensions/refuse-pattern-kill/index.ts").is_file())
            self.assertEqual((agent / "token-usage-index-v1.sqlite").read_bytes(), b"sqlite-data")
            self.assertEqual((agent / "sessions/s1/chat.jsonl").read_text(), '{"type":"session"}\n')
            self.assertEqual((agent / "auth.json").read_text(), "{}\n")

            # settings.json stripped only the retired packages, kept custom/kept ones, 0600 perms, trailing newline:
            raw = settings.read_text()
            self.assertTrue(raw.endswith("\n"))
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
            after = json.loads(raw)
            self.assertEqual(after["theme"], "omarchy-system")
            self.assertEqual(after["packages"], [
                "https://github.com/cartwmic/pi-rtk-optimizer",
                "https://github.com/cartwmic/system-one-tools",
                "npm:my-custom-pkg",
            ])

            # Structured JSONL action log emitted:
            log_file = home / ".local/state/agent-harness/retire-personal-pi-extras.jsonl"
            rows = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["action"], rows[0]["outcome"], rows[0]["removed_paths"], rows[0]["removed_packages"]),
                             ("retire-personal-pi-extras", "ok", 6, 5))

            # Second run is a clean idempotent no-op:
            r2 = self.run_script(home)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(settings.read_text(), raw)
            rows2 = [json.loads(line) for line in log_file.read_text().splitlines()]
            self.assertEqual((rows2[-1]["removed_paths"], rows2[-1]["removed_packages"]), (0, 0))

    def test_refuses_corrupt_settings_json_without_overwriting(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            settings = home / ".pi/agent/settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text("{not valid json")
            r = self.run_script(home)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(settings.read_text(), "{not valid json")

    def test_clean_noop_on_fresh_home_without_settings(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            r = self.run_script(home)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse((home / ".pi/agent/settings.json").exists())


if __name__ == "__main__":
    unittest.main()
