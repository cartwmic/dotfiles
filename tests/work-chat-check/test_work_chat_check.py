"""work-chat-check: fail-closed standalone chat check pinned strictly to the work Pi gateway."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

SCRIPT = REPO / "dot_local/bin/executable_work-chat-check"
SCRIPTS_DIR = REPO / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts"

FAKE_PI = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
rec_dir = Path(os.environ["FAKE_DIR"])
text = sys.stdin.read()
with (rec_dir / "calls.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "pi_agent_dir": os.environ.get("PI_CODING_AGENT_DIR"),
        "stdin": text,
    }) + "\n")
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
if "Delivered first promise" in text:
    print(json.dumps({"findings": [{"kind": "promise", "line": 3, "promise": "I will send the report.", "status": "done", "detail": "Delivered first promise."}]}))
elif "CHUNK2_DELIVERY" in text:
    print(json.dumps({"findings": [
        {"kind": "promise", "line": 3, "promise": "CHUNK1_PROMISE", "status": "done", "detail": "Delivered in chunk 2."},
        {"kind": "promise", "line": 4, "promise": "TAIL_PROMISE", "status": "open", "detail": "New promise in final chunk."},
    ]}))
elif "CHUNK1_PROMISE" in text:
    print(json.dumps({"findings": [{"kind": "promise", "line": 3, "promise": "CHUNK1_PROMISE", "status": "open", "detail": "Promised in chunk 1."}]}))
elif "TWO_PROMISES" in text:
    print(json.dumps({"findings": [
        {"kind": "promise", "line": 3, "promise": "I will send the report.", "status": "open", "detail": "First promise."},
        {"kind": "promise", "line": 3, "promise": "I will update the deck.", "status": "open", "detail": "Second promise on same line."},
    ]}))
else:
    print(json.dumps({"findings": [
        {"kind": "ask", "line": 2, "promise": "Standalone ask", "status": "open", "detail": "Unanswered ask."},
    ]}))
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
        t3_store.add(
            self.t3,
            "orchestration_v2_projection_provider_threads",
            payload_json=json.dumps({"nativeThreadRef": {"nativeId": "seed-t3-thread"}}),
        )

    def write_models(self, data=None, path=None):
        if data is None:
            data = {
                "providers": {
                    "deepseek": {"baseUrl": "https://api.deepseek.com", "apiKey": "other", "models": [{"id": "deepseek-v4-pro"}]},
                    "work-llm": {
                        "baseUrl": "https://gateway.example.invalid/v1",
                        "apiKey": "$WORK_LLM_API_KEY",
                        "models": [
                            {"id": "claude-sonnet-5-5", "baseUrl": "https://claude-gateway.example.invalid"},
                            {"id": "claude-haiku-5-5"},
                        ],
                    },
                }
            }
        (path or self.models_json).write_text(json.dumps(data), encoding="utf-8")

    def run_check(self, *args, **env_overrides):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.state),
            "WORK_CHAT_CHECK_SCRIPTS_DIR": str(SCRIPTS_DIR),
            "WORK_CHAT_CHECK_PI_BIN": str(self.pi_bin),
            "WORK_LLM_API_KEY": "test-placeholder-token",
            "FAKE_DIR": str(self.fake),
            **env_overrides,
        }
        env.pop("PI_CODING_AGENT_DIR", None)
        env.pop("T3CODE_HOME", None)
        if "PI_CODING_AGENT_DIR" in env_overrides and env_overrides["PI_CODING_AGENT_DIR"] is not None:
            env["PI_CODING_AGENT_DIR"] = env_overrides["PI_CODING_AGENT_DIR"]
        if "T3CODE_HOME" in env_overrides and env_overrides["T3CODE_HOME"] is not None:
            env["T3CODE_HOME"] = env_overrides["T3CODE_HOME"]
        for k, v in list(env.items()):
            if v is None:
                env.pop(k, None)
        return subprocess.run(["python3", "-I", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30)

    def calls(self):
        p = self.fake / "calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def write_standalone_pi(self, name, sid, user_text, agent_text, ts="2030-05-01T10:00:00Z"):
        p = self.home / ".pi/agent/sessions/proj" / f"{name}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"type": "session", "version": 3, "id": sid},
            {"type": "message", "id": f"{sid}-1", "timestamp": ts, "message": {"role": "user", "content": [{"type": "text", "text": user_text}]}},
            {"type": "message", "id": f"{sid}-2", "timestamp": "2030-05-01T10:01:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": agent_text}]}},
        ]
        p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        os.utime(p, (1903860100, 1903860100))
        return p

    def test_refuses_without_calling_pi_on_missing_gateway_model_url_key_or_t3_store(self):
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

        # 3. Invalid per-model baseUrl override -> refused
        self.write_models({"providers": {"work-llm": {"baseUrl": "https://gw.example.invalid/v1", "apiKey": "$WORK_LLM_API_KEY",
                                                      "models": [{"id": "claude-sonnet-5-5", "baseUrl": "not-a-url"}]}}})
        r = self.run_check("--now", "2030-05-01T12:00:00Z")
        self.assertEqual(r.returncode, 2)
        self.assertIn("invalid baseUrl", r.stderr)
        self.assertEqual(self.calls(), [])

        # 4. Separate PI_CODING_AGENT_DIR without models.json -> refused (never approves default dir while Pi uses override)
        self.write_models()
        other_dir = self.tmp / "other-pi-dir"
        other_dir.mkdir()
        r = self.run_check("--now", "2030-05-01T12:00:00Z", PI_CODING_AGENT_DIR=str(other_dir))
        self.assertEqual(r.returncode, 2)
        self.assertIn(str(other_dir), r.stderr)
        self.assertEqual(self.calls(), [])

        # 5. Model outside work-llm -> refused
        r = self.run_check("--now", "2030-05-01T12:00:00Z", "--model", "deepseek-v4-pro")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not in provider 'work-llm'", r.stderr)
        self.assertEqual(self.calls(), [])

        # 6. Missing WORK_LLM_API_KEY and non-wrapper pi -> refused
        r = self.run_check("--now", "2030-05-01T12:00:00Z", WORK_LLM_API_KEY=None)
        self.assertEqual(r.returncode, 2)
        self.assertIn("WORK_LLM_API_KEY", r.stderr)
        self.assertEqual(self.calls(), [])

        # 7. Missing T3 store -> fails closed instead of treating T3 chats as standalone
        r = self.run_check("--now", "2030-05-01T12:00:00Z", "--t3-home", str(self.tmp / "missing-t3"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("T3 store not found", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_reads_all_five_sources_excludes_t3_and_tracks_multiple_promises_per_line(self):
        # 1. Pi standalone (two promises on one line) + Pi T3-linked + Pi fork (inherited entries skipped)
        pi_solo = self.write_standalone_pi("solo", "pi-solo", "Send both", "TWO_PROMISES")
        pi_linked = self.write_standalone_pi("linked", "pi-linked", "T3 chat", "Handled in T3.")
        t3_store.add(
            self.t3,
            "orchestration_v2_projection_provider_threads",
            payload_json=json.dumps({"nativeThreadRef": {"nativeId": str(pi_linked)}}),
        )
        # 2. Claude standalone
        c_path = self.home / ".claude/projects/proj/c1.jsonl"
        c_path.parent.mkdir(parents=True)
        c_path.write_text(json.dumps({"type": "user", "entrypoint": "cli", "origin": {"kind": "human"}, "timestamp": "2030-05-01T10:02:00Z",
                                      "message": {"role": "user", "content": "Claude ask"}}) + "\n")
        os.utime(c_path, (1903860120, 1903860120))
        # 3. Codex standalone
        x_path = self.home / ".codex/sessions/2030/05/01/rollout-x1.jsonl"
        x_path.parent.mkdir(parents=True)
        x_path.write_text("".join(json.dumps(r) + "\n" for r in [
            {"timestamp": "2030-05-01T10:03:00Z", "type": "session_meta", "payload": {"id": "codex-solo", "source": "cli"}},
            {"timestamp": "2030-05-01T10:03:05Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Codex ask"}},
        ]))
        os.utime(x_path, (1903860185, 1903860185))
        # 4. Cursor standalone (untimed)
        u_path = self.home / ".cursor/projects/proj/agent-transcripts/u1.jsonl"
        u_path.parent.mkdir(parents=True)
        u_path.write_text(json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "Cursor ask"}]}}) + "\n")
        os.utime(u_path, (1903860190, 1903860190))
        # 5. Antigravity standalone
        a_path = self.home / ".gemini/antigravity/brain/agy-1/.system_generated/logs/transcript.jsonl"
        a_path.parent.mkdir(parents=True)
        a_path.write_text(json.dumps({"step_index": 1, "created_at": "2030-05-01T10:04:00Z", "type": "USER", "source": "USER_EXPLICIT", "content": "Agy ask"}) + "\n")
        os.utime(a_path, (1903860240, 1903860240))

        # Dry run sees all 5 standalone sources without calling pi
        dry = self.run_check("--now", "2030-05-01T12:00:00Z", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["chats"], 5)
        self.assertEqual(self.calls(), [])

        # Run 1: 2 open promises from pi-solo, 4 open asks from the other 4 sources
        r1 = self.run_check("--now", "2030-05-01T12:00:00Z")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        summary = json.loads(r1.stdout)
        self.assertEqual((summary["outcome"], summary["chats"], summary["open_promises"], summary["open_asks"]), ("ok", 5, 2, 4))
        self.assertEqual(len(self.calls()), 5)
        for c in self.calls():
            argv = c["argv"]
            self.assertEqual(argv[argv.index("--provider") + 1], "work-llm")
            self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
            for flag in ("-p", "--no-tools", "--no-extensions", "--no-mcp", "--no-context-files", "--no-skills"):
                self.assertIn(flag, argv)
            self.assertEqual(c["pi_agent_dir"], str((self.home / ".pi/agent").resolve()))
            self.assertNotIn("T3 chat", c["stdin"])

        # Deliver only the first promise on line 3 -> second promise on line 3 stays open (total open_promises == 1)
        with pi_solo.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "message", "id": "pi-solo-3", "timestamp": "2030-05-01T13:00:00Z",
                                 "message": {"role": "assistant", "content": [{"type": "text", "text": "Delivered first promise."}]}}) + "\n")
        os.utime(pi_solo, (1903870800, 1903870800))
        r2 = self.run_check("--now", "2030-05-01T14:00:00Z")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["open_promises"], 1)
        self.assertIn("Prior open promises in this chat:", self.calls()[-1]["stdin"])
        self.assertIn("- line 3: I will send the report.", self.calls()[-1]["stdin"])
        self.assertIn("- line 3: I will update the deck.", self.calls()[-1]["stdin"])
        findings = [json.loads(l) for l in (self.state / "work-chat-check/findings.jsonl").read_text().splitlines()]
        self.assertTrue(any(f["kind"] == "promise" and f["status"] == "open" and f["promise"] == "I will update the deck." for f in findings))
        self.assertTrue(any(f["kind"] == "promise" and f["status"] == "done" and f["promise"] == "I will send the report." for f in findings))
        st = json.loads((self.state / "work-chat-check/state.json").read_text())
        remaining = [p["promise"] for v in st["open_promises"].values() for p in v]
        self.assertEqual(remaining, ["I will update the deck."])

        # Earlier --now refuses without rewinding saved window_end
        r_rewind = self.run_check("--now", "2030-05-01T11:00:00Z")
        self.assertEqual(r_rewind.returncode, 2)
        self.assertIn("earlier than saved window_end", r_rewind.stderr)
        st_after = json.loads((self.state / "work-chat-check/state.json").read_text())
        self.assertEqual(st_after["window_end"], "2030-05-01T14:00:00.000Z")

    def test_long_chat_carries_and_closes_promises_across_chunks(self):
        p = self.home / ".pi/agent/sessions/proj/long.jsonl"
        p.parent.mkdir(parents=True)
        rows = [
            {"type": "session", "version": 3, "id": "pi-long"},
            {"type": "message", "id": "l1", "timestamp": "2030-05-01T10:00:00Z", "message": {"role": "user", "content": [{"type": "text", "text": "A" * 400}]}},
            {"type": "message", "id": "l2", "timestamp": "2030-05-01T10:01:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "CHUNK1_PROMISE " + ("B" * 580)}]}},
            {"type": "message", "id": "l3", "timestamp": "2030-05-01T10:02:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "CHUNK2_DELIVERY"}]}},
        ]
        p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        os.utime(p, (1903860120, 1903860120))
        r = self.run_check("--now", "2030-05-01T12:00:00Z", WORK_CHAT_CHECK_MAX_BYTES="600")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertGreaterEqual(len(calls), 2)
        self.assertIn("Prior open promises in this chat:", calls[-1]["stdin"])
        self.assertIn("- line 3: CHUNK1_PROMISE", calls[-1]["stdin"])
        self.assertEqual(json.loads(r.stdout)["open_promises"], 1)
        findings = [json.loads(l) for l in (self.state / "work-chat-check/findings.jsonl").read_text().splitlines()]
        self.assertTrue(any(f["promise"] == "TAIL_PROMISE" and f["status"] == "open" for f in findings))
        st = json.loads((self.state / "work-chat-check/state.json").read_text())
        self.assertEqual([p["promise"] for v in st["open_promises"].values() for p in v], ["TAIL_PROMISE"])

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
        self.assertEqual(len({l["run_id"] for l in logs}), 3)

    def test_chezmoiignore_is_on_by_default_on_work_and_never_on_personal(self):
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
        self.assertNotIn(".local/bin/work-chat-check", render(work_base))
        self.assertIn(".local/bin/work-chat-check", render({**work_base, "workChatCheck": {"enabled": False}}))
        self.assertNotIn(".local/bin/work-chat-check", render({**work_base, "workChatCheck": {"enabled": True}}))
        self.assertIn(".local/bin/work-chat-check", render({"profile": "personal", "workChatCheck": {"enabled": True}}))


if __name__ == "__main__":
    unittest.main()
