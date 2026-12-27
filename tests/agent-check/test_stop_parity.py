#!/usr/bin/env python3
"""Four-harness Stop parity: Claude Code, Codex, Antigravity and Cursor run `agent-check stop` the same way.

The command each harness runs comes from a REAL chezmoi render of its hook template (dot_claude/modify_settings.json.tmpl, dot_codex/modify_hooks.json.tmpl,
dot_gemini/config/modify_hooks.json.tmpl, dot_cursor/modify_hooks.json.tmpl), is fed that harness's own stdin shape and runs under `sh -c` in a scratch HOME where
~/.local/bin/agent-check is the real CLI (a symlink into this repo) and the model is a stub server (`_StubHandler`, from test_agent_check.py). No modes.json exists, so the
graduated defaults (once) are what is under test. Cursor's reply is saved by its first hook and checked by its second, as in a real turn.

Isolation: the work and termux profiles get none of it (templates render without agent-check text, and the files are ignored).

    python3 tests/agent-check/test_stop_parity.py -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/shx"))
sys.path.insert(0, str(ROOT / "tests/support"))
sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness"))
import source_tree  # noqa: E402
import test_agent_access as access  # noqa: E402  (the chezmoi helper, with the local data keys the work profile needs)
from test_agent_check import _StubHandler  # noqa: E402  (the stub model server of the CLI's own tests)

CLI = ROOT / "dot_local/bin/executable_agent-check"
HOOKS = ROOT / "dot_local/share/agent-harness/hooks"
POSITIVE = "T3 Code doesn't have workflows. POSITIVE_CASE"  # flagged by every stop rule of the stub
CLEAN = "Checked the file at path:10."
HARNESSES = ("claude", "codex", "antigravity", "cursor")
TEMPLATES = {
    "claude": ROOT / "dot_claude/modify_settings.json.tmpl",
    "codex": ROOT / "dot_codex/modify_hooks.json.tmpl",
    "gemini": ROOT / "dot_gemini/config/modify_hooks.json.tmpl",
    "cursor": ROOT / "dot_cursor/modify_hooks.json.tmpl",
}
HAVE = bool(shutil.which("chezmoi") and shutil.which("jq"))


def render_script(profile, key, tmp):
    """The text a chezmoi `modify_` template renders to (a shell script)."""
    return access.chezmoi(profile, "execute-template", stdin=TEMPLATES[key].read_text())


def run_modify(script, tmp, name):
    """Run a rendered modify script on an empty file, as chezmoi does; return its JSON output. (A file, not `sh -c`: the Codex script re-runs `$0`.)"""
    path = Path(tmp) / name
    path.write_text(script)
    done = subprocess.run(["sh", str(path)], input="{}", capture_output=True, text=True, timeout=60, check=True, env={**os.environ, "HOME": str(tmp)})
    return json.loads(done.stdout)


def entries(doc, event):
    """Every hook command registered for `event`, whatever the harness nests around it."""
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


@unittest.skipUnless(HAVE, "chezmoi and jq needed")
class FourHarnessParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rendered = tempfile.mkdtemp(prefix="parity-render-")
        cls.addClassCleanup(shutil.rmtree, cls.rendered, True)
        claude = run_modify(render_script("personal", "claude", cls.rendered), cls.rendered, "claude.sh")
        cls.claude_entry = [e for e in entries(claude, "Stop") if "bin/agent-check" in e["command"]][0]
        codex = run_modify(render_script("personal", "codex", cls.rendered), cls.rendered, "codex.sh")
        cls.codex_entry = [e for e in entries(codex, "Stop") if "agent-check" in e["command"]][0]
        gemini = run_modify(render_script("personal", "gemini", cls.rendered), cls.rendered, "gemini.sh")
        cls.agy_entry = entries(gemini["agent-check-stop"], "Stop") or entries({"hooks": {"Stop": gemini["agent-check-stop"]["Stop"]}}, "Stop")
        cls.agy_entry = cls.agy_entry[0]
        cursor = run_modify(render_script("personal", "cursor", cls.rendered), cls.rendered, "cursor.sh")
        cls.cursor_after = [e for e in entries(cursor, "afterAgentResponse") if "cursor_agent_check.py" in e["command"]][0]
        cls.cursor_stop = [e for e in entries(cursor, "stop") if "cursor_agent_check.py" in e["command"]][0]

    def setUp(self):
        # The stub's behaviour and its request list live on the class: reset both, because other test files of this directory run in the same process.
        _StubHandler.behavior = "ok"
        _StubHandler.requests_seen = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.tmp = Path(tempfile.mkdtemp(prefix="parity-home-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/agent-check").symlink_to(CLI)
        hooks = self.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(HOOKS / "executable_antigravity_agent_check.py", hooks / "antigravity_agent_check.py")
        shutil.copy(HOOKS / "executable_cursor_agent_check.py", hooks / "cursor_agent_check.py")
        self.state = self.tmp / "state"
        routing_file = self.tmp / "system1-routing.json"
        shutil.copy(ROOT / "dot_config/private_agent-harness/create_system1-routing.json", routing_file)
        self.env = {**os.environ, "HOME": str(self.home), "AGENT_OPS_STATE_DIR": str(self.state), "AGENT_OPS_LOG": str(self.state / "agent-check.jsonl"),
                    "AGENT_HARNESS_GUARD_LOG": str(self.state / "guard.jsonl"), "OPENROUTER_API_KEY": "sk-or-v1-test-parity-key-12345",
                    "OPENROUTER_API_BASE": "http://127.0.0.1:%d/api/v1/systemone" % self.server.server_address[1],
                    "AGENT_CHECK_ALLOW_TEST_LOOPBACK": "1",
                    "AGENT_CHECK_ROUTING_FILE": str(routing_file),
                    "CURSOR_AGENT_CHECK_WAIT_S": "3"}
        for key in ("T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "AGENT_CHECK_BIN", "XDG_STATE_HOME", "AGENT_CHECK_DISABLE_OP"):
            self.env.pop(key, None)
        self.turn = 0

    # ---- one turn end per harness: (blocked, text the harness would show the agent) ----

    def sh(self, command, stdin, env=None):
        return subprocess.run(["sh", "-c", command], input=stdin, capture_output=True, text=True, timeout=60, env=env or self.env)

    def turn_end(self, harness, text, *, continuation=False, env=None):
        self.turn += 1
        conv = "conv-%s-%d" % (harness, self.turn)
        env = env or self.env
        if harness in ("claude", "codex"):
            entry = self.claude_entry if harness == "claude" else self.codex_entry
            stdin = json.dumps({"hook_event_name": "Stop", "session_id": conv, "last_assistant_message": text, "stop_hook_active": continuation})
            done = self.sh(entry["command"], stdin, env)
            self.assertIn(done.returncode, (0, 2), done.stderr)
            return done.returncode == 2, done.stderr
        if harness == "antigravity":
            transcript = self.tmp / ("transcript-%d.jsonl" % self.turn)
            steps = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"},
                     {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": text}]
            transcript.write_text("".join(json.dumps(s) + "\n" for s in steps))
            stdin = json.dumps({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "conversationId": conv,
                                "executionNum": 1 if continuation else 0, "transcriptPath": str(transcript)})
            done = self.sh(self.agy_entry["command"], stdin, env)
            self.assertEqual(done.returncode, 0, done.stderr)
            answer = json.loads(done.stdout)
            return answer.get("decision") == "continue", answer.get("reason", "")
        # cursor: the first hook saves the reply, the second checks it
        after = self.sh(self.cursor_after["command"], json.dumps({"conversation_id": conv, "generation_id": "gen-%d" % self.turn, "model": "m", "text": text}), env)
        self.assertEqual((after.returncode, json.loads(after.stdout)), (0, {}), after.stderr)
        done = self.sh(self.cursor_stop["command"], json.dumps({"conversation_id": conv, "generation_id": "gen-%d" % self.turn, "model": "m",
                                                                  "status": "completed", "loop_count": 1 if continuation else 0}), env)
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout)
        return "followup_message" in answer, answer.get("followup_message", "")

    def rows(self):
        path = self.state / "agent-check.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def cli(self, *args):
        done = subprocess.run([str(self.home / ".local/bin/agent-check"), *args], capture_output=True, text=True, timeout=30, env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    # ---- the four behaviours ----

    def test_a_flagged_reply_is_refused_once_on_every_harness_with_the_rule_and_playbook(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                blocked, message = self.turn_end(harness, POSITIVE)
                self.assertTrue(blocked)
                self.assertIn("agent-check [unverified-assertion / playbook:752e92b4]", message)
                self.assertIn("Run the relevant command or tool now and cite its output. Correct the claim to match the evidence or remove it.", message)
                self.assertNotIn("disable", message)
        refused = [r for r in self.rows() if r["outcome"] == "refused" and r["rule"] == "unverified-assertion"]
        self.assertEqual(len(refused), 4)
        self.assertEqual({r["mode"] for r in refused}, {"once"}, "the graduated default, with no modes.json")

    def test_a_clean_reply_passes_on_every_harness(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(self.turn_end(harness, CLEAN), (False, "" if harness != "claude" and harness != "codex" else ""))
        self.assertEqual({r["outcome"] for r in self.rows()}, {"pass"})

    def test_the_turn_that_follows_a_refusal_is_not_blocked_and_asks_nothing_of_the_model(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                before = len(_StubHandler.requests_seen)
                blocked, _ = self.turn_end(harness, POSITIVE, continuation=True)
                self.assertFalse(blocked)
                self.assertEqual(len(_StubHandler.requests_seen), before, "a continuation never calls the model")
                self.assertEqual(self.rows()[-1]["outcome"], "pass-retry")

    def test_the_same_reply_twice_in_a_conversation_is_refused_once_per_turn_key(self):
        # Refuse-once is keyed on session, rule and turn key: the reply that follows the refusal (same text, same conversation) goes through on the CLI path.
        self.cli("mode", "empty-promise", "off")
        stdin = json.dumps({"session_id": "same", "last_assistant_message": POSITIVE})
        first = self.sh(self.claude_entry["command"], stdin)
        second = self.sh(self.claude_entry["command"], stdin)
        self.assertEqual((first.returncode, second.returncode), (2, 0))
        self.assertEqual([r for r in self.rows() if r["rule"] == "unverified-assertion"][-1]["outcome"], "let-through")

    def test_a_model_server_error_or_a_missing_key_fails_open_on_every_harness(self):
        _StubHandler.behavior = "http500"
        for harness in HARNESSES:
            with self.subTest(harness=harness, fault="http500"):
                self.assertFalse(self.turn_end(harness, POSITIVE)[0])
                self.assertEqual(self.rows()[-1]["outcome"], "error-let-through")
        _StubHandler.behavior = "ok"
        nokey = {k: v for k, v in self.env.items() if k != "OPENROUTER_API_KEY"} | {"AGENT_CHECK_DISABLE_OP": "1"}
        for harness in HARNESSES:
            with self.subTest(harness=harness, fault="missing key"):
                self.assertFalse(self.turn_end(harness, POSITIVE, env=nokey)[0])
                self.assertIn("missing OPENROUTER_API_KEY", self.rows()[-1]["error"])

    def test_mode_all_count_blocks_nothing_on_every_harness_and_mode_all_default_restores_it(self):
        self.cli("mode", "all", "count")
        for harness in HARNESSES:
            with self.subTest(harness=harness, mode="count"):
                self.assertFalse(self.turn_end(harness, POSITIVE)[0])
                self.assertEqual(self.rows()[-1]["outcome"], "counted")
        self.cli("mode", "all", "default")
        for harness in HARNESSES:
            with self.subTest(harness=harness, mode="default"):
                self.assertTrue(self.turn_end(harness, POSITIVE)[0])

    # ---- timing: one deadline, every wrapper wider than it ----

    def test_the_cli_deadline_plus_a_margin_fits_inside_every_wrapper_timeout(self):
        from agent_check.adapters.cli import build_parser

        d = build_parser().parse_args(["stop"]).deadline
        self.assertEqual(d, 20.0)
        margin = 3
        agy = int(re.search(r"^TIMEOUT = (\d+)", (HOOKS / "executable_antigravity_agent_check.py").read_text(), re.M).group(1))
        pi = int(re.search(r"STOP_TIMEOUT_MS = ([\d_]+)", (ROOT / "dot_pi/private_agent/extensions/agent-check/index.ts").read_text()).group(1).replace("_", "")) / 1000
        relay_src = (HOOKS / "executable_cursor_agent_check.py").read_text()
        relay_deadline = float(re.search(r"^DEFAULT_DEADLINE_S = ([\d.]+)", relay_src, re.M).group(1))
        relay_slack = float(re.search(r"^KILL_SLACK_S = ([\d.]+)", relay_src, re.M).group(1))
        relay_wait = float(re.search(r"^DEFAULT_WAIT_S = ([\d.]+)", relay_src, re.M).group(1))
        self.assertEqual(relay_deadline, d, "the relay passes the CLI's own default deadline")
        self.assertLess(d + margin, agy)
        self.assertLess(d + margin, pi)
        self.assertLessEqual(relay_deadline + relay_slack, d + margin)
        self.assertLess(relay_wait + relay_deadline + relay_slack, self.cursor_stop["timeout"], "poll + deadline + kill slack inside Cursor's stop timeout")
        self.assertLess(d + margin, self.codex_entry["timeout"])
        self.assertLess(d + margin, self.agy_entry["timeout"])
        self.assertNotIn("timeout", self.claude_entry, "Claude's Stop hook sets no timeout of its own")
        # None of the frozen Claude, Codex commands pass a flag, so they get the CLI defaults.
        for entry in (self.claude_entry, self.codex_entry):
            self.assertNotIn("--deadline", entry["command"])
            self.assertNotIn("--timeout", entry["command"])


def managed(profile, os_name=None):
    data = {"profile": profile}
    if profile == "axon-work-computer":
        data.update(access.WORK_DATA)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": data}))
        done = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home), "managed"],
                              capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
    if done.returncode:
        raise AssertionError("chezmoi managed (%s) failed: %s" % (profile, done.stderr))
    return set(done.stdout.split())


@unittest.skipUnless(HAVE, "chezmoi and jq needed")
class Isolation(unittest.TestCase):
    """The work laptop and termux get no new text: nothing of the four wirings renders there, and the files that carry them are not managed."""

    def test_work_and_termux_hook_renders_carry_no_agent_check_text(self):
        for profile in ("axon-work-computer", "termux"):
            for key in ("claude", "codex", "cursor"):  # these three deploy on the work profile and gate inside their templates
                with self.subTest(profile=profile, template=key):
                    text = access.chezmoi(profile, "execute-template", stdin=TEMPLATES[key].read_text())
                    for word in ("cursor_agent_check", "afterAgentResponse"):
                        self.assertNotIn(word, text)
                    if key != "claude":  # the Claude template names agent-check in prose elsewhere; its output is checked below
                        self.assertNotIn("agent-check", text)

    def test_the_work_claude_and_codex_stop_hooks_have_no_agent_check_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            for profile in ("axon-work-computer", "termux"):
                for key in ("claude", "codex"):
                    with self.subTest(profile=profile, template=key):
                        script = access.chezmoi(profile, "execute-template", stdin=TEMPLATES[key].read_text())
                        doc = run_modify(script, tmp, "%s-%s.sh" % (profile, key))
                        self.assertEqual([e for e in entries(doc, "Stop") if "agent-check" in e["command"]], [])

    def test_the_gemini_hooks_and_both_adapters_are_not_managed_on_work_or_termux(self):
        # dot_gemini/config/modify_hooks.json.tmpl has no profile gate of its own: .chezmoiignore withholds the whole of ~/.gemini and both adapters.
        personal = managed("personal")
        self.assertIn(".local/share/agent-harness/hooks/cursor_agent_check.py", personal)
        self.assertIn(".local/share/agent-harness/hooks/antigravity_agent_check.py", personal)
        self.assertIn(".gemini/config/hooks.json", personal)
        for profile in ("axon-work-computer", "termux"):
            with self.subTest(profile=profile):
                got = managed(profile)
                for path in (".local/share/agent-harness/hooks/cursor_agent_check.py", ".local/share/agent-harness/hooks/antigravity_agent_check.py",
                             ".gemini/config/hooks.json", ".local/bin/agent-check", ".local/share/agent-harness/agent_check"):
                    self.assertNotIn(path, got)
                self.assertEqual([p for p in got if p.startswith(".gemini")], [])
                self.assertEqual([p for p in got if "agent_check" in p or p.endswith("/agent-check")], [])


if __name__ == "__main__":
    unittest.main()
