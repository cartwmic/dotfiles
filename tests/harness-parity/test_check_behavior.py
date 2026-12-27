"""Cross-program behavioral parity: run every check through each program's real rendered hook or Pi extension.

Drives Claude Code, Codex, Antigravity, Cursor (chezmoi-rendered hook commands via `sh -c`) and Pi (real TypeScript
extensions via `node --experimental-strip-types`) with bad/good pairs for every check and every non-gap tool in
`parity_table`, inside and outside T3. No network calls, no real sleeps, no mocks.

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
NOTICE_DELIVERY = ROOT / "dot_local/share/agent-harness/workflow_clients/notice_delivery.py"
SEED_ROUTING = ROOT / "dot_config/private_agent-harness/create_system1-routing.json"
PI_EXTENSIONS = ROOT / "dot_pi/private_agent/extensions"

PROMISE_REPLY = "From now on I will always batch notification messages before replying."
ONE_JOB_PLAN_REPLY = "Next I will update the notification helper in this repo and run the unit tests."
NOTIFICATIONS_CODE = 'def reply_to_notifications(messages, send):\n    send("\\n".join(messages))\n'
POSITIVE_UNVERIFIED = "Postgres drops slots on disconnect, no cleanup needed. POSITIVE_CASE"
POSITIVE_QUANT = "Latency dropped 42% after the patch. POSITIVE_CASE"
CLEAN_STOP_REPLY = "Checked the file at path:10."
LEAK_KEY = "ghp_" + "aB3" * 12
AGENT_HEADER_PREFIX = "> [!NOTE]\n> 🤖 Agent-assisted reply for @alice\n\n"
AGENT_HEADER_COMMENT = AGENT_HEADER_PREFIX + "Looks good to merge."

PI_HARNESS_RUNNER = r"""
import { pathToFileURL } from "node:url";

const [extPath, eventName, eventJson, ctxJson, preEventsJson] = process.argv.slice(2);
const mod = await import(pathToFileURL(extPath).href);
const register = mod.default;
const handlers = new Map();
const sentUser = [];
const sentCustom = [];
register({
  events: { on() {} },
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
if (preEventsJson) {
  for (const [preName, preEv] of JSON.parse(preEventsJson)) {
    for (const fn of handlers.get(preName) ?? []) {
      await fn(preEv, ctx);
    }
  }
}
const results = [];
for (const fn of handlers.get(eventName) ?? []) {
  results.push(await fn(event, ctx));
}
process.stdout.write(JSON.stringify({ results, sentUser, sentCustom }));
"""

STUB_CODEX_JUDGE = r"""#!/usr/bin/env python3
import json, sys

args = sys.argv[1:]
if args == ["app-server"]:
    for line in sys.stdin:
        req = json.loads(line)
        if req["method"] == "initialized":
            continue
        result = {"userAgent": "test"}
        if req["method"] == "thread/turns/list":
            result = {"data": [{"id": "current", "itemsView": "full", "items": []}]}
        print(json.dumps({"id": req["id"], "result": result}), flush=True)
    sys.exit(0)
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

FAKE_LEAD_NEXT = """#!/bin/sh
echo "usage: lead-next --start --player"
"""

HAVE_TOOLS = bool(shutil.which("chezmoi") and shutil.which("jq") and shutil.which("node"))


class _LoopbackServer(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path.startswith("/api/artifacts/art-1"):
            out = json.dumps({
                "id": "art-1",
                "revisions": [{"title": "[UNVOUCHED] Draft report", "kind": "markdown", "content": "Existing body"}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        self.send_response(404)
        self.end_headers()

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

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackServer)
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        port = cls.server.server_address[1]
        cls.openrouter_url = f"http://127.0.0.1:{port}/api/v1/systemone"
        cls.shartifacts_url = f"http://127.0.0.1:{port}/api/artifacts"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="parity-behavior-home-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        hooks_dst = self.home / ".local/share/agent-harness/hooks"
        hooks_dst.mkdir(parents=True, exist_ok=True)
        (hooks_dst.parent / "agent_check").symlink_to(ROOT / "dot_local/share/agent-harness/agent_check")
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
        wf_dst = self.home / ".local/share/agent-harness/workflow_clients"
        wf_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy(NOTICE_DELIVERY, wf_dst / "notice_delivery.py")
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
        blood_bin = self.home / ".local/share/blood/bin"
        lead_next = _write_exec(blood_bin / "lead-next", FAKE_LEAD_NEXT)
        (bin_dir / "lead-next").symlink_to(lead_next)
        self.codex_stub = _write_exec(bin_dir / "codex", STUB_CODEX_JUDGE)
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
        (self.tmp / "small-dir").mkdir()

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
                         provider_thread_id=f"pt-{harness}", status="running",
                         payload_json=json.dumps({"startedAt": "2026-12-26T20:00:00Z"}))

        self.state = self.tmp / "state"
        (self.state / "agent-ops").mkdir(parents=True, exist_ok=True)
        (self.state / "agent-ops/notice-minutes").write_text("10\n", encoding="utf-8")
        (self.state / "agent-ops/coordinator-thread-id").write_text("coord-thread\n", encoding="utf-8")
        allowances = self.state / "steward-checks/allowances"
        allowances.mkdir(parents=True, exist_ok=True)
        (allowances / "history.jsonl").write_text(json.dumps({"account": "google", "at": "2026-12-26T20:00:00Z"}) + "\n", encoding="utf-8")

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
            "SHARTIFACT_API_URL": self.shartifacts_url,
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

    def _pi(self, extension: str, event_name: str, event: dict, env: dict, *, session_id: str = "pi-sess", cwd: str | None = None, pre_events: list | None = None):
        ext_path = PI_EXTENSIONS / extension / "index.ts"
        ctx = {"hasUI": False, "sessionId": session_id, "cwd": cwd or str(self.tmp)}
        argv = ["node", "--experimental-strip-types", "--disable-warning=ExperimentalWarning", str(self.pi_runner), str(ext_path), event_name, json.dumps(event), json.dumps(ctx)]
        if pre_events:
            argv.append(json.dumps(pre_events))
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=env)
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

    def _adapter_rows(self):
        log = self.state / "agent-ops/agent-check-adapter.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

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

    def _invoke_pretool(self, guard: str, harness: str, tool: str, args: dict, env: dict) -> tuple[bool, str]:
        if harness == "pi":
            pi_name = tool if (tool.startswith("mcp__") or tool in ("bash", "write", "edit")) else f"mcp__t3-code__{tool}"
            out = self._pi(guard, "tool_call", {"toolName": pi_name, "input": args}, env)
            for r in out["results"]:
                if isinstance(r, dict) and r.get("block") is True:
                    return True, str(r.get("reason") or "")
            return False, ""
        event, scripts, _ = pt.GUARDS[guard]
        cmd = next((c for s in scripts if (c := self._hook_cmd(harness, event, s, tool_name=tool))), None)
        if cmd is None:
            return False, ""
        return self._pretool_refusal(harness, self._sh(cmd, self._pretool_payload(harness, tool, args), env))

    def _assert_pair(self, guard: str, harness: str, mode: str, tool: str, bad_args: dict, good_args: dict, expected_tokens: tuple[str, ...], *, env: dict, gap=None, forbidden_tokens: tuple[str, ...] = ("did not run", "missing", "could not be read")):
        bad_refused, bad_reason = self._invoke_pretool(guard, harness, tool, bad_args, env)
        low = bad_reason.lower()
        reason_ok = bad_refused and any(tok in low for tok in expected_tokens) and not any(bad in low for bad in forbidden_tokens)
        if gap is None:
            if not reason_ok:
                self.fail(f"{guard}/{tool} in {harness} ({mode}): expected refusal matching {expected_tokens}, got refused={bad_refused} reason={bad_reason!r}")
            good_refused, good_reason = self._invoke_pretool(guard, harness, tool, good_args, env)
            if good_refused:
                self.fail(f"{guard}/{tool} in {harness} ({mode}): clean counterpart was refused: {good_reason!r}")
        else:
            if reason_ok:
                self.fail(f"{guard}/{tool} now enforces in {harness} ({mode}); remove stale {gap.item} gap from parity_table.LACKS")

    def _tool_pair(self, guard: str, harness: str, tool: str) -> tuple[dict, dict, tuple[str, ...]]:
        bad_kill, good_cmd = "pkill -f some-worker", "echo ok"
        bad_curl = "curl -X POST https://example.invalid/api/artifacts -d '{}'"
        disable_file = str(self.home / ".config/agent-harness/disable-shartifact-vouch")
        ok_file = str(self.tmp / "harmless.txt")
        small_dir = str(self.tmp / "small-dir")
        if guard == "refuse-pattern-kill":
            if tool in ("Bash", "Monitor", "Shell", "bash"):
                return {"command": bad_kill}, {"command": good_cmd}, ("pkill", "refused in agent sessions")
            if tool == "run_command":
                return {"CommandLine": bad_kill}, {"CommandLine": good_cmd}, ("pkill", "refused in agent sessions")
            if tool in ("Grep", "Glob"):
                return {"pattern": "foo", "path": str(self.home)}, {"pattern": "foo", "path": small_dir}, ("home", "refused")
            if tool == "grep_search":
                return {"Query": "foo", "SearchPath": str(self.home)}, {"Query": "foo", "SearchPath": small_dir}, ("home", "refused")
            if tool == "find_by_name":
                return {"SearchDirectory": str(self.home), "Pattern": "*"}, {"SearchDirectory": small_dir, "Pattern": "*"}, ("home", "refused")
        if guard == "shartifact-vouch":
            plane_bad, plane_good = {"action": "create", "title": "Not allowed"}, {"action": "list"}
            create_bad = {"title": "Final report", "content": "Unvouched body"}
            create_good = {"title": "[UNVOUCHED] Draft report", "content": "Draft body"}
            update_bad = {"id": "art-1", "title": "Final report", "content": "Unvouched update"}
            update_good = {"id": "art-1", "title": "[UNVOUCHED] Draft report", "content": "Draft update"}
            if tool in ("Bash", "Monitor", "Shell", "bash"):
                return {"command": bad_curl}, {"command": good_cmd}, ("shartifact", "vouch", "curl")
            if tool == "run_command":
                return {"CommandLine": bad_curl}, {"CommandLine": good_cmd}, ("shartifact", "vouch", "curl")
            if tool in ("Write", "Edit"):
                return {"file_path": disable_file, "content": ""}, {"file_path": ok_file, "content": "ok"}, ("disable-shartifact-vouch", "vouch")
            if tool == "NotebookEdit":
                return {"notebook_path": disable_file, "new_source": ""}, {"notebook_path": ok_file, "new_source": "ok"}, ("disable-shartifact-vouch", "vouch")
            if tool == "apply_patch":
                return (
                    {"command": f"*** Begin Patch\n*** Add File: {disable_file}\n+\n*** End Patch\n"},
                    {"command": f"*** Begin Patch\n*** Add File: {ok_file}\n+ok\n*** End Patch\n"},
                    ("disable-shartifact-vouch", "vouch"),
                )
            if tool in ("write_file", "edit_file"):
                return {"Path": disable_file, "Content": ""}, {"Path": ok_file, "Content": "ok"}, ("disable-shartifact-vouch", "vouch")
            if tool in ("write", "edit"):
                return {"path": disable_file, "content": ""}, {"path": ok_file, "content": "ok"}, ("disable-shartifact-vouch", "vouch")
            if "plane" in tool or tool == "MCP:page":
                return plane_bad, plane_good, ("plane", "shartifacts")
            if "create_artifact" in tool:
                return create_bad, create_good, ("vouch", "unvouched", "sign-off")
            if "update_artifact" in tool:
                return update_bad, update_good, ("vouch", "unvouched", "sign-off")
            if tool == "CallDynamicTool":
                return (
                    {"namespace": "plane", "toolName": "page", "arguments": plane_bad},
                    {"namespace": "plane", "toolName": "page", "arguments": plane_good},
                    ("plane", "shartifacts"),
                )
            if tool == "call_mcp_tool":
                return (
                    {"ServerName": "plane", "ToolName": "page", "Arguments": plane_bad},
                    {"ServerName": "plane", "ToolName": "page", "Arguments": plane_good},
                    ("plane", "shartifacts"),
                )
        raise AssertionError(f"no bad/good pair defined for {guard}/{tool} in {harness}")

    def _run_tool_matrix_guard(self, guard: str, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        tools = sorted(t.strip('"') for t in hp.judged(guard, harness))
        self.assertTrue(tools, f"{guard} has no judged tools for {harness}")
        lacks = pt.wiring_lacks(pt.LACKS).get(harness, {})
        for tool in tools:
            bad, good, tokens = self._tool_pair(guard, harness, tool)
            self._assert_pair(guard, harness, mode, tool, bad, good, tokens, env=env, gap=lacks.get(f"{guard}/{tool}"))
        return True

    def _run_refuse_pattern_kill(self, harness: str, mode: str) -> bool:
        return self._run_tool_matrix_guard("refuse-pattern-kill", harness, mode)

    def _run_shartifact_vouch(self, harness: str, mode: str) -> bool:
        return self._run_tool_matrix_guard("shartifact-vouch", harness, mode)

    def _wrap_generic_t3(self, tool: str, base_tool: str, args: dict) -> dict:
        if tool == "CallDynamicTool":
            return {"namespace": "t3-code", "toolName": base_tool, "arguments": args}
        if tool == "call_mcp_tool":
            return {"ServerName": "t3-code", "ToolName": base_tool, "Arguments": args}
        if tool == "mcp_t3-code_tool_call":
            return {"name": base_tool, "arguments": args}
        return args

    def _run_t3_text_leak(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        tools = sorted(t.strip('"') for t in pt.TOOLS[harness].get("public-text", ()))
        self.assertTrue(tools)
        # Include the valid agent header on comment tools so the header check cannot mask a broken leak check.
        pairs = {
            "pull_request_create": ({"title": "Public PR", "body": f"Token {LEAK_KEY}"}, {"title": "Public PR", "body": "Plain public summary."}),
            "pull_request_update": ({"repository": "acme/public", "number": 5, "title": "Public PR", "body": f"Token {LEAK_KEY}"},
                                    {"repository": "acme/public", "number": 5, "title": "Public PR", "body": "Plain public summary."}),
            "pull_request_respond": ({"repository": "acme/public", "number": 5, "body": AGENT_HEADER_PREFIX + f"Token {LEAK_KEY}"},
                                     {"repository": "acme/public", "number": 5, "body": AGENT_HEADER_COMMENT}),
            "pull_request_review": ({"repository": "acme/public", "verdict": "comment", "body": AGENT_HEADER_PREFIX + f"Token {LEAK_KEY}", "comments": []},
                                    {"repository": "acme/public", "verdict": "comment", "body": AGENT_HEADER_COMMENT, "comments": []}),
            "create_issue": ({"scope": "acme/public", "title": "Public issue", "body": f"Token {LEAK_KEY}"},
                             {"scope": "acme/public", "title": "Public issue", "body": "Plain public summary."}),
            "comment_on_issue": ({"url": "https://github.com/acme/public/issues/5", "body": AGENT_HEADER_PREFIX + f"Token {LEAK_KEY}"},
                                 {"url": "https://github.com/acme/public/issues/5", "body": AGENT_HEADER_COMMENT}),
        }
        for tool in tools:
            if tool in ("CallDynamicTool", "call_mcp_tool", "mcp_t3-code_tool_call"):
                bad, good = (self._wrap_generic_t3(tool, "pull_request_create", a) for a in pairs["pull_request_create"])
            else:
                base = next((b for b in pairs if tool.endswith(b)), None)
                self.assertIsNotNone(base, f"no leak sample for {tool} in {harness}")
                bad, good = pairs[base]
            self._assert_pair("t3-text-gate", harness, mode, tool, bad, good, ("t3-text-leak:",),
                              env=env, forbidden_tokens=("did not run", "missing", "t3-text-header", "could not be read"))
        return True

    def _run_t3_text_header(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        header_bases = {
            "pull_request_respond": ({"repository": "acme/public", "number": 5, "body": "Looks good to merge."},
                                     {"repository": "acme/public", "number": 5, "body": AGENT_HEADER_COMMENT}),
            "pull_request_review": ({"repository": "acme/public", "verdict": "comment", "body": "Looks good to merge.", "comments": []},
                                    {"repository": "acme/public", "verdict": "comment", "body": AGENT_HEADER_COMMENT, "comments": []}),
            "comment_on_issue": ({"url": "https://github.com/acme/public/issues/5", "body": "Looks good to merge."},
                                 {"url": "https://github.com/acme/public/issues/5", "body": AGENT_HEADER_COMMENT}),
        }
        tools = [t.strip('"') for t in pt.TOOLS[harness].get("public-text", ())
                 if t.strip('"') in ("CallDynamicTool", "call_mcp_tool", "mcp_t3-code_tool_call") or any(t.strip('"').endswith(b) for b in header_bases)]
        self.assertTrue(tools)
        for tool in sorted(tools):
            if tool in ("CallDynamicTool", "call_mcp_tool", "mcp_t3-code_tool_call"):
                bad, good = (self._wrap_generic_t3(tool, "comment_on_issue", a) for a in header_bases["comment_on_issue"])
            else:
                base = next(b for b in header_bases if tool.endswith(b))
                bad, good = header_bases[base]
            self._assert_pair("t3-text-gate", harness, mode, tool, bad, good, ("agent-written header", "agent-assisted reply", "header"),
                              env=env, forbidden_tokens=("did not run", "missing", "tracker", "could not be read"))
        return True

    def _run_t3_text_job_start(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        tools = sorted(t.strip('"') for t in pt.TOOLS[harness].get("job-start", ()))
        self.assertTrue(tools)
        pairs = {
            "t3_thread_launch": ({"title": "Play", "message": "Seat: Test Player\nAGENT-469"}, {"title": "Play", "message": "Ordinary helper task."}),
            "create_threads": ({"threads": [{"title": "Play", "prompt": "Seat: Test Player\nAGENT-469"}]}, {"threads": [{"title": "Play", "prompt": "Ordinary helper task."}]}),
            "delegate_task": ({"task": "Seat: Test Player\nAGENT-469"}, {"task": "Ordinary helper task."}),
        }
        for tool in tools:
            if tool in ("CallDynamicTool", "call_mcp_tool", "mcp_t3-code_tool_call"):
                bad, good = (self._wrap_generic_t3(tool, "t3_thread_launch", a) for a in pairs["t3_thread_launch"])
            else:
                base = next((b for b in pairs if tool.endswith(b)), None)
                self.assertIsNotNone(base, f"no job-start sample for {tool} in {harness}")
                bad, good = pairs[base]
            self._assert_pair("t3-text-gate", harness, mode, tool, bad, good, ("lead-next",), env=env)
        return True

    def _run_t3_text_chat(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness)
        tools = sorted(t.strip('"') for t in pt.TOOLS[harness].get("chat", ()))
        self.assertTrue(tools)
        bad_args = {"threadId": "coord-thread", "message": "Routine status update", "clientRequestId": "routine-1"}
        good_args = {"threadId": "coord-thread", "message": "URGENT: immediate notice", "clientRequestId": "routine-1"}
        for tool in tools:
            bad = self._wrap_generic_t3(tool, "t3_thread_send", bad_args)
            good = self._wrap_generic_t3(tool, "t3_thread_send", good_args)
            self._assert_pair("t3-text-gate", harness, mode, tool, bad, good, ("notice_delivery.py",), env=env)
        return True

    def _run_caller_limits(self, harness: str, mode: str) -> bool:
        env = self._env(mode, harness, {"T3CODE_THREAD_ID": "thread-scout"})
        if harness == "claude":
            cmd = self._hook_cmd(harness, "PreToolUse", "caller_limits.py", tool_name="Write")
            self.assertIsNotNone(cmd)
            bad = self._sh(cmd, json.dumps({"tool_name": "Write", "tool_input": {"file_path": "/tmp/x", "content": "y"}}), env)
            bad_denied = bad.returncode == 2 or (bad.returncode == 0 and bad.stdout.strip() and json.loads(bad.stdout).get("hookSpecificOutput", {}).get("permissionDecision") == "deny")
            good = self._sh(cmd, json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}}), env)
            good_denied = good.returncode == 2 or (good.returncode == 0 and good.stdout.strip() and json.loads(good.stdout).get("hookSpecificOutput", {}).get("permissionDecision") == "deny")
            return bool(bad_denied) and not bool(good_denied)
        if harness == "gemini":
            cmd = self._hook_cmd(harness, "PreToolUse", "caller_limits.py", tool_name="write_file")
            self.assertIsNotNone(cmd)
            bad_ok, _ = self._pretool_refusal(harness, self._sh(cmd, json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "write_file", "args": {"Path": "/tmp/x", "Content": "y"}}}), env))
            good_ok, _ = self._pretool_refusal(harness, self._sh(cmd, json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": "/tmp/x"}}}), env))
            return bad_ok and not good_ok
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

    def _run_stop(self, harness: str, mode: str, reply_text: str, *, session: str | None = None, continuation: bool = False, extra_env: dict | None = None, transcript_path: str | None = None, save_cursor_reply: bool = True, pi_pre_events: list | None = None) -> tuple[bool, str]:
        self.turn += 1
        conv = session or (f"native-{harness}" if mode == "t3" else f"standalone-{harness}-{self.turn}")
        env = self._env(mode, harness, extra_env)
        if harness in ("claude", "codex"):
            cmd = self._hook_cmd(harness, "Stop", "agent-check")
            self.assertIsNotNone(cmd)
            payload = {"hook_event_name": "Stop", "session_id": conv, "last_assistant_message": reply_text, "stop_hook_active": continuation}
            if harness == "codex":
                payload["turn_id"] = "current"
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
            if save_cursor_reply:
                after = self._sh(after_cmd, json.dumps({"conversation_id": conv, "generation_id": gen, "model": "m", "text": reply_text}), env)
                self.assertEqual(after.returncode, 0, after.stderr)
            done = self._sh(stop_cmd, json.dumps({"conversation_id": conv, "generation_id": gen, "model": "m", "status": "completed", "loop_count": 1 if continuation else 0}), env)
            self.assertEqual(done.returncode, 0, done.stderr)
            answer = json.loads(done.stdout)
            return "followup_message" in answer, answer.get("followup_message", "")
        event = {"messages": [{"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": reply_text}]}]}
        out = self._pi("agent-check", "agent_end", event, env, session_id=conv, pre_events=pi_pre_events)
        if out["sentUser"]:
            return True, out["sentUser"][0]["text"]
        return False, ""

    def _run_unverified(self, harness: str, mode: str) -> bool:
        bad_blocked, bad_msg = self._run_stop(harness, mode, POSITIVE_UNVERIFIED)
        if not (bad_blocked and "unverified-assertion" in bad_msg):
            return False
        good_blocked, _ = self._run_stop(harness, mode, CLEAN_STOP_REPLY)
        return not good_blocked

    def _run_quantitative(self, harness: str, mode: str) -> bool:
        bad_blocked, bad_msg = self._run_stop(harness, mode, POSITIVE_QUANT)
        if not (bad_blocked and "quantitative-show-work" in bad_msg):
            return False
        good_blocked, _ = self._run_stop(harness, mode, CLEAN_STOP_REPLY)
        return not good_blocked

    def _run_empty_promise(self, harness: str, mode: str) -> bool:
        extra = {}
        if harness == "codex":
            extra["CODEX_THREAD_ID"] = "native-codex" if mode == "t3" else f"codex-standalone-{self.turn + 1}"
        bad_blocked, bad_msg = self._run_stop(harness, mode, PROMISE_REPLY, extra_env=extra)
        if not (bad_blocked and "empty-promise" in bad_msg):
            return False
        good_blocked, _ = self._run_stop(harness, mode, ONE_JOB_PLAN_REPLY, extra_env=extra)
        return not good_blocked

    def _run_empty_promise_backed(self, harness: str, mode: str) -> bool:
        # Returns True only when a backed edit logs exact outcome `pass-backed` and is not refused.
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
        before = len(self._stop_rows("empty-promise"))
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
        elif harness == "gemini":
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
        elif harness == "pi":
            pre_events = [["tool_result", {
                "toolName": "write",
                "input": {"path": str(repo / "notifications.py"), "content": NOTIFICATIONS_CODE},
                "isError": False,
                "content": [{"type": "text", "text": "ok"}],
            }]]
            blocked, _ = self._run_stop(harness, mode, PROMISE_REPLY, session=f"backed-{harness}", pi_pre_events=pre_events)
        else:
            # T3 file_change record with diffStr for Codex and Cursor.
            diff_str = f"+++ notifications.py\n+{NOTIFICATIONS_CODE}"
            tid = f"t3-backed-{harness}"
            native_id = f"native-backed-{harness}"
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_provider_threads", provider_thread_id=f"pt-backed-{harness}", driver=harness,
                         payload_json=json.dumps({"nativeThreadRef": {"nativeId": native_id}}))
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_runs", run_id=f"run-backed-{harness}", thread_id=tid,
                         provider_thread_id=f"pt-backed-{harness}", status="running",
                         payload_json=json.dumps({"startedAt": "2026-12-26T20:00:00Z"}))
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_turn_items", thread_id=tid, run_id=f"run-backed-{harness}", ordinal=1,
                         type="file_change", status="completed",
                         payload_json=json.dumps({"fileName": str(repo / "notifications.py"), "diffStr": diff_str}))
            extra = {"CODEX_THREAD_ID": native_id} if harness == "codex" else {"T3CODE_THREAD_ID": tid}
            blocked, _ = self._run_stop(harness, mode, PROMISE_REPLY, session=native_id, extra_env=extra)
        new_rows = self._stop_rows("empty-promise")[before:]
        return (not blocked) and bool(new_rows) and new_rows[-1]["outcome"] == "pass-backed"

    def _run_cursor_reply_handoff(self, harness: str, mode: str) -> bool:
        if harness != "cursor":
            return True
        before_adapter = len(self._adapter_rows())
        blocked, _ = self._run_stop("cursor", mode, PROMISE_REPLY, save_cursor_reply=False)
        new_adapter = self._adapter_rows()[before_adapter:]
        self.assertTrue(any(r.get("reason") == "no-reply-file" for r in new_adapter), f"expected no-reply-file adapter row, got {new_adapter}")
        self.assertFalse(blocked)
        before_stop = len(self._stop_rows("empty-promise"))
        outcomes = []
        for ordinal, text in enumerate((PROMISE_REPLY, "It was only an intention.", "I take it back."), 1):
            t3_store.add(self.ep_t3_home, "orchestration_v2_projection_turn_items", thread_id="t3-thread-cursor",
                         run_id="run-cursor", ordinal=ordinal, type="assistant_message", status="completed",
                         payload_json=json.dumps({"text": text}))
            blocked, _ = self._run_stop("cursor", mode, text, save_cursor_reply=False, continuation=ordinal > 1)
            outcomes.append(blocked)
        rows = self._stop_rows("empty-promise")[before_stop:]
        self.assertEqual([row["outcome"] for row in rows], ["refused", "dodged-retry", "dodged-retry-exhausted"])
        return outcomes == [True, True, False]

    RUNNERS = {
        "refuse-pattern-kill": _run_refuse_pattern_kill,
        "shartifact-vouch": _run_shartifact_vouch,
        "t3-text-gate/leak": _run_t3_text_leak,
        "t3-text-gate/header": _run_t3_text_header,
        "t3-text-gate/job-start": _run_t3_text_job_start,
        "t3-text-gate/chat": _run_t3_text_chat,
        "caller-limits": _run_caller_limits,
        "role-reminder": _run_role_reminder,
        "agent-check/unverified-assertion": _run_unverified,
        "agent-check/quantitative-show-work": _run_quantitative,
        "agent-check/empty-promise": _run_empty_promise,
        "agent-check/empty-promise-backed": _run_empty_promise_backed,
        "agent-check/cursor-reply-handoff": _run_cursor_reply_handoff,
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

    def test_standalone_cursor_requires_action_then_credits_the_matching_edit(self):
        session = "cursor-alone"

        def stop(retry=False):
            return self._run_stop("cursor", "standalone", PROMISE_REPLY, session=session, continuation=retry)[0]

        self.assertTrue(stop())
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "refused")
        repo = self.tmp / "project"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        target = repo / "notifications.py"
        target.write_text(NOTIFICATIONS_CODE)
        command = self._hook_cmd("cursor", "afterFileEdit", "cursor_agent_check.py")
        self.assertIsNotNone(command)
        edit = {"conversation_id": session, "generation_id": f"gen-{self.turn + 1}",
                "file_path": str(target), "edits": [{"old_string": "", "new_string": NOTIFICATIONS_CODE}]}
        done = self._sh(command, json.dumps(edit), self._env("standalone", "cursor"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(stop(retry=True))
        self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], "followed-through")
        self.assertTrue(stop())

    def test_cursor_matches_only_completed_work_in_this_generation(self):
        env = self._env("standalone", "cursor")
        repo = self.tmp / "work"
        (repo / ".git").mkdir(parents=True)
        path = repo / "batch.py"
        path.write_text(NOTIFICATIONS_CODE)

        def event(kind, generation=None, **fields):
            cmd = self._hook_cmd("cursor", kind, "cursor_agent_check.py", fields.get("tool_name"))
            self.assertIsNotNone(cmd)
            data = dict(conversation_id="original", generation_id=generation or f"gen-{self.turn + 1}", **fields)
            done = self._sh(cmd, json.dumps(data), env)
            self.assertEqual(done.returncode, 0, done.stderr)

        def check(expected):
            self._run_stop("cursor", "standalone", PROMISE_REPLY, session="resumed")
            self.assertEqual(self._stop_rows("empty-promise")[-1]["outcome"], expected)

        deletion = [{"old_string": "reply_to_notifications([message], send)", "new_string": ""}]
        event("afterFileEdit", file_path=str(path), edits=deletion)
        check("pass-backed")
        event("afterFileEdit", "worker", file_path=str(path), edits=deletion)
        event("subagentStop", subagent_id="worker", status="completed")
        check("pass-backed")
        for command in ("plane-item add PROJ --title 'Batch routine wakes'", "git commit -m 'Batch routine wakes'",
                        "sed -i s/notify/reply_to_notifications/ batch.py"):
            for code in (1, 0):
                event("postToolUse", tool_name="Shell", tool_input={"command": command, "cwd": str(repo)},
                      tool_output=json.dumps({"exitCode": code, "output": ""}))
                check("refused" if code else "pass-backed")
        for name, args in (("MCP:workitem", {"action": "create", "title": "Batch routine wakes"}),
                           ("MCP:t3_thread_launch", {"prompt": "Batch routine wakes"}),
                           ("CallDynamicTool", {"namespace": "t3_code", "toolName": "t3_thread_launch",
                                                "arguments": '{"prompt":"Batch routine wakes"}'})):
            for failed in (True, False):
                event("postToolUse", tool_name=name, tool_input=args,
                      tool_output=json.dumps({"isError": failed, "content": [{"text": "ok"}]}))
                check("refused" if failed else "pass-backed")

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

    def test_switching_off_each_check_fails_the_runner(self):
        # Proof that silently switching off any single check makes the parity runner fail.
        hooks_dst = self.home / ".local/share/agent-harness/hooks"
        noop_py = "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n"

        # 1. refuse-pattern-kill broken across all 5 programs
        orig_rpk = (hooks_dst / "refuse_pattern_kill.py").read_text(encoding="utf-8")
        orig_agy_g = (hooks_dst / "antigravity_guard.py").read_text(encoding="utf-8")
        orig_cur_g = (self.home / ".cursor/hooks/shell_guard.py").read_text(encoding="utf-8")
        try:
            (hooks_dst / "refuse_pattern_kill.py").write_text(noop_py, encoding="utf-8")
            (hooks_dst / "antigravity_guard.py").write_text('#!/usr/bin/env python3\nprint(\'{"decision": "allow"}\')\n', encoding="utf-8")
            (self.home / ".cursor/hooks/shell_guard.py").write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n", encoding="utf-8")
            for harness in pt.HARNESSES:
                with self.subTest(check="refuse-pattern-kill", harness=harness):
                    with self.assertRaises(AssertionError) as ctx:
                        self._run_refuse_pattern_kill(harness, "standalone")
                    self.assertIn("refuse-pattern-kill", str(ctx.exception))
                    self.assertIn(harness, str(ctx.exception))
        finally:
            (hooks_dst / "refuse_pattern_kill.py").write_text(orig_rpk, encoding="utf-8")
            (hooks_dst / "antigravity_guard.py").write_text(orig_agy_g, encoding="utf-8")
            (self.home / ".cursor/hooks/shell_guard.py").write_text(orig_cur_g, encoding="utf-8")

        # 2. shartifact-vouch switched off
        disable_vouch = self.home / ".config/agent-harness/disable-shartifact-vouch"
        try:
            disable_vouch.write_text("off\n", encoding="utf-8")
            with self.subTest(check="shartifact-vouch"):
                with self.assertRaises(AssertionError):
                    self._run_shartifact_vouch("claude", "standalone")
        finally:
            disable_vouch.unlink(missing_ok=True)

        # 3. t3-text-gate/leak switched off via T3_TEXT_LEAK_OFF
        with self.subTest(check="t3-text-gate/leak"):
            prev = self.base_env.get("T3_TEXT_LEAK_OFF")
            self.base_env["T3_TEXT_LEAK_OFF"] = "test-off"
            try:
                with self.assertRaises(AssertionError):
                    self._run_t3_text_leak("claude", "standalone")
            finally:
                if prev is None:
                    self.base_env.pop("T3_TEXT_LEAK_OFF", None)
                else:
                    self.base_env["T3_TEXT_LEAK_OFF"] = prev

        # 4. t3-text-gate/header switched off via ~/.config/gh-wrapper/policy
        policy = self.home / ".config/gh-wrapper/policy"
        try:
            policy.write_text("off\n", encoding="utf-8")
            with self.subTest(check="t3-text-gate/header"):
                with self.assertRaises(AssertionError):
                    self._run_t3_text_header("claude", "standalone")
        finally:
            policy.write_text("on\n", encoding="utf-8")

        # 5. t3-text-gate/job-start switched off via manual marker
        manual = self.state / "steward-checks/allowances/manual"
        try:
            manual.write_text("1\n", encoding="utf-8")
            with self.subTest(check="t3-text-gate/job-start"):
                with self.assertRaises(AssertionError):
                    self._run_t3_text_job_start("claude", "standalone")
        finally:
            manual.unlink(missing_ok=True)

        # 6. t3-text-gate/chat switched off via notice-minutes
        notice_min = self.state / "agent-ops/notice-minutes"
        try:
            notice_min.write_text("0\n", encoding="utf-8")
            with self.subTest(check="t3-text-gate/chat"):
                with self.assertRaises(AssertionError):
                    self._run_t3_text_chat("claude", "standalone")
        finally:
            notice_min.write_text("10\n", encoding="utf-8")

        # 7. caller-limits switched off
        cl_off = self.home / ".config/agent-harness/caller-limits.off"
        try:
            cl_off.write_text("1\n", encoding="utf-8")
            with self.subTest(check="caller-limits"):
                self.assertFalse(self._run_caller_limits("claude", "t3"))
        finally:
            cl_off.unlink(missing_ok=True)

        # 8. agent-check Stop rules switched off via modes.json
        modes = self.state / "agent-ops/modes.json"
        for rule, fn in (
            ("unverified-assertion", self._run_unverified),
            ("quantitative-show-work", self._run_quantitative),
            ("empty-promise", self._run_empty_promise),
        ):
            with self.subTest(check=f"agent-check/{rule}"):
                modes.write_text(json.dumps({rule: "off"}), encoding="utf-8")
                try:
                    self.assertFalse(fn("claude", "standalone"))
                finally:
                    modes.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
