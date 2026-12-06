"""The one adapter (hooks/comment_sync_adapter.py) that puts the comment-sync gate, the shartifacts vouch gate and the comment-sync inject on Cursor, Antigravity, Vibe, Pi and Codex.

Each test starts the real adapter as a child process and feeds it the JSON that harness sends, then reads the answer in that harness's own form. The adapter runs the real gate scripts
beside it (the personal hooks render), which call a real comment-sync over a stand-in `gh` and a fake vouch over a fake shartifacts server: no network.
What each harness really sends is observed or inferred, see docs/gate-coverage.md; these tests pin the mapping, not the harness.

Run directly: python3 tests/comment-sync/test_adapter.py
"""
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
from test_hooks import COMMENT, HookBase  # noqa: E402
from test_watch import PR  # noqa: E402

HOOKS = hooks_render.hooks_dir("personal")
ADAPTER = HOOKS / "executable_comment_sync_adapter.py"
CLOSEOUT = "closeout for the change"
_ADAPTER_CONTRACT_RAN = False


class AdapterBase(HookBase):
    def setUp(self):
        super().setUp()
        self.server = support.FakeShartifacts()
        self.addCleanup(self.server.close)
        self.vouched = self.dir / "vouched.txt"
        self.vouched.write_text("")
        self.vouch = support.write_fake_vouch(self.dir)

    def run_adapter(self, harness, payload, event="gate", raw=None, **env):
        global _ADAPTER_CONTRACT_RAN
        run_env = self.hook_env(**dict({"SHARTIFACT_VOUCH_BIN": str(self.vouch), "SHARTIFACT_API_URL": self.server.url, "FAKE_VOUCHED": str(self.vouched), "SHARTIFACT_VOUCH_TIMEOUT": "10", "HOME": str(self.dir)}, **env))
        text_in = raw if raw is not None else json.dumps(payload)
        if old_suite.OLD or not _ADAPTER_CONTRACT_RAN:
            _ADAPTER_CONTRACT_RAN = True
            return subprocess.run([sys.executable, "-I", str(ADAPTER), "--harness", harness, "--event", event], input=text_in,
                                  capture_output=True, text=True, timeout=90, env=run_env, cwd=self.work)
        return inproc.run_script(ADAPTER, "--harness", harness, "--event", event, input=text_in, env=run_env, cwd=self.work)

    def vouched_file(self, text="# Closeout\nall done\n"):
        path = self.dir / "closeout.md"
        path.write_text(text)
        self.vouched.write_text(support.sha(text.encode()) + "\n")
        return path, text

    def unvouched_create(self):
        return {"title": CLOSEOUT, "kind": "markdown", "content": "# Closeout\nnot vouched\n"}

    def guard_rules(self):
        return [(row["action"], row["rule"]) for row in self.guard_rows()]


def cursor_shell(command, cwd):
    return {"tool_name": "Shell", "tool_input": {"command": command}, "cwd": str(cwd)}


class CommentSyncGate(AdapterBase):
    MERGE = "gh pr merge 7 --repo octo/repo --squash"

    def test_cursor_denies_a_merge_with_unread_comments_in_its_own_form(self):
        r = self.run_adapter("cursor", cursor_shell(self.MERGE, self.work))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["permission"], "deny")
        self.assertIn("comment-sync ack --pr octo/repo#7", out["agent_message"])

    def test_cursor_has_no_opinion_on_a_clean_command(self):
        r = self.run_adapter("cursor", cursor_shell("ls -la", self.work))
        self.assertEqual((r.returncode, r.stdout), (1, ""))

    def test_after_the_ack_the_merge_passes(self):
        self.run_adapter("cursor", cursor_shell(self.MERGE, self.work))
        subprocess.run([str(self.bin), "ack", "--pr", PR], env=self.env(), check=True, capture_output=True)
        self.assertEqual(self.run_adapter("cursor", cursor_shell(self.MERGE, self.work)).returncode, 1)

    def test_antigravity_run_command_is_denied_and_allowed_in_its_form(self):
        deny = self.run_adapter("antigravity", {"toolCall": {"name": "run_command", "args": {"CommandLine": self.MERGE}}, "cwd": str(self.work)})
        self.assertEqual(json.loads(deny.stdout)["decision"], "deny")
        self.assertIn("unread", json.loads(deny.stdout)["reason"])
        allow = self.run_adapter("antigravity", {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, "cwd": str(self.work)})
        self.assertEqual(json.loads(allow.stdout), {"decision": "allow"})
        other = self.run_adapter("antigravity", {"toolCall": {"name": "view_file", "args": {}}, "cwd": str(self.work)})
        self.assertEqual(json.loads(other.stdout), {"decision": "allow"})

    def test_vibe_group_dot_leaf_names_are_read_by_the_leaf(self):
        for name in ("file_system.bash", "bash"):
            r = self.run_adapter("vibe", {"tool_name": name, "tool_input": {"command": self.MERGE}, "cwd": str(self.work)})
            self.assertEqual(json.loads(r.stdout)["decision"], "deny", name)

    def test_pi_and_codex_get_exit_2_and_the_reason_on_stderr(self):
        for harness in ("pi", "codex"):
            r = self.run_adapter(harness, {"tool_name": "Bash", "tool_input": {"command": self.MERGE}, "cwd": str(self.work)})
            self.assertEqual((r.returncode, r.stdout), (2, ""), harness)
            self.assertIn("1 unread", r.stderr)
            ok = self.run_adapter(harness, {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.work)})
            self.assertEqual((ok.returncode, ok.stderr), (0, ""), harness)

    def test_the_gate_scripts_are_found_when_python_runs_isolated(self):
        """`python3 -I` drops the script folder from sys.path: a gate that could not import its sibling would exit 1 and read as a pass."""
        r = self.run_adapter("codex", {"tool_name": "Bash", "tool_input": {"command": self.MERGE}, "cwd": str(self.work)})
        self.assertEqual(r.returncode, 2)
        self.assertIn(("deny", "comment-sync"), self.guard_rules())

    def test_garbage_input_and_unknown_tools_pass(self):
        self.assertEqual(self.run_adapter("pi", None, raw="not json").returncode, 0)
        self.assertEqual(self.run_adapter("cursor", None, raw="not json").returncode, 1)
        self.assertEqual(self.run_adapter("pi", {"tool_name": "Read", "tool_input": {}, "cwd": str(self.work)}).returncode, 0)
        self.assertEqual(self.run_adapter("cursor", {"tool_name": "MCP:something_else", "tool_input": {}}).returncode, 1)

    def test_a_missing_comment_sync_denies_as_the_gate_does(self):
        r = self.run_adapter("codex", {"tool_name": "Bash", "tool_input": {"command": self.MERGE}, "cwd": str(self.work)}, COMMENT_SYNC_BIN=str(self.dir / "nope"))
        self.assertEqual(r.returncode, 2)


class VouchGate(AdapterBase):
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
        draft = dict(self.unvouched_create(), title="[DRAFT] " + CLOSEOUT)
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
            env = self.hook_env(HOME=str(self.dir))
            r = subprocess.run([sys.executable, "-I", str(folder / "executable_comment_sync_adapter.py"), "--harness", "codex"], input=json.dumps(payload), capture_output=True, text=True, env=env, cwd=self.work, timeout=60)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("refused", r.stderr)

    def test_a_missing_gate_script_is_not_a_refusal(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hooks"
            shutil.copytree(HOOKS, folder, ignore=shutil.ignore_patterns("__pycache__"))
            (folder / "shartifact_vouch_gate.py").unlink()
            (folder / "comment_sync_gate.py").unlink()
            payload = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.work)}
            r = subprocess.run([sys.executable, "-I", str(folder / "executable_comment_sync_adapter.py"), "--harness", "codex"], input=json.dumps(payload), capture_output=True, text=True,
                               env=self.hook_env(HOME=str(self.dir)), cwd=self.work, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)


def support_marker(path, text):
    return "<!-- vouched-file: %s -->\n%s" % (path, text)


class Inject(AdapterBase):
    def setUp(self):
        super().setUp()
        self.run_script("watch", "--pr", PR)

    def test_each_harness_gets_the_unread_comments_in_its_own_context_form(self):
        payload = {"cwd": str(self.work), "prompt": "go"}
        cursor = json.loads(self.run_adapter("cursor", payload, event="inject").stdout)
        self.assertTrue(cursor["continue"])
        self.assertIn("comment-sync ack", cursor["additional_context"])
        vibe = json.loads(self.run_adapter("vibe", payload, event="inject").stdout)
        self.assertIn("pr:" + PR, vibe["hook_specific_output"]["additional_context"])
        for harness in ("pi", "codex"):
            out = json.loads(self.run_adapter(harness, payload, event="inject").stdout)
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn(COMMENT["body"][:30], out["hookSpecificOutput"]["additionalContext"])

    def test_the_injector_logs_which_harness_it_served(self):
        for harness in ("cursor", "pi", "codex"):
            self.run_adapter(harness, {"cwd": str(self.work)}, event="inject")
        served = [row["delivered_via"] for row in self.log_rows() if row.get("script") == "comment_sync_inject"]
        self.assertEqual(served, ["cursor", "pi", "codex"])

    def test_a_clean_target_prints_nothing(self):
        self.set_gh()
        for harness in ("cursor", "vibe", "pi", "codex"):
            r = self.run_adapter(harness, {"cwd": str(self.work)}, event="inject")
            self.assertEqual((r.returncode, r.stdout), (0, ""), harness)

    def test_a_broken_comment_sync_never_fails_the_turn(self):
        r = self.run_adapter("cursor", {"cwd": str(self.work)}, event="inject", COMMENT_SYNC_BIN=str(self.dir / "nope"))
        self.assertEqual(r.returncode, 0)


def miss_query():
    """The filter of the `jq -s '...'` command in docs/gate-coverage.md, read from the doc so the doc and this test cannot drift apart."""
    import re
    doc = (Path(__file__).resolve().parents[2] / "docs/gate-coverage.md").read_text()
    found = re.search(r"jq -s '(.*?)' ~/\.local/state/agent-harness/comment-sync\.jsonl", doc, re.S)
    assert found, "docs/gate-coverage.md holds no missed-comment query"
    return found.group(1)


def seeded(rows):
    import tempfile
    log = Path(tempfile.mkdtemp()) / "comment-sync.jsonl"
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return log


def misses(log):
    out = subprocess.run(["jq", "-c", "-s", miss_query(), str(log)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def surfaced(target, *ids):
    return {"script": "comment-sync", "command": "check-all", "target": target, "outcome": "unread", "unread": len(ids), "unread_ids": ["pr:o/r#1:%s" % i for i in ids]}


INJECTED = {"script": "comment_sync_inject", "command": "inject", "outcome": "injected", "delivered_via": "pi"}


@unittest.skipUnless(shutil.which("jq"), "jq needed")
class MissQuery(AdapterBase):
    """The named `jq` query in docs/gate-coverage.md: an owner comment id that a `check-all` found unread and that no `inject` row delivered before the next `check-all`. Seeded logs, then real runs."""

    def setUp(self):
        super().setUp()
        self.run_script("watch", "--pr", PR)

    def test_it_finds_each_kind_of_miss_and_passes_a_delivered_comment(self):
        log = seeded([surfaced("a", "1"), INJECTED,                                           # delivered: clean
                      surfaced("b", "2"), dict(INJECTED, outcome="failed"),                   # the injector failed: miss
                      surfaced("c", "3"), surfaced("d", "4"), INJECTED,                       # c was followed by another check-all with no inject: miss; d delivered
                      {"script": "comment-sync", "command": "check", "target": "pr:o/r#9", "outcome": "unread", "unread": 1, "unread_ids": ["pr:o/r#9:9"]},  # a check prints to its caller
                      surfaced("e", "5")])                                                    # nothing after it: miss
        self.assertEqual([m["target"] for m in misses(log)], ["b", "c", "e"])

    def test_a_clean_log_has_no_miss(self):
        self.assertEqual(misses(seeded([])), [])
        self.assertEqual(misses(seeded([{"script": "comment-sync", "command": "check-all", "target": "x", "outcome": "clean", "unread": 0}, INJECTED])), [])

    def test_a_real_injected_comment_is_logged_with_its_id_and_is_not_a_miss(self):
        self.run_adapter("pi", {"cwd": str(self.work)}, event="inject")
        rows = self.log_rows()
        row = next(r for r in rows if r.get("command") == "check-all" and r.get("unread"))
        self.assertEqual(row["unread_ids"], ["pr:%s:issue:%s" % (PR, COMMENT["id"])])
        self.assertNotIn(COMMENT["body"], json.dumps(rows))  # ids only, never text
        self.assertEqual(misses(self.log), [])

    def test_a_real_check_all_that_no_hook_delivered_is_a_miss(self):
        subprocess.run([str(self.bin), "check-all", "--cwd", str(self.work)], env=self.env(), capture_output=True, text=True, timeout=60, cwd=self.work)
        found = misses(self.log)
        self.assertEqual([m["unread_ids"] for m in found], [["pr:%s:issue:%s" % (PR, COMMENT["id"])]])

    def test_a_single_target_check_logs_the_unread_ids_too(self):
        """`check --pr` (not only `check-all`) names the unread ids in its row, so a miss on it can be found."""
        done = subprocess.run([str(self.bin), "check", "--pr", PR], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 1, done.stderr)
        row = next(r for r in self.log_rows() if r.get("command") == "check" and r.get("outcome") == "unread")
        self.assertEqual(row["unread_ids"], ["pr:%s:issue:%s" % (PR, COMMENT["id"])])
        self.assertNotIn(COMMENT["body"], json.dumps(row))

    def test_an_ack_row_names_the_acked_ids(self):
        subprocess.run([str(self.bin), "check", "--pr", PR], env=self.env(), capture_output=True, text=True, timeout=60)
        subprocess.run([str(self.bin), "ack", "--pr", PR], env=self.env(), capture_output=True, text=True, timeout=60)
        ack = next(r for r in self.log_rows() if r.get("command") == "ack")
        self.assertEqual(ack["acked_ids"], ["pr:%s:issue:%s" % (PR, COMMENT["id"])])


if __name__ == "__main__":
    unittest.main()
