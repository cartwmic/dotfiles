"""Lock 3 on shartifacts: hooks/shartifact_vouch_gate.py (PreToolUse) and bin/shartifact-publish (the publisher).

Every test starts the real hook or publisher as a child process against a fake shartifacts server (real HTTP, 127.0.0.1) and a fake `vouch` command (see support.py).
The Plane Pages ban (`plane-page-deny`), the raw-curl refusal and the kill-switch file guard live in the same hook and are tested here too.

Run directly: python3 tests/shartifact-vouch/test_shartifact_vouch.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import hooks_render  # noqa: E402
import inproc  # noqa: E402
import old_suite  # noqa: E402
from support import FakeShartifacts, PUBLISH, sha, write_fake_vouch  # noqa: E402

_GATE_CONTRACT_RAN = False
_PUB_CONTRACT_RAN = False

HOOKS = hooks_render.hooks_dir("personal")
GATE = HOOKS / "shartifact_vouch_gate.py"
CREATE = "mcp__shartifacts__create_artifact"
UPDATE = "mcp__shartifacts__update_artifact"
PLANE = "mcp__plane__page"
PLAN_TEXT = "# Phase 4 closeout\n\nEverything shipped.\n"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FakeShartifacts()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.home = self.dir / "home"
        self.home.mkdir()
        self.vouch = write_fake_vouch(self.dir)
        self.vouched, self.unsigned = self.dir / "vouched.txt", self.dir / "unsigned.txt"
        self.guard = self.dir / "guard.jsonl"
        self.publish_log = self.dir / "publish.jsonl"
        self.server.artifacts.clear()
        self.server.posts.clear()
        self.server.fail_get = self.server.fail_post = False
        self.doc = self.dir / "closeout.md"
        self.doc.write_text(PLAN_TEXT)
        self.vouch_file(self.doc)

    def vouch_file(self, path):
        with self.vouched.open("a") as handle:
            handle.write(sha(Path(path).read_bytes()) + "\n")

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "SHARTIFACT_API_URL": self.server.url, "SHARTIFACT_VOUCH_BIN": str(self.vouch),
               "FAKE_VOUCHED": str(self.vouched), "FAKE_UNSIGNED": str(self.unsigned), "AGENT_HARNESS_GUARD_LOG": str(self.guard), "SHARTIFACT_PUBLISH_LOG": str(self.dir / "publish.jsonl"), "SHARTIFACT_VOUCH_TIMEOUT": "10"}
        env.update(extra)
        return env

    def gate(self, tool, tool_input, **env):
        global _GATE_CONTRACT_RAN
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(self.dir)}
        run_env = self.env(**env)
        if old_suite.OLD or not _GATE_CONTRACT_RAN:
            _GATE_CONTRACT_RAN = True
            return subprocess.run([sys.executable, "-I", str(GATE)], input=json.dumps(payload), capture_output=True, text=True, timeout=60, env=run_env)
        return inproc.run_script(GATE, input=json.dumps(payload), env=run_env)

    def guard_rows(self):
        return [json.loads(line) for line in self.guard.read_text().splitlines()] if self.guard.exists() else []

    def marked(self, path=None):
        path = Path(path or self.doc)
        return "<!-- vouched-file: %s -->\n%s" % (path, path.read_text())


class CreateGate(Base):
    def test_a_closeout_with_no_marker_is_denied(self):
        r = self.gate(CREATE, {"title": "Phase 4 Closeout", "kind": "markdown", "content": PLAN_TEXT})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("vouched-file", r.stderr)
        self.assertIn("shartifact-publish", r.stderr)

    def test_a_title_with_report_anywhere_is_sign_off_class(self):
        for title in (
            "Report: onboarding", "Q4 audit findings", "Migration plan v2", "Design doc: locks", "the intent", "Signoff", "Sign-off for 1.2", "A vouched thing",
            "Phase 4 Audits", "Weekly Reports", "Q1 Plans", "Owner Intents", "Phase 4 Closeouts", "Sign-offs", "Design Document: locks", "Design Documents",
        ):
            self.assertEqual(self.gate(CREATE, {"title": title, "kind": "markdown", "content": "x"}).returncode, 2, title)

    def test_the_marker_plus_a_vouched_file_passes(self):
        r = self.gate(CREATE, {"title": "Phase 4 Closeout", "kind": "markdown", "content": self.marked()})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_one_changed_byte_is_denied(self):
        r = self.gate(CREATE, {"title": "Phase 4 Closeout", "kind": "markdown", "content": self.marked().replace("shipped", "shipped!")})
        self.assertEqual(r.returncode, 2)
        self.assertIn("not the bytes", r.stderr)

    def test_a_file_changed_after_vouching_is_denied(self):
        content = self.marked()
        self.doc.write_text(PLAN_TEXT + "late edit\n")
        self.assertEqual(self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": content}).returncode, 2)

    def test_an_exit_0_without_sign_off_is_not_a_pass(self):
        other = self.dir / "other.md"
        other.write_text("# not signed off\n")
        self.unsigned.write_text(sha(other.read_bytes()) + "\n")
        r = self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": self.marked(other)})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("sign_off", r.stderr)  # Test-edit: the refusal now names sign_off from vouch verify --json, not the pass text

    def test_old_draft_spellings_cannot_bypass_or_appear_in_steering(self):
        for title in ("[DRAFT] Phase 4 Closeout", "Phase 4 Closeout [draft]", "Draft: plan", "draft : audit"):
            r = self.gate(CREATE, {"title": title, "kind": "markdown", "content": "no marker"})
            self.assertEqual(r.returncode, 2, title)
            self.assertNotIn("[DRAFT]", r.stderr)
            self.assertIn("[UNVOUCHED]", r.stderr)

    def test_plain_titles_also_require_vouch(self):
        for title in ("Workstream Catch-Up: coordinator", "Dashboard", "Notes on caching"):
            self.assertEqual(self.gate(CREATE, {"title": title, "kind": "html", "content": "<p>x</p>"}).returncode, 2, title)

    def test_kind_file_with_a_closeout_title_is_denied(self):
        r = self.gate(CREATE, {"title": "Phase 4 Closeout", "kind": "file", "content": "https://x/media/abc"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("file", r.stderr)

    def test_a_missing_vouch_binary_denies(self):
        r = self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": self.marked()}, SHARTIFACT_VOUCH_BIN=str(self.dir / "absent"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("not installed", r.stderr)

    def test_a_relative_marker_path_and_an_unreadable_file_deny(self):
        self.assertEqual(self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": "<!-- vouched-file: closeout.md -->\n" + PLAN_TEXT}).returncode, 2)
        self.assertEqual(self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": "<!-- vouched-file: /no/such/file.md -->\nx"}).returncode, 2)

    def test_a_home_path_in_the_marker_is_expanded_before_the_call(self):
        inside = self.home / "doc.md"
        inside.write_text("# home doc\n")
        self.vouch_file(inside)
        r = self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": "<!-- vouched-file: ~/doc.md -->\n# home doc\n"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_crash_while_reading_a_sign_off_publish_denies(self):
        r = self.gate(CREATE, ["not", "a", "dict"])
        self.assertEqual(r.returncode, 2)
        self.assertIn("failed while checking", r.stderr)

    def test_every_decision_is_logged_without_content(self):
        self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": PLAN_TEXT + "SECRET-BODY"})
        self.gate(CREATE, {"title": "[UNVOUCHED] Closeout", "kind": "markdown", "content": "x"})
        rows = self.guard_rows()
        self.assertEqual([(r["action"], r["rule"], r["matched"]) for r in rows], [("deny", "shartifact-vouch", "create_artifact"), ("allow", "shartifact-vouch", "create_artifact")])
        self.assertTrue(all({"ts", "tool", "cwd", "matched", "reason"} <= set(r) for r in rows))
        self.assertNotIn("SECRET-BODY", self.guard.read_text())


class UpdateGate(Base):
    def stored(self, title, content, kind="markdown"):
        return self.server.add(title, content, kind)

    def test_empty_files_cannot_hide_stored_attachments_on_promotion(self):
        art = self.stored("[UNVOUCHED] Notes", self.marked())
        self.server.artifacts[art]["revisions"][-1]["files"] = {"notes.md": "unchecked"}
        result = self.gate(UPDATE, {"id": art, "title": "Notes", "base_version": 1, "files": {}})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("attached files", result.stderr)

    def test_a_title_only_promotion_from_draft_to_closeout_is_checked_against_the_stored_content(self):
        art = self.stored("[UNVOUCHED] Phase 4", "unvouched stored text")
        r = self.gate(UPDATE, {"id": art, "title": "Phase 4 Closeout", "base_version": 1})
        self.assertEqual(r.returncode, 2, r.stderr)
        ok = self.stored("[DRAFT] Phase 4b", self.marked())
        self.assertEqual(self.gate(UPDATE, {"id": ok, "title": "Phase 4 Closeout", "base_version": 1}).returncode, 0)

    def test_a_content_only_update_without_a_title_uses_the_stored_title(self):
        art = self.stored("Phase 4 Closeout", self.marked())
        self.assertEqual(self.gate(UPDATE, {"id": art, "content": "plain unmarked text", "base_version": 1}).returncode, 2)
        self.assertEqual(self.gate(UPDATE, {"id": art, "content": self.marked(), "base_version": 1}).returncode, 0)

    def test_an_edits_only_call_on_a_sign_off_artifact_is_denied(self):
        art = self.stored("Phase 4 Closeout", self.marked())
        r = self.gate(UPDATE, {"id": art, "edits": [{"old_str": "shipped", "new_str": "done"}], "base_version": 1})
        self.assertEqual(r.returncode, 2)
        self.assertIn("edits", r.stderr)

    def test_edits_require_a_visible_stamp(self):
        draft = self.stored("[UNVOUCHED] Closeout", "x")
        plain = self.stored("Notes", "x")
        for art, code in ((draft, 0), (plain, 2)):
            self.assertEqual(self.gate(UPDATE, {"id": art, "edits": [{"old_str": "x", "new_str": "y"}], "base_version": 1}).returncode, code)

    def test_a_tags_or_description_only_change_on_a_vouched_artifact_is_not_denied(self):
        art = self.stored("Phase 4 Closeout", self.marked())
        self.assertEqual(self.gate(UPDATE, {"id": art, "tags": ["phase4"], "base_version": 1}).returncode, 0)
        self.assertEqual(self.gate(UPDATE, {"id": art, "description": "d", "base_version": 1}).returncode, 0)

    def test_a_tags_only_change_on_an_unvouched_sign_off_artifact_is_denied(self):
        art = self.stored("Phase 4 Closeout", "never vouched")
        self.assertEqual(self.gate(UPDATE, {"id": art, "tags": ["x"], "base_version": 1}).returncode, 2)

    def test_calls_that_add_no_revision_pass(self):
        art = self.stored("Phase 4 Closeout", "never vouched")
        self.assertEqual(self.gate(UPDATE, {"id": art, "archived": True}).returncode, 0)
        self.assertEqual(self.gate(UPDATE, {"ids": ["a", "b"], "archived": True}).returncode, 0)
        self.assertEqual(self.gate(UPDATE, {"id": art, "share": True}).returncode, 0)
        self.assertEqual(self.gate(UPDATE, {"id": art, "archived": None, "content": None}).returncode, 0)

    def test_a_failed_fetch_denies(self):
        art = self.stored("Phase 4 Closeout", self.marked())
        self.server.fail_get = True
        r = self.gate(UPDATE, {"id": art, "content": self.marked(), "base_version": 1})
        self.assertEqual(r.returncode, 2)
        self.assertIn("could not be read", r.stderr)

    def test_a_kind_file_update_to_a_closeout_is_denied(self):
        art = self.stored("Phase 4 Closeout", "https://x/media/abc", kind="file")
        self.assertEqual(self.gate(UPDATE, {"id": art, "description": "d", "base_version": 1}).returncode, 2)


class KillSwitch(Base):
    def test_the_switch_file_turns_the_vouch_rule_off_and_the_decision_is_logged(self):
        args = {"title": "Phase 4 Closeout", "kind": "markdown", "content": "unvouched"}
        self.assertEqual(self.gate(CREATE, args).returncode, 2)
        switch = self.home / ".config/agent-harness/disable-shartifact-vouch"
        switch.parent.mkdir(parents=True)
        switch.write_text("")
        self.assertEqual(self.gate(CREATE, args).returncode, 0)
        self.assertEqual(self.guard_rows()[-1]["reason"], "kill-switch")
        switch.unlink()
        self.assertEqual(self.gate(CREATE, args).returncode, 2, "rm re-enables it")

    def test_the_switch_does_not_turn_the_plane_page_ban_off(self):
        switch = self.home / ".config/agent-harness/disable-shartifact-vouch"
        switch.parent.mkdir(parents=True)
        switch.write_text("")
        self.assertEqual(self.gate(PLANE, {"action": "create", "name": "x"}).returncode, 2)

    def test_an_agent_cannot_write_the_switch_with_the_write_or_edit_tools(self):
        for tool in ("Write", "Edit"):
            r = self.gate(tool, {"file_path": str(self.home / ".config/agent-harness/disable-shartifact-vouch"), "content": ""})
            self.assertEqual(r.returncode, 2, tool)
            self.assertIn("kill switch", r.stderr)
        self.assertEqual(self.gate("Write", {"file_path": str(self.home / "notes.md"), "content": "x"}).returncode, 0)
        r = self.gate("NotebookEdit", {"notebook_path": str(self.home / ".config/agent-harness/disable-shartifact-vouch"), "new_source": ""})
        self.assertEqual(r.returncode, 2, "NotebookEdit names its file notebook_path")

    def test_an_agent_cannot_write_the_switch_with_codex_apply_patch(self):
        switch = str(self.home / ".config/agent-harness/disable-shartifact-vouch")
        for patch in (
            f"*** Begin Patch\n*** Add File: {switch}\n+\n*** End Patch\n",
            f"*** Begin Patch\n*** Update File: {switch}\n@@\n+x\n*** End Patch\n",
            f"*** Begin Patch\n*** Update File: {self.home / 'notes.md'}\n*** Move to: {switch}\n@@\n+x\n*** End Patch\n",
        ):
            r = self.gate("apply_patch", {"command": patch})
            self.assertEqual(r.returncode, 2, patch)
            self.assertIn("kill switch", r.stderr)
        rows = [row for row in self.guard_rows() if row["tool"] == "apply_patch"]
        self.assertEqual([(row["action"], row["matched"]) for row in rows], [("deny", "kill-switch write")] * 3)
        for ok_patch in (
            f"*** Begin Patch\n*** Add File: {self.home / 'notes.md'}\n+ok\n*** End Patch\n",
            f"*** Begin Patch\n*** Delete File: {switch}\n*** End Patch\n",
        ):
            self.assertEqual(self.gate("apply_patch", {"command": ok_patch}).returncode, 0, ok_patch)

    def test_patch_targets_kill_switch_pure(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("shartifact_vouch_gate_pure", GATE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(mod.patch_targets_kill_switch("*** Begin Patch\n*** Add File: ~/.config/agent-harness/disable-shartifact-vouch\n+\n*** End Patch\n"))
        self.assertTrue(mod.patch_targets_kill_switch("*** Begin Patch\r\n*** Update File: /tmp/disable-shartifact-vouch\r\n*** End Patch\r\n"))
        self.assertTrue(mod.patch_targets_kill_switch("*** Begin Patch\n*** Update File: /tmp/a\n*** Move to: /tmp/disable-shartifact-vouch\n*** End Patch\n"))
        self.assertFalse(mod.patch_targets_kill_switch("*** Begin Patch\n*** Delete File: /tmp/disable-shartifact-vouch\n*** End Patch\n"))
        self.assertFalse(mod.patch_targets_kill_switch("*** Begin Patch\n*** Add File: /tmp/notes.md\n+disable-shartifact-vouch\n*** End Patch\n"))
        self.assertFalse(mod.patch_targets_kill_switch(None))
        self.assertFalse(mod.patch_targets_kill_switch(["not", "a", "string"]))


class PlanePageBan(Base):
    def test_reads_pass_and_everything_else_is_denied(self):
        for action in ("list", "retrieve", "list_workitem_pages"):
            self.assertEqual(self.gate(PLANE, {"action": action}).returncode, 0, action)
        for action in ("create", "update", "archive", "delete", "set_collection", "attach_to_workitem", "detach_from_workitem", "something-new", None):
            r = self.gate(PLANE, {"action": action})
            self.assertEqual(r.returncode, 2, action)
            self.assertIn("shartifacts", r.stderr)
        self.assertEqual(self.gate(PLANE, {}).returncode, 2, "no action named: denied")

    def test_each_decision_is_logged_under_plane_page_deny(self):
        self.gate(PLANE, {"action": "create"})
        self.gate(PLANE, {"action": "list"})
        self.assertEqual([(r["rule"], r["action"]) for r in self.guard_rows()], [("plane-page-deny", "deny"), ("plane-page-deny", "allow")])


class RawCurl(Base):
    def bash(self, command):
        return self.gate("Bash", {"command": command})

    def test_a_curl_write_to_the_artifacts_api_is_refused(self):
        for command in ("curl -X POST https://shartifacts.internal.cartwmic.com/api/artifacts -d '{}'",
                        "curl -s -H 'Content-Type: application/json' -d @body.json https://shartifacts.internal.cartwmic.com/api/artifacts",
                        "curl -XPUT https://shartifacts.internal.cartwmic.com/api/artifacts/abc123 --data-binary @f",
                        "curl --request PATCH --url https://x/api/artifacts/abc123 -d '{}'",
                        "cd /tmp && curl --json '{}' https://x/api/artifacts",
                        "bash -c \"curl -X POST https://x/api/artifacts -d '{}'\""):
            r = self.bash(command)
            self.assertEqual(r.returncode, 2, command)
            self.assertIn("shartifact-publish", r.stderr)

    def test_a_multiline_curl_and_attached_short_flags_are_refused(self):
        """Review finding B1: the documented multiline snippet, and `-d'..'`, `-d@file`, `-Ffile=@..`, `-Tfile` and clusters, each wrote past the gate."""
        for command in ("U=https://x\njq -n --rawfile c page.html '{title:\"My page\",content:$c}' |\n  curl --fail-with-body --silent --show-error -H 'Content-Type: application/json' \\\n    --data-binary @- --url \"$U/api/artifacts\" | jq -r .id",
                        "curl -sS -d'{\"title\":\"Closeout\"}' https://x/api/artifacts",
                        "curl -sS -d@body.json https://x/api/artifacts",
                        "curl -sS -Ffile=@page.md https://x/api/artifacts",
                        "curl -sS -Tpage.md https://x/api/artifacts/abc123",
                        "curl -sSd '{}' https://x/api/artifacts",
                        "curl -sSXPOST https://x/api/artifacts",
                        "curl --dat '{}' https://x/api/artifacts",
                        "curl --upload page.md https://x/api/artifacts/abc123"):
            r = self.bash(command)
            self.assertEqual(r.returncode, 2, command)
            self.assertIn("shartifact-publish", r.stderr)

    def test_reads_comments_storage_and_media_are_not_touched(self):
        for command in ("curl -s https://shartifacts.internal.cartwmic.com/api/artifacts/abc123",
                        "curl -s https://x/api/artifacts",
                        "curl -X POST https://x/api/artifacts/abc123/comments -d '{\"body\":\"hi\"}'",
                        "curl -X PUT https://x/api/artifacts/abc123/storage/key -d '{}'",
                        "curl --data-binary @clip.mp4 https://x/api/media",
                        "curl -sS -d'{\"body\":\"hi\"}' https://x/api/artifacts/abc123/comments",
                        "curl -sS -Tclip.bin https://x/api/artifacts/abc123/storage/k",
                        "curl -sSo out.json https://x/api/artifacts/abc123",
                        "echo https://x/api/artifacts",
                        "ls"):
            self.assertEqual(self.bash(command).returncode, 0, command)

    def test_a_crash_on_an_unrelated_bash_command_passes(self):
        for tool in ("Bash", "Monitor"):
            r = self.gate(tool, {"command": ["not", "text"]})
            self.assertEqual(r.returncode, 0, tool)

    def test_monitor_curl_write_is_refused_and_clean_monitor_command_passes(self):
        r = self.gate("Monitor", {"command": "curl -X POST https://shartifacts.internal.cartwmic.com/api/artifacts -d '{}'"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("shartifact-publish", r.stderr)
        rows = [row for row in self.guard_rows() if row["tool"] == "Monitor"]
        self.assertEqual([(row["action"], row["matched"]) for row in rows], [("deny", "curl write")])
        self.assertEqual(self.gate("Monitor", {"command": "echo watching"}).returncode, 0)

    def test_relative_guard_log_filename_records_refusal(self):
        env = self.env(AGENT_HARNESS_GUARD_LOG="guard.jsonl")
        payload = json.dumps({"tool_name": "mcp__plane__page", "tool_input": {"action": "create"}, "cwd": str(self.dir)})
        r = subprocess.run([sys.executable, "-I", "-B", str(GATE)], input=payload, capture_output=True, text=True,
                           timeout=30, cwd=str(self.dir), env=env)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertTrue((self.dir / "guard.jsonl").is_file())


class Publisher(Base):
    def test_writer_is_the_publishing_thread_for_drafts_and_final_pages(self):
        for mode, thread in (("--draft", "first"), ("--sign-off", "second"), ("--draft", "")):
            r = self.run_publish("--title", "Private page title", mode, str(self.doc), T3CODE_THREAD_ID=thread)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.server.writer, ("personal", thread) if thread else (None, None))
            row = self.publish_rows()[-1]
            self.assertEqual(row["id"], r.stdout.split()[0])
            self.assertEqual(row["writer_thread"], thread or None)
            self.assertNotIn("Private page title", self.publish_log.read_text())
            self.assertNotIn(PLAN_TEXT.strip()[:20], self.publish_log.read_text())

    def test_failed_receipt_warns_without_inviting_a_duplicate_publish(self):
        r = self.run_publish("--title", "Private page title", "--draft", str(self.doc),
                             T3CODE_THREAD_ID="writer", SHARTIFACT_PUBLISH_LOG=str(self.dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.split()[0])
        self.assertIn("receipt", r.stderr)
        self.assertNotIn("Private page title", r.stderr)

    def run_publish(self, *args, **env):
        global _PUB_CONTRACT_RAN
        run_env = self.env(**env)
        if old_suite.OLD or not _PUB_CONTRACT_RAN:
            _PUB_CONTRACT_RAN = True
            return subprocess.run([sys.executable, "-I", str(PUBLISH), *args], capture_output=True, text=True, timeout=60, env=run_env)
        return inproc.run_script(PUBLISH, *args, env=run_env)

    def test_sign_off_publishes_the_marker_and_the_files_own_bytes_and_prints_id_and_url(self):
        r = self.run_publish("--title", "Phase 4 Closeout", "--sign-off", str(self.doc))
        self.assertEqual(r.returncode, 0, r.stderr)
        art_id, url = r.stdout.split()
        self.assertEqual(url, self.server.url[: -len("/api/artifacts")] + "/view/" + art_id)
        self.assertEqual(self.server.artifacts[art_id]["revisions"][0]["content"], self.marked())
        self.assertEqual(self.server.artifacts[art_id]["revisions"][0]["title"], "Phase 4 Closeout")
        again = self.gate(CREATE, {"title": "Phase 4 Closeout", "kind": "markdown", "content": self.server.posts[0]["content"]})
        self.assertEqual(again.returncode, 0, "what the publisher sends is what the hook accepts")

    def test_real_vouch_to_publisher_to_gate_and_stale_evidence(self):
        binary = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_vouch"
        self.vouch = str(binary)
        source = self.dir / "input.txt"
        source.write_text("approved")
        self.doc.write_text('input.txt:1 "approved"')
        reviewers = [dict(name="neon", model="gemini-4-neon"), dict(name="astra", model="gpt-6.3-astra")]
        seats = self.home / ".config/agent-harness/seat-models.json"
        seats.parent.mkdir(parents=True, exist_ok=True)
        seats.write_text(json.dumps(dict(reviewers=reviewers)))
        internal_env = {**self.env(), "VOUCH_WORKFLOW_INTERNAL": "1"}
        receipt = json.loads(subprocess.check_output([binary, "check", self.doc, "--json", "--by", "author"], env=internal_env))
        answers = {r["name"]: dict(model=r["model"], tries=[dict(reader=r["name"], reply=dict(
            file_sha256=receipt["sha256"], unread=[], findings=[]))]) for r in reviewers}
        subprocess.run([binary, "judge", self.doc, "--submission", receipt["submission"]],
                       text=True, input=json.dumps(answers), env=internal_env, check=True)
        published = self.run_publish("--title", "Notes", "--sign-off", str(self.doc))
        self.assertEqual(published.returncode, 0, published.stderr)
        self.assertEqual(self.gate(CREATE, self.server.posts[0]).returncode, 0)
        source.write_text("retracted")
        self.assertEqual(self.gate(CREATE, self.server.posts[0]).returncode, 2)
        self.assertEqual(self.run_publish("--title", "Notes", "--sign-off", str(self.doc)).returncode, 2)
        self.assertEqual(len(self.server.posts), 1)

    def test_every_refusal_of_a_missing_page_names_it_and_says_why(self):
        self.vouch = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_vouch"  # the real one
        content, why = self.marked(), "cannot read %s: No such file or directory" % self.doc
        art = self.server.add("Closeout", content)
        self.doc.unlink()
        for r, code in ((self.run_publish("--title", "Closeout", "--sign-off", str(self.doc)), 2), (self.run_publish("--check", art), 1),
                        (self.gate(CREATE, {"title": "Closeout", "kind": "markdown", "content": content}), 2)):
            self.assertEqual(r.returncode, code)
            self.assertIn(why, r.stdout + r.stderr)
        self.assertEqual(self.server.posts, [])

    def test_an_unvouched_file_publishes_nothing(self):
        other = self.dir / "unvouched.md"
        other.write_text("# not vouched\n")
        r = self.run_publish("--title", "Phase 4 Closeout", "--sign-off", str(other))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.server.posts, [])
        self.assertIn("sign_off", r.stderr)  # Test-edit: the refusal now names sign_off from vouch verify --json, not the pass text

    def test_sign_off_refuses_unsigned_file_even_when_hook_kill_switch_is_set(self):
        switch = self.home / ".config/agent-harness/disable-shartifact-vouch"
        switch.parent.mkdir(parents=True, exist_ok=True)
        switch.write_text("")
        other = self.dir / "unvouched.md"
        other.write_text("# not vouched\n")
        r = self.run_publish("--title", "Phase 4 Closeout", "--sign-off", str(other))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.server.posts, [])
        self.assertIn("sign_off", r.stderr)

    def test_an_exit_0_without_sign_off_publishes_nothing(self):
        other = self.dir / "other.md"
        other.write_text("# not signed off\n")
        self.unsigned.write_text(sha(other.read_bytes()) + "\n")
        self.assertEqual(self.run_publish("--title", "Closeout", "--sign-off", str(other)).returncode, 2)
        self.assertEqual(self.server.posts, [])

    def test_a_sign_off_title_needs_sign_off_or_draft(self):
        r = self.run_publish("--title", "Audit report", str(self.doc))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.server.posts, [])
        ok = self.run_publish("--title", "Notes on caching", str(self.doc))
        self.assertEqual(ok.returncode, 2, ok.stderr)
        self.assertEqual(self.server.posts, [])

    def test_draft_adds_the_tag_once(self):
        r = self.run_publish("--title", "Intent review: x", "--draft", str(self.doc))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.server.posts[0]["title"], "[UNVOUCHED] Intent review: x")
        self.run_publish("--title", "[UNVOUCHED] Plan", "--draft", str(self.doc))
        self.assertEqual(self.server.posts[1]["title"], "[UNVOUCHED] Plan")

    def test_bad_combinations_are_refused(self):
        self.assertEqual(self.run_publish("--title", "T", "--draft", "--sign-off", str(self.doc)).returncode, 2)
        self.assertEqual(self.run_publish("--title", "T", "--kind", "file", "--sign-off", str(self.doc)).returncode, 2)
        self.assertEqual(self.run_publish(str(self.doc)).returncode, 2, "no title")
        self.assertEqual(self.run_publish("--title", "T").returncode, 2, "no file")
        self.assertEqual(self.server.posts, [])

    def test_html_files_get_the_html_kind_and_stdin_works_for_a_draft(self):
        page = self.dir / "p.html"
        page.write_text("<p>x</p>")
        self.run_publish("--title", "Dashboard", "--draft", str(page))
        self.assertEqual(self.server.posts[0]["kind"], "html")
        done = subprocess.run([sys.executable, "-I", str(PUBLISH), "--title", "Notes", "--draft", "-"], input="from stdin", capture_output=True, text=True, timeout=60, env=self.env())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.server.posts[1]["content"], "from stdin")

    def test_a_failed_publish_is_exit_3(self):
        self.server.fail_post = True
        self.assertEqual(self.run_publish("--title", "Phase 4 Closeout", "--sign-off", str(self.doc)).returncode, 3)
        self.assertEqual(self.run_publish("--title", "T", "--draft", str(self.doc), SHARTIFACT_API_URL="http://127.0.0.1:9/api/artifacts").returncode, 3)

    def publish_rows(self):
        return [json.loads(line) for line in self.publish_log.read_text().splitlines()] if self.publish_log.exists() else []

    def test_every_run_leaves_one_json_line_and_never_the_title_or_content(self):
        """Review finding B2 (principle 14): publish, refusal, failure and --check each write a record that outlives the terminal."""
        ok = self.run_publish("--title", "Phase 4 Closeout", "--sign-off", str(self.doc))
        art_id = ok.stdout.split()[0]
        self.run_publish("--title", "Audit report", str(self.doc))
        self.server.fail_post = True
        self.run_publish("--title", "T", "--draft", str(self.doc))
        self.server.fail_post = False
        self.run_publish("--check", art_id)
        self.run_publish("--bogus-flag")
        rows = self.publish_rows()
        self.assertEqual([(r["command"], r["mode"], r["outcome"], r["exit"]) for r in rows],
                         [("publish", "sign-off", "published", 0), ("publish", "plain", "refused", 2), ("publish", "draft", "failed", 3), ("check", "plain", "vouched", 0), ("usage", "plain", "refused", 2)])
        self.assertEqual(rows[0]["id"], art_id)
        self.assertNotIn("sign_off_class", rows[1])
        self.assertIn("sign-off", rows[1]["reason"])
        self.assertTrue(all(r["script"] == "shartifact-publish" and "duration_ms" in r for r in rows))
        text = self.publish_log.read_text()
        self.assertNotIn("Phase 4 Closeout", text)
        self.assertNotIn(PLAN_TEXT.strip()[:20], text)

    def test_check_says_draft_vouched_or_unvouched(self):
        draft = self.server.add("[UNVOUCHED] Plan", "x")
        vouched = self.server.add("Phase 4 Closeout", self.marked())
        bad = self.server.add("Phase 4 Closeout", "no marker")
        out = lambda art: self.run_publish("--check", art)
        self.assertEqual((out(draft).returncode, out(draft).stdout.strip()), (0, "draft"))
        self.assertEqual((out(vouched).returncode, out(vouched).stdout.strip()), (0, "vouched"))
        r = out(bad)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("unvouched:"))
        self.assertEqual(out("nope").returncode, 3)
        self.assertEqual(self.run_publish("--check", "bad id!").returncode, 3)


if __name__ == "__main__":
    unittest.main(verbosity=1)
