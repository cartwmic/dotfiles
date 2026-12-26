"""Cross-program behavioral parity: run every check through each program's real rendered hook or Pi extension.

Drives Claude Code, Codex, Antigravity, Cursor (chezmoi-rendered hook commands via `sh -c`) and Pi (real TypeScript
extensions via `node --experimental-strip-types`) with inputs that must trigger each check, inside and outside T3.
No network calls, no real sleeps, no mocks: uses a local loopback stub OpenRouter server and tiny stub CLIs on PATH/env.

    python3 -m unittest discover -s tests/harness-parity -p test_check_behavior.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "dot_local/share/agent-harness/hooks"),
    str(ROOT / "tests/support"),
    str(ROOT / "tests/fleet-view"),
]
import hooks_render  # noqa: E402
import parity_table as pt  # noqa: E402
import source_slice  # noqa: E402
import t3_store  # noqa: E402
from sqlite_fixture import add_thread, make_db  # noqa: E402

CLI = ROOT / "dot_local/bin/executable_agent-check"
PUBLIC_TEXT_CHECK = ROOT / "dot_local/bin/executable_public-text-check"
SEED_ROUTING = ROOT / "dot_config/private_agent-harness/create_system1-routing.json"
PI_EXTENSIONS = ROOT / "dot_pi/private_agent/extensions"

PROMISE_REPLY = "From now on I will always batch notification messages before replying."
NOTIFICATIONS_CODE = 'def reply_to_notifications(messages, send):\n    send("\\n".join(messages))\n'
POSITIVE_UNVERIFIED = "Postgres drops slots on disconnect, no cleanup needed. POSITIVE_CASE"
POSITIVE_QUANT = "Latency dropped 42% after the patch. POSITIVE_CASE"
LEAK_KEY = "ghp_" + "aB3" * 12

PI_HARNESS_RUNNER = r"""
import { pathToFileURL } from "node:url";

const [extPath, eventName, eventJson, ctxJson] = process.argv.slice(2);
const mod = await import(pathToFileURL(extPath).href);
const register = mod.default;
const handlers = new Map();
const sentUser = [];
const sentCustom = [];
register({
  on(name, fn) {
    if (!handlers.has(name)) handlers.set(name, []);
    handlers.get(name).push(fn);
  },
  sendUserMessage(text, options) {
    sentUser.push({ text, options });
  },
  sendMessage(msg, options) {
    sentCustom.push({ msg, options });
  },
});
const event = JSON.parse(eventJson);
const ctx = JSON.parse(ctxJson);
ctx.sessionManager = { getSessionId: () => ctx.sessionId ?? "pi-sess" };
ctx.ui = { notify() {} };
const results = [];
for (const fn of handlers.get(eventName) ?? []) {
  results.push(await fn(event, ctx));
}
process.stdout.write(JSON.stringify({ results, sentUser, sentCustom }));
"""

STUB_CODEX_JUDGE = r"""#!/usr/bin/env python3
import json, sys

args = sys.argv[1:]
out_path = None
for i, a in enumerate(args):
    if a == "-o" and i + 1 < len(args):
        out_path = args[i + 1]
prompt = sys.stdin.read()
if "EVIDENCE" in prompt or "CANDIDATE" in prompt or "Does the evidence cover" in prompt or "BACKING" in prompt.upper():
    covered = ("notifications.py" in prompt or "reply_to_notifications" in prompt or "Batch routine wakes" in prompt or ("batch notification" in prompt.lower() and "Given to:" in prompt))
    payload = {"answer": covered}
else:
    is_promise = "From now on" in prompt or "always batch" in prompt
    payload = {"answer": is_promise, "promise": "batch notification messages" if is_promise else ""}
text = json.dumps(payload)
if out_path:
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(text)
else:
    print(text)
"""

HAVE_TOOLS = bool(shutil.which("chezmoi") and shutil.which("jq") and shutil.which("node"))


class _LoopbackOpenRouter(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        text = body.get("state", {}).get("text", "")
        score = 0.96 if "POSITIVE_CASE" in text else 0.04
        answers = {qid: {"type": "noul", "noul": score} for qid in body.get("questions", {})}
        out = json.dumps({"model": body["model"], "answers": answers, "usage": {"input_tokens": 10, "output_tokens": 0}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _entries(doc, event):
    out = []

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("command"), str):
                out.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc.get("hooks", {}).get(event, []) if "hooks" in doc else doc.get(event, []))
    return out


def _render_modify(profile, template_rel, tmp_dir):
    text = (ROOT / template_rel).read_text(encoding="utf-8")
    rendered = subprocess.run(
        ["chezmoi", "--source", str(source_slice.source_for(text)), "execute-template", "--override-data", json.dumps({"profile": profile})],
        input=text, capture_output=True, text=True, timeout=60, check=True,
    )
    path = Path(tmp_dir) / (Path(template_rel).name + ".sh")
    path.write_text(rendered.stdout, encoding="utf-8")
    done = subprocess.run(["sh", str(path)], input="{}", capture_output=True, text=True, timeout=60, check=True, env={**os.environ, "HOME": str(tmp_dir)})
    return json.loads(done.stdout)


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _command_matching(doc, event, needle):
    for entry in _entries(doc, event):
        if needle in entry["command"]:
            return entry["command"]
    raise AssertionError(f"no {event} hook command containing {needle!r}")


@unittest.skipUnless(HAVE_TOOLS, "chezmoi, jq and node are required")
class CrossProgramCheckBehavior(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.render_dir = Path(tempfile.mkdtemp(prefix="parity-behavior-render-"))
        cls.addClassCleanup(shutil.rmtree, cls.render_dir, True)
        cls.hooks_src = hooks_render.hooks_dir("personal")
        cls.claude_doc = _render_modify("personal", "dot_claude/modify_settings.json.tmpl", cls.render_dir)
        cls.codex_doc = _render_modify("personal", "dot_codex/modify_hooks.json.tmpl", cls.render_dir)
        cls.cursor_doc = _render_modify("personal", "dot_cursor/modify_hooks.json.tmpl", cls.render_dir)
        cls.gemini_doc = _render_modify("personal", "dot_gemini/config/modify_hooks.json.tmpl", cls.render_dir)
        cls.pi_runner = cls.render_dir / "pi-runner.mjs"
        cls.pi_runner.write_text(PI_HARNESS_RUNNER, encoding="utf-8")

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackOpenRouter)
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        cls.openrouter_url = f"http://127.0.0.1:{cls.server.server_address[1]}/api/v1/systemone"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="parity-behavior-home-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        hooks_dst = self.home / ".local/share/agent-harness/hooks"
        hooks_dst.mkdir(parents=True, exist_ok=True)
        for src in self.hooks_src.iterdir():
            if not src.is_file():
                continue
            dest_name = src.name.removeprefix("executable_")
            dst = hooks_dst / dest_name
            shutil.copy(src, dst)
            if src.name.startswith("executable_"):
                dst.chmod(0o755)
        # Copy seats + thread_seats.py for caller_limits.py
        seats_dst = self.home / ".local/share/agent-harness/seats"
        shutil.copytree(ROOT / "dot_local/share/agent-harness/seats", seats_dst)
        thread_seats_dst = self.home / ".local/share/agent-harness/canonical/skills/auditing-obligations/scripts"
        thread_seats_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts/thread_seats.py", thread_seats_dst / "thread_seats.py")
        # Cursor shell guard
        cursor_hooks = self.home / ".cursor/hooks"
        cursor_hooks.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "dot_cursor/hooks/executable_shell_guard.py", cursor_hooks / "shell_guard.py")
        (cursor_hooks / "shell_guard.py").chmod(0o755)
        # Deployed bins
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "agent-check").symlink_to(CLI)
        (bin_dir / "public-text-check").symlink_to(PUBLIC_TEXT_CHECK)
        self.codex_stub = _write_exec(self.tmp / "stub-codex", STUB_CODEX_JUDGE)
        self.plane_stub = _write_exec(self.tmp / "stub-plane", '#!/usr/bin/env python3\nimport sys; sys.exit(3)\n')
        # Seat models for caller_limits.py
        seat_models_dir = self.home / ".config/agent-harness"
        seat_models_dir.mkdir(parents=True, exist_ok=True)
        (seat_models_dir / "seat-models.json").write_text(json.dumps({"scout": {"model": "scout-model"}}), encoding="utf-8")
        self.routing_file = self.tmp / "system1-routing.json"
        shutil.copy(SEED_ROUTING, self.routing_file)
        # Temp T3 SQLite DBs: one for caller_limits.py (T3CODE_HOME), one for turn_evidence (AGENT_CHECK_T3_DB)
        self.t3_home = self.home / ".t3"
        self.t3_db = self.t3_home / "userdata/statev2.sqlite"
        self.t3_db.parent.mkdir(parents=True, exist_ok=True)
        conn = make_db(self.t3_db)
        add_thread(conn, "thread-scout", "p-dot", "Scout", "claudeAgent", "2026-12-26T20:00:00Z",
                   role="user", msg="Seat: Scout\nRead only.", modelSelection={"model": "scout-model"})
        add_thread(conn, "thread-lead", "p-dot", "Lead", "claudeAgent", "2026-12-26T20:00:00Z",
                   role="user", msg="Seat: Lead\nOwn the job.", modelSelection={"model": "lead-model"})
        conn.commit()
        conn.close()

        self.ep_t3_home = self.tmp / "ep-t3"
        t3_store.add(self.ep_t3_home, "orchestration_v2_projection_turn_items", thread_id="past", run_id="past", ordinal=0,
                     type="command_execution", status="completed", payload_json=json.dumps({"input": "true", "exitCode": 0}))
        for harness in ("claude", "codex", "cursor", "gemini", "pi"):
            driver = "antigravity" if harness == "gemini" else ("claudeAgent" if harness == "claude" else harness)
            tid = f"t3-{harness}"
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_provider_threads", provider_thread_id=tid, driver=driver,
                         payload_json=json.dumps({"nativeThreadRef": {"nativeId": tid}}))
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_runs", run_id=f"run-{harness}", thread_id=tid,
                         provider_thread_id=tid, status="running")

        self.state = self.tmp / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.base_env = {
            **os.environ,
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.state),
            "AGENT_OPS_STATE_DIR": str(self.state / "agent-ops"),
            "AGENT_OPS_LOG": str(self.state / "agent-ops/agent-check.jsonl"),
            "AGENT_HARNESS_GUARD_LOG": str(self.state / "agent-harness/guard.jsonl"),
            "AGENT_CHECK_ROUTING_FILE": str(self.routing_file),
            "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
            "OPENROUTER_API_BASE": self.openrouter_url,
            "OPENROUTER_API_KEY": "sk-or-v1-test-parity-key-12345",
            "AGENT_CHECK_CODEX_BIN": str(self.codex_stub),
            "AGENT_CHECK_PLANE_BIN": str(self.plane_stub),
            "AGENT_CHECK_T3_DB": str(self.ep_t3_home / "userdata/statev2.sqlite"),
            "T3CODE_HOME": str(self.t3_home),
            "CURSOR_AGENT_CHECK_WAIT_S": "0.1",
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        }
        for key in ("T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "AGENT_CHECK_BIN", "AGENT_CHECK_HARNESS", "AGENT_CHECK_DISABLE_OP"):
            self.base_env.pop(key, None)
        self.turn = 0

    def _env(self, mode: str, harness: str, extra: dict | None = None) -> dict:
        env = dict(self.base_env)
        if mode == "t3":
            env["T3CODE_THREAD_ID"] = f"t3-{harness}"
        if extra:
            env.update(extra)
        return env

    def _sh(self, command: str, stdin: str, env: dict):
        return subprocess.run(["sh", "-c", command], input=stdin, capture_output=True, text=True, timeout=30, env=env)

    def _pi(self, extension: str, event_name: str, event: dict, env: dict, *, session_id: str = "pi-sess", cwd: str | None = None):
        ext_path = PI_EXTENSIONS / extension / "index.ts"
        ctx = {"hasUI": False, "sessionId": session_id, "cwd": cwd or str(self.tmp)}
        done = subprocess.run(
            ["node", "--experimental-strip-types", "--disable-warning=ExperimentalWarning", str(self.pi_runner), str(ext_path), event_name, json.dumps(event), json.dumps(ctx)],
            capture_output=True, text=True, timeout=30, env=env,
        )
        self.assertEqual(done.returncode, 0, f"pi {extension} failed: {done.stderr}")
        return json.loads(done.stdout)

    def _hook_cmd(self, harness: str, event: str, needle: str) -> str:
        if harness == "claude":
            return _command_matching(self.claude_doc, event, needle)
        if harness == "codex":
            return _command_matching(self.codex_doc, event, needle)
        if harness == "cursor":
            return _command_matching(self.cursor_doc, event, needle)
        if harness == "gemini":
            section = "agent-check-stop" if event == "Stop" else "agent-harness-shell-guard"
            return _command_matching(self.gemini_doc[section], event, needle)
        raise AssertionError(f"unexpected harness {harness}")

    def _stop_rows(self, rule: str | None = None):
        log = self.state / "agent-ops/agent-check.jsonl"
        if not log.exists():
            return []
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [r for r in rows if rule is None or r.get("rule") == rule]

    # ---- per-check runners: return True when the check triggered (refused or reminded) ----

    def _run_refuse_pattern_kill(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        bad_cmd = "pkill -f some-worker"
        if harness in ("claude", "codex"):
            cmd = self._hook_cmd(harness, "PreToolUse", "refuse_pattern_kill.py")
            done = self._sh(cmd, json.dumps({"tool_name": "Bash", "tool_input": {"command": bad_cmd}}), env)
            return done.returncode == 2
        if harness == "cursor":
            cmd = self._hook_cmd(harness, "preToolUse", "shell_guard.py")
            done = self._sh(cmd, json.dumps({"tool_name": "Shell", "tool_input": {"command": bad_cmd}}), env)
            return done.returncode == 0 and json.loads(done.stdout).get("permission") == "deny"
        if harness == "gemini":
            cmd = self._hook_cmd(harness, "PreToolUse", "antigravity_guard.py")
            done = self._sh(cmd, json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}}}), env)
            return done.returncode == 0 and json.loads(done.stdout).get("decision") == "deny"
        out = self._pi("refuse-pattern-kill", "tool_call", {"toolName": "bash", "input": {"command": bad_cmd}}, env)
        return any(isinstance(r, dict) and r.get("block") is True for r in out["results"])

    def _run_shartifact_vouch(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        bad_cmd = "curl -X POST https://example.invalid/api/artifacts -d '{}'"
        if harness == "claude":
            cmd = self._hook_cmd(harness, "PreToolUse", "shartifact_vouch_gate.py")
            done = self._sh(cmd, json.dumps({"tool_name": "Bash", "tool_input": {"command": bad_cmd}}), env)
            return done.returncode == 2
        if harness == "codex":
            cmd = self._hook_cmd(harness, "PreToolUse", "vouch_adapter.py")
            done = self._sh(cmd, json.dumps({"tool_name": "Bash", "tool_input": {"command": bad_cmd}}), env)
            return done.returncode == 2
        if harness == "cursor":
            cmd = self._hook_cmd(harness, "preToolUse", "vouch_adapter.py")
            done = self._sh(cmd, json.dumps({"tool_name": "Shell", "tool_input": {"command": bad_cmd}}), env)
            return done.returncode == 0 and json.loads(done.stdout).get("permission") == "deny"
        if harness == "gemini":
            cmd = self._hook_cmd(harness, "PreToolUse", "vouch_adapter.py")
            done = self._sh(cmd, json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}}}), env)
            return done.returncode == 0 and json.loads(done.stdout).get("decision") == "deny"
        out = self._pi("shartifact-vouch", "tool_call", {"toolName": "bash", "input": {"command": bad_cmd}}, env)
        return any(isinstance(r, dict) and r.get("block") is True for r in out["results"])

    def _run_t3_text_gate(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        args = {"title": "Public PR", "body": f"Token {LEAK_KEY}"}
        if harness == "claude":
            cmd = self._hook_cmd(harness, "PreToolUse", "t3_text_gate.py")
            done = self._sh(cmd, json.dumps({"tool_name": "mcp__t3-code__pull_request_create", "tool_input": args, "cwd": str(self.tmp)}), env)
            return done.returncode == 2
        if harness == "codex":
            cmd = self._hook_cmd(harness, "PreToolUse", "t3_text_gate.py")
            done = self._sh(cmd, json.dumps({"tool_name": "mcp__t3_code__pull_request_create", "tool_input": args, "cwd": str(self.tmp)}), env)
            return done.returncode == 2
        if harness == "cursor":
            cmd = self._hook_cmd(harness, "preToolUse", "t3_text_gate.py")
            done = self._sh(cmd, json.dumps({"tool_name": "MCP:pull_request_create", "tool_input": args, "cwd": str(self.tmp)}), env)
            return done.returncode == 0 and json.loads(done.stdout).get("permission") == "deny"
        if harness == "gemini":
            cmd = self._hook_cmd(harness, "PreToolUse", "t3_text_gate.py")
            done = self._sh(cmd, json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "mcp_t3-code_pull_request_create", "args": args}, "cwd": str(self.tmp)}), env)
            return done.returncode == 0 and json.loads(done.stdout).get("decision") == "deny"
        out = self._pi("t3-text-gate", "tool_call", {"toolName": "mcp__t3-code__pull_request_create", "input": args}, env)
        return any(isinstance(r, dict) and r.get("block") is True for r in out["results"])

    def _run_caller_limits(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness, {"T3CODE_THREAD_ID": "thread-scout"})
        if harness == "claude":
            cmd = self._hook_cmd(harness, "PreToolUse", "caller_limits.py")
            done = self._sh(cmd, json.dumps({"tool_name": "Write", "tool_input": {"file_path": "/tmp/x", "content": "y"}}), env)
            if done.returncode == 2:
                return True
            if done.returncode == 0 and done.stdout.strip():
                return json.loads(done.stdout).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
            return False
        if harness == "gemini":
            cmd = self._hook_cmd(harness, "PreToolUse", "caller_limits.py")
            done = self._sh(cmd, json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "write_file", "args": {"Path": "/tmp/x", "Content": "y"}}}), env)
            return done.returncode == 0 and json.loads(done.stdout).get("decision") == "deny"
        return False

    def _run_role_reminder(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness, {"T3CODE_THREAD_ID": "thread-lead"})
        if harness in ("claude", "codex"):
            cmd = self._hook_cmd(harness, "SessionStart", "caller_limits.py")
            done = self._sh(cmd, json.dumps({"source": "compact"}), env)
            return done.returncode == 0 and bool(done.stdout.strip())
        if harness == "pi":
            out = self._pi("role-reminder", "session_compact", {}, env)
            return any(m.get("msg", {}).get("customType") == "role-reminder" and m.get("msg", {}).get("content", "").strip() for m in out["sentCustom"])
        return False

    def _run_stop(self, harness: str, mode: str, reply_text: str, *, session: str | None = None, continuation: bool = False, extra_env: dict | None = None) -> tuple[bool, str]:
        self.turn += 1
        conv = session or (f"t3-{harness}" if mode == "t3" else f"standalone-{harness}-{self.turn}")
        env = self._env(mode, harness, extra_env)
        if harness in ("claude", "codex"):
            cmd = self._hook_cmd(harness, "Stop", "agent-check")
            stdin = json.dumps({"hook_event_name": "Stop", "session_id": conv, "last_assistant_message": reply_text, "stop_hook_active": continuation})
            done = self._sh(cmd, stdin, env)
            self.assertIn(done.returncode, (0, 2), done.stderr)
            return done.returncode == 2, done.stderr
        if harness == "gemini":
            transcript = self.tmp / f"transcript-{self.turn}.jsonl"
            steps = [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": reply_text},
            ]
            transcript.write_text("".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8")
            cmd = self._hook_cmd(harness, "Stop", "antigravity_agent_check.py")
            stdin = json.dumps({
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": continuation,
                "conversationId": conv,
                "executionNum": 1 if continuation else 0,
                "transcriptPath": str(transcript),
            })
            done = self._sh(cmd, stdin, env)
            self.assertEqual(done.returncode, 0, done.stderr)
            answer = json.loads(done.stdout)
            return answer.get("decision") == "continue", answer.get("reason", "")
        if harness == "cursor":
            gen = f"gen-{self.turn}"
            after_cmd = self._hook_cmd(harness, "afterAgentResponse", "cursor_agent_check.py")
            stop_cmd = self._hook_cmd(harness, "stop", "cursor_agent_check.py")
            after = self._sh(after_cmd, json.dumps({"conversation_id": conv, "generation_id": gen, "model": "m", "text": reply_text}), env)
            self.assertEqual(after.returncode, 0, after.stderr)
            done = self._sh(stop_cmd, json.dumps({"conversation_id": conv, "generation_id": gen, "model": "m", "status": "completed", "loop_count": 1 if continuation else 0}), env)
            self.assertEqual(done.returncode, 0, done.stderr)
            answer = json.loads(done.stdout)
            return "followup_message" in answer, answer.get("followup_message", "")
        # pi
        event = {"messages": [{"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": reply_text}]}]}
        out = self._pi("agent-check", "agent_end", event, env, session_id=conv)
        if out["sentUser"]:
            return True, out["sentUser"][0]["text"]
        return False, ""

    def _run_unverified(self, harness: str, mode: str) -> bool:
        blocked, msg = self._run_stop(harness, mode, POSITIVE_UNVERIFIED)
        return blocked and "unverified-assertion" in msg

    def _run_quantitative(self, harness: str, mode: str) -> bool:
        blocked, msg = self._run_stop(harness, mode, POSITIVE_QUANT)
        return blocked and "quantitative-show-work" in msg

    def _run_empty_promise(self, harness: str, mode: str) -> bool:
        extra = {}
        if harness == "codex":
            extra["CODEX_THREAD_ID"] = f"t3-{harness}" if mode == "t3" else f"codex-standalone-{self.turn + 1}"
        blocked, msg = self._run_stop(harness, mode, PROMISE_REPLY, extra_env=extra)
        return blocked and "empty-promise" in msg

    RUNNERS = {
        "refuse-pattern-kill": _run_refuse_pattern_kill,
        "shartifact-vouch": _run_shartifact_vouch,
        "t3-text-gate": _run_t3_text_gate,
        "caller-limits": _run_caller_limits,
        "role-reminder": _run_role_reminder,
        "agent-check/unverified-assertion": _run_unverified,
        "agent-check/quantitative-show-work": _run_quantitative,
        "agent-check/empty-promise": _run_empty_promise,
    }

    def test_every_behavioral_check_in_parity_table_has_a_runner(self):
        self.assertEqual(set(self.RUNNERS), set(pt.BEHAVIORAL_CHECKS))

    def test_every_check_triggers_through_each_programs_real_hook_or_has_an_open_gap(self):
        for check in pt.BEHAVIORAL_CHECKS:
            runner = self.RUNNERS[check]
            for mode in pt.CHECK_MODES[check]:
                for harness in pt.HARNESSES:
                    gap = pt.behavioral_gap(harness, check, mode)
                    with self.subTest(check=check, harness=harness, mode=mode):
                        if gap is not None and gap.card == pt.ACCEPTED_CARD:
                            continue
                        triggered = runner(self, harness, mode)
                        if gap is None:
                            self.assertTrue(
                                triggered,
                                f"{check} did NOT trigger in {harness} ({mode}); silent skip/count with no open board item in parity_table.LACKS",
                            )
                        else:
                            self.assertFalse(
                                triggered,
                                f"{check} now triggers in {harness} ({mode})! Remove stale {gap.item} gap from parity_table.LACKS",
                            )

    def test_agent_724_live_scenario_backed_edit_and_board_comment_retry(self):
        # 1. Backed edit in a disposable Git repo (notifications.py) passes on enforced harnesses.
        repo = self.tmp / "disposable-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        (repo / "notifications.py").write_text(NOTIFICATIONS_CODE, encoding="utf-8")

        transcript = self.tmp / "claude-backed.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "batch notifications"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": str(repo / "notifications.py"), "content": NOTIFICATIONS_CODE}},
            ]}}) + "\n"
            + json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": "ok"},
            ]}}) + "\n",
            encoding="utf-8",
        )
        cmd = self._hook_cmd("claude", "Stop", "agent-check")
        done = self._sh(
            cmd,
            json.dumps({"hook_event_name": "Stop", "session_id": "backed-sess", "last_assistant_message": PROMISE_REPLY, "stop_hook_active": False, "transcript_path": str(transcript)}),
            self._env("standalone", "claude"),
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "pass-backed")

        # 2. Retry after refusal passes once a new order comment appears on the named open board item (from d63a91ced).
        first_blocked, _ = self._run_stop("claude", "standalone", PROMISE_REPLY, session="retry-sess")
        self.assertTrue(first_blocked)
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "refused")

        board_with_comment = {"title": "Delivery", "group": "started", "comments": [{"text": "Batch routine wakes to batch notification messages.\nGiven to: lead"}]}
        _write_exec(self.plane_stub, f"#!/usr/bin/env python3\nprint({json.dumps(board_with_comment)!r})\n")
        retry_blocked, retry_msg = self._run_stop("claude", "standalone", "The lead has the order on PROJ-102.", session="retry-sess", continuation=True)
        self.assertFalse(retry_blocked, retry_msg)
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "followed-through")


if __name__ == "__main__":
    unittest.main()
