"""Render .chezmoitemplates/pi_settings_desired (the Pi settings this repository wants; the modify script merges it into the live file) for both desktop profiles with the real chezmoi.

Native Pi auto-compaction stays off (the auto-compact extension decides when to compact), but compaction.reserveTokens
sets the summary output cap (min(0.8 x reserveTokens, model max output)). Pi's default of 16384 caps summaries at
13107 tokens, which a long-lived session's iterative summary outgrew.

    python3 -m unittest discover -s tests/pi-settings-render -v
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
TEMPLATE = ROOT / ".chezmoitemplates" / "pi_settings_desired"
MODELS = ROOT / "dot_pi/private_agent/private_models.json.tmpl"


# The local data keys the work profile requires (docs/profiles.md, "Local data keys"); placeholder values.
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


def render(profile, template=TEMPLATE):
    with tempfile.TemporaryDirectory() as home:
        config = Path(home) / "chezmoi.yaml"
        config.write_text("{}\n")  # no hooks from the developer's own config
        result = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(template.read_text(encoding="utf-8"))), "--config", str(config), "--destination", home,
             "execute-template", "--override-data", json.dumps({"profile": profile, **(WORK_DATA if profile == "axon-work-computer" else {})})],
            input=template.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=120,
        )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class SettingsRenderTests(unittest.TestCase):
    def test_native_auto_compaction_is_off_in_both_profiles(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile):
                comp = render(profile)["compaction"]
                self.assertIs(comp["enabled"], False)
                self.assertNotIn("modelOverrides", comp)  # no per-model native triggers alongside the extension

    def test_pi_subagent_default_model_is_haiku_on_personal_and_the_work_builders_model_on_work(self):
        # pi-subagents docs/models.md: subagents.defaultModel is the default for every sub-agent that sets no model of its own.
        # Personal: Haiku 5.5. Work: the model its builder seat runs on (work-glm/<workGlmModelId>, profile-work.md's Builder row); it keeps its disableThinking switch.
        personal, work = render("personal"), render("axon-work-computer")
        self.assertEqual(personal["subagents"], {"defaultModel": "claude-compat/claude-haiku-5-5"})
        self.assertEqual(work["subagents"], {"defaultModel": "work-glm/test-model", "disableThinking": True})
        for settings in (personal, work):
            self.assertIn(settings["subagents"]["defaultModel"], settings["enabledModels"])

    def test_summary_cap_is_raised_above_the_default(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile):
                reserve = render(profile)["compaction"]["reserveTokens"]
                self.assertEqual(reserve, 100000)
                self.assertGreater(int(0.8 * reserve), 13107)  # Pi default cap that was hit

    def test_pi_on_personal_knows_opus_5_6_with_the_size_and_price_of_5_5(self):
        """Pi's own catalog has no Opus 5.6 for our Claude provider: without this entry Pi would start on a model it does not know."""
        model = {m["id"]: m for m in render("personal", MODELS)["providers"]["claude-compat"]["models"]}[render("personal")["defaultModel"]]
        self.assertEqual((model["id"], model["api"]), ("claude-opus-5-6", "claude-compat-messages"))
        self.assertEqual((model["contextWindow"], model["maxTokens"], model["reasoning"], model["input"]), (1000000, 128000, True, ["text", "image"]))
        self.assertEqual(model["cost"], {"input": 4, "output": 20, "cacheRead": 0.2, "cacheWrite": 5})
        self.assertEqual({k for k, v in model["thinkingLevelMap"].items() if v}, {"low", "medium", "high", "xhigh", "max"})

    def test_opus_5_6_is_high_and_every_other_model_keeps_its_level(self):
        # Models with no modelThinkingLevels entry (other providers, /model switches, resumes) follow defaultThinkingLevel,
        # so only the Opus routes move and the global default stays high.
        expected = {
            "personal": {
                "openai-codex/gpt-6.1-sol": "high", "openai-codex/gpt-6-astra": "high",
                "claude-compat/claude-opus-5-6": "high", "claude-compat/claude-opus-5-5": "medium", "claude-compat/claude-sonnet-5-5": "high",
                "claude-compat/claude-haiku-5-5": "xhigh",
            },
            "axon-work-computer": {"anthropic/claude-opus-5-5": "medium"},
        }
        for profile, levels in expected.items():
            with self.subTest(profile=profile):
                s = render(profile)
                self.assertEqual(s["defaultModel"], "claude-opus-5-6" if profile == "personal" else "claude-opus-5-5")
                self.assertEqual(s["defaultThinkingLevel"], "high")
                self.assertEqual(s["modelThinkingLevels"], levels)


if __name__ == "__main__":
    unittest.main()
