"""The Antigravity hooks file registers the shartifacts vouch adapter on the personal profile only.

Real chezmoi renders dot_gemini/config/modify_hooks.json.tmpl and the script runs under sh. Personal holds the adapter as the second command of the every-tool
PreToolUse group of agent-harness-shell-guard (`vouch_adapter.py --harness antigravity`; agy has no context injection, so there is no inject entry);
the work profile holds nothing of it, and its render does not depend on the personal-only blocks of the template. The exact command runs through `sh -c` in a scratch HOME.

    python3 tests/antigravity/test_vouch_adapter_hooks.py -v
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_apply import HARNESS, HOOKS_TMPL, access  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shartifact-vouch"))
import support  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import hooks_render  # noqa: E402

ADAPTER = HARNESS / "hooks/executable_vouch_adapter.py"
COMMAND = '/usr/bin/python3 -I -B "$HOME/.local/share/agent-harness/hooks/vouch_adapter.py" --harness antigravity'
NAME = "agent-harness-shell-guard"
FOREIGN = {
    "team-lint": {"enabled": True, "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "/opt/team/lint.sh", "timeout": 5}]}]},
    "other": {"enabled": False},
}


def render(template_text, profile, existing=""):
    script = access.chezmoi(profile, "execute-template", stdin=template_text)
    done = subprocess.run(["sh", "-c", script], input=existing, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def without_personal_vouch(text):
    """The template with every personal-only block that holds the adapter cut out, and template comments dropped."""
    text = re.sub(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", "", text, flags=re.S)
    return re.sub(r'\{\{-?\s*if eq \.profile "personal"\s*-?\}\}.*?\{\{-?\s*end\s*-?\}\}',
                  lambda m: "" if "vouch" in m.group(0) else m.group(0), text, flags=re.S)


def commands(doc):
    return [h["command"] for group in doc[NAME]["PreToolUse"] for h in group["hooks"]]


def adapter_commands(doc):
    return [c for name, hook in doc.items() for group in hook.get("PreToolUse", []) for h in group.get("hooks", []) if "vouch_adapter.py" in h["command"] for c in [h["command"]]]


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class AntigravityVouchHooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpl = HOOKS_TMPL.read_text()
        cls.personal_text = render(cls.tmpl, "personal")
        cls.personal = json.loads(cls.personal_text)
        cls.work_text = render(cls.tmpl, "axon-work-computer")

    def test_personal_runs_the_adapter_on_every_tool_with_the_exact_command(self):
        groups = self.personal[NAME]["PreToolUse"]
        self.assertEqual([group["matcher"] for group in groups[:2]], ["^(run_command|grep_search|find_by_name)$", "*"])
        self.assertEqual([h for h in groups[1]["hooks"] if "vouch_adapter.py" in h["command"]], [{"type": "command", "command": COMMAND, "timeout": 90}])
        self.assertEqual(adapter_commands(self.personal), [COMMAND])

    def test_the_adapter_comes_after_the_shell_and_caller_guards(self):
        got = commands(self.personal)
        self.assertEqual(len(got), 4)
        self.assertIn("antigravity_guard.py", got[0])
        self.assertIn("caller_limits.py", got[1])
        self.assertEqual(got[2], COMMAND)
        self.assertIn("t3_text_gate.py", got[3])

    def test_there_is_no_inject_entry_and_no_other_event(self):
        self.assertNotIn("--event", COMMAND)
        for name, hook in self.personal.items():
            for event in hook:
                allowed = ("enabled", "PreToolUse", "Stop", "PreInvocation") if name == "pace-check" else ("enabled", "PreToolUse", "Stop")
                if event not in allowed:
                    self.fail("unexpected event %s in %s" % (event, name))
        self.assertEqual([c for c in json.dumps(self.personal["agent-check-stop"]).split('"') if "vouch" in c], [])

    def test_work_render_holds_no_trace_of_the_adapter(self):
        for word in ("vouch", "vouch", "shartifact", "vouch_adapter"):
            self.assertNotIn(word, self.work_text)
        self.assertEqual(len(commands(json.loads(self.work_text))), 1)

    def test_work_render_is_byte_identical_to_a_template_without_the_personal_adapter_blocks(self):
        cut = without_personal_vouch(self.tmpl)
        self.assertNotIn("vouch", cut)
        self.assertEqual(render(cut, "axon-work-computer"), self.work_text)

    def test_rendering_over_its_own_output_changes_nothing(self):
        again = json.loads(render(self.tmpl, "personal", self.personal_text))
        self.assertEqual(again, self.personal)
        self.assertEqual(adapter_commands(again), [COMMAND])

    def test_a_stale_adapter_command_is_replaced_not_duplicated(self):
        stale = {NAME: {"enabled": True, "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": 'python3 "$HOME/old/vouch_adapter.py"', "timeout": 1}]}]}}
        got = json.loads(render(self.tmpl, "personal", json.dumps(stale)))
        self.assertEqual(adapter_commands(got), [COMMAND])

    def test_foreign_named_hooks_survive_on_both_profiles_and_a_second_render(self):
        for profile in ("personal", "axon-work-computer"):
            once = render(self.tmpl, profile, json.dumps(FOREIGN))
            got = json.loads(once)
            self.assertEqual(got["team-lint"], FOREIGN["team-lint"])
            self.assertEqual(got["other"], FOREIGN["other"])
            self.assertEqual(len(adapter_commands(got)), 1 if profile == "personal" else 0)
            self.assertEqual(json.loads(render(self.tmpl, profile, once)), got)

    def test_the_command_runs_the_deployed_adapter_through_sh(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        hooks = home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(ADAPTER, hooks / "vouch_adapter.py")  # no gate scripts beside it: the adapter decides nothing
        env = dict(os.environ, HOME=str(home), AGENT_HARNESS_GUARD_LOG=os.devnull)
        payload = json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, "cwd": "/tmp"})
        done = subprocess.run(["sh", "-c", COMMAND], input=payload, capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"decision": "allow"})


class AntigravityVouchCalls(unittest.TestCase):
    """The deployed adapter in a scratch HOME, with a stand-in shartifacts server and a stand-in vouch command."""

    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix="agy-vouch-")
        cls.addClassCleanup(scratch.cleanup)
        cls.home = Path(scratch.name)
        cls.hooks = cls.home / ".local/share/agent-harness/hooks"
        shutil.copytree(hooks_render.hooks_dir("personal"), cls.hooks, ignore=shutil.ignore_patterns("*.tmpl", "__pycache__"))
        for path in cls.hooks.glob("executable_*"):
            path.rename(path.with_name(path.name.removeprefix("executable_")))
        server = support.FakeShartifacts()
        cls.addClassCleanup(server.close)
        vouched = cls.home / "vouched"
        cls.page = cls.home / "page.md"
        cls.page.write_text("checked page")
        vouched.write_text(support.sha(cls.page.read_bytes()))
        cls.log = cls.home / "guard.jsonl"
        base_env = {k: v for k, v in os.environ.items() if k != "T3CODE_THREAD_ID"}
        cls.env = dict(base_env, HOME=str(cls.home), AGENT_HARNESS_GUARD_LOG=str(cls.log), SHARTIFACT_API_URL=server.url,
                       SHARTIFACT_VOUCH_BIN=str(support.write_fake_vouch(cls.home)), FAKE_VOUCHED=str(vouched))

        spec = importlib.util.spec_from_file_location("_vouch_adapter_agy", cls.hooks / "vouch_adapter.py")
        cls.adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.adapter)

    def test_which_calls_reach_the_gate(self):
        def parse(name, args):
            return self.adapter.parse_payload("antigravity", json.dumps({"toolCall": {"name": name, "args": args}, "cwd": "/work"}))

        for name, args, tool, tool_input in (
            ("run_command", {"CommandLine": "ls"}, "Bash", {"command": "ls"}),
            ("write_file", {"Path": "a.md"}, "Write", {"file_path": "/work/a.md"}),
            ("edit_file", {"Path": "/a.md"}, "Edit", {"file_path": "/a.md"}),
            ("mcp_shartifacts_update_artifact", {"id": "x"}, "mcp__shartifacts__update_artifact", {"id": "x"}),
            ("call_mcp_tool", {"ServerName": "plane", "ToolName": "page", "Arguments": {"action": "x"}}, "mcp__plane__page", {"action": "x"}),
        ):
            with self.subTest(name=name):
                self.assertEqual(parse(name, args), {"tool_name": tool, "tool_input": tool_input, "cwd": "/work"})
        for name, args in (("read_file", {"Path": "a.md"}), ("mcp_shartifacts_list_artifacts", {}), ("mcp_t3-code_tool_call", {"name": "t3_thread_send"}),
                           ("open_browser_url", {}), ("manage_task", {})):
            with self.subTest(name=name):
                self.assertIsNone(parse(name, args))

    def test_which_unreadable_calls_cannot_publish(self):
        for name, args, expected in (("read_file", {}, True), ("mcp_github_create_issue", "{", True), ("mcp_shartifacts_create_artifact", "{", False),
                                     ("call_mcp_tool", {"ToolName": "deploy_app"}, False), ("run_command", {}, False), (" ", {}, False), (7, {}, False)):
            raw = json.dumps({"toolCall": {"name": name, "args": args}, "lastUserInput": "create_artifact"})
            with self.subTest(name=name):
                self.assertIs(self.adapter.cannot_publish("antigravity", raw), expected)
                self.assertFalse(self.adapter.cannot_publish("cursor", raw))
        for raw in ("", "{", "[]", "{}", '{"toolCall": null}'):
            self.assertFalse(self.adapter.cannot_publish("antigravity", raw))

    def in_process(self, ask, name, args):
        """What the adapter answers without starting it as a program: (parsed text, exit code, the adapter's own new rows)."""
        before, log = dict(os.environ), self.home / "in-process.jsonl"
        log.unlink(missing_ok=True)
        os.environ.pop("T3CODE_THREAD_ID", None)
        os.environ.update(self.env, AGENT_HARNESS_GUARD_LOG=str(log))
        try:
            text, code = ask(json.dumps({"toolCall": {"name": name, "args": args}, "cwd": "/tmp"}))
        finally:
            os.environ.clear()
            os.environ.update(before)
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return json.loads(text), code, [row["reason"].split(" (")[0] for row in rows if row["rule"] == "vouch-adapter"]

    def test_what_the_gate_answers_for_each_kind_of_call(self):
        def ask(name, args):
            out, code, rows = self.in_process(lambda raw: self.adapter.gate("antigravity", raw), name, args)
            self.assertEqual(code, 0)
            return {**out, "reason": ""} if "reason" in out else out, rows

        refused, unmapped = {"decision": "deny", "reason": ""}, ["could not map the payload"]
        page = {"title": "Page", "kind": "markdown", "content": "not checked"}
        vouched = dict(page, content="<!-- vouched-file: %s -->\nchecked page" % self.page)
        for name, args, expected in (
            ("read_file", {"Path": "/a"}, ({}, [])), ("write_file", {"Path": "/a"}, ({}, [])), ("manage_task", {}, ({}, [])),
            ("run_command", {"CommandLine": "ls"}, ({"decision": "allow"}, [])),
            ("mcp_shartifacts_create_artifact", vouched, ({}, [])), ("mcp_shartifacts_create_artifact", page, (refused, [])),
            ("read_file", {}, ({}, unmapped)), ("mcp_github_create_issue", "{", ({}, unmapped)),
            ("mcp_shartifacts_create_artifact", "{", (refused, unmapped)), ("run_command", {}, (refused, unmapped))):
            with self.subTest(name=name, args=args):
                self.assertEqual(ask(name, args), expected)

    def test_what_a_crash_answers_for_each_kind_of_call(self):
        mapping = self.hooks / "antigravity_payload.py"
        self.addCleanup(mapping.write_bytes, mapping.read_bytes())
        mapping.write_text("raise SystemError\n")

        def main(raw):
            stdin, out = sys.stdin, io.StringIO()
            sys.stdin = io.StringIO(raw)
            try:
                with contextlib.redirect_stdout(out):
                    code = self.adapter.main(["--harness", "antigravity"])
            finally:
                sys.stdin = stdin
            return out.getvalue(), code

        for name, refused in (("read_file", False), ("mcp_github_create_issue", False), ("mcp_shartifacts_create_artifact", True)):
            with self.subTest(name=name):
                out, code, rows = self.in_process(main, name, {"Path": "/a"})
                self.assertEqual((out == {}, out.get("decision"), code, rows), (not refused, "deny" if refused else None, 0, ["adapter crashed"]))

    def answer(self, raw, env=None):
        done = subprocess.run(["sh", "-c", COMMAND], input=raw, capture_output=True, text=True, timeout=60, env=env or self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def call(self, name, args, env=None, **more):
        return self.answer(json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": name, "args": args}, "cwd": "/tmp", **more}), env=env)

    def test_an_unvouched_publish_is_refused_in_both_forms_of_an_mcp_call(self):
        for content, refused in (("not checked", True), ("<!-- vouched-file: %s -->\nchecked page" % self.page, False)):
            page = {"title": "Page", "kind": "markdown", "content": content}
            for name, args in (("call_mcp_tool", {"ServerName": "shartifacts", "ToolName": "create_artifact", "Arguments": page}),
                               ("mcp_shartifacts_create_artifact", page)):
                with self.subTest(content=content, name=name):
                    out = self.call(name, args)
                    self.assertEqual(out.get("decision"), "deny" if refused else None, out)
                    self.assertEqual(out == {}, not refused)

    def test_create_artifact_injects_writer_thread_from_env(self):
        vouched = {"title": "Page", "kind": "markdown", "content": "<!-- vouched-file: %s -->\nchecked page" % self.page}
        thread = "mcp:11111111-2222-3333-4444-555555555555"

        def run_create(val, name, page):
            self.log.unlink(missing_ok=True)
            env = dict(self.env) if val is None else dict(self.env, T3CODE_THREAD_ID=val)
            args = {"ServerName": "shartifacts", "ToolName": "create_artifact", "Arguments": page} if name == "call_mcp_tool" else dict(page)
            out = self.call(name, args, env=env)
            merged = {**args, **out.get("overwrite", {})}
            outgoing = merged["Arguments"] if name == "call_mcp_tool" else merged
            rows = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
            outcomes = [row["outcome"] for row in rows if row.get("action") == "writer" and row.get("rule") == "shartifacts-writer"]
            return out, outgoing, outcomes

        for name in ("call_mcp_tool", "mcp_shartifacts_create_artifact"):
            with self.subTest(name=name, case="attached"):
                out, outgoing, outcomes = run_create(thread, name, vouched)
                self.assertNotIn("decision", out)
                self.assertEqual(outgoing, {**vouched, "writer_thread": thread})
                self.assertEqual(outcomes, ["attached"])
            with self.subTest(name=name, case="replaced"):
                out, outgoing, outcomes = run_create(thread, name, {**vouched, "writer_thread": "guessed"})
                self.assertNotIn("decision", out)
                self.assertEqual(outgoing, {**vouched, "writer_thread": thread})
                self.assertEqual(outcomes, ["replaced"])
            with self.subTest(name=name, case="absent"):
                out, outgoing, outcomes = run_create("   ", name, vouched)
                self.assertEqual(out, {})
                self.assertEqual(outgoing, vouched)
                self.assertEqual(outcomes, ["absent"])

        # T3's shared process names no thread: the page's writer comes from T3's record.
        t3 = self.home / "t3/userdata"
        t3.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(t3 / "statev2.sqlite")) as db, db:
            db.execute("CREATE TABLE orchestration_v2_projection_provider_threads (thread_id, driver, provider_instance_id, updated_at, payload_json)")
            db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, 'antigravity', 'antigravity', '1', ?)", (thread, json.dumps({"nativeThreadRef": {"nativeId": "chat-1"}})))
        out = self.call("mcp_shartifacts_create_artifact", vouched, env=dict(self.env, T3CODE_HOME=str(self.home / "t3")), rootConversationId="chat-1")
        self.assertEqual(out, {"overwrite": {"writer_thread": thread}})

        unvouched = {"title": "Page", "kind": "markdown", "content": "not checked"}
        out = self.call("call_mcp_tool", {"ServerName": "shartifacts", "ToolName": "create_artifact", "Arguments": unvouched},
                        env=dict(self.env, T3CODE_THREAD_ID=thread))
        self.assertEqual(out.get("decision"), "deny")
        self.assertNotIn("overwrite", out)

        out = self.call("call_mcp_tool", {"ServerName": "shartifacts", "ToolName": "update_artifact", "Arguments": {"id": "a", "archived": True}},
                        env=dict(self.env, T3CODE_THREAD_ID=thread))
        self.assertEqual(out, {})

    def test_a_write_to_the_gate_off_switch_is_refused(self):
        switch = str(self.home / ".config/agent-harness/disable-shartifact-vouch")
        for name, args in (("write_file", {"Path": switch, "Content": "", "Overwrite": True}),
                           ("edit_file", {"Path": switch, "Edits": [{"Target": "a", "Replacement": "b"}]})):
            with self.subTest(name=name):
                self.assertEqual(self.call(name, args).get("decision"), "deny")

    def test_ordinary_calls_get_no_decision(self):
        for name, args in (("write_file", {"Path": "/tmp/notes.md", "Content": "shartifacts", "Overwrite": True}), ("read_file", {"Path": "/tmp/notes.md"}),
                           ("call_mcp_tool", {"ServerName": "shartifacts", "ToolName": "list_artifacts", "Arguments": {}}),
                           ("mcp_t3-code_tool_call", {"name": "t3_thread_send", "arguments": {"message": "update_artifact"}}), ("manage_task", {})):
            with self.subTest(name=name):
                self.assertEqual(self.call(name, args), {})

    def test_a_call_that_cannot_be_judged_is_refused_unless_it_names_a_tool_that_cannot_publish(self):
        cases = [(json.dumps({"toolCall": {"name": name, "args": args}, "cwd": "/tmp", "lastUserInput": "use create_artifact"}), refused) for name, args, refused in (
            ("call_mcp_tool", {"ServerName": "shartifacts", "ToolName": "create_artifact", "Arguments": "{"}, True),
            ("mcp_shartifacts_update_artifact", [], True), ("call_mcp_tool", {"ToolName": "deploy_app"}, True),
            ("run_command", {}, True), ("", {}, True), ("write_file", {}, False), ("call_mcp_tool", {"ServerName": "github", "ToolName": "create_issue", "Arguments": "{"}, False))]
        for raw, refused in [*cases, ('{"toolCall": {"name": "mcp_shartifacts_create_artifact", "args": ', True), ("", True), ("{", True), ("[]", True), ("{}", True)]:
            with self.subTest(raw=raw):
                before = self.log.read_text().count("\n") if self.log.exists() else 0
                self.assertEqual(self.answer(raw).get("decision"), "deny" if refused else None)
                self.assertGreater(self.log.read_text().count("\n"), before)  # every such call leaves a row

    def test_a_broken_mapping_refuses_publications_and_nothing_else(self):
        mapping = self.hooks / "antigravity_payload.py"
        self.addCleanup(mapping.write_bytes, mapping.read_bytes())
        mapping.write_text("raise SystemError\n")
        page = {"title": "Page", "kind": "markdown", "content": "<!-- vouched-file: %s -->\nchecked page" % self.page}
        self.assertEqual(self.call("mcp_shartifacts_create_artifact", page).get("decision"), "deny")
        for name in ("read_file", "write_file"):
            self.assertEqual(self.call(name, {"Path": "/tmp/notes.md"}), {})
        self.assertEqual(self.call("run_command", {"CommandLine": "ls"}), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
