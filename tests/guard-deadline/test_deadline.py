"""The time limit of the safety checks, tested in this process: guard_deadline.py, the order of all the limits (read from the rendered files), what each adapter answers
when its own limit runs out, and the merge lookup. test_examples.py runs the same rules through each app's own entries."""
import importlib.util
import io
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apps import EXTENSIONS, FOREVER, HANGS, HOOKS, ROOT, SLOW, LogPipe, Machine, entries  # noqa: E402
import hooks_render  # noqa: E402

RENDERED = hooks_render.hooks_dir("personal")
sys.path.insert(0, str(RENDERED))
import bash_rules  # noqa: E402
import guard_deadline  # noqa: E402
import refuse_pattern_kill  # noqa: E402

REFUSED = "refused in agent sessions: the %s did not finish in %g seconds, so this call was not checked and did not run."


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def number(path, name):
    """A limit written in a source file, in seconds (`NAME = 15`, or TypeScript's `NAME = 25_000;` in milliseconds)."""
    found = re.findall(r"(?m)^(?:export const )?%s = ([\d._]+)" % name, path.read_text())
    assert len(found) == 1, (path, name, found)
    value = float(found[0].replace("_", ""))
    return value / 1000 if path.suffix == ".ts" else value


def setenv(test, **values):
    """Environment variables for this test only."""
    for name, value in values.items():
        old = os.environ.get(name)
        test.addCleanup(lambda name=name, old=old: os.environ.pop(name, None) if old is None else os.environ.update({name: old}))
        os.environ[name] = str(value)


class LogCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.log = Path(folder) / "made/on/demand/guard.jsonl"
        setenv(self, AGENT_HARNESS_GUARD_LOG=self.log)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


class Deadline(LogCase):
    def hanging(self, first="pass"):
        """A process whose check never ends, with a limit of a tenth of a second and an `except Exception` around the check. It runs `first` before."""
        code = "import os, sys\n%s\nsys.path.insert(0, %r)\nimport guard_deadline\nguard_deadline.arm('page check', 0.1)\ntry:\n    exec(%r)\nexcept Exception:\n    pass\n" % (first, str(RENDERED), SLOW % FOREVER)
        process = subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.wait, 60)
        self.addCleanup(process.kill)
        return process

    def test_a_check_still_running_at_its_limit_refuses_and_logs_and_no_except_in_it_can_stop_that(self):
        process = self.hanging()
        self.assertEqual(process.communicate(timeout=50)[1], guard_deadline.refusal("page check", 0.1) + "\n")
        self.assertEqual(process.returncode, 2)
        self.assertEqual([(l["check"], l["limit"], l["timed_out_s"]) for l in self.lines()], [("page check", "check", 0.1)])

    def test_the_answer_goes_out_before_the_log_line_is_written(self):
        """The log is a pipe here. Writing to it blocks until this test reads it, as a disk that hangs would, and the answer is there before."""
        self.log.parent.mkdir(parents=True)
        os.mkfifo(self.log)
        process = self.hanging()
        self.assertTrue(select.select([process.stderr], [], [], 50)[0], "no answer while the log could not be written")
        self.assertEqual(process.stderr.readline(), guard_deadline.refusal("page check", 0.1) + "\n")
        self.assertEqual(json.loads(self.log.read_text())["check"], "page check")
        self.assertEqual(process.wait(50), 2)

    def test_the_call_is_refused_and_logged_when_the_refusal_cannot_be_written(self):
        self.assertEqual(self.hanging("os.close(2)").wait(50), 2)
        self.assertEqual([l["check"] for l in self.lines()], ["page check"])

    def test_the_words_say_what_happened_and_what_to_do(self):
        text = guard_deadline.refusal("page check", 35)
        self.assertTrue(text.startswith(REFUSED % ("page check", 35)))
        self.assertIn("Run it once more. If it is refused again, stop and tell your lead", text)

    def test_a_log_that_cannot_be_written_does_not_undo_the_refusal(self):
        self.log.parent.parent.mkdir(parents=True)
        self.log.parent.write_text("a file where the folder should be")
        self.assertEqual(guard_deadline.expired("page check", 45, "pi"), guard_deadline.refusal("page check", 45))

    def test_without_its_time_limit_file_a_check_still_works(self):
        """An older or half-applied install: the check has no limit of its own then, and does everything else."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        for name in ("refuse_pattern_kill.py", "browse_only_hook.py", "browse_only.py"):
            shutil.copy(RENDERED / name, folder)
        for name, args, command in (("refuse_pattern_kill.py", [], "pkill x"), ("browse_only_hook.py", ["--harness", "claude"], "open -a 'Google Chrome'")):
            done = subprocess.run([sys.executable, str(folder / name), *args], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}), capture_output=True, text=True,
                                  timeout=60, env=dict(os.environ, HOME=str(folder)))
            self.assertEqual(done.returncode, 2, name + done.stderr)


class SlowCheck(LogCase):
    """A check that ends by itself. With SLOW_S at 0 every check took too long."""

    def run_check(self, work="", slow_s=0, limit=50):
        """(exit code, stdout, stderr) of a check that does `work` and then refuses the call."""
        code = ("import signal, sys\nsys.path.insert(0, %r)\nimport guard_deadline\nguard_deadline.SLOW_S = %g\nguard_deadline.arm('page check', %g)\n%s\n"
                "print('answer')\nprint('why', file=sys.stderr)\nsys.exit(2)\n" % (str(RENDERED), slow_s, limit, work))
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        return done.returncode, done.stdout, done.stderr

    def test_a_slow_check_writes_one_line_and_a_log_that_hangs_does_not_hold_its_answer_back(self):
        """Nobody reads the pipe until the check has ended, so writing to it blocks, as on a disk that hangs."""
        pipe = LogPipe(self.log)
        self.assertEqual(self.run_check("sum(range(3 * 10**7))"), (2, "answer\n", "why\n"))  # work of some tenths of a second
        self.addCleanup(pipe.open().close)
        note, = pipe.notes(1)
        self.assertGreater(note.pop("took_s"), 0)  # counted from `arm`, not from the end
        del note["ts"]
        self.assertEqual(note, {"action": "slow", "rule": "slow-check", "check": "page check", "limit_s": 50})  # no `timed_out_s`: that field counts refusals

    def noted(self, seconds):
        """(the log lines, the seconds since the start) after a check that began `seconds` ago has ended, and the process that writes the line too."""
        started = time.monotonic() - seconds
        guard_deadline.note_if_slow("page check", 50, started)
        since = time.monotonic() - started
        try:
            os.waitpid(-1, 0)
        except ChildProcessError:  # none was started, or it has ended already
            pass
        return self.lines(), since

    def test_the_line_has_the_seconds_the_check_took(self):
        (note,), since = self.noted(guard_deadline.SLOW_S + 1)
        self.assertGreaterEqual(note["took_s"], guard_deadline.SLOW_S + 1)
        self.assertLessEqual(note["took_s"], since + 0.05)  # the line is rounded to a tenth

    def test_a_quick_check_starts_no_process_and_writes_nothing(self):
        guard_deadline.note_if_slow("page check", 50, time.monotonic() - guard_deadline.SLOW_S + 5)
        self.assertRaises(ChildProcessError, os.waitpid, -1, 0)  # this process has no child
        self.assertEqual(self.run_check(slow_s=guard_deadline.SLOW_S), (2, "answer\n", "why\n"))
        self.assertFalse(self.log.exists())

    def test_the_number_is_the_owners(self):
        self.assertEqual(guard_deadline.SLOW_S, 10)

    def test_only_the_personal_profile_has_the_note(self):
        """The core limit is on the personal computer, and the approved change leaves the work computer as it is."""
        self.assertIn("def note_if_slow", hooks_render.render("personal", hooks_render.DEADLINE))
        for profile in ("axon-work-computer", "termux"):
            text = hooks_render.render(profile, hooks_render.DEADLINE)
            for word in ("note_if_slow", "SLOW_S", "slow-check", "atexit"):
                self.assertNotIn(word, text, profile)

    def test_a_run_that_timed_out_has_only_its_refusal(self):
        self.run_check("guard_deadline.expired('page check', 1, 'check')")
        self.run_check("signal.pause()", limit=0.4)
        self.assertEqual([l["action"] for l in self.lines()], ["refuse", "refuse"])


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
class LimitOrder(unittest.TestCase):
    """Each limit must be longer than the ones inside it. An inner one that runs out later than the outer one never answers, and in Cursor and Antigravity the call then runs."""
    START_S = 5  # room for one check or adapter to start; the slowest seen on a busy computer took 4.5 s with its work

    def own(self, name):
        return number(RENDERED / name, "DEADLINE_S")

    def adapter(self, path, name="GUARD_LIMIT_S"):
        return number(ROOT / path, name)

    def test_the_lookups_inside_each_check_end_before_the_check_does(self):
        shell = self.own("refuse_pattern_kill.py")
        for path, name in ((RENDERED / "refuse_pattern_kill.py", "LAND_REVIEW_LOOKUP_S"), (RENDERED / "refuse_pattern_kill.py", "DOOR_LOOKUP_S"),
                           (hooks_render.hooks_dir("axon-work-computer") / "bash_rules.py", "VISIBILITY_LOOKUP_S")):
            self.assertLess(number(path, name), shell, name)
        for name in ("bash_rules.py", "refuse_pattern_kill.py", "gh_surface.py"):  # and no lookup is written with a longer number in place
            for seconds in re.findall(r"timeout=(\d+)", (RENDERED / name).read_text()):
                self.assertLess(int(seconds), shell, name)
        self.assertLess(2 * number(RENDERED / "shartifact_vouch_gate.py", "LOOKUP_S"), self.own("shartifact_vouch_gate.py"))
        self.assertLess(5 + number(RENDERED / "t3_text_leak.py", "TIMEOUT_S"), self.own("t3_text_gate.py"))  # 5: `git remote`

    def test_each_adapter_waits_longer_than_the_check_it_runs(self):
        hooks, extensions = "dot_local/share/agent-harness/hooks/", "dot_pi/private_agent/extensions/"
        for check, adapters in {
                "refuse_pattern_kill.py": [self.adapter("dot_cursor/hooks/executable_shell_guard.py"), self.adapter(hooks + "executable_antigravity_guard.py"),
                                           self.adapter(extensions + "refuse-pattern-kill/index.ts", "GUARD_LIMIT_MS")],
                "browse_only_hook.py": [self.adapter("dot_cursor/hooks/executable_browse_only_guard.py"), self.adapter(hooks + "executable_browse_only_antigravity.py"),
                                        self.adapter(extensions + "browse-only/index.ts", "GUARD_LIMIT_MS")],
                "shartifact_vouch_gate.py": [self.adapter(hooks + "executable_vouch_adapter.py", "GATE_TIMEOUT_S")]}.items():
            for limit in adapters:
                self.assertGreaterEqual(limit, self.own(check) + self.START_S, check)
        self.assertGreaterEqual(self.adapter(extensions + "t3-text-gate/index.ts", "TIMEOUT_MS"), self.own("t3_text_gate.py") + self.START_S)
        self.assertGreaterEqual(self.adapter(extensions + "shartifact-vouch/index.ts", "TIMEOUT_MS"), self.adapter(hooks + "executable_vouch_adapter.py", "GATE_TIMEOUT_S") + self.START_S)

    def test_each_app_waits_longer_than_what_its_entry_runs_and_refuses_after_that_where_it_can(self):
        """The rendered entries. An entry that runs several checks one after the other must outlast their sum, and the start of each. Cursor's two shell entries have no limit in the file: Cursor's own holds."""
        inner = {name: self.own(name) for name in ("refuse_pattern_kill.py", "browse_only_hook.py", "shartifact_vouch_gate.py", "t3_text_gate.py")}
        hooks = ROOT / HOOKS.replace(".local", "dot_local", 1)
        inner["antigravity_guard.py"] = number(hooks / "executable_antigravity_guard.py", "GUARD_LIMIT_S")
        inner["browse_only_antigravity.py"] = number(hooks / "executable_browse_only_antigravity.py", "GUARD_LIMIT_S")
        inner["vouch_adapter.py"] = number(hooks / "executable_vouch_adapter.py", "GATE_TIMEOUT_S")
        first = {"antigravity": number(hooks / "caller_limits.py", "DEADLINE_S")}  # there the caller check goes on to the browse-only one in the same program: two limits, one start
        seen = []
        for app in ("claude", "codex", "cursor", "antigravity"):
            for profile in ("personal", "axon-work-computer"):
                for _, handler in entries(app, profile):
                    names = sorted(name for name in inner if "hooks/" + name in handler["command"])
                    if app == "cursor" and not names:
                        self.assertRegex(handler["command"], r"cursor/hooks/(shell_guard|browse_only_guard)\.py")
                        self.assertNotIn("timeout", handler)
                        continue
                    if not names:
                        continue  # another hook of the harness, not one of the four checks
                    with self.subTest(app=app, profile=profile, names=names):
                        self.assertGreaterEqual(handler["timeout"], sum(inner[name] + self.START_S for name in names) + first.get(app, 0) * ("hooks/caller_limits.py" in handler["command"]))
                        self.assertEqual(handler.get("onFailure"), "block" if app in ("claude", "codex") else None)
                    seen.append((app, profile, *names))
        for app, shell in (("claude", [("refuse_pattern_kill.py",), ("browse_only_hook.py",)]), ("codex", [("browse_only_hook.py", "refuse_pattern_kill.py")])):
            for profile in ("personal", "axon-work-computer"):
                for names in shell:
                    self.assertIn((app, profile, *names), seen)
        for app, page in (("claude", "shartifact_vouch_gate.py"), ("codex", "vouch_adapter.py"), ("cursor", "vouch_adapter.py"), ("antigravity", "vouch_adapter.py")):
            self.assertIn((app, "personal", page), seen)
        for app in ("claude", "codex", "cursor"):
            self.assertIn((app, "personal", "t3_text_gate.py"), seen)


class Adapters(LogCase):
    """What each adapter answers when the check under it never answers. The check here sleeps, with no limit of its own, and the adapter's limit is cut to half a second."""

    def setUp(self):
        super().setUp()
        self.machine = Machine(self)
        for name in ("refuse_pattern_kill.py", "browse_only_hook.py", "shartifact_vouch_gate.py"):
            (self.machine.hooks / name).write_text(SLOW % FOREVER)
        setenv(self, HOME=self.machine.home)

    def adapter(self, path, limit="GUARD_LIMIT_S"):
        module = load(self.machine.home / path)
        setattr(module, limit, 0.5)
        return module

    def assert_logged(self, check, app):
        self.assertEqual([(l["rule"], l["check"], l["limit"], l["timed_out_s"]) for l in self.lines()], [("timed-out", check, app, 0.5)])

    def test_cursor(self):
        for name, check in (("shell_guard", "shell command check"), ("browse_only_guard", "browse-only check")):
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                answer = self.adapter(".cursor/hooks/%s.py" % name).decide(self.payload("cursor"))
                self.assertEqual(answer["permission"], "deny")
                self.assertTrue(answer["agent_message"].startswith(REFUSED % (check, 0.5)))
                self.assertEqual(answer["user_message"], answer["agent_message"])
                self.assert_logged(check, "cursor")

    def test_antigravity(self):
        for name, check in (("antigravity_guard", "shell command check"), ("browse_only_antigravity", "browse-only check")):
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                answer = self.adapter("%s/%s.py" % (HOOKS, name)).decide(self.payload("antigravity"))
                self.assertEqual(answer["decision"], "deny")
                self.assertTrue(answer["reason"].startswith(REFUSED % (check, 0.5)))
                self.assert_logged(check, "antigravity")

    def test_the_page_adapter_in_each_app_that_uses_it(self):
        """A shell command too: the page check also looks for a page posted with curl, and one that hangs has not said there is none."""
        adapter = self.adapter(HOOKS + "/vouch_adapter.py", "GATE_TIMEOUT_S")
        for app in ("cursor", "antigravity", "pi", "codex"):
            with self.subTest(app):
                self.log.unlink(missing_ok=True)
                err = io.StringIO()
                with redirect_stderr(err):
                    text, code = adapter.gate(app, self.payload(app))
                answer = json.loads(text) if text else {}
                self.assertEqual((answer.get("permission") or answer.get("decision"), code), ("deny", 0) if text else (None, 2))
                self.assertIn(REFUSED % ("page check", 0.5), answer.get("agent_message") or answer.get("reason") or err.getvalue())
                self.assert_logged("page check", app)

    def payload(self, app):
        return json.dumps(self.machine.payload(app, "shell", "true")[1])

    @unittest.skipUnless(shutil.which("node"), "node needed")
    def test_pi_says_and_logs_what_the_python_adapters_do(self):
        """The same words and the same log fields, from Pi's TypeScript and from guard_deadline.py."""
        script = 'const m = await import(process.argv[1]); process.stdout.write(m.timedOut("page check", 60000));'
        path = self.machine.home / ".pi/agent/extensions" / EXTENSIONS[0] / "timed-out.ts"
        done = subprocess.run(["node", "--input-type=module", "-e", script, path.as_uri()], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout, guard_deadline.expired("page check", 60, "pi"), done.stderr)
        ours, theirs = self.lines()
        self.assertEqual({**ours, "ts": None}, {**theirs, "ts": None})


class PageLookups(unittest.TestCase):
    """A lookup of the page check that does not answer is told apart from one that fails: the first is a time-out, the second says what is wrong with the page."""

    def setUp(self):
        self.gate = load(RENDERED / "shartifact_vouch_gate.py")
        self.machine = Machine(self)
        setenv(self, SHARTIFACT_VOUCH_BIN=self.machine.bin / "vouch", SHARTIFACT_VOUCH_TIMEOUT=0.5)

    def test_a_slow_vouch_is_a_time_out_and_a_failing_one_is_not(self):
        content = "<!-- vouched-file: /vouched/page.md -->\nx"
        self.machine.program("vouch", HANGS)
        self.assertRaises(self.gate.TimedOut, self.gate.check_content, content)
        self.machine.program("vouch", "echo broken")
        self.assertEqual(self.gate.check_content(content), (False, "vouch verify did not return a usable result"))
        (self.machine.bin / "vouch").chmod(0o644)  # it cannot be started
        self.assertEqual(self.gate.check_content(content), (False, "vouch verify did not return a usable result"))

    def test_a_slow_server_is_a_time_out_and_one_that_is_not_there_is_not(self):
        with socket.create_server(("127.0.0.1", 0), backlog=0) as server:  # it never accepts
            setenv(self, SHARTIFACT_API_URL="http://127.0.0.1:%d/api/artifacts" % server.getsockname()[1])
            with self.subTest("connected, no answer"):
                self.assertRaises(self.gate.TimedOut, self.gate.effective, {"id": "a"})
            with self.subTest("its queue is full, so no connection either"):
                waiting = [socket.socket() for _ in range(8)]
                for one in waiting:
                    self.addCleanup(one.close)
                    one.setblocking(False)
                    one.connect_ex(server.getsockname())
                self.assertRaises(self.gate.TimedOut, self.gate.effective, {"id": "a"})
        self.assertRaises(self.gate.Deny, self.gate.effective, {"id": "a"})

    def test_an_older_python_that_has_its_own_socket_time_out_counts_it_too(self):
        """Python 3.9, as on macOS: socket.timeout is an OSError there, not a TimeoutError."""
        self.addCleanup(setattr, socket, "timeout", socket.timeout)
        socket.timeout = type("timeout", (OSError,), {})
        for slow in (socket.timeout("read"), urllib.error.URLError(socket.timeout("connect"))):
            self.assertTrue(self.gate.is_slow(slow))
        self.assertFalse(self.gate.is_slow(urllib.error.URLError(ConnectionRefusedError())))


class MergeLookup(LogCase):
    def lookup(self, body):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "gh").write_text("#!/bin/sh\n%s\n" % body)
        (folder / "gh").chmod(0o755)
        setenv(self, PATH="%s:%s" % (folder, os.environ["PATH"]))
        self.addCleanup(setattr, refuse_pattern_kill, "LAND_REVIEW_LOOKUP_S", refuse_pattern_kill.LAND_REVIEW_LOOKUP_S)
        refuse_pattern_kill.LAND_REVIEW_LOOKUP_S = 1
        return refuse_pattern_kill.requires_land_review("o/r")

    def test_only_a_slow_answer_is_unknown(self):
        self.assertIsNone(self.lookup(HANGS))
        self.assertIs(self.lookup("""echo '{"contexts": ["land/reviewed"]}'"""), True)
        self.assertIs(self.lookup("echo '{}'"), False)
        self.assertIs(self.lookup("exit 1"), False)  # an error is not a time-out: no change there

    def test_an_unknown_answer_refuses_the_merge_and_nothing_else(self):
        asked = []
        context = bash_rules.Context(profile="personal", env={"HOME": "/nowhere"}, cwd="/work", read_file=lambda path: None, origin_of=lambda folder: None,
                                     container=False, coordinator_repo=None, visibility=None, requires_land_review=lambda repo: asked.append(repo))
        rule, message, matched = bash_rules.refusal("gh pr merge 7 -R o/r", context)
        self.assertEqual((rule, asked), ("raw_merge", ["o/r"]))
        self.assertIn("the merge check did not finish: GitHub did not say in 5 seconds", message)
        self.assertIn("If it is refused again, stop and tell your lead", message)
        self.assertEqual(bash_rules.refusal("gh pr view 7 -R o/r", context), None)
        self.assertEqual(asked, ["o/r"])

    def test_the_log_line_carries_the_field_that_counts_every_time_out(self):
        refusal = bash_rules._merge_timed_out()
        self.assertEqual((refusal.log["timed_out_s"], refusal.log["reason"]), (5, "the land review lookup ran out of time"))


if __name__ == "__main__":
    unittest.main()
