"""dot_pi/private_agent/modify_private_settings.json.tmpl merges the Pi settings this repository wants into the live ~/.pi/agent/settings.json
and keeps everything Pi writes there (the old whole-file render collided with every Pi write: the E16 failure of `chezmoi update`).

Real chezmoi renders the script for both desktop profiles; real jq runs it over fixtures. No real HOME.

    python3 -m unittest discover -s tests/pi-settings-modify -v
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_pi/private_agent/modify_private_settings.json.tmpl"
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}
DEFAULT = {"personal": "claude-compat/claude-opus-5-6", "axon-work-computer": "anthropic/claude-opus-5-5"}  # the work computer stays on Opus 5.5
PINNED = "git:github.com/cartwmic/pi-claude-request-compat@9ecb03a8cafa77b555f08f7d640762adeb89d219"


def render(profile):
    data = {"profile": profile, **(WORK_DATA if profile == "axon-work-computer" else {})}
    with tempfile.TemporaryDirectory() as home:
        cfg = Path(home) / "chezmoi.yaml"
        cfg.write_text("{}\n")
        r = subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(cfg), "--destination", home, "execute-template",
                            "--override-data", json.dumps(data)], input=SCRIPT.read_text(), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class ModifyScript(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.scripts = {}
        for profile in ("personal", "axon-work-computer"):
            cls.scripts[profile] = cls.tmp / ("modify-" + profile)
            cls.scripts[profile].write_text(render(profile))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def run_script(self, profile, live):
        text = live if isinstance(live, str) else json.dumps(live)
        return subprocess.run(["sh", str(self.scripts[profile])], input=text, capture_output=True, text=True, timeout=60)

    def modify(self, profile, live):
        r = self.run_script(profile, live)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_a_fresh_machine_gets_everything_this_repository_wants(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                s = self.modify(profile, {})
                self.assertEqual("%s/%s" % (s["defaultProvider"], s["defaultModel"]), DEFAULT[profile])
                self.assertEqual(s["defaultThinkingLevel"], "high")
                self.assertEqual(s["compaction"], {"enabled": False, "reserveTokens": 100000})
                self.assertEqual(s["codemode"], {"mode": "only"})
                self.assertEqual(s["defaultTools"], ["+codemode"])
                self.assertEqual((s["theme"], s["hideThinkingBlock"]), ("dark", False))
                self.assertEqual(profile == "axon-work-computer", "https://github.com/cartwmic/pi-sub" in s["packages"])
                self.assertEqual(profile == "axon-work-computer", "https://github.com/cartwmic/pi-token-usage" in s["packages"])
                self.assertEqual(profile == "axon-work-computer", "npm:@narumitw/pi-stamp" in s["packages"])
                self.assertFalse(any("pi-auto-session-name" in (p["source"] if isinstance(p, dict) else p) for p in s["packages"]))
                self.assertEqual(profile == "personal", any(isinstance(p, dict) and p["source"] == PINNED for p in s["packages"]))
                if profile == "personal":
                    self.assertEqual(s["packages"], [{"source": PINNED, "extensions": []}])
                if profile == "axon-work-computer":
                    self.assertEqual(s["subagents"], {"defaultModel": "work-glm/test-model", "disableThinking": True})
                    self.assertIn("work-glm/test-model", s["enabledModels"])
                    self.assertEqual(s["modelThinkingLevels"], {"anthropic/claude-opus-5-5": "medium"})
                else:
                    self.assertNotIn("subagents", s)
                    custom = {"defaultModel": "local/custom"}
                    self.assertEqual(self.modify(profile, {"subagents": custom})["subagents"], custom)
                    self.assertEqual(s["modelThinkingLevels"][DEFAULT[profile]], "low")
                    self.assertIn(DEFAULT[profile], s["enabledModels"])
                    self.assertIn("claude-compat/claude-opus-5-5", s["enabledModels"])  # still there to pick

    def test_an_empty_file_is_a_fresh_machine_and_the_final_newline_follows_the_file(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                r = self.run_script(profile, "")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(r.stdout), self.modify(profile, {}))
                self.assertFalse(r.stdout.endswith("\n"))
                with_newline = self.run_script(profile, "{}\n").stdout
                self.assertTrue(with_newline.endswith("}\n"))
                self.assertFalse(self.run_script(profile, "{}").stdout.endswith("\n"))
                self.assertEqual(self.run_script(profile, with_newline).stdout, with_newline)  # unchanged file, unchanged bytes

    def test_what_pi_and_the_user_write_is_kept(self):
        live = {"theme": "light", "hideThinkingBlock": True, "lastChangelogVersion": "9.9.9", "deviceId": "abc", "defaultThinkingLevel": "low",
                "futureKey": {"a": [1, 2]}, "modelThinkingLevels": {"my/model": "low"},
                "enabledModels": ["my/model"], "packages": ["npm:my-own-package", {"source": "npm:object-form", "extensions": ["x"]}]}
        for profile in self.scripts:
            with self.subTest(profile=profile):
                s = self.modify(profile, live)
                for key in ("theme", "hideThinkingBlock", "lastChangelogVersion", "deviceId", "defaultThinkingLevel", "futureKey"):
                    self.assertEqual(s[key], live[key], key)
                self.assertEqual(s["modelThinkingLevels"]["my/model"], "low")
                self.assertIn(DEFAULT[profile], s["modelThinkingLevels"])  # ours added beside it
                self.assertIn("my/model", s["enabledModels"])
                self.assertIn("npm:my-own-package", s["packages"])
                self.assertIn({"source": "npm:object-form", "extensions": ["x"]}, s["packages"])

    def test_owned_keys_are_set_again_and_a_changed_thinking_entry_is_kept_except_an_opus_or_astra_on_personal(self):
        live = {"defaultModel": "something-else", "defaultProvider": "other", "tuiMode": "fullscreen", "compaction": {"enabled": True}, "codemode": {"mode": "off"},
                "modelThinkingLevels": {key: "xhigh" for key in (*DEFAULT.values(), "openai-codex/gpt-6-astra", "claude-compat/claude-sonnet-5-5", "other/claude-opus-4")}}
        for profile in self.scripts:
            with self.subTest(profile=profile):
                s = self.modify(profile, live)
                self.assertEqual("%s/%s" % (s["defaultProvider"], s["defaultModel"]), DEFAULT[profile])
                self.assertEqual(s["tuiMode"], "regular")  # owned: the documented way to change it is the template
                self.assertEqual(s["compaction"]["enabled"], False)
                self.assertEqual(s["codemode"], {"mode": "only"})
                levels = s["modelThinkingLevels"]
                personal = profile == "personal"
                self.assertEqual(levels[DEFAULT[profile]], "low" if personal else "xhigh")
                self.assertEqual(levels["openai-codex/gpt-6-astra"], "medium" if personal else "xhigh")
                self.assertEqual((levels["claude-compat/claude-sonnet-5-5"], levels["other/claude-opus-4"]), ("xhigh", "xhigh"))  # not ours to decide, or not a model we list

    def test_a_pin_bump_replaces_the_old_pin_and_a_missing_package_comes_back_in_our_order(self):
        live = {"packages": ["npm:mine", {"source": "git:github.com/cartwmic/pi-claude-request-compat@0000000000000000000000000000000000000000", "extensions": []}]}
        s = self.modify("personal", live)
        pins = [p for p in s["packages"] if isinstance(p, dict) and "pi-claude-request-compat" in p["source"]]
        self.assertEqual(len(pins), 1)
        self.assertEqual(pins[0]["source"], PINNED)
        self.assertEqual(s["packages"][-1], "npm:mine")  # ours first, then what the user added
        for retired in ("https://github.com/cartwmic/pi-token-usage", "https://github.com/cartwmic/pi-rtk-optimizer",
                        "https://github.com/cartwmic/pi-cursor", "https://github.com/cartwmic/pi-subagents",
                        "https://github.com/cartwmic/system-one-tools"):
            self.assertNotIn(retired, s["packages"])
        work = self.modify("axon-work-computer", {"packages": ["npm:mine", "https://github.com/cartwmic/pi-rtk-optimizer"]})
        self.assertEqual(work["packages"].count("https://github.com/cartwmic/pi-rtk-optimizer"), 1)
        self.assertEqual(work["packages"][-1], "npm:mine")
        self.assertIn("https://github.com/cartwmic/system-one-tools", work["packages"])

    def test_a_list_that_already_holds_our_entries_is_left_alone_with_its_order_and_a_dropped_package(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                ours = self.modify(profile, {})["packages"]
                live = {"packages": ["npm:mine", *ours[1:], "https://github.com/cartwmic/no-longer-ours", *ours[:1]]}
                self.assertEqual(self.modify(profile, live)["packages"], live["packages"])
                for changed in ([p for p in live["packages"] if p != ours[0]], live["packages"] + [{"source": ours[0]["source"] if isinstance(ours[0], dict) else ours[0], "extensions": []}]):  # one missing; one of ours twice
                    self.assertEqual(self.modify(profile, {"packages": changed})["packages"], ours + ["npm:mine", "https://github.com/cartwmic/no-longer-ours"])

    def test_idempotent_and_stable_after_pi_saves_the_file_again(self):
        for profile in self.scripts:
            with self.subTest(profile=profile):
                once = self.run_script(profile, {"theme": "light"}).stdout
                self.assertEqual(self.run_script(profile, once).stdout, once)

    def test_a_file_that_is_not_a_json_object_is_an_error_not_an_overwrite(self):
        for bad in ("not json", "[1, 2]", '"text"'):
            with self.subTest(bad=bad):
                self.assertNotEqual(self.run_script("personal", bad).returncode, 0)


if __name__ == "__main__":
    unittest.main()
