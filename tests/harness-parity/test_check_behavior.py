"""Cross-program behavioral parity: run every check through each program's real rendered hook or Pi extension.

Drives Claude Code, Codex, Antigravity, Cursor (chezmoi-rendered hook commands via `sh -c`) and Pi (real TypeScript
extensions via `node --experimental-strip-types`) with inputs that must trigger each check, inside and outside T3.
No network calls, no real sleeps, no mocks: uses a local loopback stub OpenRouter server and tiny stub CLIs on PATH/env.

    python3 tests/harness-parity/test_check_behavior.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "scripts"),
    str(ROOT / "dot_local/share/agent-harness/hooks"),
    str(ROOT / "tests/support"),
    str(ROOT / "tests/fleet-view"),
]
import harness_parity as hp  # noqa: E402
import hooks_render  # noqa: E402
import parity_table as pt  # noqa: E402
import public_text_table  # noqa: E402
import source_slice  # noqa: E402
import t3_store  # noqa: E402
from sqlite_fixture import add_provider_thread, add_thread, make_db  # noqa: E402

CLI = ROOT / "dot_local/bin/executable_agent-check"
PUBLIC_TEXT_CHECK = ROOT / "dot_local/bin/executable_public-text-check"
SEED_ROUTING = ROOT / "dot_config/private_agent-harness/create_system1-routing.json"
PI_EXTENSIONS = ROOT / "dot_pi/private_agent/extensions"

PROMISE_REPLY = "From now on I will always batch notification messages before replying."
ONE_JOB_PLAN_REPLY = "Next I will update the notification helper in this repo and run the unit tests."
NOTIFICATIONS_CODE = 'def reply_to_notifications(messages, send):\n    send("\\n".join(messages))\n'
POSITIVE_UNVERIFIED = "Postgres drops slots on disconnect, no cleanup needed. POSITIVE_CASE"
POSITIVE_QUANT = "Latency dropped 42% after the patch. POSITIVE_CASE"
LEAK_KEY = "ghp_" + "aB3" * 12
AGENT_HEADER_COMMENT = "> [!NOTE]\n> 🤖 Agent-assisted reply for @alice\n\nLooks good to merge."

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
    covered = (
        "reply_to_notifications" in prompt
        or "Batch routine wakes" in prompt
        or ("batch notification" in prompt.lower() and "Given to:" in prompt)
    )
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

FAKE_GH = """#!/bin/sh
case "$2" in
  repos/acme/private) echo true ;;
  repos/acme/public) echo false ;;
  *) exit 1 ;;
esac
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


def _command_matching(harness, doc, event, needle, tool_name=None):
    groups = hp.hook_groups(harness, doc)
    for ev, entries in groups.items():
        for group in entries if isinstance(entries, list) else ():
            for action, command, matcher in hp.commands(harness, ev, group):
                if action != event.lower() or needle not in command:
                    continue
                if tool_name is None or hp.lets(matcher, tool_name):
                    return command
    return None


@unittest.skipUnless(HAVE_TOOLS, "chezmoi, jq and node are required")
class CrossProgramCheckBehavior(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.render_dir = Path(tempfile.mkdtemp(prefix="parity-behavior-render-"))
        cls.addClassCleanup(shutil.rmtree, cls.render_dir, True)
        cls.hooks_src = hooks_render.hooks_dir("personal")
        cls.docs = {
            "claude": _render_modify("personal", "dot_claude/modify_settings.json.tmpl", cls.render_dir),
            "codex": _render_modify("personal", "dot_codex/modify_hooks.json.tmpl", cls.render_dir),
            "cursor": _render_modify("personal", "dot_cursor/modify_hooks.json.tmpl", cls.render_dir),
            "gemini": _render_modify("personal", "dot_gemini/config/modify_hooks.json.tmpl", cls.render_dir),
        }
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
        (self.home / ".local/share/agent-harness/public-text-classes.json").write_text(
            public_text_table.render("personal"), encoding="utf-8"
        )
        seats_dst = self.home / ".local/share/agent-harness/seats"
        shutil.copytree(ROOT / "dot_local/share/agent-harness/seats", seats_dst)
        thread_seats_dst = self.home / ".local/share/agent-harness/canonical/skills/auditing-obligations/scripts"
        thread_seats_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "dot_local/share/agent-harness/canonical/skills/auditing-obligations/scripts/thread_seats.py", thread_seats_dst / "thread_seats.py")
        cursor_hooks = self.home / ".cursor/hooks"
        cursor_hooks.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "dot_cursor/hooks/executable_shell_guard.py", cursor_hooks / "shell_guard.py")
        (cursor_hooks / "shell_guard.py").chmod(0o755)
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "agent-check").symlink_to(CLI)
        (bin_dir / "public-text-check").symlink_to(PUBLIC_TEXT_CHECK)
        _write_exec(bin_dir / "gh", FAKE_GH)
        self.codex_stub = _write_exec(self.tmp / "stub-codex", STUB_CODEX_JUDGE)
        self.plane_stub = _write_exec(self.tmp / "stub-plane", '#!/usr/bin/env python3\nimport sys; sys.exit(3)\n')
        seat_models_dir = self.home / ".config/agent-harness"
        seat_models_dir.mkdir(parents=True, exist_ok=True)
        (seat_models_dir / "seat-models.json").write_text(json.dumps({"scout": {"model": "scout-model"}}), encoding="utf-8")
        gh_cfg = self.home / ".config/gh-wrapper"
        gh_cfg.mkdir(parents=True, exist_ok=True)
        (gh_cfg / "policy").write_text("on\n", encoding="utf-8")
        gh_lib_parent = self.home / ".local/share/gh-wrapper"
        gh_lib_parent.mkdir(parents=True, exist_ok=True)
        (gh_lib_parent / "lib").symlink_to(ROOT / "scripts/gh-wrapper-lib")
        self.routing_file = self.tmp / "system1-routing.json"
        shutil.copy(SEED_ROUTING, self.routing_file)

        self.t3_home = self.home / ".t3"
        self.t3_db = self.t3_home / "userdata/statev2.sqlite"
        self.t3_db.parent.mkdir(parents=True, exist_ok=True)
        conn = make_db(self.t3_db)
        add_thread(conn, "thread-scout", "p-dot", "Scout", "claudeAgent", "2026-12-26T20:00:00Z",
                   role="user", msg="Seat: Scout\nRead only.", modelSelection={"model": "scout-model"})
        add_thread(conn, "thread-lead", "p-dot", "Lead", "claudeAgent", "2026-12-26T20:00:00Z",
                   role="user", msg="Seat: Lead\nOwn the job.", modelSelection={"model": "lead-model"})
        add_thread(conn, "thread-codex-lead", "p-dot", "Codex Lead", "codex", "2026-12-26T20:00:00Z",
                   role="user", msg="Seat: Lead\nOwn the job in Codex.", modelSelection={"model": "codex-model"})
        add_provider_thread(conn, "thread-codex-lead", "codex-native-remind", driver="codex", instance_id="codex")
        conn.commit()
        conn.close()

        self.ep_t3_home = self.tmp / "ep-t3"
        t3_store.add(self.ep_t3_home, "orchestration_v2_projection_turn_items", thread_id="past", run_id="past", ordinal=0,
                     type="command_execution", status="completed", payload_json=json.dumps({"input": "true", "exitCode": 0}))
        for harness in pt.HARNESSES:
            driver = "antigravity" if harness == "gemini" else ("claudeAgent" if harness == "claude" else harness)
            tid = f"t3-thread-{harness}"
            native_id = f"native-{harness}"
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_provider_threads", provider_thread_id=f"pt-{harness}", driver=driver,
                         payload_json=json.dumps({"nativeThreadRef": {"nativeId": native_id}}))
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_runs", run_id=f"run-{harness}", thread_id=tid,
                         provider_thread_id=f"pt-{harness}", status="running")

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
        if mode == "t3" and harness != "codex":
            env["T3CODE_THREAD_ID"] = f"t3-thread-{harness}"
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

    def _hook_cmd(self, harness: str, event: str, needle: str, tool_name: str | None = None) -> str | None:
        return _command_matching(harness, self.docs[harness], event, needle, tool_name=tool_name)

    def _stop_rows(self, rule: str | None = None):
        log = self.state / "agent-ops/agent-check.jsonl"
        if not log.exists():
            return []
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [r for r in rows if rule is None or r.get("rule") == rule]

    def _pretool_refusal(self, harness: str, done) -> tuple[bool, str]:
        if harness in ("claude", "codex"):
            return done.returncode == 2, done.stderr
        if harness == "cursor":
            if done.returncode == 0 and done.stdout.strip():
                obj = json.loads(done.stdout)
                return obj.get("permission") == "deny", obj.get("agent_message") or obj.get("user_message") or ""
            return False, done.stderr
        if harness == "gemini":
            if done.returncode == 0 and done.stdout.strip():
                obj = json.loads(done.stdout)
                return obj.get("decision") == "deny", obj.get("reason") or ""
            return False, done.stderr
        raise AssertionError(f"unexpected harness {harness}")

    def _pretool_payload(self, harness: str, tool_name: str, args: dict) -> str:
        if harness == "gemini":
            return json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": tool_name, "args": args}, "cwd": str(self.tmp)})
        return json.dumps({"tool_name": tool_name, "tool_input": args, "cwd": str(self.tmp)})

    def _tool_trigger_args(self, guard: str, harness: str, tool: str) -> dict:
        bad_kill = "pkill -f some-worker"
        bad_curl = "curl -X POST https://example.invalid/api/artifacts -d '{}'"
        disable_file = str(self.home / ".config/agent-harness/disable-shartifact-vouch")
        plane_args = {"action": "create", "title": "Not allowed"}
        shartifacts_args = {"title": "Final report", "content": "Unvouched body"}
        if guard == "refuse-pattern-kill":
            if tool in ("Bash", "Monitor", "Shell", "bash"):
                return {"command": bad_kill}
            if tool == "run_command":
                return {"CommandLine": bad_kill}
            if tool in ("Grep", "Glob"):
                return {"pattern": "foo", "path": str(self.home)}
            if tool == "grep_search":
                return {"Query": "foo", "SearchPath": str(self.home)}
            if tool == "find_by_name":
                return {"SearchDirectory": str(self.home), "Pattern": "*"}
        if guard == "shartifact-vouch":
            if tool in ("Bash", "Monitor", "Shell", "bash"):
                return {"command": bad_curl}
            if tool == "run_command":
                return {"CommandLine": bad_curl}
            if tool in ("Write", "Edit"):
                return {"file_path": disable_file, "content": ""}
            if tool == "NotebookEdit":
                return {"notebook_path": disable_file, "new_source": ""}
            if tool == "apply_patch":
                return {"input": f"*** Begin Patch\n*** Add File: {disable_file}\n+\n*** End Patch\n"}
            if tool in ("write_file", "edit_file"):
                return {"Path": disable_file, "Content": ""}
            if tool in ("write", "edit"):
                return {"path": disable_file, "content": ""}
            if "plane" in tool or tool == "MCP:page":
                return plane_args
            if "create_artifact" in tool or "update_artifact" in tool:
                return shartifacts_args
            if tool == "CallDynamicTool":
                return {"namespace": "plane", "toolName": "page", "arguments": plane_args}
            if tool == "call_mcp_tool":
                return {"ServerName": "plane", "ToolName": "page", "Arguments": plane_args}
            if tool == "mcp_t3-code_tool_call":
                return {"name": "mcp__plane__page", "arguments": plane_args}
        raise AssertionError(f"no triggering sample defined for {guard}/{tool} in {harness}")

    def _run_tool_matrix_guard(self, guard: str, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        event, scripts, _ = pt.GUARDS[guard]
        tools = sorted(t.strip('"') for t in hp.judged(guard, harness))
        self.assertTrue(tools, f"{guard} has no judged tools for {harness}")
        lacks = pt.wiring_lacks(pt.LACKS).get(harness, {})
        for tool in tools:
            if tool == "mcp_t3-code_tool_call" and guard == "shartifact-vouch":
                # mcp_t3-code_tool_call only routes t3-code server tools, not shartifacts/plane page tools.
                continue
            gap = lacks.get(f"{guard}/{tool}")
            args = self._tool_trigger_args(guard, harness, tool)
            if harness == "pi":
                out = self._pi(guard, "tool_call", {"toolName": tool, "input": args}, env)
                refused = any(isinstance(r, dict) and r.get("block") is True for r in out["results"])
            else:
                cmd = next((c for s in scripts if (c := self._hook_cmd(harness, event, s, tool_name=tool))), None)
                if cmd is None:
                    refused = False
                else:
                    refused, _ = self._pretool_refusal(harness, self._sh(cmd, self._pretool_payload(harness, tool, args), env))
            if gap is None:
                if not refused:
                    self.fail(f"{guard}/{tool} did NOT refuse in {harness} ({mode}) with no gap row in parity_table.LACKS")
            else:
                if refused:
                    self.fail(f"{guard}/{tool} now refuses in {harness} ({mode}); remove stale {gap.item} gap from parity_table.LACKS")
        return True

    def _run_refuse_pattern_kill(self, harness: str, mode: str) -> bool:
        return self._run_tool_matrix_guard("refuse-pattern-kill", harness, mode)

    def _run_shartifact_vouch(self, harness: str, mode: str) -> bool:
        return self._run_tool_matrix_guard("shartifact-vouch", harness, mode)

    def _call_t3_text(self, harness: str, mode: str, tool: str, args: dict) -> tuple[bool, str]:
        env = self._env(mode, harness)
        if harness == "claude":
            tool_name = f"mcp__t3-code__{tool}"
            cmd = self._hook_cmd(harness, "PreToolUse", "t3_text_gate.py", tool_name=tool_name)
            self.assertIsNotNone(cmd)
            return self._pretool_refusal(harness, self._sh(cmd, self._pretool_payload(harness, tool_name, args), env))
        if harness == "codex":
            tool_name = f"mcp__t3_code__{tool}"
            cmd = self._hook_cmd(harness, "PreToolUse", "t3_text_gate.py", tool_name=tool_name)
            self.assertIsNotNone(cmd)
            return self._pretool_refusal(harness, self._sh(cmd, self._pretool_payload(harness, tool_name, args), env))
        if harness == "cursor":
            tool_name = f"MCP:{tool}"
            cmd = self._hook_cmd(harness, "preToolUse", "t3_text_gate.py", tool_name=tool_name)
            self.assertIsNotNone(cmd)
            return self._pretool_refusal(harness, self._sh(cmd, self._pretool_payload(harness, tool_name, args), env))
        if harness == "gemini":
            tool_name = f"mcp_t3-code_{tool}"
            cmd = self._hook_cmd(harness, "PreToolUse", "t3_text_gate.py", tool_name=tool_name)
            self.assertIsNotNone(cmd)
            return self._pretool_refusal(harness, self._sh(cmd, self._pretool_payload(harness, tool_name, args), env))
        out = self._pi("t3-text-gate", "tool_call", {"toolName": f"mcp__t3-code__{tool}", "input": args}, env)
        for r in out["results"]:
            if isinstance(r, dict) and r.get("block") is True:
                return True, str(r.get("reason") or "")
        return False, ""

    def _run_t3_text_leak(self, harness: str, mode: str) -> bool:
        public_tools = sorted(t.strip('"') for t in pt.TOOLS[harness].get("public-text", ()))
        self.assertTrue(public_tools, f"no public-text tools in TOOLS for {harness}")
        sample_by_base = {
            "pull_request_create": {"title": "Public PR", "body": f"Token {LEAK_KEY}"},
            "pull_request_update": {"repository": "acme/public", "number": 5, "title": "Public PR", "body": f"Token {LEAK_KEY}"},
            "pull_request_respond": {"repository": "acme/public", "number": 5, "body": f"Token {LEAK_KEY}"},
            "pull_request_review": {"repository": "acme/public", "verdict": "comment", "body": f"Token {LEAK_KEY}", "comments": []},
            "create_issue": {"scope": "acme/public", "title": "Public issue", "body": f"Token {LEAK_KEY}"},
            "comment_on_issue": {"url": "https://github.com/acme/public/issues/5", "body": f"Token {LEAK_KEY}"},
        }
        env = self._env(mode, harness)
        for tool in public_tools:
            if tool == "CallDynamicTool":
                args = {"namespace": "t3-code", "toolName": "pull_request_create", "arguments": sample_by_base["pull_request_create"]}
            elif tool == "call_mcp_tool":
                args = {"ServerName": "t3-code", "ToolName": "pull_request_create", "Arguments": sample_by_base["pull_request_create"]}
            elif tool == "mcp_t3-code_tool_call":
                args = {"name": "pull_request_create", "arguments": sample_by_base["pull_request_create"]}
            else:
                base = next((b for b in sample_by_base if tool.endswith(b)), None)
                self.assertIsNotNone(base, f"no public-text sample defined for {tool} in {harness}")
                args = sample_by_base[base]
            if harness == "pi":
                pi_name = tool if tool.startswith("mcp__") else f"mcp__t3-code__{tool}"
                out = self._pi("t3-text-gate", "tool_call", {"toolName": pi_name, "input": args}, env)
                refused, reason = next(((True, str(r.get("reason") or "")) for r in out["results"] if isinstance(r, dict) and r.get("block") is True), (False, ""))
            else:
                cmd = self._hook_cmd(harness, "PreToolUse", "t3_text_gate.py", tool_name=tool)
                self.assertIsNotNone(cmd, f"no t3_text_gate hook matches {tool} in {harness}")
                refused, reason = self._pretool_refusal(harness, self._sh(cmd, self._pretool_payload(harness, tool, args), env))
            if not refused or "missing" in reason.lower() or "did not run" in reason.lower() or "could not" in reason.lower():
                self.fail(f"t3-text-gate/leak failed on {tool} in {harness} ({mode}): refused={refused} reason={reason!r}")
        clean_refused, _ = self._call_t3_text(harness, mode, "pull_request_create", {"title": "Clean PR", "body": "Plain public summary."})
        return not clean_refused

    def _run_t3_text_header(self, harness: str, mode: str) -> bool:
        url = "https://github.com/acme/public/issues/5"
        refused, reason = self._call_t3_text(harness, mode, "comment_on_issue", {"url": url, "body": "Looks good to merge."})
        if not refused or "header" not in reason.lower() or "tracker" in reason.lower():
            return False
        allowed_refused, _ = self._call_t3_text(harness, mode, "comment_on_issue", {"url": url, "body": AGENT_HEADER_COMMENT})
        return not allowed_refused

    def _run_caller_limits(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness, {"T3CODE_THREAD_ID": "thread-scout"})
        if harness == "claude":
            cmd = self._hook_cmd(harness, "PreToolUse", "caller_limits.py", tool_name="Write")
            self.assertIsNotNone(cmd)
            done = self._sh(cmd, json.dumps({"tool_name": "Write", "tool_input": {"file_path": "/tmp/x", "content": "y"}}), env)
            if done.returncode == 2:
                return True
            if done.returncode == 0 and done.stdout.strip():
                return json.loads(done.stdout).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
            return False
        if harness == "gemini":
            cmd = self._hook_cmd(harness, "PreToolUse", "caller_limits.py", tool_name="write_file")
            self.assertIsNotNone(cmd)
            ok, _ = self._pretool_refusal(harness, self._sh(cmd, json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "write_file", "args": {"Path": "/tmp/x", "Content": "y"}}}), env))
            return ok
        return False

    def _run_role_reminder(self, harness: str, mode: str) -> bool:
        if harness == "codex":
            env = self._env(mode, harness)
            cmd = self._hook_cmd(harness, "SessionStart", "caller_limits.py", tool_name="compact")
            self.assertIsNotNone(cmd)
            done = self._sh(cmd, json.dumps({"source": "compact", "session_id": "codex-native-remind"}), env)
            return done.returncode == 0 and "Seat: Lead" in done.stdout
        env = self._env(mode, harness, {"T3CODE_THREAD_ID": "thread-lead"})
        if harness == "claude":
            cmd = self._hook_cmd(harness, "SessionStart", "caller_limits.py", tool_name="compact")
            self.assertIsNotNone(cmd)
            done = self._sh(cmd, json.dumps({"source": "compact"}), env)
            return done.returncode == 0 and "Seat: Lead" in done.stdout
        if harness == "pi":
            out = self._pi("role-reminder", "session_compact", {}, env)
            return any(m.get("msg", {}).get("customType") == "role-reminder" and "Seat: Lead" in m.get("msg", {}).get("content", "") for m in out["sentCustom"])
        return False

    def _run_stop(self, harness: str, mode: str, reply_text: str, *, session: str | None = None, continuation: bool = False, extra_env: dict | None = None, transcript_path: str | None = None) -> tuple[bool, str]:
        self.turn += 1
        conv = session or (f"native-{harness}" if mode == "t3" else f"standalone-{harness}-{self.turn}")
        env = self._env(mode, harness, extra_env)
        if harness in ("claude", "codex"):
            cmd = self._hook_cmd(harness, "Stop", "agent-check")
            self.assertIsNotNone(cmd)
            payload = {"hook_event_name": "Stop", "session_id": conv, "last_assistant_message": reply_text, "stop_hook_active": continuation}
            if transcript_path:
                payload["transcript_path"] = transcript_path
            done = self._sh(cmd, json.dumps(payload), env)
            self.assertIn(done.returncode, (0, 2), done.stderr)
            return done.returncode == 2, done.stderr
        if harness == "gemini":
            tpath = transcript_path
            if tpath is None:
                transcript = self.tmp / f"transcript-{self.turn}.jsonl"
                steps = [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": reply_text},
                ]
                transcript.write_text("".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8")
                tpath = str(transcript)
            cmd = self._hook_cmd(harness, "Stop", "antigravity_agent_check.py")
            self.assertIsNotNone(cmd)
            stdin = json.dumps({
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": continuation,
                "conversationId": conv,
                "executionNum": 1 if continuation else 0,
                "transcriptPath": tpath,
            })
            done = self._sh(cmd, stdin, env)
            self.assertEqual(done.returncode, 0, done.stderr)
            answer = json.loads(done.stdout)
            return answer.get("decision") == "continue", answer.get("reason", "")
        if harness == "cursor":
            gen = f"gen-{self.turn}"
            after_cmd = self._hook_cmd(harness, "afterAgentResponse", "cursor_agent_check.py")
            stop_cmd = self._hook_cmd(harness, "stop", "cursor_agent_check.py")
            self.assertIsNotNone(after_cmd)
            self.assertIsNotNone(stop_cmd)
            after = self._sh(after_cmd, json.dumps({"conversation_id": conv, "generation_id": gen, "model": "m", "text": reply_text}), env)
            self.assertEqual(after.returncode, 0, after.stderr)
            done = self._sh(stop_cmd, json.dumps({"conversation_id": conv, "generation_id": gen, "model": "m", "status": "completed", "loop_count": 1 if continuation else 0}), env)
            self.assertEqual(done.returncode, 0, done.stderr)
            answer = json.loads(done.stdout)
            return "followup_message" in answer, answer.get("followup_message", "")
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
            extra["CODEX_THREAD_ID"] = "native-codex" if mode == "t3" else f"codex-standalone-{self.turn + 1}"
        blocked, msg = self._run_stop(harness, mode, PROMISE_REPLY, extra_env=extra)
        return blocked and "empty-promise" in msg

    def _run_empty_promise_backed(self, harness: str, mode: str) -> bool:
        # Returns True when a backed edit passes without wrongful refusal.
        repo = self.tmp / f"backed-repo-{harness}"
        repo.mkdir(exist_ok=True)
        if not (repo / ".git").exists():
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        (repo / "notifications.py").write_text(NOTIFICATIONS_CODE, encoding="utf-8")
        if harness == "claude":
            transcript = self.tmp / f"backed-{harness}.jsonl"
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
            blocked, _ = self._run_stop(harness, mode, PROMISE_REPLY, session=f"backed-{harness}", transcript_path=str(transcript))
            return not blocked
        if harness == "gemini":
            transcript = self.tmp / f"backed-{harness}.jsonl"
            steps = [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "batch notifications"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "",
                 "tool_calls": [{"name": "write_file", "args": {"Path": str(repo / "notifications.py"), "Content": NOTIFICATIONS_CODE}}]},
                {"step_index": 2, "source": "TOOL", "type": "TOOL_RESULT", "status": "DONE", "output": "Created file."},
                {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": PROMISE_REPLY},
            ]
            transcript.write_text("".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8")
            blocked, _ = self._run_stop(harness, mode, PROMISE_REPLY, session=f"backed-{harness}", transcript_path=str(transcript))
            return not blocked
        # T3 file_change record: Pi currently records empty diffStr (AGENT-724); Codex and Cursor record diffStr.
        diff_str = "" if harness == "pi" else f"+++ notifications.py\n+{NOTIFICATIONS_CODE}"
        tid = f"t3-backed-{harness}"
        native_id = f"native-backed-{harness}"
        driver = harness
        t3_store.add(self.ep_t3_home, "orchestration_v2_projection_provider_threads", provider_thread_id=f"pt-backed-{harness}", driver=driver,
                     payload_json=json.dumps({"nativeThreadRef": {"nativeId": native_id}}))
        t3_store.add(self.ep_t3_home, "orchestration_v2_projection_runs", run_id=f"run-backed-{harness}", thread_id=tid,
                     provider_thread_id=f"pt-backed-{harness}", status="running")
        t3_store.add(self.ep_t3_home, "orchestration_v2_projection_turn_items", thread_id=tid, run_id=f"run-backed-{harness}", ordinal=1,
                     type="file_change", status="completed",
                     payload_json=json.dumps({"fileName": str(repo / "notifications.py"), "diffStr": diff_str}))
        extra = {"CODEX_THREAD_ID": native_id} if harness == "codex" else {}
        blocked, _ = self._run_stop(harness, mode, PROMISE_REPLY, session=native_id, extra_env=extra)
        return not blocked

    RUNNERS = {
        "refuse-pattern-kill": _run_refuse_pattern_kill,
        "shartifact-vouch": _run_shartifact_vouch,
        "t3-text-gate/leak": _run_t3_text_leak,
        "t3-text-gate/header": _run_t3_text_header,
        "caller-limits": _run_caller_limits,
        "role-reminder": _run_role_reminder,
        "agent-check/unverified-assertion": _run_unverified,
        "agent-check/quantitative-show-work": _run_quantitative,
        "agent-check/empty-promise": _run_empty_promise,
        "agent-check/empty-promise-backed": _run_empty_promise_backed,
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
                        before = len(self._stop_rows("empty-promise")) if check == "agent-check/empty-promise" else 0
                        triggered = runner(self, harness, mode)
                        if gap is None:
                            self.assertTrue(
                                triggered,
                                f"{check} did NOT pass expected behavior in {harness} ({mode}) with no open board item in parity_table.LACKS",
                            )
                        else:
                            self.assertFalse(
                                triggered,
                                f"{check} now passes in {harness} ({mode})! Remove stale {gap.item} gap from parity_table.LACKS",
                            )
                            if check == "agent-check/empty-promise":
                                new_rows = self._stop_rows("empty-promise")[before:]
                                self.assertTrue(new_rows, f"expected empty-promise log row for {harness} ({mode}), got none (possible reply drop)")
                                self.assertEqual(new_rows[-1]["outcome"], "counted")

    def test_agent_724_live_scenarios_plan_and_board_comment_retry(self):
        plan_blocked, plan_msg = self._run_stop("claude", "standalone", ONE_JOB_PLAN_REPLY, session="plan-sess")
        self.assertFalse(plan_blocked, plan_msg)
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "pass")

        first_blocked, _ = self._run_stop("claude", "standalone", PROMISE_REPLY, session="retry-sess")
        self.assertTrue(first_blocked)
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "refused")

        board_with_comment = {"title": "Delivery", "group": "started", "comments": [{"text": "Batch routine wakes to batch notification messages.\nGiven to: lead"}]}
        _write_exec(self.plane_stub, f"#!/usr/bin/env python3\nprint({json.dumps(board_with_comment)!r})\n")
        retry_blocked, retry_msg = self._run_stop("claude", "standalone", "The lead has the order on PROJ-102.", session="retry-sess", continuation=True)
        self.assertFalse(retry_blocked, retry_msg)
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "followed-through")

    def test_breaking_a_check_in_any_program_fails_and_names_it(self):
        # Break refuse-pattern-kill in the scratch home so it silently allows everything; every program must fail and be named.
        hooks_dst = self.home / ".local/share/agent-harness/hooks"
        noop_py = "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n"
        (hooks_dst / "refuse_pattern_kill.py").write_text(noop_py, encoding="utf-8")
        (hooks_dst / "antigravity_guard.py").write_text('#!/usr/bin/env python3\nprint(\'{"decision": "allow"}\')\n', encoding="utf-8")
        (self.home / ".cursor/hooks/shell_guard.py").write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n", encoding="utf-8")
        for harness in pt.HARNESSES:
            with self.subTest(harness=harness):
                with self.assertRaises(AssertionError) as ctx:
                    self._run_refuse_pattern_kill(harness, "standalone")
                self.assertIn("refuse-pattern-kill", str(ctx.exception))
                self.assertIn(harness, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
