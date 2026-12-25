"""Artifact gate translation for Cursor, Pi and Codex."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shartifact-vouch"))
import hooks_render  # noqa: E402
import inproc  # noqa: E402
import old_suite  # noqa: E402
import support  # noqa: E402

HOOKS = hooks_render.hooks_dir("personal")
ADAPTER = HOOKS / "executable_vouch_adapter.py"
sys.path.insert(0, str(HOOKS))
import executable_vouch_adapter as adapter  # noqa: E402
CLOSEOUT = "closeout for the change"
_ADAPTER_CONTRACT_RAN = False


class PayloadTest(unittest.TestCase):
    def test_cursor_defaults_missing_or_null_arguments_only_for_unrelated_tools(self):
        for fields in ({}, {"arguments": None}):
            with self.subTest(fields=fields):
                call = {"namespace": "hindsight", "toolName": "list_tags", **fields}
                mapped = adapter.parse_payload("cursor", json.dumps({"tool_name": "CallDynamicTool", "tool_input": call}))
                self.assertEqual(mapped["tool_input"], {})
                for tool in ("create_artifact", "update_artifact", "deploy_app"):
                    call = {"namespace": "shartifacts", "toolName": tool, **fields}
                    with self.subTest(tool=tool), self.assertRaises(ValueError):
                        adapter.parse_payload("cursor", json.dumps({"tool_name": "CallDynamicTool", "tool_input": call}))

    def test_nonstandard_numbers_are_invalid_in_both_json_layers(self):
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    adapter.parse_payload("codex", '{"tool_name":"Bash","tool_input":{"value":' + token + '}}')
                call = {"namespace": "hindsight", "toolName": "list_tags", "arguments": '{"value":' + token + '}'}
                with self.assertRaises(ValueError):
                    adapter.parse_payload("cursor", json.dumps({"tool_name": "CallDynamicTool", "tool_input": call}))

    def test_unreadable_calls_cannot_be_mistaken_for_unrelated_tools(self):
        for raw in ("", "{", "null", "[]", "42", "{}", '{"tool_name":false}',
                    '{"tool_name":"mcp__shartifacts__create_artifact","tool_input":',
                    '{"tool_name":"mcp__shartifacts__update_artifact","tool_input":[]}',
                    '{"tool_name":"mcp__shartifacts__deploy_app"}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                adapter.parse_payload("codex", raw)
        self.assertIsNone(adapter.parse_payload("cursor", '{"tool_name":"Read","tool_input":{}}'))

    def test_cursor_rejects_broken_dynamic_arguments_and_keeps_valid_ones(self):
        call = {"namespace": "shartifacts", "toolName": "deploy_app"}
        for arguments in ("{", "null", [], None):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                adapter.parse_payload("cursor", json.dumps({"tool_name": "CallDynamicTool", "tool_input": dict(call, arguments=arguments)}))
        call["arguments"] = '{"id":"demo"}'
        mapped = adapter.parse_payload("cursor", json.dumps({"tool_name": "CallDynamicTool", "tool_input": call}))
        self.assertEqual(mapped["tool_input"], {"id": "demo"})


class AdapterBase(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = self.work = Path(tmp.name)
        self.server = support.FakeShartifacts()
        self.addCleanup(self.server.close)
        self.vouched = self.dir / "vouched.txt"
        self.vouched.write_text("")
        self.vouch = support.write_fake_vouch(self.dir)

    def run_adapter(self, harness, payload, raw=None, **env):
        global _ADAPTER_CONTRACT_RAN
        run_env = dict(os.environ, **dict({"SHARTIFACT_VOUCH_BIN": str(self.vouch), "SHARTIFACT_API_URL": self.server.url, "FAKE_VOUCHED": str(self.vouched), "SHARTIFACT_VOUCH_TIMEOUT": "10", "HOME": str(self.dir)}, **env))
        text_in = raw if raw is not None else json.dumps(payload)
        if old_suite.OLD or not _ADAPTER_CONTRACT_RAN:
            _ADAPTER_CONTRACT_RAN = True
            return subprocess.run([sys.executable, "-I", str(ADAPTER), "--harness", harness], input=text_in,
                                  capture_output=True, text=True, timeout=90, env=run_env, cwd=self.work)
        return inproc.run_script(ADAPTER, "--harness", harness, input=text_in, env=run_env, cwd=self.work)

    def vouched_file(self, text="# Closeout\nall done\n"):
        path = self.dir / "closeout.md"
        path.write_text(text)
        self.vouched.write_text(support.sha(text.encode()) + "\n")
        return path, text

    def unvouched_create(self):
        return {"title": CLOSEOUT, "kind": "markdown", "content": "# Closeout\nnot vouched\n"}


class VouchGate(AdapterBase):
    def test_cursor_passes_no_argument_calls_but_denies_nonstandard_json(self):
        for fields in ({}, {"arguments": None}):
            call = {"namespace": "hindsight", "toolName": "list_tags", **fields}
            result = self.run_adapter("cursor", {"tool_name": "CallDynamicTool", "tool_input": call})
            self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", ""))
        result = self.run_adapter("cursor", None, raw='{"tool_name":"Read","tool_input":{"offset":NaN}}')
        self.assertEqual(json.loads(result.stdout)["permission"], "deny")

    def test_invalid_json_is_denied_in_each_hook_protocol_without_echoing_input(self):
        for harness in ("cursor", "antigravity", "pi", "codex"):
            with self.subTest(harness=harness):
                result = self.run_adapter(harness, None, raw='{"tool_name":"shartifacts","private-text":')
                if harness in ("cursor", "antigravity"):
                    key = "permission" if harness == "cursor" else "decision"
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(json.loads(result.stdout)[key], "deny")
                else:
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("JSON", result.stderr)
                self.assertNotIn("private-text", result.stdout + result.stderr)

    def test_installed_codex_command_blocks_bad_input_and_allows_shell_reads(self):
        command = (Path(__file__).resolve().parents[2] / ".chezmoitemplates/codex_vouch_command").read_text()
        hooks = self.dir / ".local/share/agent-harness/hooks"
        shutil.copytree(HOOKS, hooks)
        (hooks / ADAPTER.name).rename(hooks / "vouch_adapter.py")
        for raw, code in (("garbage", 2), ("[]", 2), ('{"tool_name":"mcp__shartifacts__create_artifact",', 2),
                          ('{"tool_name":"Bash","tool_input":{"command":"ls"}}', 0)):
            with self.subTest(raw=raw):
                result = subprocess.run(["sh", "-c", command], input=raw, capture_output=True, text=True,
                                        env=dict(os.environ, HOME=str(self.dir)), timeout=10)
                self.assertEqual(result.returncode, code, result.stderr)
                if code:
                    self.assertIn("JSON", result.stderr)

    def test_cursor_unvouched_signoff_via_mcp_tool_name_without_a_server_is_denied(self):
        r = self.run_adapter("cursor", {"tool_name": "MCP:create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)})
        self.assertEqual(json.loads(r.stdout)["permission"], "deny")
        self.assertIn("vouched", r.stdout)

    def test_cursor_call_dynamic_tool_with_dict_or_json_string_arguments(self):
        for arguments in (self.unvouched_create(), json.dumps(self.unvouched_create())):
            r = self.run_adapter("cursor", {"tool_name": "CallDynamicTool", "tool_input": {"namespace": "shartifacts", "toolName": "create_artifact", "arguments": arguments}, "cwd": str(self.work)})
            self.assertEqual(json.loads(r.stdout)["permission"], "deny", arguments)

    def test_cursor_unreadable_arguments_on_a_publish_fail_closed(self):
        r = self.run_adapter("cursor", {"tool_name": "CallDynamicTool", "tool_input": {"namespace": "shartifacts", "toolName": "create_artifact", "arguments": "{broken"}, "cwd": str(self.work)})
        self.assertEqual(json.loads(r.stdout)["permission"], "deny")

    def test_a_vouched_closeout_passes_and_a_draft_passes(self):
        path, text = self.vouched_file()
        vouched = {"title": CLOSEOUT, "kind": "markdown", "content": support_marker(path, text)}
        self.assertEqual(self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": vouched, "cwd": str(self.work)}).returncode, 0)
        old = dict(self.unvouched_create(), title="[DRAFT] " + CLOSEOUT)
        self.assertEqual(self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": old, "cwd": str(self.work)}).returncode, 2)
        draft = dict(self.unvouched_create(), title="[UNVOUCHED] " + CLOSEOUT)
        self.assertEqual(self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": draft, "cwd": str(self.work)}).returncode, 0)

    def test_codex_and_pi_deny_an_unvouched_closeout_with_exit_2(self):
        for harness in ("codex", "pi"):
            r = self.run_adapter(harness, {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)})
            self.assertEqual(r.returncode, 2, harness)
            self.assertIn("vouch", r.stderr)

    def test_plane_page_writes_are_denied_and_reads_pass(self):
        write = self.run_adapter("pi", {"tool_name": "mcp__plane__page", "tool_input": {"action": "create"}, "cwd": str(self.work)})
        self.assertEqual(write.returncode, 2)
        self.assertIn("Plane is Work Items & Boards only", write.stderr)
        self.assertEqual(self.run_adapter("pi", {"tool_name": "mcp__plane__page", "tool_input": {"action": "list"}, "cwd": str(self.work)}).returncode, 0)
        cursor = self.run_adapter("cursor", {"tool_name": "MCP:page", "tool_input": {"action": "create"}, "cwd": str(self.work)})
        self.assertEqual(json.loads(cursor.stdout)["permission"], "deny")

    def test_a_vouch_gate_crash_on_a_publish_is_a_refusal_but_not_on_a_shell_command(self):
        env = {"SHARTIFACT_VOUCH_BIN": str(self.dir / "no-vouch")}
        r = self.run_adapter("codex", {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)}, **env)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.run_adapter("codex", {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.work)}, **env).returncode, 0)

    def test_a_gate_script_that_exits_1_on_a_publish_is_a_refusal(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hooks"
            shutil.copytree(HOOKS, folder, ignore=shutil.ignore_patterns("__pycache__"))
            (folder / "shartifact_vouch_gate.py").write_text("import sys\nsys.exit(1)\n")
            payload = {"tool_name": "mcp__shartifacts__create_artifact", "tool_input": self.unvouched_create(), "cwd": str(self.work)}
            env = dict(os.environ, HOME=str(self.dir))
            r = subprocess.run([sys.executable, "-I", str(folder / "executable_vouch_adapter.py"), "--harness", "codex"], input=json.dumps(payload), capture_output=True, text=True, env=env, cwd=self.work, timeout=60)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("refused", r.stderr)

    def test_a_missing_gate_script_blocks_publishing_but_allows_shell_reads(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hooks"
            shutil.copytree(HOOKS, folder, ignore=shutil.ignore_patterns("__pycache__"))
            (folder / "shartifact_vouch_gate.py").unlink()
            payload = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.work)}
            r = subprocess.run([sys.executable, "-I", str(folder / "executable_vouch_adapter.py"), "--harness", "codex"], input=json.dumps(payload), capture_output=True, text=True,
                               env=dict(os.environ, HOME=str(self.dir)), cwd=self.work, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

            for harness, tool in (("codex", "mcp__shartifacts__create_artifact"), ("pi", "mcp__shartifacts__update_artifact"),
                                  ("cursor", "MCP:create_artifact")):
                payload = {"tool_name": tool, "tool_input": self.unvouched_create()}
                r = subprocess.run([sys.executable, "-I", str(folder / ADAPTER.name), "--harness", harness],
                                   input=json.dumps(payload), capture_output=True, text=True, env=dict(os.environ, HOME=tmp))
                if harness == "cursor":
                    self.assertEqual(json.loads(r.stdout)["permission"], "deny")
                else:
                    self.assertEqual(r.returncode, 2)
                    self.assertIn("shartifact_vouch_gate.py", r.stderr)

    def test_a_broken_guard_deadline_helper_keeps_vouch_adapter_verdicts(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hooks"
            shutil.copytree(HOOKS, folder, ignore=shutil.ignore_patterns("__pycache__"))
            (folder / "guard_deadline.py").write_text("def broken(:\n")
            payload = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.work)}
            r = subprocess.run([sys.executable, "-I", "-B", str(folder / ADAPTER.name), "--harness", "codex"],
                               input=json.dumps(payload), capture_output=True, text=True, env=dict(os.environ, HOME=str(self.dir)), cwd=self.work, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_codex_installer_preserves_custom_vouch_wrapper_and_upgrades_previous_command(self):
        import shutil
        import tempfile
        import source_slice
        if not (shutil.which("chezmoi") and shutil.which("jq")):
            self.skipTest("chezmoi and jq needed")
        repo_root = Path(__file__).resolve().parents[2]
        tmpl = repo_root / "dot_codex/modify_hooks.json.tmpl"
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text(json.dumps({"data": {"profile": "personal", "hub": {"enabled": False}}}))
            mod = subprocess.check_output(
                ["chezmoi", "--source", str(source_slice.source_for(tmpl.read_text())), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
                input=tmpl.read_text(), text=True, timeout=60, env=dict(os.environ, HOME=tmp),
            )
            sh = Path(tmp) / "codex_mod.sh"
            sh.write_text(mod)
            custom = {"hooks": {"PreToolUse": [{"matcher": "^Read$", "hooks": [{"type": "command", "command": "my-wrapper hooks/vouch_adapter.py"}]}]}}
            r = subprocess.run(["sh", str(sh)], input=json.dumps(custom), capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            groups = json.loads(r.stdout)["hooks"]["PreToolUse"]
            self.assertTrue(any(g.get("matcher") == "^Read$" and g["hooks"][0]["command"] == "my-wrapper hooks/vouch_adapter.py" for g in groups))
            self.assertTrue(any("/usr/bin/python3 -I -B" in json.dumps(g) and "vouch_adapter.py" in json.dumps(g) for g in groups))

            prev_cmd = 'command -v python3 >/dev/null 2>&1 || exit 0; a=$HOME/.local/share/agent-harness/hooks/vouch_adapter.py; [ -r "$a" ] || exit 0; python3 -I -X pycache_prefix=/var/empty "$a" --harness codex; [ $? -eq 2 ] && exit 2; exit 0'
            old = {"hooks": {"PreToolUse": [{"matcher": "^(Bash|Write|Edit)$", "hooks": [{"type": "command", "command": prev_cmd, "timeout": 90}]}]}}
            r2 = subprocess.run(["sh", str(sh)], input=json.dumps(old), capture_output=True, text=True, timeout=30)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            vouch_groups = [g for g in json.loads(r2.stdout)["hooks"]["PreToolUse"] if "vouch_adapter.py" in json.dumps(g)]
            self.assertEqual(len(vouch_groups), 1)
            self.assertIn("/usr/bin/python3 -I -B", json.dumps(vouch_groups[0]))
            self.assertNotIn("pycache_prefix=/var/empty", json.dumps(vouch_groups[0]))


def support_marker(path, text):
    return "<!-- vouched-file: %s -->\n%s" % (path, text)


if __name__ == "__main__":
    unittest.main()
