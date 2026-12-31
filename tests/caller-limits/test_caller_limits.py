"""What each kind of T3 thread may use (hooks/caller_limits.py), through the hook commands the personal profile renders.

Each case runs the rendered command with `sh -c` in a scratch HOME: the check and what it loads, copied from this tree, and a small T3 record made here. No real record is read.
"""
import contextlib
import json
import os
import re
import runpy
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests/support"), str(ROOT / "tests/guard-deadline"), str(ROOT / "tests/fleet-view"), str(ROOT / "tests/t3-workflows")]
import apps  # noqa: E402  (the rendered hook files)
import inproc  # noqa: E402  (runs unmodified caller_limits.py in-process after first real sh -c check per harness)
import google_alerts  # noqa: E402
import test_watchdog_lost_notices as watchdog  # noqa: E402  (a scan of the real watchdog)
from sqlite_fixture import add_message, add_provider_thread, add_thread, make_db  # noqa: E402

_REAL_VERIFIED = set()  # harnesses whose rendered sh -c command has already been proven in this process

HARNESS = ".local/share/agent-harness"
SOURCE = ROOT / "dot_local/share/agent-harness"
RENDERED = apps.hooks_render.hooks_dir("personal").parent  # guard_deadline.py is a template
CHECK = HARNESS + "/hooks/caller_limits.py"
HOMELAB_FILE = "/etc/agent-harness/homelab-chat.json"
SCOUT_MODEL = "scout-model"
FILES = {"hooks/caller_limits.py": "hooks/caller_limits.py", "hooks/guard_deadline.py": "hooks/guard_deadline.py", "hooks/homelab_chat_allowlist.py": "hooks/homelab_chat_allowlist.py",
         "hooks/antigravity_payload.py": "hooks/antigravity_payload.py",
         "seats/seats.json": "seats/seats.json",
         "workflow_clients/land-evidence.py": "workflow_clients/land-evidence.py",
         "canonical/skills/auditing-obligations/scripts/thread_seats.py": "canonical/skills/auditing-obligations/scripts/thread_seats.py"}
BOT = {"command": "python3 ~/git/cartwmic-homelab-v2/scripts/homelab-bot/homelab_bot.py queue"}
# (Claude's tool, its input, Antigravity's name for it, its arguments there)
READS = [("Bash", {"command": "ls"}, "run_command", {"CommandLine": "ls"}), ("Read", {"file_path": "/a"}, "read_file", {"Path": "/a"}), ("Grep", {"pattern": "a"}, "grep_search", {"Query": "a"}),
         ("mcp__t3-code__t3_submit_output", {}, "call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": json.dumps({"name": "t3_submit_output", "arguments": {}})})]
WRITES = [("Write", {"file_path": "/a", "content": "b"}, "write_file", {"Path": "/a", "Content": "b"}), ("Edit", {"file_path": "/a"}, "edit_file", {"Path": "/a", "Edits": []}),
          ("CronCreate", {}, "schedule", {}), ("CronList", {}, "list_schedules", {}), ("mcp__plane__workitem", {"action": "create"}, "mcp_plane_workitem", {"action": "create"}),
          ("mcp__t3-code__t3_thread_launch", {}, "call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": json.dumps({"name": "t3_thread_launch", "arguments": {}})}),
          ("mcp__t3-code__a_tool_t3_adds_later", {}, "mcp_t3-code_a_tool_t3_adds_later", {}), ("AToolClaudeAddsLater", {}, "a_tool_agy_adds_later", {})]
PR_OPEN = "pr-open --title 'A fix' --body-file body.md"
OPENS_A_PULL_REQUEST = [("Bash", {"command": PR_OPEN}, "run_command", {"CommandLine": PR_OPEN}),
                        ("mcp__t3-code__pull_request_create", {}, "call_mcp_tool", {"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": json.dumps({"name": "pull_request_create", "arguments": {}})})]

PASSES = {"claude": {""}, "antigravity": {"", "allow"}}  # Antigravity answers a shell command that passes with an allow, and other tools with {}


def command(app, event="PreToolUse"):
    groups = apps.rendered(app)["hooks" if app in ("claude", "codex") else "agent-harness-shell-guard"][event]
    return next(h["command"] for g in groups for h in g["hooks"] if "caller_limits.py" in h["command"])


class Home(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="caller-limits-"))
        self.addCleanup(shutil.rmtree, self.home)
        for source, target in FILES.items():
            path = self.home / HARNESS / target
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy((RENDERED if source.startswith("hooks/") else SOURCE) / source, path)
        self.homelab = self.home / "homelab-chat.json"
        (self.home / CHECK).write_text(self.in_scratch((self.home / CHECK).read_text()))
        self._base_files = {target: (self.home / HARNESS / target).read_text() for target in FILES.values()}
        self.models(builder="builder-model")
        self.db = self.home / ".t3/userdata/statev2.sqlite"
        self.db.parent.mkdir(parents=True)
        make_db(self.db).close()

    def in_scratch(self, text):
        """The check or its command with the homelab chat's file in the scratch home. The real path is fixed, so only a changed copy can name another."""
        self.assertEqual(text.count(HOMELAB_FILE), 1)
        return text.replace(HOMELAB_FILE, str(self.homelab))

    def write(self, rel, value):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def models(self, **rows):
        self.write(".config/agent-harness/seat-models.json", {seat: {"model": model} for seat, model in {"scout": SCOUT_MODEL, **rows}.items()})

    def thread(self, thread_id, brief="Do this.", model="other-model", made_by="agent", project="p", run=None, parent=None, scheduled=None):
        """`scheduled`: a T3 schedule sent the thread's `first` message, or a `later` one."""
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM fixture_rows WHERE data->>'$.thread_id' = ?", (thread_id,))
            add_thread(db, thread_id, project, "", "claudeAgent", "1", created_by=made_by, parent=parent, msg=brief, role="user", projectId=project, modelSelection={"model": model},
                       providerInstanceId="claudeAgent", workflowRun=run and dict(zip(("workflow", "step"), run)))
            if scheduled:
                message = {"message_id": "msg-scheduled-" + thread_id, "thread_id": thread_id, "role": "user", "created_at": {"first": "0", "later": "2"}[scheduled],
                           "payload_json": json.dumps({"text": brief if scheduled == "first" else "Seat: Scout. The daily look.", "scheduledTaskId": "scheduled-task:1"})}
                db.execute("INSERT INTO fixture_rows VALUES ('message', ?)", (json.dumps(message),))
        return thread_id

    def provider_thread(self, thread_id, native_id, driver="codex", instance_id="codex", updated_at="1", status="idle"):
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            add_provider_thread(db, thread_id, native_id, driver=driver, instance_id=instance_id, updated_at=updated_at, status=status)

    def run_command(self, text, thread_id, stdin="", **env):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], **({"T3CODE_THREAD_ID": thread_id} if thread_id else {}), **env}
        return subprocess.run(["sh", "-c", text], input=stdin, capture_output=True, text=True, env=env, timeout=30)

    def _can_run_inproc(self, app):
        if os.environ.get("CI_OLD_SUITE") or app not in _REAL_VERIFIED:
            return False
        if (self.home / ".config/agent-harness/caller-limits.off").exists():
            return False
        for target, base_text in self._base_files.items():
            path = self.home / HARNESS / target
            if not path.exists() or path.read_text() != base_text:
                return False
        return True

    def ask(self, thread_id, tool, value, app="claude"):
        """(`allow`, `deny` or `` for no opinion, the reason)."""
        call = {"tool_name": tool, "tool_input": value} if app == "claude" else {"toolCall": {"name": tool, "args": value}, "cwd": "/"}
        payload = json.dumps(call)
        done = None
        if self._can_run_inproc(app):
            env = {"HOME": str(self.home), "PATH": os.environ["PATH"], **({"T3CODE_THREAD_ID": thread_id} if thread_id else {})}
            cand = inproc.run(self.home / CHECK, "--harness", app, input=payload, env=env)
            if cand.returncode == 0 or (app == "claude" and cand.returncode == 2):
                done = cand
        if done is None:
            done = self.run_command(self.in_scratch(command(app)), thread_id, payload)
            if done.returncode == 0 or (app == "claude" and done.returncode == 2):
                _REAL_VERIFIED.add(app)
        if done.returncode == 2 and app == "claude":
            return "deny", done.stderr
        self.assertEqual(done.returncode, 0, done.stderr)
        said = json.loads(done.stdout.strip() or "{}")
        said = said.get("hookSpecificOutput", said)
        return said.get("permissionDecision") or said.get("decision") or "", said.get("permissionDecisionReason") or said.get("reason") or ""

    def answers(self, thread_id, calls, app="claude"):
        return {self.ask(thread_id, *(call[:2] if app == "claude" else call[2:]), app=app)[0] for call in calls}

    def lines(self, rel):
        path = self.home / ".local/state" / rel
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def hide_record(self):
        self.db.rename(self.db.with_suffix(".hidden"))


class Callers(Home):
    def assert_read_only(self, thread_id, app="claude"):
        self.assertEqual(self.answers(thread_id, READS, app), PASSES[app])
        self.assertEqual(self.answers(thread_id, WRITES, app), {"deny"})
        self.assertEqual(self.answers(thread_id, READS[-1:], app), {""})  # a job that was refused still hands in its result

    def test_who_is_read_only(self):
        limited = {
            "a scheduled job": dict(run=("steward-x", "run-steward")),
            "a scheduled job on a new thread": dict(run=("steward-x", "run-steward-new-thread"), brief="Seat: Lead"),
            "a Scout": dict(brief="Seat: Scout · any model\nRead this."),
            "a Scout below T3's own words": dict(brief="You are a delegated agent.\n" * 5 + "**Seat:** Scout"),
            "a helper of a lead job": dict(run=("steward-obligations", "run-steward"), brief="Seat: Scout"),
            "the Scout model and a seat nobody knows": dict(model=SCOUT_MODEL, brief="Seat: helper"),
        }
        free = {
            "a lead job": dict(run=("steward-obligations", "run-steward"), brief="Seat: Lead — x"),
            "another workflow": dict(run=("implement", "build"), brief="Seat: Builder"),
            "a lead that writes about Scouts": dict(brief="Seat: Lead\nA helper's brief starts with `Seat: Scout`."),
            "a Scout named far down": dict(brief="x " * 400 + "Seat: Scout"),
            "the owner on the Scout model": dict(model=SCOUT_MODEL, made_by="user"),
            "no seat, another model": {},
        }
        for number, (name, thread) in enumerate(limited.items()):
            with self.subTest(limited=name):
                self.assertEqual(self.answers(self.thread("t%d" % number, **thread), [READS[0], WRITES[0]]), {"", "deny"})
        for number, (name, thread) in enumerate(free.items()):
            with self.subTest(free=name):
                self.assertEqual(self.answers(self.thread("f%d" % number, **thread), [READS[0], WRITES[0]]), {""})

    def test_a_job_on_the_list_of_lead_jobs_is_free_whatever_its_first_message_says(self):
        job = self.thread("workflow:1", "Seat: Scout", SCOUT_MODEL, run=("steward-obligations", "run-steward"))
        self.assertEqual(self.answers(job, READS + WRITES), {""})

    def test_a_thread_a_schedule_opened_is_read_only_whatever_its_brief_says(self):
        for number, brief in enumerate(("Run the weekly check.", "Seat: Lead", "Seat: Builder")):
            with self.subTest(brief=brief):
                self.assert_read_only(self.thread("s%d" % number, brief, scheduled="first"), "antigravity" if number else "claude")
        self.assertEqual(self.ask(self.thread("mine", made_by="user", scheduled="first"), *WRITES[0][:2])[0], "deny")

    def test_a_scheduled_message_later_changes_nothing(self):
        for name, thread in {"no seat": {}, "a lead": dict(brief="Seat: Lead"), "the coordinator": dict(brief="Seat: Coordinator"), "the owner's own": dict(made_by="user")}.items():
            with self.subTest(name):
                self.assertEqual(self.answers(self.thread(name, scheduled="later", **thread), READS + WRITES), {""})

    def test_a_helper_has_its_parents_limits_whatever_model_it_runs(self):
        for seat, answer in (("Builder", ""), ("Scout", "deny")):
            with self.subTest(parent=seat):
                parent = self.thread(seat, brief="Seat: %s" % seat)
                self.assertEqual(self.ask(self.thread("thread:subagent:" + seat, brief="Seat: Scout", model=SCOUT_MODEL, parent=parent), *WRITES[0][:2])[0], answer)

    def test_example_2_a_read_only_job_cannot_change_a_file_start_a_thread_or_change_plane(self):
        for app in ("claude", "antigravity"):
            with self.subTest(app=app):
                self.assert_read_only(self.thread("workflow:" + app, run=("steward-x", "run-steward")), app)

    def test_example_3_a_helper_whose_brief_forgot_the_word_scout_cannot_change_a_file(self):
        self.assertEqual(self.ask(self.thread("t", "Read the log.", SCOUT_MODEL), *WRITES[0][:2])[0], "deny")

    def test_example_4_a_builder_can_do_everything_except_antigravity_schedule(self):
        computer = apps.Machine(self)  # with every check we install, the one for shell commands too
        for app in ("claude", "antigravity"):
            with self.subTest(app=app):
                thread = self.thread("b-" + app, "Seat: Builder")
                for call in READS + WRITES + OPENS_A_PULL_REQUEST:
                    tool, args = call[:2] if app == "claude" else call[2:]
                    expected = {"schedule": "deny", "run_command": "allow"}.get(tool, "")
                    self.assertEqual(self.ask(thread, tool, args, app)[0], expected, tool)
                self.assertIsNone(computer.refused(app, "shell", PR_OPEN))
                self.assertIn("pr-open", computer.refused(app, "shell", "gh pr create --fill"))

    def test_two_rows_with_the_model_of_reading_helpers(self):
        self.models(builder=SCOUT_MODEL)
        self.assertEqual(self.ask(self.thread("named", "Seat: Builder", SCOUT_MODEL), "Write", {})[0], "")
        said, why = self.ask(self.thread("unnamed", "Build it.", SCOUT_MODEL), "Write", {})
        self.assertEqual(said, "deny")
        self.assertIn("says what it is on the first line, for example `Seat: Builder`", why)

    def test_the_answer_of_the_first_call_stays(self):
        self.thread("scout", "Seat: Scout")
        self.thread("builder", "Seat: Builder")
        self.answers("scout", READS[:1]), self.answers("builder", READS[:1])
        self.thread("scout", "Seat: Builder")
        self.thread("builder", "Seat: Scout")
        self.assertEqual((self.ask("scout", "Write", {})[0], self.ask("builder", "Write", {})[0]), ("deny", ""))
        self.hide_record()
        self.assertEqual((self.ask("scout", "Write", {})[0], self.ask("builder", "Write", {})[0]), ("deny", ""))
        self.assertEqual([line["action"] for line in self.lines("agent-harness/guard.jsonl")], ["refuse", "refuse"])

    def test_a_changed_job_list_reaches_a_job_that_already_ran(self):
        def lead_jobs(*names):
            os.utime(self.write(HARNESS + "/seats/seats.json", {"lead_jobs": names}), (2e9, 2e9))  # newer than every saved answer
        job = self.thread("workflow:1", run=("steward-x", "run-steward"))
        threads = (self.thread("thread:subagent:1", parent=job), job)  # the helper first: its parent's saved answer is old too
        may_write = lambda: [self.ask(thread, *WRITES[0][:2])[0] for thread in threads]
        self.assertEqual(may_write(), ["deny"] * 2)
        lead_jobs("steward-x")
        self.assertEqual(may_write(), [""] * 2)
        lead_jobs()
        self.assertEqual(may_write(), ["deny"] * 2)
        lead_jobs("steward-x")
        self.hide_record()
        self.assertEqual(may_write(), ["deny"] * 2)
        self.assertEqual({line["action"] for line in self.lines("agent-harness/guard.jsonl")}, {"refuse", "saved-answer-kept"})
        self.assertEqual(self.lines("agent-ops/workflows.jsonl"), [])

    def test_the_lead_jobs_are_jobs(self):
        jobs = json.loads((SOURCE / "seats/seats.json").read_text())["lead_jobs"]
        names = re.findall(r'^    name: "(steward-[^"]+)"', (ROOT / "dot_t3/workflows/stewards.ts").read_text(), re.M)
        self.assertEqual([job for job in jobs if job not in names], [])

    def test_a_session_t3_did_not_start(self):
        self.write(self.homelab, {"projectIds": ["chat"]})
        self.assertEqual(self.answers("", READS + WRITES), {""})


class SeatIn(unittest.TestCase):
    def test_the_seat_a_brief_names(self):
        check = runpy.run_path(str(SOURCE / "hooks/caller_limits.py"))
        seats = check["seat_reader"]()
        for brief, seat in (("Seat: Builder · any model\nBuild it.", "builder"), ("**Seat:** Scout\nRead it.", "scout"), ("Seat: Computer use\nOpen the page.", "computer use"),
                            ("Seat: Lead\nA helper's brief starts with `Seat: Scout`.", "lead"), ("Build it.", ""), ("", "")):
            with self.subTest(brief=brief):
                self.assertEqual(check["seat_in"](brief, seats), seat)


class HomelabChat(Home):
    def setUp(self):
        super().setUp()
        self.write(self.homelab, {"projectIds": ["chat"]})

    def test_example_1_the_homelab_chat_has_only_its_list_and_an_explicit_allow(self):
        chat = self.thread("chat", project="chat", brief="Seat: Lead", made_by="user")
        self.assertEqual(self.ask(chat, "Bash", BOT)[0], "allow")
        self.assertEqual(self.ask(chat, "run_command", {"CommandLine": BOT["command"]}, "antigravity")[0], "allow")
        for tool, value in (("Bash", {"command": "ls"}), ("Read", {"file_path": "/a"}), ("Grep", {}), ("mcp__plane__page", {})):
            with self.subTest(tool=tool):
                self.assertEqual(self.ask(chat, tool, value)[0], "deny")
        self.assertEqual({line["decision"] for line in self.lines("homelab-chat/hook.jsonl")}, {"allowed", "denied"})
        by_schedule = self.thread("by schedule", project="chat", scheduled="first")
        self.assertEqual([self.ask(by_schedule, "Bash", value)[0] for value in (BOT, {"command": "ls"})], ["allow", "deny"])
        self.assertEqual(self.answers(self.thread("other"), READS + WRITES), {""})

    def test_a_thread_that_ran_before_the_file_was_there(self):
        self.homelab.unlink()
        self.thread("early", project="chat")
        self.assertEqual(self.ask("early", "Write", {})[0], "")
        self.write(self.homelab, {"projectIds": ["chat"]})
        os.utime(self.homelab, (2e9, 2e9))
        self.hide_record()
        self.assertEqual(self.ask("early", "Write", {})[0], "")
        self.db.with_suffix(".hidden").rename(self.db)
        self.assertEqual(self.ask("early", "Write", {})[0], "deny")

    def test_a_missing_an_empty_and_a_broken_file(self):
        """A file that is there says this machine runs the chat, whatever is in it: a thread the check cannot place gets no tool, and one it already knows goes on."""
        self.homelab.unlink()
        self.assertEqual(self.ask(self.thread("known"), "Write", {})[0], "")
        for name, text in (("empty", ""), ("broken", '{"projectIds": ['), ("no ids", "{}")):
            with self.subTest(name):
                self.homelab.write_text(text)
                os.utime(self.homelab, (2e9, 2e9))
                self.assertEqual([self.ask(thread, *READS[0][:2])[0] for thread in (self.thread("new " + name), "known")], ["deny", ""])

    def test_the_check_and_its_command_name_one_fixed_file(self):
        for name, text in (("check", (SOURCE / "hooks/caller_limits.py").read_text()), ("claude", command("claude")), ("antigravity", command("antigravity"))):
            with self.subTest(name):
                self.assertEqual(re.findall(r"""[^\s"'=]*homelab-chat\.json""", text), [HOMELAB_FILE])
        self.assertIn('\nHOMELAB_FILE = "%s"  #' % HOMELAB_FILE, (SOURCE / "hooks/caller_limits.py").read_text())  # the path and nothing else, for example no environment variable

    def test_a_thread_nobody_can_identify_gets_no_tool(self):
        self.hide_record()
        for name in ("a new chat", "workflow:1"):
            self.assertEqual(self.answers(name, [("Bash", BOT), READS[1]]), {"deny"})


class Relay(Home):
    """The pod's notice relay: agent-made, on the small model, and its first message has no `Seat:` line."""
    SEND = ("mcp__t3-code__t3_thread_send", {"threadId": "x", "message": "y"})

    def relay_file(self, *lines):
        path = self.home / ".local/state/agent-ops/coordinator-relay-thread-id"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line + "\n" for line in lines))

    def test_shared_relay_uses_the_root_conversation_and_unknown_stays_refused(self):
        self.write(self.homelab, {"projectIds": ["chat"]})
        self.relay_file("mcp:relay", "env")
        self.thread("mcp:relay", model=SCOUT_MODEL)
        self.provider_thread("mcp:relay", "known", driver="antigravity", instance_id="antigravity")
        for root in ("unknown", "known"):
            for tool in (self.SEND[0], "mcp__t3-code__t3_submit_output"):
                payload = json.dumps({"toolCall": {"name": tool, "args": self.SEND[1]}, "rootConversationId": root, "cwd": "/"})
                result = self.run_command(self.in_scratch(command("antigravity")), "", payload,
                                          GEMINI_HOME=AntigravityCallerLimits.PROFILE, T3CODE_HOME=str(self.home / ".t3"))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual("deny" in result.stdout, root == "unknown", (root, tool, result.stdout))

    def test_it_may_send_while_the_file_names_it(self):
        for relay in ("mcp:old", "mcp:new"):
            self.thread(relay, model=SCOUT_MODEL)
            self.assertEqual(self.ask(relay, *self.SEND)[0], "deny")
        self.thread("mcp:old", model=SCOUT_MODEL, scheduled="first")
        self.relay_file("mcp:old", "env")
        self.assertEqual([self.ask(relay, *self.SEND)[0] for relay in ("mcp:old", "mcp:new")], ["", "deny"])
        self.relay_file("mcp:new", "env")
        self.assertEqual([self.ask(relay, *self.SEND)[0] for relay in ("mcp:old", "mcp:new")], ["deny", ""])
        for lines in (["mcp:new"], ["mcp:new", ""], ["mcp:new", "env", "more"]):
            self.relay_file(*lines)
            self.assertEqual(self.ask("mcp:new", *self.SEND)[0], "deny", lines)

    def test_it_sends_the_alert_about_a_record_or_a_check_that_does_not_work(self):
        self.write(self.homelab, {"projectIds": ["chat"]})
        self.relay_file("mcp:relay", "env")
        self.hide_record()
        self.assertEqual([self.ask(thread, *self.SEND)[0] for thread in ("mcp:relay", "mcp:other")], ["", "deny"])
        (self.home / HARNESS / "hooks/caller_limits.py").unlink()
        self.assertEqual([self.ask(thread, *self.SEND)[0] for thread in ("mcp:relay", "mcp:other")], ["", "deny"])


class NoAnswer(Home):
    def test_no_record(self):
        self.hide_record()
        self.assertEqual(self.answers("workflow:1", READS), {""})
        self.assertEqual(self.answers("workflow:1", WRITES), {"deny"})
        self.assertEqual(self.answers("mcp:1", READS + WRITES), {""})
        rows = [line for line in self.lines("agent-harness/guard.jsonl") if line["action"] == "record-unreadable"]
        self.assertEqual({(row["thread"], row["caller"]) for row in rows}, {("workflow:1", "read-only"), ("mcp:1", "normal")})
        alerts = self.lines("agent-ops/workflows.jsonl")
        self.assertGreater(len(alerts), 10)
        watchdog.scenario("the-row-the-check-writes", "fs.copyFileSync(%s, wfLog);" % json.dumps(str(self.home / ".local/state/agent-ops/workflows.jsonl")) + watchdog.RECORD_UNREADABLE)

    def test_a_record_of_another_shape(self):
        self.thread("workflow:1", run=("steward-x", "run-steward"))
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE fixture_rows SET data = replace(data, 'workflowRun', 'run')")
        self.assertEqual(self.ask("workflow:1", "Write", {})[0], "deny")
        done = self.run_command("/usr/bin/python3 -I $HOME/%s --check-record" % CHECK, "x")
        self.assertEqual((done.returncode, "cannot read T3's record" in done.stderr), (1, True), done.stderr)
        self.thread("workflow:1", run=("steward-x", "run-steward"))
        self.assertEqual(self.run_command("/usr/bin/python3 -I $HOME/%s --check-record" % CHECK, "x").returncode, 0)

    def test_check_record_allows_not_loaded_codex_thread_and_fails_on_broken_loaded_row(self):
        self.thread("workflow:1", run=("steward-x", "run-steward"))
        self.provider_thread("codex-pending", None, status="not_loaded", updated_at="2")
        done = self.run_command("/usr/bin/python3 -I $HOME/%s --check-record" % CHECK, "x")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.provider_thread("codex-broken", None, status="idle", updated_at="3")
        bad = self.run_command("/usr/bin/python3 -I $HOME/%s --check-record" % CHECK, "x")
        self.assertEqual(bad.returncode, 1, bad.stdout)

    def test_the_log_names_the_file_an_older_install_lacks(self):
        self.thread("job", run=("steward-x", "run-steward"))
        self.thread("t")
        self.write(HARNESS + "/seats/seats.json", {})
        (self.home / HARNESS / "canonical/skills/auditing-obligations/scripts/thread_seats.py").unlink()
        self.answers("job", READS[:1])
        self.answers("t", READS[:1])
        reasons = [line["reason"] for line in self.lines("agent-harness/guard.jsonl")]
        self.assertIn("seats/seats.json has no lead_jobs", reasons[0])
        self.assertIn("thread_seats.py", reasons[1])

    def test_the_way_back_takes_out_only_this_check(self):
        self.hide_record()
        self.assertEqual(self.answers("workflow:1", WRITES), {"deny"})
        self.run_command("touch $HOME/.config/agent-harness/caller-limits.off", "")
        for app in ("claude", "antigravity"):
            self.assertEqual(self.answers("workflow:1", WRITES, app), {""})
        self.assertEqual({"caller_limits.py" in h["command"] for g in apps.rendered("claude")["hooks"]["PreToolUse"] for h in g["hooks"] if "caller-limits.off" in h["command"]}, {True})

    def test_a_missing_a_broken_and_a_hanging_check(self):
        check = self.home / CHECK
        for name, text, passes in (("missing", None, True), ("broken", "raise ValueError", True), ("out of time", "import os; os._exit(2)", False)):
            check.unlink(missing_ok=True)
            if text:
                check.write_text(text)
            for app in ("claude", "antigravity"):
                with self.subTest(check=name, app=app):
                    call = READS[0][:2] if app == "claude" else READS[0][2:]
                    self.assertEqual(self.ask("workflow:1", *call, app=app)[0], "deny")
                    self.assertEqual(self.ask("mcp:1", *call, app=app)[0], "" if passes else "deny")

    def test_a_missing_and_a_broken_check_do_not_look_at_the_saved_answer(self):
        """A job is refused and the rest go on; on the homelab chat's machine every T3 thread is refused every tool. A thread with a saved answer is no exception."""
        self.thread("workflow:saved", run=("steward-obligations", "run-steward"))
        for thread in (self.thread("mcp:saved"), self.thread("scout:saved", "Seat: Scout"), "workflow:saved"):
            self.assertEqual(self.ask(thread, *READS[0][:2])[0], "")
        for homelab in (False, True):
            if homelab:
                self.write(self.homelab, {"projectIds": ["chat"]})
            for text in ("raise ValueError", None):
                (self.home / CHECK).write_text(text) if text else (self.home / CHECK).unlink()
                for app in ("claude", "antigravity"):
                    for thread in ("mcp:new", "mcp:saved", "scout:saved", "workflow:new", "workflow:saved"):
                        with self.subTest(homelab=homelab, text=text, app=app, thread=thread):
                            self.assertEqual(self.answers(thread, READS + WRITES[:1], app), {"deny"} if homelab or thread.startswith("workflow:") else {""})


class SavedAnswers(Home):
    def test_the_check_itself_still_saves_the_answer_of_a_first_call(self):
        self.thread("scout", "Seat: Scout")
        self.assertEqual(self.ask("scout", "Write", {})[0], "deny")
        self.assertEqual(len(list((self.home / ".local/state/agent-harness/callers").iterdir())), 1)
        self.hide_record()
        self.assertEqual(self.ask("scout", "Write", {})[0], "deny")


class AntigravityCallerLimits(Home):
    """In Antigravity, caller_limits translates tool calls with antigravity_payload.py and answers allowed calls cleanly."""

    def hook(self, name, text):
        (self.home / HARNESS / "hooks" / name).write_text(text)

    def test_schedule_in_t3_directs_the_thread_to_end_its_turn(self):
        for thread in (self.thread("t", model="gemini"), self.thread("s", "Seat: Scout")):
            with self.subTest(thread=thread):
                decision, reason = self.ask(thread, "schedule", {}, "antigravity")
                self.assertEqual(decision, "deny")
                self.assertIn("`run-and-wake -- ", reason)
                self.assertIn(" SECONDS`", reason)
                self.assertIn("end your turn", reason)
        rows = self.lines("agent-harness/guard.jsonl")
        self.assertEqual([(r["thread"], r["tool"]) for r in rows if r["action"] == "refuse"], [("t", "schedule"), ("s", "schedule")])

    def test_schedule_keeps_the_chat_and_unknown_refusals(self):
        refusal = runpy.run_path(str(SOURCE / "hooks/caller_limits.py"))["refusal"]
        call = {"tool_name": "schedule", "tool_input": {}}
        for kind, reason in (("homelab-chat", "homelab-chat tool list"), ("unknown", "T3's record")):
            self.assertIn(reason, refusal(kind, call, "antigravity"))

    def test_schedule_outside_t3_passes(self):
        self.assertEqual(self.ask("", "schedule", {}, "antigravity"), ("", ""))

    PROFILE = "/home/x/.t3/userdata/providers/antigravity/abc"

    def shared(self, root, tool, args, profile=PROFILE):
        """A call in T3's shared Antigravity process: no thread id in the environment, the main chat's conversation on stdin (a helper's own id beside it)."""
        payload = json.dumps({"toolCall": {"name": tool, "args": args}, "cwd": "/", "conversationId": "a-helper", **({"rootConversationId": root} if root else {})})
        done = self.run_command(self.in_scratch(command("antigravity")), "", payload, GEMINI_HOME=profile)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_a_chat_in_the_shared_process_keeps_its_limits(self):
        self.thread("workflow:j", "Seat: Builder", run=("steward-x", "run-steward"))
        self.thread("s", "Seat: Scout")
        self.thread("t", "Seat: Builder")
        for thread in ("workflow:j", "s", "t"):
            self.provider_thread(thread, "chat-" + thread, driver="antigravity", instance_id="antigravity")
        self.assertEqual(self.shared("chat-workflow:j", *WRITES[1][2:])["decision"], "deny")
        self.assertEqual(self.shared("chat-s", *WRITES[0][2:])["decision"], "deny")
        self.assertEqual(self.shared("chat-t", *WRITES[0][2:]), {})
        for root in ("chat-s", "chat-t"):
            self.assertEqual(self.shared(root, "schedule", {})["decision"], "deny")
        self.assertEqual([r["thread"] for r in self.lines("agent-harness/guard.jsonl")], ["workflow:j", "s", "s", "t"])

    def test_a_chat_t3_cannot_name_is_not_limited_and_raises_the_alert_only_under_t3(self):
        for root in ("nobody", None):
            self.assertEqual(self.shared(root, *WRITES[0][2:]), {})
        self.assertEqual([(r["outcome"], r["conversation"]) for r in self.lines("agent-ops/workflows.jsonl")], [("record-read-failed", root) for root in ("nobody", "")])
        self.write(self.homelab, {"projectIds": ["chat"]})
        self.assertEqual(self.run_command(self.in_scratch(command("antigravity")), "", json.dumps({"toolCall": {"name": WRITES[0][2], "args": WRITES[0][3]}, "cwd": "/", "rootConversationId": "nobody"}),
                                          GEMINI_HOME=self.PROFILE, T3CODE_HOME=str(self.home / ".t3")).stdout.count("deny"), 1, "the homelab chat's machine refuses a chat nobody knows")
        self.assertEqual([r["conversation"] for r in self.lines("agent-ops/workflows.jsonl")][2:], ["nobody"])
        homelab = self.lines("agent-ops/workflows.jsonl")[2:]
        for name, rows in (("pace-first", [google_alerts.UNKNOWN, *homelab]), ("tool-first", [*homelab, google_alerts.UNKNOWN])):
            watchdog.scenario("the-homelab-chats-machine-" + name, "writeJsonl(wfLog, %s.map((row, i) => ({...row, utc: iso(20000 - i * 1000)})));" % json.dumps(rows) + """
const seen = await scan();
oneMessage('one message for both hooks', seen, 'which chat a Google conversation is', "only the homelab chat's machine refuses them every tool");
if (JSON.stringify(seen).includes('new T3 threads are refused')) fail('a second alert says the opposite');
await quiet('the same break', 2);
""")
        self.homelab.unlink()
        (self.home / ".local/state/agent-ops/workflows.jsonl").write_text("")
        self.shared("nobody", *READS[1][2:])
        watchdog.scenario("a-google-chat-that-uses-no-tool", """
writeJsonl(wfLog, [{utc:iso(20000), ...%s}]);
oneMessage('the row of the pace check alone', await scan(), 'which chat a Google conversation is', 'nobody', 'Stop by hand');
await quiet('the same row', 2);
""" % json.dumps(google_alerts.UNKNOWN))
        watchdog.scenario("a-google-chat-nobody-knows", "fs.copyFileSync(%s, wfLog);" % json.dumps(str(self.home / ".local/state/agent-ops/workflows.jsonl")) + """
oneMessage('the first unknown chat', await scan(), 'which chat a Google conversation is', 'nobody', 'Stop by hand');
await quiet('the same break', 2);
fs.appendFileSync(wfLog, JSON.stringify({utc:iso(2000), ...%s}) + '\\n');
await quiet('the row of the pace check in the same break', 2);
fs.appendFileSync(wfLog, JSON.stringify({utc:iso(1000), ...%s}) + '\\n');
oneMessage('a full stop in the break', await scan(), 'if Main runs on Google, it is refused too', 'pace-check release-next antigravity');
""" % (json.dumps(google_alerts.UNKNOWN), json.dumps(google_alerts.STOPPED)))
        rows = len(self.lines("agent-ops/workflows.jsonl"))
        self.assertEqual(self.shared("nobody", "schedule", {}, profile="/home/x/.gemini"), {})
        self.assertEqual(len(self.lines("agent-ops/workflows.jsonl")), rows)

    def test_a_crashed_check_in_t3s_shared_process_refuses_nothing_and_tells_the_coordinator_once(self):
        log = self.home / ".local/state/agent-ops/workflows.jsonl"
        for break_it in ((self.home / CHECK).unlink, lambda: (self.home / CHECK).write_text("raise ValueError")):
            break_it()
            self.assertEqual(self.shared("nobody", *WRITES[0][2:]), {})
        self.assertEqual(self.shared("nobody", *WRITES[0][2:], profile="/home/x/.gemini"), {})
        self.assertEqual([r["outcome"] for r in self.lines("agent-ops/workflows.jsonl")], ["google-check-failed"] * 2)
        watchdog.scenario("a-google-check-that-crashed", "fs.copyFileSync(%s, wfLog);" % json.dumps(str(log)) + """
oneMessage('the crash', await scan(), 'missing or broken', 'read-only jobs there may use every tool');
await quiet('the same crash', 2);
""")

    def test_only_antigravitys_own_schedule_is_refused(self):
        thread = self.thread("t")
        self.assertEqual(self.ask(thread, "schedule", {}, "claude"), ("", ""))
        for tool in ("list_schedules", "mcp_t3-code_schedule_task"):
            self.assertEqual(self.ask(thread, tool, {}, "antigravity"), ("", ""))
        done = self.run_command(self.in_scratch(command("antigravity")), thread, "{")
        self.assertEqual(json.loads(done.stdout), {})

    def test_allowed_calls_pass_and_blocked_calls_are_denied(self):
        self.thread("t")
        self.thread("s", "Seat: Scout")
        self.assertEqual(self.ask("t", *READS[0][2:], app="antigravity")[0], "allow")
        self.assertEqual(self.ask("t", *WRITES[0][2:], app="antigravity")[0], "")
        self.assertEqual(self.ask("s", *WRITES[0][2:], app="antigravity")[0], "deny")

    def test_when_off_or_missing_or_crashed_a_normal_thread_passes_with_empty_json(self):
        self.write(".config/agent-harness/caller-limits.off", "")
        self.assertEqual(self.ask(self.thread("workflow:1", run=("steward-x", "run-steward")), *READS[0][2:], app="antigravity"), ("", ""))
        (self.home / ".config/agent-harness/caller-limits.off").unlink()
        (self.home / CHECK).unlink()
        self.assertEqual(self.ask("t", *READS[0][2:], app="antigravity"), ("", ""))

    def test_the_caller_check_out_of_time_is_a_refusal(self):
        source = (self.home / CHECK).read_text().replace("DEADLINE_S = 15", "DEADLINE_S = 1").replace("def caller(thread_id, conversation=None):\n", "def caller(thread_id, conversation=None):\n    signal.pause()\n")
        self.hook("caller_limits.py", source)
        self.assertEqual(self.ask("t", *READS[0][2:], app="antigravity")[0], "deny")
        self.assertEqual([line["check"] for line in self.lines("agent-harness/guard.jsonl")], ["caller check"])

    def test_the_homelab_chat_gets_its_allow_on_allowed_calls(self):
        self.write(self.homelab, {"projectIds": ["chat"]})
        call = ("run_command", {"CommandLine": BOT["command"]}, "antigravity")
        self.assertEqual(self.ask(self.thread("c", project="chat"), *call)[0], "allow")


class Reminder(Home):
    def setUp(self):
        super().setUp()
        decision = self.home / ".t3/workflows/decision.ts"  # names Main
        decision.parent.mkdir()
        shutil.copy(ROOT / "dot_t3/workflows/decision.ts", decision)
        self.main_id = re.search(r'^const MAIN_THREAD_ID = "(.+)";$', decision.read_text(), re.M)[1]

    def remind(self, brief):
        self.thread("t", brief)
        (self.home / HARNESS / "seats/coordinator.md").write_text("x")
        done = self.run_command(command("claude", "SessionStart"), "t", "{}")
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_example_5_the_coordinator_gets_its_role_and_playbook_back(self):
        said = self.remind("Seat: Coordinator · a model\n\nRead ~/the/playbook.md\nThird.\nFourth.")
        self.assertIn("Seat: Coordinator · a model\nRead ~/the/playbook.md\nThird.\n\nThat is still your role.", said)
        self.assertIn(str(self.home / HARNESS / "seats/coordinator.md"), said)
        self.assertNotIn("Fourth", said)

    def test_only_the_coordinator_is_also_sent_to_its_notes(self):
        notes = ", and ~/.local/share/coordinator-workspace/STATE.md."
        self.assertTrue(self.remind("Seat: Coordinator · a model").endswith(notes))
        self.assertNotIn("STATE.md", self.remind("Seat: Lead · a model"))

    def restart(self, thread_id, ordinal, text, started="1"):
        """A later message that T3 sent with an empty history."""
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            add_message(db, thread_id, "restart-%d" % ordinal, "user", str(ordinal), text)
            run = {"run_id": "run-%d" % ordinal, "thread_id": thread_id, "ordinal": ordinal, "requested_at": str(ordinal), "status": "completed" if started else "queued",
                   "payload_json": json.dumps({"userMessageId": "restart-%d" % ordinal, "freshContext": True, "startedAt": started})}
            db.execute("INSERT INTO fixture_rows VALUES ('run', ?)", (json.dumps(run),))

    def test_a_chat_restarted_with_an_empty_history_is_reminded_of_the_message_since_then(self):
        """28 December 2026: the lead of AGENT-756 was told it still led the job this chat had a week before."""
        old = "Seat: Lead · model gemini-helium high (seat-models get lead)\nBar: cartwmic/dotfiles = shared\n# Tier 6 — five-harness parity"
        self.assertIn("Tier 6", self.remind(old))
        self.restart("t", 50, "Seat: Lead\n\nThe job between the two.")
        self.restart("t", 698, "Seat: Lead — claude-opus-5-6 low (Claude Code, through T3)\n\nYou are the lead of AGENT-756.")
        self.restart("t", 800, "Seat: Lead\n\nA restart that still waits.", started=None)
        said = self.run_command(command("claude", "SessionStart"), "t", "{}").stdout
        self.assertIn("began:\n\nSeat: Lead — claude-opus-5-6 low (Claude Code, through T3)\nYou are the lead of AGENT-756.\n\nThat is still your role.", said)
        self.assertNotIn("Tier 6", said)

    def test_a_restart_that_names_no_role_keeps_the_last_role_named(self):
        """The Coordinator's daily restart says only what to read."""
        self.remind("Seat: Coordinator · a model\nThe old job.")
        self.restart("t", 9, "Fresh start after the scheduled context clear. Read your playbook.")
        said = self.run_command(command("claude", "SessionStart"), "t", "{}").stdout.strip()
        self.assertIn("began:\n\nFresh start after the scheduled context clear. Read your playbook.\n\nThat is still your role.", said)
        self.assertIn(str(self.home / HARNESS / "seats/coordinator.md"), said)
        self.assertTrue(said.endswith("STATE.md."), said)
        self.assertNotIn("old job", said)
        self.restart("t", 10, "Seat: Lead\nAnother role.")
        self.restart("t", 11, "Go on.")
        said = self.run_command(command("claude", "SessionStart"), "t", "{}").stdout
        self.assertIn("began:\n\nGo on.\n\nThat is still your role.", said)
        self.assertNotIn("coordinator", said)

    def test_it_says_nothing_without_a_role(self):
        self.assertEqual(self.remind("Hello."), "")
        self.assertEqual(self.remind("Please review this.\nLine two.\nLine three.\nSeat: Builder · a model\nDo this."), "")

    def test_main_whose_first_message_names_no_role_is_sent_to_its_role_file(self):
        """An ordinary chat of the owner, with the same first message, gets nothing."""
        said = {}
        for thread_id in (self.main_id, "another-chat"):
            self.thread(thread_id, "Hello.", made_by="user")
            said[thread_id] = self.run_command(command("claude", "SessionStart"), thread_id, "{}").stdout.strip()
        playbook = self.home / HARNESS / "seats/main.md"
        self.assertEqual(said, {self.main_id: "Your history was just shortened. You are Main. Before you do anything else, read again, in full: %s." % playbook, "another-chat": ""})
        self.assertEqual(self.lines("agent-harness/guard.jsonl"), [])

    def test_codex_session_start_compact_reminds_builder_via_session_id_and_is_silent_without_role(self):
        """Card cf73a3f0 examples for Codex: a shortened Codex builder thread gets the same reminder (resolved via stdin session_id, since Codex hooks inherit no T3CODE_THREAD_ID); a thread without a role or outside T3 gets nothing."""
        codex_cmd = command("codex", "SessionStart")
        self.thread("codex-builder", "Seat: Builder · a model\nRead ~/brief.md")
        self.provider_thread("codex-builder", "01a2aa95-builder")
        self.thread("codex-plain", "Hello.", made_by="user")
        self.provider_thread("codex-plain", "01a2aa95-plain")
        payload = lambda sid: json.dumps({"session_id": sid, "hook_event_name": "SessionStart", "source": "compact", "cwd": str(self.home), "model": "gpt", "permission_mode": "default", "transcript_path": None})
        builder_out = self.run_command(codex_cmd, "", payload("01a2aa95-builder"))
        self.assertEqual(builder_out.returncode, 0, builder_out.stderr)
        claude_out = self.run_command(command("claude", "SessionStart"), "codex-builder", "{}")
        self.assertEqual(builder_out.stdout.strip(), claude_out.stdout.strip())
        self.assertIn("Seat: Builder · a model\nRead ~/brief.md", builder_out.stdout)
        self.assertEqual(self.run_command(codex_cmd, "", payload("01a2aa95-plain")).stdout.strip(), "")
        self.assertEqual(self.run_command(codex_cmd, "", payload("01a2aa95-standalone")).stdout.strip(), "")
        self.assertTrue(any(row.get("reason") == "codex-session-unmatched" for row in self.lines("agent-harness/guard.jsonl")))
        self.assertEqual(self.run_command(codex_cmd, "codex-builder", "{}").stdout.strip(), claude_out.stdout.strip())

    def test_pi_role_reminder_reminds_builder_and_is_silent_without_role(self):
        """Card cf73a3f0 examples for Pi: the role-reminder extension injects the exact caller_limits.py --remind text after compaction without duplicating it, and stays silent without a role."""
        ext = ROOT / "dot_pi/private_agent/extensions/role-reminder/index.ts"
        self.assertTrue(ext.is_file(), "missing Pi role-reminder extension: %s" % ext)
        self.thread("pi-builder", "Seat: Builder · a model\nRead ~/brief.md")
        self.thread("pi-plain", "Hello.", made_by="user")
        claude_text = self.run_command(command("claude", "SessionStart"), "pi-builder", "{}").stdout.strip()
        driver = """
import { pathToFileURL } from "node:url";
const [extPath] = process.argv.slice(1);
const mod = await import(pathToFileURL(extPath).href);
const sent = [];
const handlers = {};
const pi = {
  on(event, fn) { (handlers[event] ||= []).push(fn); },
  sendMessage(msg, opts) { sent.push({ msg, opts }); },
};
mod.default(pi);
for (const fn of handlers.session_compact || []) await fn({ type: "session_compact", reason: "manual", willRetry: false });
console.log(JSON.stringify({ sent, contextHandlers: (handlers.context || []).length }));
"""
        for tid, want in (("pi-builder", claude_text), ("pi-plain", ""), ("", "")):
            with self.subTest(tid=tid):
                done = self.run_command("node --input-type=module -e %s %s" % tuple(map(shlex.quote, (driver, str(ext)))), tid)
                self.assertEqual(done.returncode, 0, done.stderr)
                out = json.loads(done.stdout)
                self.assertEqual(out["contextHandlers"], 0)
                if not want:
                    self.assertEqual(out["sent"], [])
                else:
                    self.assertEqual(len(out["sent"]), 1)
                    self.assertEqual(out["sent"][0]["msg"]["content"], want)
                    self.assertEqual(out["sent"][0]["opts"], {"triggerTurn": False})


class EndOfTurn(Home):
    def test_a_building_helper_ends_its_turn_while_its_job_runs(self):
        """No Stop hook of the shared settings holds it. The job is one that the job counter sees."""
        shutil.copy(SOURCE / "hooks/stop_running_jobs.py", self.home / HARNESS / "hooks/stop_running_jobs.py")
        cmd = [sys.executable, "-c", "import signal; signal.alarm(120); signal.pause()"]
        job = subprocess.Popen(cmd, env={**os.environ, "RUN_AND_WAKE_JOB": "job-1"})
        self.addCleanup(job.wait)
        self.addCleanup(job.kill)
        self.write(".local/state/run-and-wake/log.jsonl", {"event": "start", "job": "job-1", "thread": "t", "pid": job.pid, "cmd": cmd})
        self.thread("t", "Seat: Builder · a model\nDo this.")
        self.assertEqual(self.run_command('python3 "$HOME/%s/hooks/stop_running_jobs.py" --count' % HARNESS, "t").stdout.strip(), "1")
        stops = [h["command"] for g in apps.rendered("claude")["hooks"]["Stop"] for h in g["hooks"]]
        self.assertTrue(stops)
        for stop in stops:
            with self.subTest(stop=stop):
                done = self.run_command(stop, "t", "{}")
                self.assertEqual((done.returncode, done.stderr), (0, ""))


class Wiring(unittest.TestCase):
    def test_personal(self):
        settings = apps.rendered("claude")
        group = next(g for g in settings["hooks"]["PreToolUse"] if "caller_limits.py" in g["hooks"][0]["command"])
        self.assertEqual((group["matcher"], group["hooks"][0]["onFailure"], group["hooks"][0]["timeout"]), ("*", "block", 30))
        self.assertEqual([g["matcher"] for g in settings["hooks"]["SessionStart"]], ["compact"])
        codex = apps.rendered("codex")
        self.assertEqual([g["matcher"] for g in codex["hooks"]["SessionStart"]], ["compact"])
        self.assertIn("caller_limits.py", codex["hooks"]["SessionStart"][0]["hooks"][0]["command"])
        trust = apps.access.chezmoi("personal", "execute-template", stdin=(ROOT / "run_after_90_codex_hook_trust.sh.tmpl").read_text())
        self.assertIn('--event sessionStart --label "role reminder"', trust)
        self.assertEqual(settings["permissions"]["deny"], [
            "Artifact", "ListAgents", "ReportFindings", "ScheduleWakeup", "Workflow",
            "mcp__t3-code__preview_act", "mcp__t3-code__preview_dialog", "mcp__t3-code__preview_evaluate",
            "mcp__t3-code__preview_navigate", "mcp__t3-code__preview_open", "mcp__t3-code__preview_recording_start",
            "mcp__t3-code__preview_recording_stop", "mcp__t3-code__preview_resize", "mcp__t3-code__preview_set_appearance",
            "mcp__t3-code__preview_snapshot", "mcp__t3-code__preview_status", "mcp__t3-code__preview_wait_for",
        ])
        self.assertEqual(settings["env"]["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"], "1")
        every = next(g for g in apps.rendered("antigravity")["agent-harness-shell-guard"]["PreToolUse"] if g["matcher"] == "*")
        self.assertEqual(["caller_limits.py" in h["command"] for h in every["hooks"] if "caller_limits.py" in h["command"]], [True])

    def test_the_switch_takes_out_all_four_and_nothing_else(self):
        """The way out before a revert: the script of before knows none of these entries and would leave them. Switched off, it leaves what a computer that never had them gets."""
        on = apps.access.chezmoi("personal", "execute-template", stdin=(ROOT / apps.TEMPLATES["claude"]).read_text())
        switch = "\nCALLER_LIMITS=%s\n"
        self.assertEqual(on.count(switch % "true"), 1)
        off = on.replace(switch % "true", switch % "false")
        apply = lambda script, settings: json.loads(subprocess.run(["sh", "-c", script], input=json.dumps(settings), capture_output=True, text=True, check=True, timeout=30).stdout)
        mine = {event: {"matcher": "x", "hooks": [{"type": "command", "command": "mine"}]} for event in ("PreToolUse", "SessionStart", "Stop")}
        for start in ({}, {"hooks": {event: [group] for event, group in mine.items()}, "permissions": {"deny": ["Mine"]}, "env": {"MINE": "1"}}):
            with self.subTest(start=start):
                added, never = apply(on, start), apply(off, start)
                self.assertEqual(apply(off, added), never)
                for ours in ("caller_limits.py", "CLAUDE_CODE_DISABLE_ADVISOR_TOOL", "Artifact", "Workflow"):
                    self.assertIn(ours, json.dumps(added))
                    self.assertNotIn(ours, json.dumps(never))
        self.assertEqual((never["permissions"], never["env"]["MINE"]), (start["permissions"], "1"))
        self.assertEqual([group in never["hooks"][event] for event, group in mine.items()], [True] * 3)

    def test_an_apply_takes_out_the_stop_hook_that_held_a_building_helper(self):
        script = apps.access.chezmoi("personal", "execute-template", stdin=(ROOT / apps.TEMPLATES["claude"]).read_text())
        apply = lambda settings: json.loads(subprocess.run(["sh", "-c", script], input=json.dumps(settings), capture_output=True, text=True, check=True, timeout=30).stdout)
        mine, retired = ({"type": "command", "command": command} for command in ("mine", 'python3 "$HOME/%s/hooks/stop_running_jobs.py"; [ $? -eq 2 ] && exit 2; exit 0' % HARNESS))
        never = apply({"hooks": {"Stop": [{"hooks": [mine]}]}})
        self.assertIn({"hooks": [mine]}, never["hooks"]["Stop"])
        self.assertNotIn("stop_running_jobs.py", json.dumps(never))
        for name, stop in {"a group of its own": [{"hooks": [mine]}, {"hooks": [retired]}], "in the owner's group": [{"hooks": [mine, retired]}]}.items():
            with self.subTest(name):
                self.assertEqual(apply({"hooks": {"Stop": stop}}), never)

    def test_the_work_profile_has_none_of_it(self):
        settings = apps.rendered("claude", "axon-work-computer")
        self.assertNotIn("permissions", settings)
        self.assertNotIn("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", settings.get("env", {}))
        for name in ("caller_limits.py", "stop_running_jobs.py"):
            self.assertNotIn(name, json.dumps(settings))
        codex_work = apps.rendered("codex", "axon-work-computer")
        self.assertNotIn("SessionStart", codex_work.get("hooks", {}))
        self.assertNotIn("caller_limits.py", json.dumps(codex_work))
        trust_work = apps.access.chezmoi("axon-work-computer", "execute-template", stdin=(ROOT / "run_after_90_codex_hook_trust.sh.tmpl").read_text())
        self.assertNotIn("sessionStart", trust_work)
        self.assertNotIn("REMIND_CMD", trust_work)


if __name__ == "__main__":
    unittest.main()
