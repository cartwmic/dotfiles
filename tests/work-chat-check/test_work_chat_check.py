"""work-chat-check: fail-closed standalone chat check pinned strictly to the work Pi gateway."""
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "dot_local/bin/executable_work-chat-check"
SCRIPTS_DIR = REPO / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts"

FAKE_PI = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
rec_dir = Path(os.environ["FAKE_DIR"])
calls_file = rec_dir / "calls.jsonl"
with calls_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "stdin": sys.stdin.read()}) + "\n")
mode = os.environ.get("FAKE_PI_MODE", "ok")
if mode == "exit1":
    sys.stderr.write("No API key found for work-llm\n")
    sys.exit(1)
if mode == "garbage":
    print("not json at all")
    sys.exit(0)
if mode == "badschema":
    print(json.dumps({"findings": [{"line": "not-an-int"}]}))
    sys.exit(0)
print(json.dumps({"findings": [{"line": 2, "promise": "I will send the report.", "status": "open", "detail": "Not delivered yet."}]}))
'''


class WorkChatCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="work-chat-check-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.state = self.tmp / "state"
        self.fake = self.tmp / "fake"
        self.t3 = self.home / ".t3"
        for d in (self.home / ".pi/agent", self.state, self.fake, self.t3 / "userdata"):
            d.mkdir(parents=True)
        self.pi_bin = self.tmp / "fake-pi"
        self.pi_bin.write_text(FAKE_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        self.models_json = self.home / ".pi/agent/models.json"
        self.write_models()

    def write_models(self, data=None):
        if data is None:
            data = {
                "providers": {
                    "deepseek": {"baseUrl": "https://api.deepseek.com", "apiKey": "other", "models": [{"id": "deepseek-v4-pro"}]},
                    "work-llm": {
                        "baseUrl": "https://gateway.example.invalid/v1",
                        "apiKey": "$WORK_LLM_API_KEY",
                        "models": [{"id": "claude-sonnet-5-5"}, {"id": "claude-haiku-5-5"}],
                    },
                }
            }
        self.models_json.write_text(json.dumps(data), encoding="utf-8")

    def run_check(self, *args, **env_overrides):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.state),
            "WORK_CHAT_CHECK_SCRIPTS_DIR": str(SCRIPTS_DIR),
            "WORK_CHAT_CHECK_MODELS_JSON": str(self.models_json),
            "WORK_CHAT_CHECK_PI_BIN": str(self.pi_bin),
            "WORK_LLM_API_KEY": "test-placeholder-token",
            "FAKE_DIR": str(self.fake),
            **env_overrides,
        }
        for k, v in list(env.items()):
            if v is None:
                env.pop(k, None)
        return subprocess.run(["python3", "-I", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30)

    def calls(self):
        p = self.fake / "calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def write_standalone_pi(self, name, sid, user_text, agent_text, ts="2030-05-01T10:00:00Z", parent=None):
        p = self.home / ".pi/agent/sessions/proj" / f"{name}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        header = {"type": "session", "version": 3, "id": sid}
        if parent:
            header["parentSession"] = str(parent)
        rows = [
            header,
            {"type": "message", "id": f"{sid}-1", "timestamp": ts, "message": {"role": "user", "content": [{"type": "text", "text": user_text}]}},
            {"type": "message", "id": f"{sid}-2", "timestamp": "2030-05-01T10:01:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": agent_text}]}},
        ]
        p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        os.utime(p, (1903860100, 1903860100))
        return p

    def test_refuses_without_calling_pi_when_gateway_provider_or_model_or_key_is_missing(self):
        self.write_standalone_pi("solo", "pi-1", "Send the report", "I will send the report.")

        # 1. Missing models.json
        self.models_json.unlink()
        r = self.run_check("--now", "2030-05-01T12:00:00Z")
        self.assertEqual(r.returncode, 2)
        self.assertIn("models.json not found", r.stderr)
        self.assertEqual(self.calls(), [])

        # 2. Missing work-llm provider (only deepseek present -> never falls back)
        self.write_models({"providers": {"deepseek": {"baseUrl": "https://api.deepseek.com", "apiKey": "x", "models": [{"id": "deepseek-v4-pro"}]}}})
        r = self.run_check("--now", "2030-05-01T12:00:00Z")
        self.assertEqual(r.returncode, 2)
        self.assertIn("work-llm", r.stderr)
        self.assertEqual(self.calls(), [])

        # 3. Model outside work-llm -> refused, no fallback
        self.write_models()
        r = self.run_check("--now", "2030-05-01T12:00:00Z", "--model", "deepseek-v4-pro")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not in provider 'work-llm'", r.stderr)
        self.assertEqual(self.calls(), [])

        # 4. Missing WORK_LLM_API_KEY and non-wrapper pi -> refused
        r = self.run_check("--now", "2030-05-01T12:00:00Z", WORK_LLM_API_KEY=None)
        self.assertEqual(r.returncode, 2)
        self.assertIn("WORK_LLM_API_KEY", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_reads_standalone_chats_excludes_t3_links_and_pins_pi_to_work_llm_only(self):
        solo = self.write_standalone_pi("solo", "pi-solo", "Send the report", "I will send the report.")
        linked = self.write_standalone_pi("linked", "pi-linked", "T3 chat", "Handled in T3.")
        db = sqlite3.connect(self.t3 / "userdata/statev2.sqlite")
        db.execute("CREATE TABLE orchestration_v2_projection_provider_threads (payload_json TEXT)")
        db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?)",
                   (json.dumps({"nativeThreadRef": {"nativeId": str(linked)}}),))
        db.commit()
        db.close()

        # Dry run checks gateway and counts chats without calling pi or writing state.json
        dry = self.run_check("--now", "2030-05-01T12:00:00Z", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["chats"], 1)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.state / "work-chat-check/state.json").exists())

        # Real run judges only the unlinked standalone chat via work-llm with locked-down flags
        r = self.run_check("--now", "2030-05-01T12:00:00Z")
        self.assertEqual(r.returncode, 0, r.stderr)
        summary = json.loads(r.stdout)
        self.assertEqual((summary["outcome"], summary["provider"], summary["model"], summary["chats"], summary["findings"]),
                         ("ok", "work-llm", "claude-sonnet-5-5", 1, 1))
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertEqual(argv[argv.index("--provider") + 1], "work-llm")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        for flag in ("-p", "--no-tools", "--no-extensions", "--no-mcp", "--no-context-files", "--no-skills"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--session-dir") + 1], str(self.state / "work-chat-check/sessions"))
        self.assertIn("Send the report", calls[0]["stdin"])
        self.assertNotIn("T3 chat", calls[0]["stdin"])

        findings = [json.loads(l) for l in (self.state / "work-chat-check/findings.jsonl").read_text().splitlines()]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["promise"], "I will send the report.")

        # Second run over same window does not re-call pi
        r2 = self.run_check("--now", "2030-05-01T12:00:00Z")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_judge_failure_aborts_without_fallback_or_advancing_window(self):
        self.write_standalone_pi("solo", "pi-fail", "Send the report", "I will send the report.")
        for mode in ("exit1", "garbage", "badschema"):
            with self.subTest(mode=mode):
                r = self.run_check("--now", "2030-05-01T12:00:00Z", FAKE_PI_MODE=mode)
                self.assertEqual(r.returncode, 2)
                self.assertFalse((self.state / "work-chat-check/state.json").exists())
                self.assertFalse((self.state / "work-chat-check/findings.jsonl").exists())
        logs = [json.loads(l) for l in (self.state / "work-chat-check/log.jsonl").read_text().splitlines()]
        self.assertEqual([l["outcome"] for l in logs], ["refused", "refused", "refused"])

    def test_chezmoiignore_is_off_by_default_on_work_and_never_on_personal(self):
        if not shutil.which("chezmoi"):
            self.skipTest("chezmoi not installed")
        ignore_src = (REPO / ".chezmoiignore").read_text(encoding="utf-8")

        def render(data):
            cfg = self.tmp / "chezmoi.json"
            cfg.write_text(json.dumps({"data": data}), encoding="utf-8")
            r = subprocess.run(
                ["chezmoi", "execute-template", "--config", str(cfg), "--source", str(REPO), "--no-tty"],
                input=ignore_src,
                capture_output=True,
                text=True,
                check=True,
            )
            return r.stdout.splitlines()

        work_base = {"profile": "axon-work-computer", "workGitHost": "git.example.invalid"}
        self.assertIn(".local/bin/work-chat-check", render(work_base))
        self.assertIn(".local/bin/work-chat-check", render({**work_base, "workChatCheck": {"enabled": False}}))
        self.assertNotIn(".local/bin/work-chat-check", render({**work_base, "workChatCheck": {"enabled": True}}))
        self.assertIn(".local/bin/work-chat-check", render({"profile": "personal", "workChatCheck": {"enabled": True}}))


if __name__ == "__main__":
    unittest.main()
