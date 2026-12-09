"""The optional work-llm Pi provider (work profile only; docs/profiles.md, "Work LLM gateway in Pi").

One provider, five models, each model carrying its own api/baseUrl (and compat for the Claude
ones). It renders only when the profile is axon-work-computer AND all three local data keys
(workLlmBaseUrl, workLlmClaudeBaseUrl, workLlmKeyRef) are set; otherwise the render succeeds
without it. The key is read once by the pi launcher and handed over as WORK_LLM_API_KEY, so no
key value and no per-request key command may appear anywhere.

    python3 -m unittest discover -s tests/pi-settings-render -v
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
MODELS = ROOT / "dot_pi" / "private_agent" / "private_models.json.tmpl"
SETTINGS = ROOT / ".chezmoitemplates" / "pi_settings_desired"
WRAPPER = ROOT / "dot_local" / "bin" / "private_executable_pi.tmpl"
GATEWAY_MODELS = ["openai/gpt-6.2-sol", "openai/gpt-6.2-astra",
                  "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"]
RESPONSES_MODELS = GATEWAY_MODELS[:3]

# The local data keys the work profile requires (docs/profiles.md, "Local data keys"); placeholder values.
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}
GATEWAY_DATA = {"workLlmBaseUrl": "https://llm-gateway.example/v1",
                "workLlmClaudeBaseUrl": "https://llm-gateway.example", "workLlmKeyRef": "op://test/gateway-key"}


def render_text(template, data):
    text = template.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as home:
        config = Path(home) / "chezmoi.yaml"
        config.write_text("{}\n")  # no hooks from the developer's own config
        result = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config),
             "--destination", home, "execute-template", "--override-data", json.dumps(data)],
            input=text, capture_output=True, text=True, timeout=120,
        )
    assert result.returncode == 0, result.stderr
    return result.stdout


def work(profile="axon-work-computer", gateway=True):
    return {"profile": profile, **WORK_DATA, **(GATEWAY_DATA if gateway else {})}


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class WorkLlmRenderTests(unittest.TestCase):
    def test_work_with_keys_renders_one_provider_with_the_five_models(self):
        provider = json.loads(render_text(MODELS, work()))["providers"]["work-llm"]
        self.assertEqual([m["id"] for m in provider["models"]], GATEWAY_MODELS)
        self.assertEqual(provider["apiKey"], "$WORK_LLM_API_KEY")
        for model in provider["models"]:
            if model["id"] in RESPONSES_MODELS:
                self.assertEqual(model["api"], "openai-responses")
                self.assertEqual(model["baseUrl"], GATEWAY_DATA["workLlmBaseUrl"])
            else:
                self.assertEqual(model["api"], "anthropic-messages")
                self.assertEqual(model["baseUrl"], GATEWAY_DATA["workLlmClaudeBaseUrl"])
                self.assertEqual(model["compat"], {"supportsTemperature": False, "forceAdaptiveThinking": True})
        rendered = json.dumps(provider)
        self.assertNotIn("security ", rendered)  # no per-request key command anywhere
        self.assertNotIn("sk-", rendered)  # a variable name, never a key value

    def test_work_without_any_one_key_renders_neither_and_does_not_fail(self):
        for missing in ("workLlmBaseUrl", "workLlmClaudeBaseUrl", "workLlmKeyRef"):
            with self.subTest(missing=missing):
                data = {k: v for k, v in work().items() if k != missing}
                providers = json.loads(render_text(MODELS, data))["providers"]
                self.assertNotIn("work-llm", providers)

    def test_personal_never_renders_it_even_with_the_keys(self):
        providers = json.loads(render_text(MODELS, work(profile="personal")))["providers"]
        self.assertNotIn("work-llm", providers)

    def test_enabled_models_follow_the_same_gate(self):
        with_keys = json.loads(render_text(SETTINGS, work()))["enabledModels"]
        for model in GATEWAY_MODELS:
            self.assertIn("work-llm/" + model, with_keys)
        without = json.loads(render_text(SETTINGS, work(gateway=False)))["enabledModels"]
        for model in GATEWAY_MODELS:
            self.assertNotIn("work-llm/" + model, without)
        personal = json.loads(render_text(SETTINGS, work(profile="personal")))["enabledModels"]
        for model in GATEWAY_MODELS:
            self.assertNotIn("work-llm/" + model, personal)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class WorkLlmKeyFromEnv(unittest.TestCase):
    """The launcher reads the work-llm key once, like the work-glm key (test_pi_key_env.py)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="work-llm-key-env-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.config = self.tmp / "chezmoi.yaml"
        self.config.write_text("{}\n")
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("WORK_GLM_API_KEY", "WORK_LLM_API_KEY", "OP_SERVICE_ACCOUNT_TOKEN")}
        self.env["HOME"] = str(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self, key_script, data):
        """The rendered wrapper, a stand-in key script and a stand-in pi launcher that prints what it got."""
        wrapper = self.tmp / "pi"
        wrapper.write_text(render_text(WRAPPER, data))
        wrapper.chmod(0o755)
        scripts = self.home / ".local/user_scripts"
        scripts.mkdir(parents=True)
        (scripts / "op_read_cached.sh").write_text(key_script)
        (scripts / "op_read_cached.sh").chmod(0o755)
        launcher = self.home / ".pi/agent/bin"
        launcher.mkdir(parents=True)
        (launcher / "pi").write_text("#!/bin/sh\\nprintf \"glm=%s llm=%s\\\\n\" \"${WORK_GLM_API_KEY-unset}\" \"${WORK_LLM_API_KEY-unset}\"\\n")
        (launcher / "pi").chmod(0o755)
        return wrapper

    def run_wrapper(self, wrapper):
        return subprocess.run([str(wrapper), "--version"], capture_output=True, text=True, timeout=30, env=self.env)

    def test_the_launcher_reads_both_keys_once_and_hands_them_to_pi(self):
        calls = self.tmp / "calls"
        wrapper = self.install('#!/bin/sh\necho "$*" >> "%s"\nprintf key-"$1"\n' % calls, work())
        done = self.run_wrapper(wrapper)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "glm=key-op://test/gateway llm=key-op://test/gateway-key")
        self.assertEqual(sorted(calls.read_text().splitlines()), sorted(["op://test/gateway", "op://test/gateway-key"]),
                         "one read per key, by the ref from local data")

    def test_without_the_gateway_ref_the_launcher_reads_nothing_for_it(self):
        calls = self.tmp / "calls"
        wrapper = self.install('#!/bin/sh\necho "$*" >> "%s"\nprintf key-"$1"\n' % calls, work(gateway=False))
        done = self.run_wrapper(wrapper)
        self.assertEqual(done.stdout.strip(), "glm=key-op://test/gateway llm=unset")
        self.assertEqual(calls.read_text().splitlines(), ["op://test/gateway"])

    def test_a_failed_gateway_read_warns_and_still_starts_pi(self):
        wrapper = self.install("#!/bin/sh\ncase \"$1\" in op://test/gateway-key) exit 1;; *) printf glm-key;; esac\n", work())
        done = self.run_wrapper(wrapper)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "glm=glm-key llm=unset")
        self.assertIn("[pi] WARN: could not read the work-llm key", done.stderr)


if __name__ == "__main__":
    unittest.main()
