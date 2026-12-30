"""standing.py inputs: what the daily check reads, at its command line on a made-up T3 store: the owner's messages and the answers to them, and no other talk.

Run: python3 tests/auditing-obligations/test_standing_threads.py
"""
import support  # first: keeps every run out of the real log and the real HOME
import datetime
import json
import os
import shlex
import subprocess
import unittest
from pathlib import Path

import test_standing as world  # its store and clock; imported whole, so its tests do not run again here


class OwnerSide(unittest.TestCase):
    def setUp(self):
        self.w = world.World()
        self.w.thread("t-main", "Main", json.dumps({"createdBy": "user"}))

    def at(self, minutes, k=0):
        """A time in the window of run k."""
        return world.iso(self.w.window(k)[0] + datetime.timedelta(minutes=minutes))

    def owner(self, minutes, text, thread="t-main", run=None, **kw):
        self.w.msg(self.at(minutes), thread, text, run=run, **kw)

    def agent(self, minutes, text, thread="t-main", run=None, **kw):
        self.w.msg(self.at(minutes), thread, text, by="agent", run=run, **kw)

    def answer(self, minutes, text, thread="t-main", run=None):
        self.agent(minutes, text, thread, run, role="assistant")

    def read(self, info):
        """{thread: [(author, text)]} as the files of a run hold it."""
        files = {r["thread_id"]: json.loads(Path(r["file"]).read_text()) for r in world.tsv_rows(Path(info["out"]) / "THREADS.tsv")}
        self.assertEqual(sorted(p.name for p in (Path(info["out"]) / "threads").iterdir()), sorted(f"{world.standing.safe(t)}.json" for t in files))
        return {t: [(m["author"], m["text"]) for m in f["messages"]] for t, f in files.items()}

    def settled(self, k):
        """Run k, done: the next window starts where its window ends."""
        _, s, _ = self.w.cycle(k, new=[("an ask", None)], verdicts={"an ask": "DONE"})
        self.assertEqual(s.returncode, 0, s.stderr)

    def test_standalone_promise_is_read_once_without_subagent_or_t3_copies(self):
        root = self.w.t3 / "home"
        sessions = root / ".codex/sessions/2030/01/01"
        sessions.mkdir(parents=True)
        world.t3_store.add(self.w.t3, world.TABLES + "provider_threads", provider_thread_id="p", thread_id="t-main",
                           driver="codex", provider_instance_id="codex", updated_at=self.at(1),
                           payload_json=json.dumps({"nativeThreadRef": {"nativeId": "linked"}}))
        for native in ("standalone", "linked", "child"):
            events = [{"timestamp": self.at(1), "type": "session_meta", "payload": {"id": native, "source": {"subagent": {}} if native == "child" else "cli"}},
                      {"timestamp": self.at(2), "type": "event_msg", "payload": {"type": "user_message", "message": "Can you batch updates?"}},
                      {"timestamp": self.at(3), "type": "event_msg", "payload": {"type": "agent_message", "message": "From now on we reply less often."}},
                      {"timestamp": self.at(4), "type": "event_msg", "payload": {"type": "user_message", "message": "Seat: Builder. Please review this pasted brief."}},
                      {"timestamp": self.at(5), "type": "event_msg", "payload": {"type": "agent_message", "message": "I will review it."}}]
            path = sessions / f"rollout-{native}.jsonl"
            path.write_text("".join(json.dumps(event) + "\n" for event in events))
            os.utime(path, (world.N0.timestamp(), world.N0.timestamp()))
        self.owner(1, "one T3 message")
        info = self.w.inputs(0, env={"HOME": str(root)})
        self.assertIn("owner or possible owner messages: 3", info["text"])
        self.assertIn("Use standing.py capture --t3-home", info["text"])
        native = [v for k,v in self.read(info).items() if k != "t-main"]
        self.assertEqual(native, [[("cannot tell", "Can you batch updates?"), ("answer to possible owner", "From now on we reply less often."),
                                    ("cannot tell", "Seat: Builder. Please review this pasted brief."), ("answer to possible owner", "I will review it.")]])

    def test_codex_item_completed_and_pi_t3_path_exclusion(self):
        root = self.w.t3 / "home"
        codex_dir = root / ".codex/sessions/2030/01/01"
        codex_dir.mkdir(parents=True)
        codex_path = codex_dir / "rollout-v180.jsonl"
        codex_events = [
            {"timestamp": self.at(1), "type": "session_meta", "payload": {"id": "codex-v180", "source": "cli"}},
            {"timestamp": self.at(2), "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "Please check backups", "text_elements": []}]}}},
            {"timestamp": self.at(3), "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "id": "a1", "phase": "final_answer", "content": [{"type": "Text", "text": "I will check backups today."}]}}},
        ]
        codex_path.write_text("".join(json.dumps(e) + "\n" for e in codex_events))
        os.utime(codex_path, (world.N0.timestamp(), world.N0.timestamp()))
        for name, meta in (
            ("t3-replaced", {"id": "codex-old-t3", "source": "vscode", "originator": "T3 Code"}),
            ("oneshot-exec", {"id": "codex-exec", "source": "exec"}),
        ):
            p = codex_dir / f"rollout-{name}.jsonl"
            p.write_text("".join(json.dumps(e) + "\n" for e in [
                {"timestamp": self.at(1), "type": "session_meta", "payload": meta},
                {"timestamp": self.at(2), "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": f"Skip {name}", "text_elements": []}]}}},
            ]))
            os.utime(p, (world.N0.timestamp(), world.N0.timestamp()))

        claude_dir = root / ".claude/projects/proj"
        claude_dir.mkdir(parents=True)
        for name, ep, text in (
            ("sdk", "sdk-cli", "Skip sdk"),
            ("t3", "t3-code", "Skip t3 claude"),
            ("cli", "cli", "Standalone Claude ask"),
        ):
            p = claude_dir / f"{name}.jsonl"
            rows = [{"type": "user", "entrypoint": ep, "origin": {"kind": "human"}, "timestamp": self.at(2), "message": {"role": "user", "content": text}}]
            if name == "cli":
                rows.append({"type": "user", "entrypoint": ep, "origin": {"kind": "task-notification"}, "timestamp": self.at(3), "message": {"role": "user", "content": "Background task done"}})
            p.write_text("".join(json.dumps(r) + "\n" for r in rows))
            os.utime(p, (world.N0.timestamp(), world.N0.timestamp()))

        pi_dir = root / ".pi/agent/sessions/proj"
        pi_dir.mkdir(parents=True)
        pi_linked = pi_dir / "t3-linked.jsonl"
        pi_linked.write_text("".join(json.dumps(r) + "\n" for r in [
            {"type": "session", "version": 3, "id": "pi-linked-id"},
            {"type": "message", "timestamp": self.at(2), "message": {"role": "user", "content": [{"type": "text", "text": "Skip T3 Pi"}]}},
        ]))
        os.utime(pi_linked, (world.N0.timestamp(), world.N0.timestamp()))
        world.t3_store.add(self.w.t3, world.TABLES + "provider_threads", provider_thread_id="p-pi", thread_id="t-main",
                           driver="pi", provider_instance_id="pi", updated_at=self.at(1),
                           payload_json=json.dumps({"nativeThreadRef": {"nativeId": str(pi_linked)}}))
        pi_solo = pi_dir / "standalone.jsonl"
        pi_solo.write_text("".join(json.dumps(r) + "\n" for r in [
            {"type": "session", "version": 3, "id": "pi-solo-id"},
            {"type": "message", "timestamp": self.at(2), "message": {"role": "user", "content": [{"type": "text", "text": "Standalone Pi ask"}]}},
            {"type": "message", "timestamp": self.at(3), "message": {"role": "assistant", "content": [{"type": "text", "text": "I will handle Pi."}]}},
        ]))
        os.utime(pi_solo, (world.N0.timestamp(), world.N0.timestamp()))

        self.owner(1, "one T3 message")
        info = self.w.inputs(0, env={"HOME": str(root)})
        got = sorted(v for k, v in self.read(info).items() if k != "t-main")
        self.assertEqual(got, sorted([
            [("cannot tell", "Please check backups"), ("answer to possible owner", "I will check backups today.")],
            [("cannot tell", "Standalone Claude ask")],
            [("cannot tell", "Standalone Pi ask"), ("answer to possible owner", "I will handle Pi.")],
        ]))

    def test_only_new_unread_lines_are_reported_after_settlement(self):
        root = self.w.t3 / "home"
        env = {"HOME": str(root)}
        path = root / ".cursor/projects/project/agent-transcripts/sample.jsonl"
        path.parent.mkdir(parents=True)
        for k, damaged in enumerate((True, False, True)):
            with path.open("a") as stream:
                if damaged:
                    print("broken", file=stream)
                print(json.dumps({"role": "user", "message": {"content": "Another question"}}), file=stream)
            stamp = (world.N0 + k * world.DAY).timestamp() - 10
            os.utime(path, (stamp, stamp))
            self.owner(2, "check", run=str(k))
            out = self.w.inputs(k, env=env)["out"]
            self.assertEqual((Path(out) / "NOT-READ.txt").read_text(),
                             "1 unread standalone records or headers\n" if damaged else "")
            self.assertEqual(world.stand("settle", "--empty", "--out", out, "--now", self.w.day(k), env=env).returncode, 0)

    def test_standalone_untimed_append_and_unread_header(self):
        root = self.w.t3 / "home"
        env = {"HOME": str(root)}
        path = root / ".cursor/projects/project/agent-transcripts/sample.jsonl"
        path.parent.mkdir(parents=True)
        for k, word in enumerate(("Coordinator, can you follow up?", "Only this new turn")):
            with path.open("a") as f:
                f.write(json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": word}]}}) + "\n")
            stamp = (world.N0 + k * world.DAY).timestamp() - 10
            os.utime(path, (stamp, stamp))
            self.owner(2, "check", run=str(k))
            info = self.w.inputs(k, env=env)
            self.assertEqual([v for t,v in self.read(info).items() if t != "t-main"], [[("cannot tell", word)]])
            settled = world.stand("settle", "--empty", "--out", info["out"], "--now", self.w.day(k), env=env)
            self.assertEqual(settled.returncode, 0, settled.stderr)
        bad = root / ".codex/sessions/2030/01/01/rollout-bad.jsonl"
        bad.parent.mkdir(parents=True)
        bad.write_text("broken\n")
        os.utime(bad, (stamp+100, stamp+100))
        unread = self.w.inputs(2, env=env)
        self.assertTrue(unread["wake"])
        self.assertIn("unread", (Path(unread["out"]) / "NOT-READ.txt").read_text())

    def test_untimed_correction_preserves_prior_file_time(self):
        root = self.w.t3 / "home"
        env = {"HOME": str(root)}
        path = root / ".cursor/projects/project/agent-transcripts/sample.jsonl"
        path.parent.mkdir(parents=True)
        for k, turns in enumerate(([("user", "Fix exports"), ("assistant", "I will fix exports")],
                                   [("assistant", "Correction: exports still fail")])):
            with path.open("a") as stream:
                for role, text in turns:
                    print(json.dumps({"role": role, "message": {"content": [{"type": "text", "text": text}]}}), file=stream)
            stamp = (world.N0 + k * world.DAY).timestamp() - 10
            os.utime(path, (stamp, stamp))
            self.owner(2, "check", run=str(k))
            out = self.w.inputs(k, env=env)["out"]
            source, = (Path(out) / "threads").glob("standalone-*.json")
            if not k:
                first = json.loads(source.read_text())["messages"][-1]
                self.assertEqual(world.stand("settle", "--empty", "--out", out, "--now", self.w.day(k), env=env).returncode, 0)
        result = world.stand("earlier", "--out", out, str(source), "3", "fix exports", "--t3-home", str(self.w.t3), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        earlier = json.loads(result.stdout)["earlier"]
        self.assertEqual(earlier["text"], first["text"])
        self.assertEqual(earlier["time"], first["time"])

    def test_standalone_chats_wake_the_reader_without_a_t3_message(self):
        root = self.w.t3 / "home"
        records = {
            ".pi/agent/sessions/project/time_pi.jsonl": [{"type": "session", "version": 3, "id": "pi"}],
            ".claude/projects/project/claude.jsonl": [],
            ".cursor/projects/project/agent-transcripts/cursor/cursor.jsonl": [],
            ".gemini/antigravity/brain/agy/.system_generated/logs/transcript.jsonl": [],
        }
        for name, entries in records.items():
            path = root / name
            path.parent.mkdir(parents=True)
            for n, (role, text) in enumerate((("user", "Please batch updates"), ("assistant", "I will batch them.")), 1):
                message = {"role": role, "content": [{"type": "text", "text": text}]}
                if name.startswith(".gemini"):
                    entries.append({"step_index": n, "created_at": self.at(n), "type": "PLANNER_RESPONSE",
                                    "source": "USER_EXPLICIT" if n == 1 else "MODEL", "content": text})
                else:
                    entries.append({"type": role if name.startswith(".claude") else "message", "timestamp": self.at(n),
                                    "role": role, "message": message})
            path.write_text("".join(json.dumps(event) + "\n" for event in entries))
            os.utime(path, (world.N0.timestamp(), world.N0.timestamp()))
        pages = support.page_server(self, {}, {})
        result = self.w.inputs(0, env={"HOME": str(root), "SHARTIFACTS_URL": pages})
        self.assertTrue(result["wake"])
        got = self.read(result)
        self.assertEqual(len(got), 4)
        self.assertEqual({tid.split("-")[1] for tid in got}, {"pi", "claude", "cursor", "antigravity"})
        for exchange in got.values():
            self.assertEqual([text for _, text in exchange], ["Please batch updates", "I will batch them."])

    def test_forked_pi_session_skips_inherited_entries_from_parent(self):
        root = self.w.t3 / "home"
        pi_dir = root / ".pi/agent/sessions/proj"
        pi_dir.mkdir(parents=True)
        parent = pi_dir / "parent.jsonl"
        parent_rows = [
            {"type": "session", "version": 3, "id": "pi-parent"},
            {"type": "message", "id": "e1", "timestamp": self.at(1), "message": {"role": "user", "content": [{"type": "text", "text": "Fix the timer"}]}},
            {"type": "message", "id": "e2", "timestamp": self.at(2), "message": {"role": "assistant", "content": [{"type": "text", "text": "I will fix the timer."}]}},
        ]
        parent.write_text("".join(json.dumps(r) + "\n" for r in parent_rows))
        os.utime(parent, (world.N0.timestamp(), world.N0.timestamp()))
        fork = pi_dir / "fork.jsonl"
        fork_rows = [
            {"type": "session", "version": 3, "id": "pi-fork", "parentSession": str(parent)},
            *parent_rows[1:],
            {"type": "message", "id": "e3", "timestamp": self.at(3), "message": {"role": "user", "content": [{"type": "text", "text": "Also check logs"}]}},
            {"type": "message", "id": "e4", "timestamp": self.at(4), "message": {"role": "assistant", "content": [{"type": "text", "text": "I will check logs."}]}},
        ]
        fork.write_text("".join(json.dumps(r) + "\n" for r in fork_rows))
        os.utime(fork, (world.N0.timestamp(), world.N0.timestamp()))
        pages = support.page_server(self, {}, {})
        result = self.w.inputs(0, env={"HOME": str(root), "SHARTIFACTS_URL": pages})
        self.assertTrue(result["wake"])
        exchanges = sorted(self.read(result).values())
        self.assertEqual(exchanges, sorted([
            [("cannot tell", "Fix the timer"), ("answer to possible owner", "I will fix the timer.")],
            [("cannot tell", "Also check logs"), ("answer to possible owner", "I will check logs.")],
        ]))

    def test_antigravity_cutoff_and_cli_automatic_return_guard(self):
        root = self.w.t3 / "home"
        pages = support.page_server(self, {}, {})

        def write_agy(folder, uuid, entries):
            p = root / f".gemini/{folder}/brain/{uuid}/.system_generated/logs/transcript.jsonl"
            p.parent.mkdir(parents=True)
            p.write_text("".join(json.dumps(e) + "\n" for e in entries))
            os.utime(p, (world.N0.timestamp(), world.N0.timestamp()))

        # Pre-cutoff chat (began 2026-12-29) must be skipped even with a 2030 mtime and a 2030 follow-up.
        write_agy("antigravity-cli", "old-auto", [
            {"step_index": 1, "created_at": "2026-12-29T21:53:41Z", "type": "USER", "source": "USER_EXPLICIT", "content": "Old run"},
            {"step_index": 2, "created_at": self.at(2), "type": "USER", "source": "USER_EXPLICIT", "content": "Later touch"},
        ])
        # Post-cutoff IDE chat must be read.
        write_agy("antigravity-ide", "ide-chat", [
            {"step_index": 1, "created_at": self.at(1), "type": "USER", "source": "USER_EXPLICIT", "content": "Check IDE promise"},
            {"step_index": 2, "created_at": self.at(2), "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "I will check it."},
        ])
        # Post-cutoff CLI chat with an automated-run marker must be reported as skipped, not read as owner chat.
        write_agy("antigravity-cli", "auto-returned", [
            {"step_index": 1, "created_at": self.at(1), "type": "USER", "source": "USER_EXPLICIT",
             "content": "Local hook verification. Make two independent calls."},
        ])
        result = self.w.inputs(0, env={"HOME": str(root), "SHARTIFACTS_URL": pages})
        self.assertTrue(result["wake"])
        self.assertEqual(list(self.read(result).values()), [[("cannot tell", "Check IDE promise"), ("answer to possible owner", "I will check it.")]])
        self.assertIn("1 antigravity-cli sessions skipped: automatic runs appear to have returned", (Path(result["out"]) / "NOT-READ.txt").read_text())
        self.assertIn("1 antigravity-cli sessions skipped: automatic runs appear to have returned", result["text"])

    def test_pi_automated_keeps_sessions_out_of_owner_pi_folder(self):
        root = self.w.t3 / "home"
        state = self.w.t3 / "state"
        fake_pi = self.w.t3 / "fake-pi"
        fake_pi.write_text("#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
                           "d = Path(sys.argv[sys.argv.index('--session-dir') + 1])\n"
                           "p = d / 'auto.jsonl'\n"
                           "p.write_text(json.dumps({'type':'session','version':3,'id':'auto-1'}) + '\\n' + "
                           "json.dumps({'type':'message','timestamp':os.environ['WHEN'],'message':{'role':'user','content':[{'type':'text','text':'Automated prompt'}]}}) + '\\n')\n"
                           "os.utime(p, (float(os.environ['MTIME']), float(os.environ['MTIME'])))\n"
                           "print(json.dumps(sys.argv[1:]))\n")
        fake_pi.chmod(0o755)
        launcher = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_pi-automated"
        ran = subprocess.run(["sh", str(launcher), "-p", "check"], capture_output=True, text=True, check=True,
                             env={**os.environ, "HOME": str(root), "XDG_STATE_HOME": str(state),
                                  "PI_AUTOMATED_PI_BIN": str(fake_pi), "WHEN": self.at(2), "MTIME": str(world.N0.timestamp())})
        args = json.loads(ran.stdout)
        want_dir = str(state / "agent-harness/automated-pi-sessions")
        self.assertEqual(args[:3], ["--session-dir", want_dir, "-p"])
        self.assertTrue((Path(want_dir) / "auto.jsonl").is_file())
        self.assertFalse((root / ".pi/agent/sessions").exists())
        pages = support.page_server(self, {}, {})
        result = self.w.inputs(0, env={"HOME": str(root), "SHARTIFACTS_URL": pages})
        self.assertFalse(result["wake"])

    def test_only_the_threads_the_owner_wrote_in_are_read_whatever_their_title(self):
        self.owner(1, "move the export", run="r-a")
        self.answer(2, "moved", run="r-a")
        self.owner(3, "and here", "t-lead", run="r-b")
        self.answer(4, "here too", "t-lead", run="r-b")
        for n in range(5):
            self.w.thread(f"t-agents-{n}", "Main" if n == 0 else f"Builder {n}", json.dumps({"createdBy": "agent"}))
            self.agent(5, "Seat: Builder. Own the import.", f"t-agents-{n}", run=f"r-{n}")
            self.answer(6, "on it", f"t-agents-{n}", run=f"r-{n}")
        info = self.w.inputs(0)
        self.assertEqual(self.read(info), {"t-main": [("owner", "move the export"), ("answer to the owner", "moved")], "t-lead": [("owner", "and here"), ("answer to the owner", "here too")]})
        self.assertEqual(info["counts"]["threads"], 2)

    def test_a_message_an_agent_or_a_tool_sent_into_the_thread_and_its_answer_are_not_read(self):
        self.agent(0, "Seat: Lead", run="brief")
        self.agent(1, "the build is done", run="r-1")
        self.answer(2, "noted, the build is done", run="r-1")
        self.owner(3, "what is open?", run="r-2")
        self.answer(4, "two things", run="r-2")
        self.w.msg(self.at(5), "t-main", "a card was answered", by="system", run="r-3")
        self.answer(6, "I pass it on", run="r-3")
        self.owner(7, "a notice", run="r-4", payload={"notification": {"source": {"kind": "monitor"}}})
        self.answer(8, "the notice is read", run="r-4")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "what is open?"), ("answer to the owner", "two things")]})

    def test_the_owners_outside_sign_in_is_the_owner_and_any_other_sign_in_is_not(self):
        self.agent(1, "from the voice assistant", run="r-1", sender="message:mcp:client%3Aowner-1:")
        self.answer(2, "I start it", run="r-1")
        self.agent(3, "from another outside client", run="r-2", sender="message:mcp:client%3Aother:")
        self.agent(4, "an id that only begins alike", run="r-3", sender="message:mcp:client%3Aowner-12:")
        self.assertEqual(self.w.inputs(0)["wake"], False)   # no file: no outside sign-in is the owner
        sign_in = Path.home() / ".config/agent-harness/owner-sign-in"
        sign_in.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(sign_in.unlink)
        sign_in.write_text("\n")
        self.assertEqual(self.w.inputs(0)["wake"], False)
        sign_in.write_text("owner-1\n")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "from the voice assistant"), ("answer to the owner", "I start it")]})

    def test_an_answer_belongs_to_the_last_message_of_the_owner_before_it_in_its_run(self):
        self.agent(1, "the build is done", run="r-1")
        self.answer(2, "noted", run="r-1")
        self.owner(3, "steered into the agent's run", run="r-1")
        self.owner(4, "queued behind it", run="r-2")
        self.answer(5, "to the steered one", run="r-1")
        self.answer(6, "to the queued one", run="r-2")
        self.assertEqual([text for _, text in self.read(self.w.inputs(0))["t-main"]], ["steered into the agent's run", "queued behind it", "to the steered one", "to the queued one"])

    def test_an_answer_after_the_end_of_the_window_is_read_once_when_complete(self):
        day = 24 * 60
        self.owner(day - 1, "late in the day", run="r-1")
        self.answer(day + 1, "answered the next day", run="r-1")
        self.owner(day + 2, "one more thing", run="r-1")
        self.answer(day + 3, "that too", run="r-1")
        self.assertEqual([t for _, t in self.read(self.w.inputs(0))["t-main"]], ["late in the day"])
        self.settled(0)
        self.assertEqual([t for _, t in self.read(self.w.inputs(1))["t-main"]], ["answered the next day", "one more thing", "that too"])

    def notice(self, minutes, run, of=None, text="T3: it finished"):
        """T3's own message that a helper is done; it starts a run. T3 names the run that started the helper (`of`), or for some kinds of helper and background job no run."""
        self.agent(minutes, text, run=run, payload={"delegatedCompletion": {"parentRunId": of, "generation": 1}} if of else {"notification": {"outcome": "completed"}})

    def words(self, n=0):
        return [t for _, t in self.read(self.w.inputs(n)).get("t-main", [])]

    def test_an_answer_given_after_a_helper_finished_is_read_once(self):
        for named in (True, False):
            with self.subTest(named=named):
                self.setUp()
                self.owner(1, "sort the list", run="r-1")
                self.answer(2, "a helper does it", run="r-1")
                self.notice(7, "r-2", "r-1" if named else None)
                self.answer(8, "here is the list", run="r-2")
                self.notice(9, "r-3", "r-2" if named else None)
                self.answer(10, "and its summary", run="r-3")
                self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "sort the list"), ("answer to the owner", "a helper does it"), ("answer to the owner", "here is the list"),
                                                                         ("answer to the owner", "and its summary")]})

    def test_a_helper_that_failed_and_of_which_nobody_told_the_owner_leaves_no_answer(self):
        self.owner(1, "sort the list", run="r-1")
        self.notice(7, "r-2", "r-1", "T3: it failed")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("owner", "sort the list")]})

    def test_what_a_helper_of_an_agents_run_brings_is_not_read_and_the_owners_own_helper_is(self):
        self.agent(0, "Seat: Lead", run="brief")
        self.owner(1, "sort the list", run="r-1")
        self.agent(2, "please build it", run="r-2")
        self.answer(3, "a helper builds it", run="r-2")
        self.notice(4, "r-3", "r-2")
        self.answer(5, "the build is done", run="r-3")
        self.notice(6, "r-4", "r-1")
        self.answer(7, "here is the list", run="r-4")
        self.assertEqual(self.words(), ["sort the list", "here is the list"])

    def test_a_notice_in_a_later_window_keeps_the_answer_to_the_earlier_question(self):
        day = 24 * 60
        self.owner(day - 1, "late in the day", run="r-1")
        self.owner(day + 1, "one more thing", run="r-2")
        self.notice(day + 2, "r-3", "r-1")
        self.answer(day + 3, "done the next day", run="r-3")
        self.notice(day + 4, "r-4", "r-2")
        self.answer(day + 5, "that too", run="r-4")
        self.assertEqual(self.words(0), ["late in the day"])
        self.settled(0)
        self.assertEqual(self.words(1), ["one more thing", "done the next day", "that too"])

    def test_a_helper_answer_to_two_questions_is_read_once_at_completion(self):
        day = 24 * 60
        self.owner(day - 1, "sort the list", run="r-1")
        self.owner(day + 1, "in plain words please", run="r-1")
        self.notice(day + 2, "r-2", "r-1")
        self.answer(day + 3, "here is the list", run="r-2")
        self.assertEqual(self.words(0), ["sort the list"])
        self.settled(0)
        self.assertEqual(self.words(1), ["in plain words please", "here is the list"])

    def test_an_answer_is_read_when_the_notice_lands_in_a_run_that_an_agent_started(self):
        self.agent(0, "Seat: Lead", run="brief")
        self.owner(1, "sort the list", run="r-1")
        self.agent(2, "is the build done?", run="r-2")
        self.answer(3, "yes, it is", run="r-2")
        self.notice(4, "r-2", "r-1")
        self.answer(5, "here is the list", run="r-2")
        self.notice(6, "r-3", "r-2")
        self.answer(7, "and its summary", run="r-3")
        self.assertEqual(self.words(), ["sort the list", "here is the list", "and its summary"])

    def test_a_notice_that_names_no_run_is_not_counted_when_an_agent_wrote_after_the_owner(self):
        self.agent(0, "Seat: Lead", run="brief")
        self.owner(1, "sort the list", run="r-1")
        self.agent(2, "please watch the build", run="r-2")
        self.notice(3, "r-3")
        self.answer(4, "the build is done", run="r-3")
        self.assertEqual(self.words(), ["sort the list"])

    def test_no_words_of_the_owner_wakes_nothing_however_much_the_agents_wrote(self):
        for n in range(50):
            self.agent(n, f"report {n}", run=f"r-{n}")
            self.answer(n, f"noted {n}", run=f"r-{n}")
        info = self.w.inputs(0)
        self.assertEqual(info["wake"], False)
        self.assertIn("the owner wrote nothing", info["text"])

    def test_a_window_of_several_days_holds_the_messages_of_every_day(self):
        self.settled(0)
        for day in (1, 2, 3):
            self.w.msg(self.at(60, day), "t-main", f"day {day}")
        self.assertEqual(self.read(self.w.inputs(3)), {"t-main": [("owner", f"day {day}") for day in (1, 2, 3)]})

    def test_owner_decisions_in_helper_steward_and_workflow_threads_are_read(self):
        expected = {}
        for tid, title, payload in (("t-helper", "A", {"lineage": {"relationshipToParent": "subagent"}}), ("t-delegated", "A", {"delegatedFrom": {"threadId": "t-main"}}),
                                    ("workflow:1", "A", {}), ("t-steward", "steward-daily", {})):
            self.w.thread(tid, title, json.dumps(payload))
            self.owner(1, "ship it", tid, run=tid)
            self.answer(2, "I will send the result.", thread=tid, run=tid)
            self.agent(3, "internal order", tid, run="new-" + tid)
            self.answer(4, "internal answer", thread=tid, run="new-" + tid)
            expected[tid] = [("owner", "ship it"), ("answer to the owner", "I will send the result.")]
        self.assertEqual(self.read(self.w.inputs(0)), expected)

    def test_late_stream_and_helper_answers_wake_without_a_new_owner_message(self):
        day = 24 * 60
        self.owner(day - 2, "Tell me when done.", run="r-owner")
        world.t3_store.add_column(self.w.t3, world.TABLES + "messages", "updated_at", copy_from="created_at")
        world.t3_store.add(
            self.w.t3, world.TABLES + "messages", message_id="m-stream", thread_id="t-main",
            run_id="r-owner", role="assistant", created_at=self.at(day - 1), updated_at=self.at(day - 1),
            streaming=1, payload_json=json.dumps({"createdBy": "agent", "text": "still streaming"}),
        )
        self.assertEqual(self.words(0), ["Tell me when done."])
        self.settled(0)
        world.t3_store.update(
            self.w.t3, world.TABLES + "messages", "message_id", "m-stream",
            streaming=0, updated_at=self.at(day + 1),
            payload_json=json.dumps({"createdBy": "agent", "text": "I will send the report."}),
        )
        self.notice(day + 2, "r-named", "r-owner")
        self.answer(day + 3, "The build is ready.", run="r-named")
        self.notice(day + 4, "r-unnamed")
        self.answer(day + 5, "Here is the report.", run="r-unnamed")
        self.assertEqual(self.words(1), ["I will send the report.", "The build is ready.", "Here is the report."])
        self.settled(1)
        self.assertFalse(self.w.inputs(2)["wake"])

    def test_project_followup_after_an_earlier_request_survives(self):
        self.owner(1, "Send the export when ready.", run="ask")
        self.agent(2, "Export ready.", run="report")
        self.answer(3, "I will tell you if it changes.", run="report")
        self.assertEqual(self.words(), ["Send the export when ready.", "I will tell you if it changes."])

    def test_internal_reply_in_owner_created_seat_stays_out_of_the_ledger(self):
        self.owner(1, "Seat: Coordinator. Manage the export.", run="ask")
        self.agent(2, "From the lead: report status.", run="internal")
        self.answer(3, "I will tell the lead.", run="internal")
        saved = {("t-main", self.at(3))}
        self.assertEqual(world.standing.internal_promises(self.w.t3, saved), saved)

    def test_only_configured_main_gets_agent_started_followups(self):
        workflows = self.w.t3 / "workflows"
        workflows.mkdir()
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "t-main";\n')
        self.w.thread("mcp:other", "Main", json.dumps({"createdBy": "user"}))
        for tid in ("t-main", "mcp:other"):
            self.agent(1, "Report ready.", thread=tid, run="report-" + tid)
            self.answer(2, "I will tell you if it changes.", thread=tid, run="report-" + tid)
        self.assertEqual(self.read(self.w.inputs(0)), {"t-main": [("answer to the owner", "I will tell you if it changes.")]})

    def test_a_thread_archived_since_is_still_read(self):
        self.w.thread("t-old", "A", archived_at="2030-01-02")
        self.owner(1, "please", "t-old")
        self.assertEqual(self.read(self.w.inputs(0)), {"t-old": [("owner", "please")]})

    def test_the_extraction_workers_see_who_wrote_each_message_and_when_whatever_headings_it_holds(self):
        self.owner(1, "move the export", run="r-a")
        self.answer(2, "# Done\n\nIt runs first.\n\n## Next\n\nI will tell you tomorrow.", run="r-a")
        out = self.w.inputs(0)["out"]
        r = support.run("adapt_inputs.py", out, *shlex.split((Path(out) / "ADAPT-ARGS.txt").read_text()))
        self.assertEqual(r.returncode, 0, r.stderr)
        [source] = world.tsv_rows(Path(out) / "SOURCES.tsv")
        self.assertEqual((source["kind"], source["units"]), ("thread", "2"))
        text = (Path(out) / source["file"]).read_text()
        self.assertIn(f"## message 1 at {self.at(1)} [written by: owner]\n\nmove the export\n", text)
        self.assertIn(f"## message 2 at {self.at(2)} [written by: answer to the owner]\n\n# Done\n", text)

    def test_coordinator_and_lead_agent_only_threads_are_dropped_and_never_wake(self):
        coord = "mcp:t-coord-uuid"
        self.w.thread(coord, "Coordinator", json.dumps({"createdBy": "agent"}))
        self.w.thread("t-lead-active", "Lead: Change C", json.dumps({"createdBy": "agent"}))
        self.w.thread("t-other-agent", "Reviewer 1", json.dumps({"createdBy": "agent"}))
        self.agent(1, "steward-obligations: unvouched leads", thread=coord, run="r-1")
        self.answer(2, "Saved the rule in memory for future launches.", thread=coord, run="r-1")
        self.agent(3, "Seat: Lead — Opus 4.7. Implement Change C.", thread="t-lead-active", run="r-2")
        self.answer(4, "From now on I will always verify CI before merging.", thread="t-lead-active", run="r-2")
        self.agent(5, "Seat: Reviewer. Check diff.", thread="t-other-agent", run="r-3")
        self.answer(6, "Looks good.", thread="t-other-agent", run="r-3")
        info = self.w.inputs(0)
        self.assertEqual(info["wake"], False)
        self.assertIn("the owner wrote nothing", info["text"])

    def test_owner_writes_in_coordinator_thread_keep_only_owner_and_answers_to_owner(self):
        coord = "mcp:t-coord-mix"
        self.w.thread(coord, "Coordinator", json.dumps({"createdBy": "agent"}))
        self.owner(1, "what changed?", thread=coord, run="r-1")
        self.answer(2, "I will send you the summary tonight.", thread=coord, run="r-1")
        self.agent(3, "from a lead", thread=coord, run="r-2")
        self.answer(4, "noted, I will update the lead checklist internally", thread=coord, run="r-2")
        info = self.w.inputs(0)
        self.assertEqual(self.read(info), {
            coord: [
                ("owner", "what changed?"),
                ("answer to the owner", "I will send you the summary tonight."),
            ]
        })

    def test_main_thread_keeps_owner_asks_decisions_and_promises_while_dropping_agent_chatter(self):
        main_tid = "t-main"
        coord = "mcp:t-coord-internal"
        lead = "t-lead-internal"
        self.w.thread(coord, "Coordinator", json.dumps({"createdBy": "agent"}))
        self.w.thread(lead, "Lead: Work", json.dumps({"createdBy": "agent"}))
        self.owner(1, "Decide: ship the narrow filter and please confirm when live.", thread=main_tid, run="r-1")
        self.answer(2, "I will tell you in Main as soon as the narrow filter is live.", thread=main_tid, run="r-1")
        self.agent(3, "from a lead", thread=coord, run="r-2")
        self.answer(4, "Coordinator promise to lead: I will track the retry.", thread=coord, run="r-2")
        self.agent(5, "Seat: Lead. Do the thing.", thread=lead, run="r-3")
        self.answer(6, "Lead promise to Coordinator: I will clean up the branch.", thread=lead, run="r-3")
        info = self.w.inputs(0)
        self.assertEqual(info["wake"], True)
        self.assertEqual(self.read(info), {
            main_tid: [
                ("owner", "Decide: ship the narrow filter and please confirm when live."),
                ("answer to the owner", "I will tell you in Main as soon as the narrow filter is live."),
            ]
        })

    def test_carried_promises_in_mixed_threads_use_the_actual_answer_and_keep_unknown_sources(self):
        self.w.thread("internal", "Main", json.dumps({"createdBy": "agent"}))
        self.w.thread("mixed", "Lead", json.dumps({"createdBy": "agent"}))
        self.owner(1, "Tell me when it is ready.", thread="mixed", run="r-owner")
        self.agent(2, "Internal note", thread="internal", run="r-internal")
        self.answer(3, "I will let the lead know.", thread="internal", run="r-internal")
        self.answer(2, "I will send the file.", thread="mixed", run="r-owner")
        self.agent(4, "watch the build", thread="mixed", run="r-agent")
        self.answer(5, "I will watch it.", thread="mixed", run="r-agent")
        candidates = {("internal", self.at(3)), ("mixed", self.at(2)), ("mixed", self.at(5)),
                      ("t-main", self.at(6)), ("missing", self.at(1)), ("mixed", self.at(8))}
        self.assertEqual(world.standing.internal_promises(self.w.t3, candidates),
                         {("internal", self.at(3)), ("mixed", self.at(5))})

    def test_due_unacknowledged_and_tracked_internal_promises_cannot_wake_a_quiet_window(self):
        self.w.thread("mixed", "Lead", json.dumps({"createdBy": "agent"}))
        self.owner(1, "Publish the report", thread="mixed", run="r-owner")
        self.answer(2, "I will publish it.", thread="mixed", run="r-owner")
        self.agent(3, "call a builder", thread="mixed", run="r-internal")
        self.answer(4, "I will call one.", thread="mixed", run="r-internal")
        rows = []
        for n, (state, pending) in enumerate([("open", ""), ("open", "old"), ("tracked", "")]):
            row = dict.fromkeys(world.standing.LEDGER_COLUMNS, "")
            row.update(id=f"F20300101-{n}", time=self.at(4), type="promise", thread="mixed", state=state, pending=pending)
            rows.append(row)
        header = {"window_end": world.iso(world.N0), "run_id": "old", "settled_at": world.iso(world.N0)}
        with world.standing.locked():
            world.standing.write_ledger(header, rows)
        self.assertFalse(self.w.inputs(1)["wake"])
        rows[0]["time"] = self.at(2)
        with world.standing.locked():
            world.standing.write_ledger(header, rows)
        self.assertEqual(self.w.inputs(1)["counts"]["due"], 1)

    def test_mixed_lead_thread_keeps_owner_exchange_and_skips_later_internal_run(self):
        lead = "t-lead-mixed"
        self.w.thread(lead, "Lead: Change B", json.dumps({"createdBy": "agent"}))
        self.agent(1, "Seat: Lead — Opus 4.7. Implement Change B.", thread=lead, run="r-0")
        self.owner(2, "Please prioritize the stop hook fix.", thread=lead, run="r-1")
        self.answer(3, "Got it, doing the stop hook fix first.", thread=lead, run="r-1")
        self.agent(4, "Coordinator: also watch the export checks.", thread=lead, run="r-2")
        self.answer(5, "I will keep watching the export until checks pass and report back.", thread=lead, run="r-2")
        self.answer(24 * 60 + 5, "Next window follow-up.", thread=lead, run="r-2")

        info = self.w.inputs(0)
        self.assertEqual(info["wake"], True)
        self.assertIn("messages of the owner: 1, answers to them: 1", info["text"])
        self.assertEqual(self.read(info), {
            lead: [
                ("owner", "Please prioritize the stop hook fix."),
                ("answer to the owner", "Got it, doing the stop hook fix first."),
            ]
        })
        self.settled(0)
        info1 = self.w.inputs(1)
        self.assertFalse(info1["wake"], info1)
        self.assertIn("the owner wrote nothing", info1["text"])


if __name__ == "__main__":
    unittest.main()
