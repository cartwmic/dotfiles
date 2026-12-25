"""Check which Pi files each desktop profile manages."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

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

    def test_personal_drops_retired_extras_and_keeps_hooks_memory_search_and_cli(self):
        for path in RETIRED_PERSONAL_PATHS + DELETED_PERSONAL_ONLY_PATHS:
            self.assertNotIn(path, self.personal, path)
        for path in KEPT_PERSONAL_EXTENSIONS:
            self.assertIn(path, self.personal, path)
        # Standalone passage-review CLI stays intact on personal.
        self.assertIn(".local/bin/passage-review", self.personal)
        self.assertIn(".local/share/passage-review/passage_review.py", self.personal)

    def test_work_profile_keeps_all_retired_extras(self):
        for path in RETIRED_PERSONAL_PATHS:
            self.assertIn(path, self.work, path)


if __name__ == "__main__":
    unittest.main()
